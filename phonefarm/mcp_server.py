"""Serveur MCP : permet à Claude (Claude Code, Claude Duet…) de piloter les téléphones.

Deux modes :
  * stdio  : `python -m phonefarm mcp`            (Claude Code sur la même machine ou via SSH)
  * HTTP   : `python -m phonefarm mcp --http`     (connecteur distant, protégé par jeton)

Les outils passent par `adb` directement (indépendant du panneau web).
"""
from __future__ import annotations

import asyncio
import functools
import hmac
import io
import json
import logging
import os
import re
import shlex
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from . import control as C
from .adb import Adb, AdbError
from .config import Config
from .recording import Recorder, settings_from_config

log = logging.getLogger("phonefarm.mcp")

INSTRUCTIONS = """\
Phone Farm gives you real Android phones (different brands) plugged into a Linux box, for game/app testing.
Typical loop: list_devices -> screenshot(device) -> tap/swipe using the pixel coordinates of that screenshot
-> wait a moment -> screenshot again to check the result. `device` accepts a serial or part of the model or
brand name (e.g. "redmi", "samsung", "honor"); it can be omitted when only one phone is connected.
Coordinates are always in the pixel space of the most recent screenshot of that phone (the image may be
downscaled from the real screen; the server converts). Games (Unity, Unreal, Godot…) usually expose no UI tree,
so rely on screenshots; for regular Android UIs dump_ui/tap_element are more precise. Use get_logcat to look
for crashes (FATAL EXCEPTION, ANR) after an action.
To film a phone's screen: start_recording(device, name) -> gestures -> stop_recording(device); the mp4 stays on
the Linux box, get_recording_link gives a time-limited HTTPS download link.
"""


class PhoneFarmTools:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.adb = Adb(cfg.adb.adb_path)
        self.info_cache: dict[str, dict] = {}
        self.scales: dict[str, tuple[float, float]] = {}  # serial -> (scale_x, scale_y) image/écran

    # --- sélection du téléphone ---------------------------------------------------
    async def devices(self) -> list[dict]:
        out = []
        for e in await self.adb.devices():
            d = {"serial": e.serial, "state": e.state, "transport": e.transport,
                 "model": e.props.get("model", "").replace("_", " ")}
            if e.state == "device":
                if e.serial not in self.info_cache:
                    try:
                        self.info_cache[e.serial] = await self.adb.device_info(e.serial)
                    except AdbError:
                        self.info_cache[e.serial] = {}
                info = self.info_cache[e.serial]
                d.update({k: info.get(k) for k in ("brand", "manufacturer", "android", "screen")})
                d["model"] = info.get("model") or d["model"]
            out.append(d)
        return out

    async def resolve(self, device: str | None) -> str:
        devs = [d for d in await self.devices() if d["state"] == "device"]
        if not devs:
            raise ValueError("No phone ready. Check the USB cable and accept the USB debugging prompt on the phone.")
        if not device:
            if len(devs) == 1:
                return devs[0]["serial"]
            raise ValueError("Several phones are connected, pass `device`: "
                             + ", ".join(f"{d['model']} ({d['serial']})" for d in devs))
        for d in devs:
            if d["serial"] == device:
                return d["serial"]
        needle = device.lower()
        hits = [d for d in devs if needle in " ".join(
            str(d.get(k) or "") for k in ("model", "brand", "manufacturer", "serial")).lower()]
        if len(hits) == 1:
            return hits[0]["serial"]
        if not hits:
            raise ValueError(f"No ready phone matches '{device}'. Use list_devices.")
        raise ValueError(f"'{device}' matches several phones: " + ", ".join(h["serial"] for h in hits))

    # --- captures et coordonnées -------------------------------------------------
    async def capture(self, serial: str, max_side: int | None = None) -> tuple[bytes, int, int, int, int]:
        from PIL import Image as PILImage

        png = await self.adb.screenshot_png(serial)
        img = PILImage.open(io.BytesIO(png)).convert("RGB")
        dev_w, dev_h = img.size
        max_side = max_side or self.cfg.mcp.screenshot_max_side
        scale = min(1.0, max_side / max(dev_w, dev_h))
        if scale < 1.0:
            img = img.resize((round(dev_w * scale), round(dev_h * scale)), PILImage.LANCZOS)
        w, h = img.size
        self.scales[serial] = (w / dev_w, h / dev_h)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=80)
        return buf.getvalue(), w, h, dev_w, dev_h

    async def to_device(self, serial: str, x: float, y: float) -> tuple[int, int]:
        if serial not in self.scales:
            await self.capture(serial)  # calibre l'échelle si aucune capture n'a encore été faite
        sx, sy = self.scales[serial]
        return round(x / sx), round(y / sy)

    def to_image(self, serial: str, x: float, y: float) -> tuple[int, int]:
        sx, sy = self.scales.get(serial, (1.0, 1.0))
        return round(x * sx), round(y * sy)

    async def input(self, serial: str, args: str) -> None:
        await self.adb.shell(serial, f"input {args}", timeout=30)


def _parse_bounds(b: str) -> tuple[int, int, int, int] | None:
    m = re.match(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", b or "")
    return tuple(int(v) for v in m.groups()) if m else None  # type: ignore[return-value]


def parse_ui_xml(xml_text: str) -> list[dict]:
    """Transforme le XML de `uiautomator dump` en liste d'éléments utiles."""
    start = xml_text.find("<?xml")
    if start < 0:
        start = xml_text.find("<hierarchy")
    xml_text = xml_text[start:] if start >= 0 else xml_text
    end = xml_text.rfind("</hierarchy>")
    if end >= 0:
        xml_text = xml_text[:end + len("</hierarchy>")]
    root = ET.fromstring(xml_text)
    out = []
    for node in root.iter("node"):
        a = node.attrib
        bounds = _parse_bounds(a.get("bounds", ""))
        if not bounds:
            continue
        x1, y1, x2, y2 = bounds
        if x2 <= x1 or y2 <= y1:
            continue
        el = {
            "class": a.get("class", "").rsplit(".", 1)[-1],
            "text": a.get("text", ""),
            "resource_id": a.get("resource-id", ""),
            "content_desc": a.get("content-desc", ""),
            "clickable": a.get("clickable") == "true",
            "enabled": a.get("enabled") != "false",
            "bounds": bounds,
            "center": ((x1 + x2) // 2, (y1 + y2) // 2),
            "package": a.get("package", ""),
        }
        if el["text"] or el["content_desc"] or el["resource_id"] or el["clickable"]:
            out.append(el)
    return out


def _download(url: str, dest: str, limit: int = 4 << 30) -> None:
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": "phone-farm"})
    with urllib.request.urlopen(req, timeout=300) as resp, open(dest, "wb") as fh:
        if urlparse(resp.geturl()).scheme != "https":
            raise ValueError("Redirected to a non-https URL.")
        total = 0
        while chunk := resp.read(1 << 20):
            total += len(chunk)
            if total > limit:
                raise ValueError("APK too large.")
            fh.write(chunk)


def input_text_arg(text: str) -> str:
    """Prépare un texte pour `adb shell input text` (ASCII uniquement)."""
    if any(ord(c) > 126 or (ord(c) < 32) for c in text):
        raise ValueError("`input text` only supports plain ASCII. For accents/emoji, use the web dashboard "
                         "keyboard (scrcpy text injection) or paste via the clipboard.")
    return shlex.quote(text.replace("%", "\\%").replace(" ", "%s"))


def build_server(cfg: Config, oauth=None):
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.utilities.types import Image

    from mcp.server.mcpserver.exceptions import ToolError

    tools = PhoneFarmTools(cfg)
    recorder = Recorder(settings_from_config(cfg))
    if oauth is not None:
        from .oauth import auth_settings

        mcp = MCPServer(name="phone-farm", instructions=INSTRUCTIONS,
                        auth_server_provider=oauth, auth=auth_settings(cfg.mcp.public_url))
        mcp.custom_route("/oauth/consent", methods=["GET", "POST"])(oauth.consent)
    else:
        mcp = MCPServer(name="phone-farm", instructions=INSTRUCTIONS)

    def tool():
        """Comme @mcp.tool(), mais les erreurs prévues (adb, mauvais argument) sont montrées à Claude."""
        def deco(fn):
            @functools.wraps(fn)
            async def wrapper(*args, **kwargs):
                try:
                    return await fn(*args, **kwargs)
                except (ValueError, AdbError, OSError) as e:
                    raise ToolError(str(e)) from e
            return mcp.tool()(wrapper)
        return deco

    def j(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False, indent=1)

    @tool()
    async def list_devices() -> str:
        """List the Android phones plugged into the farm with their serial, model, brand, Android version,
        screen size and state ('device' = ready, 'unauthorized' = accept the debugging prompt on the phone)."""
        return j(await tools.devices())

    @tool()
    async def screenshot(device: str | None = None) -> list:
        """Take a screenshot of one phone. Returns the image; later tap/swipe coordinates refer to this image's
        pixels."""
        serial = await tools.resolve(device)
        data, w, h, dw, dh = await tools.capture(serial)
        return [Image(data=data, format="jpeg"),
                f"{serial}: image {w}x{h} px (real screen {dw}x{dh}). Coordinates for tap/swipe = image pixels."]

    @tool()
    async def screenshot_all() -> list:
        """Screenshot every ready phone at once (smaller images), to compare how the game renders on each model.
        Note: coordinates for later taps still refer to each phone's own latest screenshot."""
        devs = [d for d in await tools.devices() if d["state"] == "device"]
        results: list = []
        shots = await asyncio.gather(*(tools.capture(d["serial"], max_side=800) for d in devs),
                                     return_exceptions=True)
        for d, shot in zip(devs, shots):
            if isinstance(shot, Exception):
                results.append(f"{d['model']} ({d['serial']}): screenshot failed: {shot}")
                continue
            data, w, h, dw, dh = shot
            results.append(f"{d['model']} ({d['serial']}): image {w}x{h} (screen {dw}x{dh})")
            results.append(Image(data=data, format="jpeg"))
        return results or ["No phone ready."]

    @tool()
    async def tap(x: float, y: float, device: str | None = None) -> str:
        """Tap at (x, y), in pixels of the latest screenshot of this phone."""
        serial = await tools.resolve(device)
        dx, dy = await tools.to_device(serial, x, y)
        await tools.input(serial, f"tap {dx} {dy}")
        return f"Tapped ({x:.0f},{y:.0f}) -> screen ({dx},{dy}) on {serial}"

    @tool()
    async def double_tap(x: float, y: float, device: str | None = None) -> str:
        """Double-tap at (x, y) in screenshot pixels."""
        serial = await tools.resolve(device)
        dx, dy = await tools.to_device(serial, x, y)
        await tools.adb.shell(serial, f"input tap {dx} {dy}; sleep 0.08; input tap {dx} {dy}")
        return f"Double-tapped screen ({dx},{dy}) on {serial}"

    @tool()
    async def long_press(x: float, y: float, duration_ms: int = 800, device: str | None = None) -> str:
        """Press and hold at (x, y) in screenshot pixels for duration_ms milliseconds."""
        serial = await tools.resolve(device)
        dx, dy = await tools.to_device(serial, x, y)
        await tools.input(serial, f"swipe {dx} {dy} {dx} {dy} {max(50, int(duration_ms))}")
        return f"Long-pressed screen ({dx},{dy}) for {duration_ms} ms on {serial}"

    @tool()
    async def swipe(x1: float, y1: float, x2: float, y2: float, duration_ms: int = 300,
                    device: str | None = None) -> str:
        """Swipe/drag from (x1,y1) to (x2,y2) in screenshot pixels over duration_ms (use 500-1500 ms for slow
        drags, ~100 ms for flicks)."""
        serial = await tools.resolve(device)
        a = await tools.to_device(serial, x1, y1)
        b = await tools.to_device(serial, x2, y2)
        await tools.input(serial, f"swipe {a[0]} {a[1]} {b[0]} {b[1]} {max(10, int(duration_ms))}")
        return f"Swiped {a} -> {b} on {serial}"

    @tool()
    async def type_text(text: str, device: str | None = None) -> str:
        """Type ASCII text into the focused field (tap the field first)."""
        serial = await tools.resolve(device)
        await tools.input(serial, "text " + input_text_arg(text))
        return f"Typed {len(text)} characters on {serial}"

    @tool()
    async def press_key(key: str, device: str | None = None) -> str:
        """Press a key: home, back, recents, enter, delete, power, volume_up, volume_down, menu, tab, escape,
        up/down/left/right, wakeup, sleep… or a numeric Android KEYCODE."""
        serial = await tools.resolve(device)
        code = C.NAMED_KEYS.get(key.lower().strip()) if not key.strip().isdigit() else int(key)
        if code is None:
            raise ValueError(f"Unknown key '{key}'. Known: {', '.join(sorted(C.NAMED_KEYS))}")
        await tools.input(serial, f"keyevent {code}")
        return f"Pressed {key} on {serial}"

    @tool()
    async def list_apps(filter: str = "", include_system: bool = False, device: str | None = None) -> str:
        """List installed package names (third-party only unless include_system), optionally filtered."""
        serial = await tools.resolve(device)
        return j(await tools.adb.list_packages(serial, third_party=not include_system, filter_text=filter))

    @tool()
    async def launch_app(package: str, activity: str | None = None, device: str | None = None) -> str:
        """Launch an app by package name (its launcher activity, or a given activity)."""
        serial = await tools.resolve(device)
        out = await tools.adb.launch_app(serial, package, activity)
        if "No activities found" in out or "Error" in out:
            raise ValueError(out.strip())
        return f"Launched {package} on {serial}"

    @tool()
    async def stop_app(package: str, device: str | None = None) -> str:
        """Force-stop an app."""
        serial = await tools.resolve(device)
        await tools.adb.stop_app(serial, package)
        return f"Stopped {package} on {serial}"

    @tool()
    async def clear_app_data(package: str, device: str | None = None) -> str:
        """Erase all data of an app (like a fresh install: progress, settings and login are lost)."""
        serial = await tools.resolve(device)
        return (await tools.adb.clear_app(serial, package)).strip() + f" ({package} on {serial})"

    @tool()
    async def install_apk(path: str | None = None, url: str | None = None, device: str = "all") -> str:
        """Install (or update) an APK on one phone or on all ready phones (device='all').
        `path` must be a file inside the farm's APK folder on the Linux box (see get_farm_info);
        or give an https `url` to download it from."""
        apk_dir = Path(cfg.mcp.apk_dir).resolve()
        tmp = None
        try:
            if url:
                parsed = urlparse(url)
                if parsed.scheme != "https":
                    raise ValueError("Only https URLs are accepted.")
                fd, tmp = tempfile.mkstemp(suffix=".apk")
                os.close(fd)
                await asyncio.to_thread(_download, url, tmp)
                apk = tmp
            elif path:
                p = (apk_dir / path).resolve() if not os.path.isabs(path) else Path(path).resolve()
                if apk_dir not in p.parents:
                    raise ValueError(f"The APK must be inside {apk_dir}.")
                if not p.is_file():
                    raise ValueError(f"File not found: {p}")
                apk = str(p)
            else:
                raise ValueError("Give `path` or `url`.")
            if device == "all":
                serials = [d["serial"] for d in await tools.devices() if d["state"] == "device"]
            else:
                serials = [await tools.resolve(device)]

            async def one(s):
                try:
                    return s, await tools.adb.install(s, apk)
                except AdbError as e:
                    return s, f"FAILED: {e}"
            return j(dict(await asyncio.gather(*(one(s) for s in serials))))
        finally:
            if tmp and os.path.exists(tmp):
                os.unlink(tmp)

    @tool()
    async def get_logcat(package: str | None = None, lines: int = 200, min_level: str = "I",
                         grep: str | None = None, device: str | None = None) -> str:
        """Read recent logcat lines (most recent last). Filter by app package (its current process), minimum
        level (V,D,I,W,E,F) and/or a case-insensitive text. Use grep='FATAL|ANR|Exception' to spot crashes."""
        serial = await tools.resolve(device)
        lines = max(10, min(int(lines), 2000))
        args = ["logcat", "-d", "-v", "threadtime", "-t", str(lines if not grep else 5000)]
        if package:
            pid = await tools.adb.pid_of(serial, package)
            if not pid:
                return f"{package} is not running on {serial} (no process)."
            args.append(f"--pid={pid}")
        level = (min_level or "V").upper()[:1]
        if level in "VDIWEF":
            args.append(f"*:{level}")
        out = (await tools.adb.check(*args, serial=serial, timeout=60)).decode("utf-8", "replace")
        rows = out.splitlines()
        if grep:
            rx = re.compile(grep, re.I)
            rows = [r for r in rows if rx.search(r)]
        rows = rows[-lines:]
        return "\n".join(rows) or "(no matching lines)"

    @tool()
    async def clear_logcat(device: str | None = None) -> str:
        """Clear the phone's log buffer (so the next get_logcat only shows new lines)."""
        serial = await tools.resolve(device)
        await tools.adb.check("logcat", "-c", serial=serial, timeout=20)
        return f"Logcat cleared on {serial}"

    async def ui_elements(serial: str) -> list[dict]:
        text = await tools.adb.shell(
            serial, "uiautomator dump /sdcard/phonefarm_ui.xml >/dev/null 2>&1; cat /sdcard/phonefarm_ui.xml",
            timeout=60)
        if "<hierarchy" not in text:
            raise ValueError("UI dump failed (the screen may be animating, or it's a game surface without UI tree). "
                             "Use screenshot instead.")
        if serial not in tools.scales:
            await tools.capture(serial)
        return parse_ui_xml(text)

    @tool()
    async def dump_ui(only_clickable: bool = False, device: str | None = None) -> str:
        """List on-screen UI elements (Android views) with text, resource id, description and center point in
        screenshot pixels. Not useful inside most game engines (they draw everything on one surface)."""
        serial = await tools.resolve(device)
        els = await ui_elements(serial)
        lines = []
        for i, e in enumerate(els):
            if only_clickable and not e["clickable"]:
                continue
            cx, cy = tools.to_image(serial, *e["center"])
            parts = [f"[{i}] {e['class']}"]
            if e["text"]:
                parts.append(f'text="{e["text"][:80]}"')
            if e["content_desc"]:
                parts.append(f'desc="{e["content_desc"][:80]}"')
            if e["resource_id"]:
                parts.append(f"id={e['resource_id']}")
            parts.append(f"center=({cx},{cy})")
            if e["clickable"]:
                parts.append("clickable")
            if not e["enabled"]:
                parts.append("disabled")
            lines.append(" ".join(parts))
            if len(lines) >= 400:
                lines.append("… (truncated)")
                break
        return "\n".join(lines) or "(no elements)"

    @tool()
    async def tap_element(text: str | None = None, resource_id: str | None = None,
                          content_desc: str | None = None, exact: bool = False, index: int = 0,
                          device: str | None = None) -> str:
        """Find an Android UI element by text, resource id or content description (substring match unless
        exact) and tap its center. index picks among several matches."""
        if not (text or resource_id or content_desc):
            raise ValueError("Give text, resource_id or content_desc.")
        serial = await tools.resolve(device)
        els = await ui_elements(serial)

        def match(val: str, wanted: str | None) -> bool:
            if wanted is None:
                return True
            return val == wanted if exact else wanted.lower() in val.lower()

        hits = [e for e in els if match(e["text"], text) and match(e["resource_id"], resource_id)
                and match(e["content_desc"], content_desc)]
        if len(hits) <= index:
            raise ValueError(f"No element found ({len(hits)} match(es)). Try dump_ui or screenshot.")
        e = hits[index]
        x, y = e["center"]
        await tools.input(serial, f"tap {x} {y}")
        return f"Tapped {e['class']} '{e['text'] or e['content_desc'] or e['resource_id']}' at screen ({x},{y})"

    @tool()
    async def device_state(device: str | None = None) -> str:
        """Current foreground app/activity, screen on/off, orientation, battery level and temperature."""
        serial = await tools.resolve(device)
        fg = await tools.adb.foreground_app(serial)
        power = await tools.adb.shell(serial, "dumpsys power | grep -E 'mWakefulness=|Display Power'", timeout=20)
        rot = await tools.adb.shell(serial, "dumpsys input | grep -m1 -E 'SurfaceOrientation|orientation='",
                                    timeout=20)
        batt = await tools.adb.shell(serial, "dumpsys battery | grep -E 'level|temperature|status'", timeout=20)
        return j({"serial": serial, "foreground": fg, "power": power.strip(), "orientation": rot.strip(),
                  "battery": batt.strip(), **tools.info_cache.get(serial, {})})

    @tool()
    async def wait(seconds: float = 2.0) -> str:
        """Wait (max 60 s), e.g. for a level or an ad to load, before the next screenshot."""
        s = max(0.0, min(float(seconds), 60.0))
        await asyncio.sleep(s)
        return f"Waited {s:.1f} s"

    @tool()
    async def get_farm_info() -> str:
        """Where to put APKs for install_apk(path=…), and which optional tools are enabled."""
        return j({"apk_dir": cfg.mcp.apk_dir, "adb_shell_tool": cfg.mcp.allow_shell,
                  "screenshot_max_side": cfg.mcp.screenshot_max_side,
                  "recordings_dir": cfg.recording.dir, "recording_download_links": recorder.links_enabled})

    # --- enregistrement vidéo de l'écran (voir recording.py) -----------------------
    def label_of(serial: str) -> str:
        return (tools.info_cache.get(serial) or {}).get("model") or serial

    @tool()
    async def start_recording(device: str | None = None, name: str | None = None, max_seconds: int = 300,
                              bit_rate_mbps: float = 8.0, max_side: int = 0, audio: bool = False,
                              backend: str | None = None) -> str:
        """Start filming a phone's screen. Returns at once; the phone keeps recording while you tap/swipe.
        Then call stop_recording(device) to finish and get the mp4 on the Linux box.
        name: file name for the take (e.g. 'ep11_plan03_chat'); default is model + date.
        max_seconds: safety limit, the recording ends by itself after it (default 300).
        bit_rate_mbps: video quality (8 is good for 1080p). max_side: 0 = native resolution, else the longest
        side in pixels (e.g. 1280). audio: also record the phone's sound (scrcpy client only, Android 11+; on
        Android 11 the phone must be unlocked; the phone's speaker goes quiet while recording).
        backend: 'scrcpy' (no length limit, audio) or 'screenrecord' (built into Android, video only, 180 s
        per file, longer takes are chained and joined); default: scrcpy when installed."""
        serial = await tools.resolve(device)
        return j(await asyncio.to_thread(recorder.start, serial, label_of(serial), name, max_seconds,
                                         bit_rate_mbps, max_side, audio, backend))

    @tool()
    async def stop_recording(device: str | None = None) -> str:
        """Stop the recording on a phone (cleanly, so the mp4 is complete), save it on the Linux box and return
        its name, duration (s), size (MB) and, when links are on, a download_url (curl -fL -o f.mp4 '<url>').
        Also collects a recording that already ended by itself at max_seconds."""
        serial = await tools.resolve(device)
        return j(await asyncio.to_thread(recorder.stop, serial, label_of(serial)))

    @tool()
    async def list_recordings() -> str:
        """List recordings in progress and the saved mp4 files (newest first: name, size, duration)."""
        return j(await asyncio.to_thread(recorder.listing))

    @tool()
    async def get_recording_link(name: str, valid_minutes: int = 60) -> str:
        """Signed HTTPS link to download one saved recording, valid for valid_minutes (max 1440). Download it
        with curl -fL -o file.mp4 '<url>'. Anyone holding the link can get that one file until it expires,
        so don't post it publicly."""
        return j(await asyncio.to_thread(recorder.link, name, valid_minutes))

    @tool()
    async def delete_recording(name: str) -> str:
        """Delete one saved recording from the Linux box (frees disk space). Cannot be undone."""
        return j(await asyncio.to_thread(recorder.delete, name))

    from starlette.requests import Request
    from starlette.responses import FileResponse, PlainTextResponse

    @mcp.custom_route("/recordings/{name}", methods=["GET"])
    async def download_recording(request: Request):
        """Téléchargement d'une vidéo par lien signé (le jeton MCP n'est pas demandé : la signature suffit)."""
        p = recorder.check_link(request.path_params.get("name", ""), request.query_params.get("exp", ""),
                                request.query_params.get("sig", ""))
        if p is None:
            return PlainTextResponse("Not found", status_code=404)
        return FileResponse(p, media_type="video/mp4", filename=p.name)

    if cfg.mcp.allow_shell:
        @tool()
        async def adb_shell(command: str, device: str | None = None) -> str:
            """Run any `adb shell` command on a phone and return its output. Powerful: it can change settings,
            uninstall apps or delete files. Only use it for what the user asked."""
            serial = await tools.resolve(device)
            rc, out, err = await tools.adb.run("shell", command, serial=serial, timeout=120)
            text = (out + err).decode("utf-8", "replace")
            return (text[-50_000:] or "(no output)") + (f"\n[exit code {rc}]" if rc else "")

    mcp._phonefarm_tools = tools  # pour les tests
    mcp._phonefarm_recorder = recorder
    return mcp


class TokenGate:
    """Protège le point d'accès HTTP MCP par un jeton.

    Accepté : en-tête `Authorization: Bearer <jeton>` (Claude Code),
    ou URL secrète `/t/<jeton>/mcp` (connecteur personnalisé sans OAuth).
    Exception : `/recordings/…` (vidéos filmées), protégé par sa propre signature à durée limitée.
    Avec `oauth=True`, seule l'URL secrète est traitée ici (le jeton est alors passé en en-tête) :
    le reste est vérifié par l'authentification OAuth du SDK MCP.
    """

    def __init__(self, app, token: str, oauth: bool = False):
        if len(token) < 24:
            raise SystemExit("Le jeton MCP doit faire au moins 24 caractères (python -m phonefarm gen-token).")
        self.app = app
        self.token = token
        self.oauth = oauth

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path: str = scope["path"]
        if path.startswith("/recordings/") and scope.get("method") in ("GET", "HEAD"):
            return await self.app(scope, receive, send)
        if path.startswith("/t/"):
            parts = path.split("/", 3)
            token = parts[2] if len(parts) > 2 else ""
            rest = "/" + (parts[3] if len(parts) > 3 else "")
            if hmac.compare_digest(token.encode(), self.token.encode()):
                headers = [(k, v) for k, v in scope.get("headers", []) if k != b"authorization"]
                headers.append((b"authorization", b"Bearer " + self.token.encode()))
                scope = dict(scope, path=rest, raw_path=rest.encode(), headers=headers)
                return await self.app(scope, receive, send)
            return await self._deny(scope, receive, send, 404)
        if self.oauth:
            return await self.app(scope, receive, send)
        auth = ""
        for k, v in scope.get("headers", []):
            if k == b"authorization":
                auth = v.decode("latin-1")
        if auth.lower().startswith("bearer ") and hmac.compare_digest(auth[7:].strip().encode(),
                                                                       self.token.encode()):
            return await self.app(scope, receive, send)
        return await self._deny(scope, receive, send, 401 if auth else 404)

    @staticmethod
    async def _deny(scope, receive, send, status):
        from starlette.responses import PlainTextResponse
        await PlainTextResponse("Not found" if status == 404 else "Unauthorized", status_code=status)(
            scope, receive, send)


def build_http_app(cfg: Config):
    from mcp.server.transport_security import TransportSecuritySettings

    oauth = None
    if cfg.mcp.public_url:
        from .oauth import PhoneFarmOAuth

        if not cfg.mcp.public_url.startswith("https://"):
            raise SystemExit("[mcp] public_url doit commencer par https://")
        oauth = PhoneFarmOAuth(public_url=cfg.mcp.public_url, static_token=cfg.mcp.token,
                               password_hash=cfg.server.password_hash, state_dir=cfg.mcp.state_dir)
    mcp = build_server(cfg, oauth)
    app = mcp.streamable_http_app(
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        host=cfg.mcp.host,
    )
    return TokenGate(app, cfg.mcp.token, oauth=oauth is not None)


def run_stdio(cfg: Config) -> None:
    mcp = build_server(cfg)
    mcp.run("stdio")


def run_http(cfg: Config) -> None:
    import uvicorn

    if not cfg.mcp.token:
        raise SystemExit("Définissez [mcp] token dans la configuration (python -m phonefarm gen-token).")
    uvicorn.run(build_http_app(cfg), host=cfg.mcp.host, port=cfg.mcp.port, log_level="info")
