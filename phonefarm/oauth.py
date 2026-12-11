"""Serveur d'autorisation OAuth 2.1 minimal pour le serveur MCP.

Pourquoi : un connecteur personnalisé Claude Duet / claude.ai ne peut pas envoyer d'en-tête
`Authorization` fixe. Il sait en revanche faire une connexion OAuth (enregistrement dynamique du
client, code d'autorisation + PKCE). Ce module la fournit pour un seul utilisateur : la page de
consentement demande le mot de passe du panneau web (ou, à défaut, le jeton MCP).

Le jeton MCP statique reste accepté en en-tête `Authorization: Bearer` (Claude Code).
Les jetons émis sont gardés hachés (SHA-256) dans `state_dir/oauth.json` ; changer le jeton MCP
(`gen-token`) invalide toutes les connexions OAuth.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
from collections import deque
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from . import auth

log = logging.getLogger("phonefarm.oauth")

ACCESS_TTL = 24 * 3600            # jeton d'accès : 1 jour
REFRESH_TTL = 90 * 24 * 3600      # jeton de renouvellement : 90 jours
CODE_TTL = 300                    # code d'autorisation : 5 minutes
PENDING_TTL = 600                 # page de consentement : 10 minutes
MAX_CLIENTS = 50
STATIC_CLIENT = "phonefarm-static-token"
SCOPE = "phonefarm"


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def redirect_uri_allowed(uri: str) -> bool:
    """https partout, http seulement vers la machine locale (Claude Code, outils en local)."""
    try:
        u = urlparse(uri)
    except ValueError:
        return False
    if u.scheme == "https" and u.hostname:
        return True
    return u.scheme == "http" and u.hostname in ("localhost", "127.0.0.1", "::1")


class PhoneFarmOAuth:
    """Implémente OAuthAuthorizationServerProvider du SDK MCP pour un seul utilisateur."""

    def __init__(self, *, public_url: str, static_token: str, password_hash: str = "",
                 state_dir: str = ""):
        self.public_url = public_url.rstrip("/")
        self.static_token = static_token
        self.password_hash = password_hash
        self.state_path = os.path.join(state_dir, "oauth.json") if state_dir else ""
        self._lock = threading.Lock()
        self.clients: dict[str, dict] = {}
        self.access: dict[str, dict] = {}     # hash -> données
        self.refresh: dict[str, dict] = {}    # hash -> données
        self.codes: dict[str, AuthorizationCode] = {}
        self.pending: dict[str, dict] = {}
        self.failures: deque[float] = deque()
        self._load()

    # ------------------------------------------------------------------ stockage
    def _load(self) -> None:
        if not self.state_path or not os.path.exists(self.state_path):
            return
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as e:
            log.warning("État OAuth illisible (%s), connexions remises à zéro", e)
            return
        if data.get("static_token_hash") != _h(self.static_token):
            log.info("Le jeton MCP a changé : connexions OAuth précédentes révoquées")
            return
        now = time.time()
        self.clients = data.get("clients", {})
        self.access = {k: v for k, v in data.get("access", {}).items() if v.get("expires_at", 0) > now}
        self.refresh = {k: v for k, v in data.get("refresh", {}).items() if v.get("expires_at", 0) > now}

    def _save(self) -> None:
        if not self.state_path:
            return
        data = {"static_token_hash": _h(self.static_token), "clients": self.clients,
                "access": self.access, "refresh": self.refresh}
        try:
            os.makedirs(os.path.dirname(self.state_path), exist_ok=True)
            tmp = self.state_path + ".tmp"
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            os.replace(tmp, self.state_path)
        except OSError as e:
            log.warning("Impossible d'enregistrer l'état OAuth dans %s : %s", self.state_path, e)

    # ------------------------------------------------------------------ clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        data = self.clients.get(client_id)
        return OAuthClientInformationFull.model_validate(data) if data else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not redirect_uri_allowed(str(uri)):
                raise RegistrationError("invalid_redirect_uri",
                                        "Adresse de retour refusée (https, ou http://localhost seulement)")
        with self._lock:
            self.clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
            while len(self.clients) > MAX_CLIENTS:
                oldest = min(self.clients, key=lambda c: self.clients[c].get("client_id_issued_at") or 0)
                self.clients.pop(oldest)
            self._save()
        log.info("Client OAuth enregistré : %s (%s)", client_info.client_name or "?", client_info.client_id)

    # ------------------------------------------------------------------ autorisation
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not redirect_uri_allowed(str(params.redirect_uri)):
            raise AuthorizeError("invalid_request", "Adresse de retour refusée")
        self._purge()
        req = secrets.token_urlsafe(32)
        self.pending[req] = {"client_id": client.client_id, "client_name": client.client_name or "",
                             "params": params, "expires_at": time.time() + PENDING_TTL}
        return f"{self.public_url}/oauth/consent?req={req}"

    def _purge(self) -> None:
        now = time.time()
        for store in (self.pending,):
            for k in [k for k, v in store.items() if v["expires_at"] < now]:
                store.pop(k, None)
        for k in [k for k, v in self.codes.items() if v.expires_at < now]:
            self.codes.pop(k, None)

    def _rate_limited(self) -> bool:
        now = time.time()
        while self.failures and self.failures[0] < now - 600:
            self.failures.popleft()
        return len(self.failures) >= 10

    def check_secret(self, value: str) -> bool:
        if self.password_hash:
            return auth.verify_password(value, self.password_hash)
        return hmac.compare_digest(value.encode(), self.static_token.encode())

    async def consent(self, request):
        """Page /oauth/consent : l'utilisateur confirme avec le mot de passe du panneau."""
        from starlette.responses import RedirectResponse

        self._purge()
        if request.method == "GET":
            req = request.query_params.get("req", "")
            form = {}
        else:
            form = await request.form()
            req = str(form.get("req", ""))
        pending = self.pending.get(req)
        if not pending:
            return self._page("Demande expirée ou inconnue. Relancez la connexion depuis Claude.", status=400)
        params: AuthorizationParams = pending["params"]
        redirect = str(params.redirect_uri)

        if request.method == "POST":
            if form.get("action") == "deny":
                self.pending.pop(req, None)
                return RedirectResponse(construct_redirect_uri(redirect, error="access_denied",
                                                               state=params.state), status_code=302)
            if self._rate_limited():
                return self._page("Trop d'essais. Réessayez dans 10 minutes.", status=429)
            if not self.check_secret(str(form.get("secret", ""))):
                self.failures.append(time.time())
                import asyncio
                await asyncio.sleep(1)
                return self._form(req, pending, error="Mot de passe incorrect.")
            self.pending.pop(req, None)
            code = secrets.token_urlsafe(32)
            self.codes[code] = AuthorizationCode(
                code=code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL,
                client_id=pending["client_id"], code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource, subject="owner")
            log.info("Connexion OAuth autorisée pour %s", pending["client_name"] or pending["client_id"])
            return RedirectResponse(construct_redirect_uri(redirect, code=code, state=params.state),
                                    status_code=302)
        return self._form(req, pending)

    def _form(self, req: str, pending: dict, error: str = ""):
        params: AuthorizationParams = pending["params"]
        host = urlparse(str(params.redirect_uri)).hostname or "?"
        name = pending["client_name"] or "Application inconnue"
        label = "Mot de passe du panneau Phone Farm" if self.password_hash else "Jeton MCP Phone Farm"
        err = f'<p class="err">{html.escape(error)}</p>' if error else ""
        body = f"""
<h1>Autoriser l'accès aux téléphones ?</h1>
<p><b>{html.escape(name)}</b> demande à piloter les téléphones de Phone Farm
(captures d'écran, gestes, installation d'applis, logs).</p>
<p class="small">Retour vers : <code>{html.escape(host)}</code></p>
{err}
<form method="post" action="/oauth/consent">
  <input type="hidden" name="req" value="{html.escape(req)}">
  <label>{label}<input type="password" name="secret" autocomplete="current-password" autofocus></label>
  <div class="row">
    <button type="submit" name="action" value="allow">Autoriser</button>
    <button type="submit" name="action" value="deny" class="ghost" formnovalidate>Refuser</button>
  </div>
</form>"""
        return self._page(body, raw=True, status=401 if error else 200)

    @staticmethod
    def _page(content: str, *, raw: bool = False, status: int = 200):
        from starlette.responses import HTMLResponse

        if not raw:
            content = f"<p>{html.escape(content)}</p>"
        doc = f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Phone Farm</title>
<style>body{{font-family:system-ui,sans-serif;background:#111418;color:#e8eaed;max-width:28rem;
margin:3rem auto;padding:0 1rem}}input{{display:block;width:100%;margin:.4rem 0 1rem;padding:.6rem;
border-radius:6px;border:1px solid #444;background:#1c2026;color:inherit;box-sizing:border-box}}
button{{padding:.6rem 1.2rem;border-radius:6px;border:0;background:#4c8bf5;color:#fff;font-size:1rem}}
.ghost{{background:#333}}.row{{display:flex;gap:.6rem}}.err{{color:#ff8a80}}.small{{color:#9aa0a6}}
</style></head><body>{content}</body></html>"""
        return HTMLResponse(doc, status_code=status, headers={
            "X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'",
            "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    # ------------------------------------------------------------------ codes et jetons
    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        code = self.codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(48)
        now = int(time.time())
        with self._lock:
            self.access[_h(access)] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                                       "expires_at": now + ACCESS_TTL, "refresh": _h(refresh)}
            self.refresh[_h(refresh)] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                                         "expires_at": now + REFRESH_TTL}
            self._save()
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Code déjà utilisé ou expiré")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        data = self.refresh.get(_h(refresh_token))
        if not data or data["client_id"] != client.client_id or data["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=data["client_id"], scopes=data["scopes"],
                            expires_at=data["expires_at"], resource=data.get("resource"), subject="owner")

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        h = _h(refresh_token.token)
        with self._lock:
            if self.refresh.pop(h, None) is None:
                raise TokenError("invalid_grant", "Jeton de renouvellement inconnu")
            for k in [k for k, v in self.access.items() if v.get("refresh") == h]:
                self.access.pop(k, None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.static_token and hmac.compare_digest(token.encode(), self.static_token.encode()):
            return AccessToken(token=token, client_id=STATIC_CLIENT, scopes=[], subject="owner")
        data = self.access.get(_h(token))
        if not data or data["expires_at"] < time.time():
            return None
        return AccessToken(token=token, client_id=data["client_id"], scopes=data["scopes"],
                           expires_at=data["expires_at"], resource=data.get("resource"), subject="owner")

    async def revoke_token(self, token) -> None:
        h = _h(token.token)
        with self._lock:
            if h in self.access:
                ref = self.access.pop(h).get("refresh")
                if ref:
                    self.refresh.pop(ref, None)
            if h in self.refresh:
                self.refresh.pop(h, None)
                for k in [k for k, v in self.access.items() if v.get("refresh") == h]:
                    self.access.pop(k, None)
            self._save()


def auth_settings(public_url: str):
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions

    base = public_url.rstrip("/")
    return AuthSettings(
        issuer_url=base,
        resource_server_url=base + "/mcp",
        client_registration_options=ClientRegistrationOptions(
            enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
        revocation_options=RevocationOptions(enabled=True),
        # Tous les jetons acceptés sont émis par ce serveur (ou sont le jeton statique).
        validate_token_resource=False,
    )
