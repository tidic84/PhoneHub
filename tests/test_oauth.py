"""Connexion OAuth pour un connecteur personnalisé (Claude Duet / claude.ai)."""

import base64
import hashlib
import json
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from phonefarm.mcp_server import build_http_app

PUBLIC = "https://pf.exemple.ts.net"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture
def oauth_cfg(fake_env, tmp_path):
    cfg, log = fake_env
    cfg.mcp.public_url = PUBLIC
    cfg.mcp.state_dir = str(tmp_path / "state")
    return cfg


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _register(client, redirect=CALLBACK):
    return client.post("/register", json={"redirect_uris": [redirect], "client_name": "Claude",
                                          "grant_types": ["authorization_code", "refresh_token"],
                                          "response_types": ["code"]})


def _authorize(client, reg, challenge):
    r = client.get("/authorize", params={
        "response_type": "code", "client_id": reg["client_id"], "redirect_uri": CALLBACK,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "etat123", "scope": "phonefarm",
        "resource": PUBLIC + "/mcp"}, follow_redirects=False)
    assert r.status_code == 302, r.text
    loc = r.headers["location"]
    assert loc.startswith(PUBLIC + "/oauth/consent?req=")
    return parse_qs(urlparse(loc).query)["req"][0]


def test_discovery_and_401(oauth_cfg):
    with TestClient(build_http_app(oauth_cfg)) as client:
        r = client.post("/mcp", json=INIT, headers=ACCEPT)
        assert r.status_code == 401
        assert "oauth-protected-resource" in r.headers.get("www-authenticate", "")
        prm = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert prm["resource"] == PUBLIC + "/mcp"
        meta = client.get("/.well-known/oauth-authorization-server").json()
        assert meta["issuer"].rstrip("/") == PUBLIC
        assert meta["registration_endpoint"] == PUBLIC + "/register"
        assert "S256" in meta["code_challenge_methods_supported"]
        # Le jeton statique (Claude Code) et l'URL secrète marchent toujours.
        assert client.post("/mcp", json=INIT, headers={
            **ACCEPT, "Authorization": "Bearer " + oauth_cfg.mcp.token}).status_code == 200
        assert client.post(f"/t/{oauth_cfg.mcp.token}/mcp", json=INIT, headers=ACCEPT).status_code == 200
        assert client.post("/t/mauvais/mcp", json=INIT, headers=ACCEPT).status_code == 404
        assert client.post("/mcp", json=INIT, headers={**ACCEPT, "Authorization": "Bearer faux"}).status_code == 401


def test_full_flow(oauth_cfg):
    with TestClient(build_http_app(oauth_cfg)) as client:
        r = _register(client)
        assert r.status_code == 201, r.text
        reg = r.json()
        verifier, challenge = _pkce()
        req = _authorize(client, reg, challenge)

        page = client.get("/oauth/consent", params={"req": req})
        assert page.status_code == 200 and "Claude" in page.text and "claude.ai" in page.text
        assert page.headers["x-frame-options"] == "DENY"

        bad = client.post("/oauth/consent", data={"req": req, "secret": "faux", "action": "allow"},
                          follow_redirects=False)
        assert bad.status_code == 401 and "incorrect" in bad.text

        ok = client.post("/oauth/consent", data={"req": req, "secret": "motdepasse-test", "action": "allow"},
                         follow_redirects=False)
        assert ok.status_code == 302
        loc = urlparse(ok.headers["location"])
        assert f"{loc.scheme}://{loc.netloc}{loc.path}" == CALLBACK
        q = parse_qs(loc.query)
        assert q["state"] == ["etat123"]
        code = q["code"][0]

        # Mauvais vérificateur PKCE : refusé.
        r = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": CALLBACK, "client_id": reg["client_id"],
                                        "client_secret": reg["client_secret"], "code_verifier": "x" * 50})
        assert r.status_code == 400
        r = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": CALLBACK, "client_id": reg["client_id"],
                                        "client_secret": reg["client_secret"], "code_verifier": verifier,
                                        "resource": PUBLIC + "/mcp"})
        assert r.status_code == 200, r.text
        tok = r.json()
        # Le code ne sert qu'une fois.
        r2 = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                         "redirect_uri": CALLBACK, "client_id": reg["client_id"],
                                         "client_secret": reg["client_secret"], "code_verifier": verifier})
        assert r2.status_code == 400

        r = client.post("/mcp", json=INIT, headers={**ACCEPT, "Authorization": "Bearer " + tok["access_token"]})
        assert r.status_code == 200 and "phone-farm" in r.text

        # Renouvellement : nouveau jeton, l'ancien ne marche plus.
        r = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": reg["client_id"], "client_secret": reg["client_secret"]})
        assert r.status_code == 200, r.text
        tok2 = r.json()
        assert client.post("/mcp", json=INIT, headers={
            **ACCEPT, "Authorization": "Bearer " + tok["access_token"]}).status_code == 401
        assert client.post("/mcp", json=INIT, headers={
            **ACCEPT, "Authorization": "Bearer " + tok2["access_token"]}).status_code == 200

    # Les connexions survivent à un redémarrage ; jetons stockés hachés seulement.
    state = open(oauth_cfg.mcp.state_dir + "/oauth.json").read()
    assert tok2["access_token"] not in state and tok2["refresh_token"] not in state
    with TestClient(build_http_app(oauth_cfg)) as client:
        assert client.post("/mcp", json=INIT, headers={
            **ACCEPT, "Authorization": "Bearer " + tok2["access_token"]}).status_code == 200
    # Changer le jeton MCP révoque tout.
    oauth_cfg.mcp.token = "y" * 32
    with TestClient(build_http_app(oauth_cfg)) as client:
        assert client.post("/mcp", json=INIT, headers={
            **ACCEPT, "Authorization": "Bearer " + tok2["access_token"]}).status_code == 401


def test_deny_and_bad_redirect(oauth_cfg):
    with TestClient(build_http_app(oauth_cfg)) as client:
        assert _register(client, "http://evil.example/cb").status_code == 400
        reg = _register(client).json()
        _, challenge = _pkce()
        req = _authorize(client, reg, challenge)
        r = client.post("/oauth/consent", data={"req": req, "action": "deny"}, follow_redirects=False)
        assert r.status_code == 302 and "error=access_denied" in r.headers["location"]
        # Demande consommée.
        assert client.get("/oauth/consent", params={"req": req}).status_code == 400


def test_consent_rate_limit(oauth_cfg, monkeypatch):
    import asyncio

    async def no_sleep(_):
        return None
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    with TestClient(build_http_app(oauth_cfg)) as client:
        reg = _register(client).json()
        _, challenge = _pkce()
        req = _authorize(client, reg, challenge)
        for _ in range(10):
            client.post("/oauth/consent", data={"req": req, "secret": "faux", "action": "allow"})
        r = client.post("/oauth/consent", data={"req": req, "secret": "motdepasse-test", "action": "allow"},
                        follow_redirects=False)
        assert r.status_code == 429


def test_without_public_url_no_oauth(fake_env):
    cfg, _ = fake_env
    with TestClient(build_http_app(cfg)) as client:
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404
        assert client.get("/oauth/consent").status_code == 404


def test_public_client_like_claude_ai(oauth_cfg):
    """DCR en client public (token_endpoint_auth_method=none), comme Claude."""
    with TestClient(build_http_app(oauth_cfg)) as client:
        r = client.post("/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude",
                                           "token_endpoint_auth_method": "none",
                                           "grant_types": ["authorization_code", "refresh_token"],
                                           "response_types": ["code"]})
        assert r.status_code == 201, r.text
        reg = r.json()
        assert not reg.get("client_secret")
        verifier, challenge = _pkce()
        req = _authorize(client, reg, challenge)
        ok = client.post("/oauth/consent", data={"req": req, "secret": "motdepasse-test", "action": "allow"},
                         follow_redirects=False)
        code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
        r = client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                        "redirect_uri": CALLBACK, "client_id": reg["client_id"],
                                        "code_verifier": verifier},
                        headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert r.status_code == 200, r.text
        tok = r.json()
        r = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": reg["client_id"]})
        assert r.status_code == 200 and r.json()["refresh_token"] != tok["refresh_token"]
        r = client.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                        "client_id": reg["client_id"]})
        assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
