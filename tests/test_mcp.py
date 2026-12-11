"""Tests du serveur MCP (en mémoire, en stdio et la protection HTTP par jeton)."""
import asyncio
import base64
import io
import sys
import threading
import time

import pytest
from PIL import Image as PILImage
from starlette.testclient import TestClient

from phonefarm.mcp_server import build_http_app, build_server, input_text_arg, parse_ui_xml
from tests.fake_adb import UI_XML


def call(mcp, name, args=None):
    from mcp import Client

    async def run():
        async with Client(mcp) as client:
            return await client.call_tool(name, args or {})
    return asyncio.run(run())


def text_of(result):
    return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")


def test_tool_list(fake_env):
    from mcp import Client
    cfg, _ = fake_env

    async def run():
        async with Client(build_server(cfg)) as client:
            return [t.name for t in (await client.list_tools()).tools]
    names = asyncio.run(run())
    for n in ["list_devices", "screenshot", "tap", "swipe", "type_text", "press_key", "launch_app",
              "install_apk", "get_logcat", "dump_ui", "tap_element"]:
        assert n in names
    assert "adb_shell" not in names  # désactivé par défaut
    cfg.mcp.allow_shell = True
    assert "adb_shell" in [t.name for t in asyncio.run(run_list(cfg))]


async def run_list(cfg):
    from mcp import Client
    async with Client(build_server(cfg)) as client:
        return (await client.list_tools()).tools


def test_screenshot_and_tap_use_image_coordinates(fake_env):
    cfg, log = fake_env
    mcp = build_server(cfg)

    from mcp import Client

    async def run():
        async with Client(mcp) as client:
            shot = await client.call_tool("screenshot", {"device": "galaxy"})
            tap = await client.call_tool("tap", {"x": 288, "y": 640, "device": "samsung"})
            return shot, tap
    shot, tap = asyncio.run(run())
    img = [c for c in shot.content if c.type == "image"][0]
    assert img.mime_type == "image/jpeg"
    w, h = PILImage.open(io.BytesIO(base64.b64decode(img.data))).size
    assert (w, h) == (576, 1280)  # 1080x2400 réduit à 1280 px de haut
    assert "screen (540,1200)" in text_of(tap)
    assert "SHELL input tap 540 1200" in log.read_text()


def test_device_resolution_errors(fake_env):
    cfg, _ = fake_env
    res = call(build_server(cfg), "tap", {"x": 1, "y": 1, "device": "iphone"})
    assert res.is_error and "No ready phone matches" in text_of(res)


def test_type_text_and_keys(fake_env):
    cfg, log = fake_env
    mcp = build_server(cfg)
    assert not call(mcp, "type_text", {"text": "hello world 100%"}).is_error
    assert not call(mcp, "press_key", {"key": "back"}).is_error
    assert "SHELL input text 'hello%sworld%s100\\%'" in log.read_text()
    assert "SHELL input keyevent 4" in log.read_text()
    with pytest.raises(ValueError):
        input_text_arg("café")


def test_ui_dump_and_tap_element(fake_env):
    cfg, log = fake_env
    mcp = build_server(cfg)
    out = text_of(call(mcp, "dump_ui"))
    assert 'text="JOUER"' in out and "clickable" in out
    assert "center=(288,853)" in out  # (540,1600) en coordonnées d'image
    res = call(mcp, "tap_element", {"text": "jouer"})
    assert not res.is_error
    assert "SHELL input tap 540 1600" in log.read_text()
    els = parse_ui_xml(UI_XML)
    assert els[1]["content_desc"] == "Réglages"


def test_logcat_and_install(fake_env):
    cfg, log = fake_env
    mcp = build_server(cfg)
    out = text_of(call(mcp, "get_logcat", {"grep": "FATAL"}))
    assert "FATAL EXCEPTION" in out and "Game started" not in out
    res = call(mcp, "install_apk", {"path": "game.apk"})
    assert "Success" in text_of(res)
    res = call(mcp, "install_apk", {"path": "/etc/passwd"})
    assert res.is_error and "must be inside" in text_of(res)


def test_http_token_gate(fake_env):
    cfg, _ = fake_env
    app = build_http_app(cfg)
    with TestClient(app) as client:
        assert client.post("/mcp", json={}).status_code == 404
        assert client.post("/mcp", json={}, headers={"Authorization": "Bearer faux"}).status_code == 401
        assert client.get("/.well-known/oauth-authorization-server").status_code == 404
        init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
        headers = {"Accept": "application/json, text/event-stream"}
        r = client.post("/mcp", json=init, headers={**headers, "Authorization": "Bearer " + cfg.mcp.token})
        assert r.status_code == 200, r.text
        r = client.post(f"/t/{cfg.mcp.token}/mcp", json=init, headers=headers)
        assert r.status_code == 200 and "phone-farm" in r.text
        assert client.post("/t/mauvais-jeton/mcp", json=init, headers=headers).status_code == 404


def test_streamable_http_end_to_end(fake_env):
    """Vrai serveur uvicorn + vrai client MCP HTTP (comme un connecteur distant)."""
    import socket
    import uvicorn
    from mcp import Client

    cfg, _ = fake_env
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(build_http_app(cfg), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)

    async def run():
        async with Client(f"http://127.0.0.1:{port}/t/{cfg.mcp.token}/mcp") as client:
            return await client.call_tool("list_devices", {})
    try:
        out = text_of(asyncio.run(run()))
    finally:
        server.should_exit = True
        th.join(5)
    assert "Galaxy A54 5G" in out and "unauthorized" in out


def test_stdio_end_to_end(fake_env, tmp_path):
    """Lance `python -m phonefarm mcp` comme le ferait Claude Code."""
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    cfg, _ = fake_env
    conf = tmp_path / "config.toml"
    conf.write_text(f'[adb]\nadb_path = "{cfg.adb.adb_path}"\n[mcp]\napk_dir = "{cfg.mcp.apk_dir}"\n')
    params = StdioServerParameters(command=sys.executable, args=["-m", "phonefarm", "-c", str(conf), "mcp"],
                                   cwd=str(__import__("pathlib").Path(__file__).parent.parent))

    async def run():
        async with Client(params) as client:
            return await client.call_tool("list_devices", {})
    assert "SM-A546B" in text_of(asyncio.run(run())) or "Galaxy" in text_of(asyncio.run(run()))
