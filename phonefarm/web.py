"""Serveur web : panneau de contrôle multi-téléphones (HTTP + WebSocket)."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
import tempfile
import time
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlparse

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import (FileResponse, HTMLResponse, JSONResponse, RedirectResponse,
                                 Response)
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import auth
from .adb import Adb, AdbError
from .config import Config
from .devices import DeviceManager
from .scrcpy import ScrcpyError

log = logging.getLogger("phonefarm.web")
STATIC = Path(__file__).parent / "static"
COOKIE = "phonefarm_session"
PUBLIC_PATHS = ("/login", "/favicon.ico")


def _cookies(scope) -> dict:
    for k, v in scope.get("headers", []):
        if k == b"cookie":
            c = SimpleCookie()
            c.load(v.decode("latin-1"))
            return {key: m.value for key, m in c.items()}
    return {}


def _header(scope, name: bytes) -> str:
    for k, v in scope.get("headers", []):
        if k == name:
            return v.decode("latin-1")
    return ""


class AuthMiddleware:
    """Exige le cookie de session partout sauf /login et /static."""

    def __init__(self, app, cfg: Config):
        self.app = app
        self.cfg = cfg

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope["path"]
        if path in PUBLIC_PATHS or path.startswith("/static/"):
            return await self.app(scope, receive, send)

        ok = auth.check_token(self.cfg.server.secret_key, _cookies(scope).get(COOKIE))
        # Protection contre les requêtes venant d'un autre site
        origin = _header(scope, b"origin")
        if ok and origin and (scope["type"] == "websocket" or scope.get("method") != "GET"):
            if urlparse(origin).netloc != _header(scope, b"host"):
                ok = False
        if ok:
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4401})
            return
        if path.startswith("/api/"):
            resp = JSONResponse({"error": "Non connecté"}, status_code=401)
        else:
            resp = RedirectResponse("/login", status_code=303)
        await resp(scope, receive, send)


def create_app(cfg: Config) -> Starlette:
    adb = Adb(cfg.adb.adb_path)
    manager = DeviceManager(adb, cfg)
    failures: dict[str, list[float]] = {}

    def resolve(serials) -> list[str]:
        if serials in (None, "", "all", ["all"]):
            return [s for s, d in manager.devices.items() if d.state == "device"]
        if isinstance(serials, str):
            serials = [s for s in serials.split(",") if s]
        return [s for s in serials if s in manager.devices]

    async def for_each(serials: list[str], fn) -> dict:
        async def one(s):
            try:
                return s, {"ok": True, "output": await fn(s)}
            except (AdbError, ScrcpyError) as e:
                return s, {"ok": False, "error": str(e)}
        return dict(await asyncio.gather(*(one(s) for s in serials)))

    # --- pages --------------------------------------------------------------
    async def index(request: Request):
        return FileResponse(STATIC / "index.html")

    async def login_page(request: Request):
        if request.method == "GET":
            return FileResponse(STATIC / "login.html")
        ip = request.client.host if request.client else "?"
        recent = [t for t in failures.get(ip, []) if t > time.time() - 600]
        failures[ip] = recent
        if len(recent) >= 10:
            return HTMLResponse("Trop d'essais, réessayez dans 10 minutes.", status_code=429)
        form = await request.form()
        if auth.verify_password(str(form.get("password", "")), cfg.server.password_hash):
            resp = RedirectResponse("/", status_code=303)
            resp.set_cookie(COOKIE, auth.make_token(cfg.server.secret_key, cfg.server.session_hours),
                            max_age=cfg.server.session_hours * 3600, httponly=True,
                            secure=bool(cfg.server.tls_cert), samesite="strict")
            return resp
        recent.append(time.time())
        await asyncio.sleep(1)
        return RedirectResponse("/login?erreur=1", status_code=303)

    async def logout(request: Request):
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    # --- API ------------------------------------------------------------------
    async def api_devices(request: Request):
        return JSONResponse({"devices": manager.list(), "adb_error": manager.last_error,
                             "allow_shell": cfg.server.allow_shell})

    async def api_screenshot(request: Request):
        serial = request.path_params["serial"]
        try:
            png = await adb.screenshot_png(serial)
        except AdbError as e:
            return JSONResponse({"error": str(e)}, status_code=500)
        name = f"capture-{serial.replace(':', '_')}-{time.strftime('%Y%m%d-%H%M%S')}.png"
        return Response(png, media_type="image/png",
                        headers={"Content-Disposition": f'inline; filename="{name}"'})

    async def api_packages(request: Request):
        serial = request.path_params["serial"]
        try:
            pkgs = await adb.list_packages(serial, third_party=request.query_params.get("all") != "1",
                                           filter_text=request.query_params.get("q", ""))
        except AdbError as e:
            return JSONResponse({"error": str(e)}, status_code=500)
        return JSONResponse({"packages": pkgs})

    async def api_install(request: Request):
        form = await request.form()
        upload = form.get("apk")
        if upload is None or not hasattr(upload, "read"):
            return JSONResponse({"error": "Aucun fichier APK reçu"}, status_code=400)
        serials = resolve(str(form.get("serials", "all")))
        tmpdir = tempfile.mkdtemp(prefix="phonefarm-apk-")
        path = os.path.join(tmpdir, "app.apk")
        try:
            with open(path, "wb") as fh:
                while chunk := await upload.read(1 << 20):
                    fh.write(chunk)
            results = await for_each(serials, lambda s: adb.install(s, path))
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        return JSONResponse({"results": results})

    async def api_app_action(request: Request):
        action = request.path_params["action"]
        body = await request.json()
        package = str(body.get("package", "")).strip()
        if not package or any(c in package for c in " ;&|$`'\"\\"):
            return JSONResponse({"error": "Nom de paquet invalide"}, status_code=400)
        fns = {"launch": adb.launch_app, "stop": adb.stop_app, "clear": adb.clear_app}
        if action not in fns:
            return JSONResponse({"error": "Action inconnue"}, status_code=404)
        results = await for_each(resolve(body.get("serials", "all")), lambda s: fns[action](s, package))
        return JSONResponse({"results": results})

    async def api_button(request: Request):
        body = await request.json()
        name = str(body.get("button", ""))
        async def press(s):
            stream = manager.streams.get(s)
            if stream and stream.session:
                await stream.button(name)
                return "ok"
            from .control import NAMED_KEYS
            if name in NAMED_KEYS:
                return await adb.shell(s, f"input keyevent {NAMED_KEYS[name]}")
            raise AdbError(f"Bouton {name} indisponible sans flux vidéo")
        return JSONResponse({"results": await for_each(resolve(body.get("serials", "all")), press)})

    async def api_wifi(request: Request):
        serial = request.path_params["serial"]
        try:
            return JSONResponse({"message": await adb.wifi_connect(serial)})
        except AdbError as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    async def api_connect(request: Request):
        body = await request.json()
        address = str(body.get("address", "")).strip()
        if not address or " " in address:
            return JSONResponse({"error": "Adresse invalide"}, status_code=400)
        try:
            fn = adb.disconnect if request.path_params["op"] == "disconnect" else adb.connect
            msg = await fn(address)
            await manager.refresh()
            return JSONResponse({"message": msg})
        except AdbError as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    async def api_shell(request: Request):
        if not cfg.server.allow_shell:
            return JSONResponse({"error": "Commande shell désactivée (allow_shell)"}, status_code=403)
        serial = request.path_params["serial"]
        body = await request.json()
        rc, out, err = await adb.run("shell", str(body.get("cmd", "")), serial=serial, timeout=60)
        return JSONResponse({"code": rc, "output": (out + err).decode("utf-8", "replace")[-100_000:]})

    async def api_restart_stream(request: Request):
        serial = request.path_params["serial"]
        stream = manager.streams.get(serial)
        if stream:
            await stream.stop()
        return JSONResponse({"ok": True})

    # --- WebSockets -----------------------------------------------------------
    async def ws_stream(ws: WebSocket):
        serial = ws.path_params["serial"]
        await ws.accept()
        try:
            stream = manager.get_stream(serial)
            client = await stream.add_client()
        except (KeyError, AdbError, ScrcpyError) as e:
            msg = "Téléphone introuvable" if isinstance(e, KeyError) else str(e)
            await ws.send_text(json.dumps({"type": "error", "message": msg}))
            await ws.close()
            return

        async def sender():
            while True:
                msg = await client.queue.get()
                if isinstance(msg, str):
                    await ws.send_text(msg)
                else:
                    await ws.send_bytes(msg)

        task = asyncio.create_task(sender())
        try:
            while True:
                text = await ws.receive_text()
                try:
                    msg = json.loads(text)
                except ValueError:
                    continue
                target = msg.pop("to", None)
                if target:  # mode synchro : même geste envoyé à d'autres téléphones
                    for s in resolve(target):
                        st = manager.streams.get(s)
                        if st and st.session:
                            await st.handle_input(dict(msg))
                else:
                    await stream.handle_input(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            task.cancel()
            stream.remove_client(client)

    async def ws_logcat(ws: WebSocket):
        serial = ws.path_params["serial"]
        pkg = ws.query_params.get("pkg", "").strip()
        level = ws.query_params.get("level", "V").upper()[:1]
        await ws.accept()
        args = ["logcat", "-v", "threadtime", "-T", "300"]
        if pkg:
            pid = await adb.pid_of(serial, pkg)
            if not pid:
                await ws.send_text(f"[phone-farm] L'application {pkg} ne tourne pas : lancez-la puis rouvrez les logs.\n")
                await ws.close()
                return
            args.append(f"--pid={pid}")
            await ws.send_text(f"[phone-farm] Logs de {pkg} (pid {pid})\n")
        if level in "VDIWEF":
            args.append(f"*:{level}")
        proc = await asyncio.create_subprocess_exec(
            adb.adb_path, "-s", serial, *args, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, stdin=asyncio.subprocess.DEVNULL)

        async def pump():
            buf: list[str] = []
            last = time.monotonic()
            while True:
                try:
                    line = await asyncio.wait_for(proc.stdout.readline(), 0.2)
                except asyncio.TimeoutError:
                    line = None
                if line == b"":
                    break
                if line:
                    buf.append(line.decode("utf-8", "replace"))
                if buf and (time.monotonic() - last > 0.2 or len(buf) > 200):
                    await ws.send_text("".join(buf))
                    buf.clear()
                    last = time.monotonic()
            if buf:
                await ws.send_text("".join(buf))
            await ws.send_text("[phone-farm] logcat terminé\n")

        task = asyncio.create_task(pump())
        try:
            while True:
                msg = await ws.receive_text()
                if msg == "clear":
                    await adb.run("logcat", "-c", serial=serial, timeout=15)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            task.cancel()
            with contextlib.suppress(ProcessLookupError):
                proc.kill()

    @contextlib.asynccontextmanager
    async def lifespan(app):
        if not cfg.server.secret_key:
            cfg.server.secret_key = auth.new_secret()
        await manager.start()
        yield
        await manager.close()

    routes = [
        Route("/", index),
        Route("/login", login_page, methods=["GET", "POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/api/devices", api_devices),
        Route("/api/devices/{serial}/screenshot", api_screenshot),
        Route("/api/devices/{serial}/packages", api_packages),
        Route("/api/devices/{serial}/wifi", api_wifi, methods=["POST"]),
        Route("/api/devices/{serial}/shell", api_shell, methods=["POST"]),
        Route("/api/devices/{serial}/restart", api_restart_stream, methods=["POST"]),
        Route("/api/apps/install", api_install, methods=["POST"]),
        Route("/api/apps/{action}", api_app_action, methods=["POST"]),
        Route("/api/buttons", api_button, methods=["POST"]),
        Route("/api/adb/{op}", api_connect, methods=["POST"]),
        WebSocketRoute("/ws/stream/{serial}", ws_stream),
        WebSocketRoute("/ws/logcat/{serial}", ws_logcat),
        Mount("/static", app=StaticFiles(directory=STATIC), name="static"),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.manager = manager
    app.add_middleware(AuthMiddleware, cfg=cfg)
    return app


def serve(cfg: Config) -> None:
    import uvicorn

    if not cfg.server.password_hash:
        raise SystemExit("Aucun mot de passe défini. Lancez : python -m phonefarm set-password")
    ssl = {}
    if cfg.server.tls_cert and cfg.server.tls_key:
        ssl = {"ssl_certfile": cfg.server.tls_cert, "ssl_keyfile": cfg.server.tls_key}
    else:
        log.warning("HTTPS désactivé : le décodage vidéo du navigateur ne marchera qu'en http://localhost")
    app = create_app(cfg)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level="info",
                ws_max_size=1 << 20, **ssl)
