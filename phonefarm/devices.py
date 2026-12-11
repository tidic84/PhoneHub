"""Suivi des téléphones branchés et diffusion des flux vidéo vers les navigateurs."""
from __future__ import annotations

import asyncio
import json
import logging
import struct
import time
from dataclasses import dataclass, field

from . import control as C
from .adb import Adb, AdbError, DeviceEntry
from .config import Config
from .scrcpy import ScrcpyError, ScrcpySession

log = logging.getLogger("phonefarm.devices")

GOP_MAX_PACKETS = 900
GOP_MAX_BYTES = 24 * 1024 * 1024
CLIENT_QUEUE = 300


class Client:
    """Un navigateur qui regarde un téléphone."""

    def __init__(self):
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=CLIENT_QUEUE)
        self.need_key = False

    def put(self, msg, key: bool = False) -> None:
        if isinstance(msg, (bytes, bytearray)):
            if self.need_key and not key:
                return
            if key and self.need_key:
                self._clear()
                self.need_key = False
        try:
            self.queue.put_nowait(msg)
        except asyncio.QueueFull:
            # Connexion trop lente : on vide et on attend la prochaine image clé.
            self._clear()
            self.need_key = True
            if not isinstance(msg, (bytes, bytearray)):
                self.queue.put_nowait(msg)

    def _clear(self) -> None:
        """Vide les images en attente mais garde les messages texte (taille de l'écran, erreurs)."""
        keep = []
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if isinstance(item, str):
                keep.append(item)
        for item in keep[-20:]:
            self.queue.put_nowait(item)


def pack_frame(pts: int, key: bool, data: bytes) -> bytes:
    return struct.pack(">BQ", 1 if key else 0, pts) + data


class DeviceStream:
    """Fait le lien entre une session scrcpy et les navigateurs qui la regardent."""

    def __init__(self, manager: "DeviceManager", serial: str):
        self.manager = manager
        self.serial = serial
        self.clients: set[Client] = set()
        self.session: ScrcpySession | None = None
        self.width = 0
        self.height = 0
        self._config: bytes | None = None
        self._gop: list[bytes] = []
        self._gop_bytes = 0
        self._gop_valid = False
        self._frames = 0
        self._start_lock = asyncio.Lock()
        self._idle_task: asyncio.Task | None = None

    # --- callbacks scrcpy -------------------------------------------------
    def on_session(self, width: int, height: int) -> None:
        self.width, self.height = width, height
        self._gop.clear()
        self._gop_bytes = 0
        self._gop_valid = False
        self.broadcast(json.dumps({"type": "session", "width": width, "height": height}))

    def on_packet(self, pts: int, config: bool, key: bool, data: bytes) -> None:
        if config:
            self._config = data  # SPS/PPS : collé devant la prochaine image
            return
        if self._config is not None:
            data = self._config + data
            self._config = None
            key = True
        frame = pack_frame(pts, key, data)
        self._frames += 1
        if key:
            self._gop = [frame]
            self._gop_bytes = len(frame)
            self._gop_valid = True
        elif self._gop_valid:
            self._gop.append(frame)
            self._gop_bytes += len(frame)
            if len(self._gop) > GOP_MAX_PACKETS or self._gop_bytes > GOP_MAX_BYTES:
                self._gop.clear()
                self._gop_valid = False
        for c in list(self.clients):
            c.put(frame, key=key)

    async def _on_closed(self, error: str | None) -> None:
        self.session = None
        self.broadcast(json.dumps({"type": "closed", "message": error or "Flux arrêté"}))

    # --- clients ------------------------------------------------------------
    def broadcast(self, msg: str) -> None:
        for c in list(self.clients):
            c.put(msg)

    async def add_client(self) -> Client:
        if self._idle_task:
            self._idle_task.cancel()
            self._idle_task = None
        client = Client()
        self.clients.add(client)
        try:
            await self.ensure_started()
        except Exception:
            self.clients.discard(client)
            raise
        client.put(json.dumps({"type": "info", "name": self.session.device_name if self.session else ""}))
        if self.width:
            client.put(json.dumps({"type": "session", "width": self.width, "height": self.height}))
        if self._gop_valid and self._gop:
            for i, frame in enumerate(self._gop):
                client.put(frame, key=(i == 0))
        else:
            client.need_key = True
            if self._frames:
                await self.send(C.reset_video())  # force une nouvelle image clé
        return client

    def remove_client(self, client: Client) -> None:
        self.clients.discard(client)
        if not self.clients and self.session:
            delay = self.manager.cfg.video.idle_stop_seconds
            self._idle_task = asyncio.create_task(self._stop_later(delay))

    async def _stop_later(self, delay: float) -> None:
        await asyncio.sleep(delay)
        if not self.clients:
            await self.stop()

    async def ensure_started(self) -> None:
        async with self._start_lock:
            if self.session:
                return
            cfg = self.manager.cfg
            self.width = self.height = 0
            self._gop.clear()
            self._gop_valid = False
            self._config = None
            self._frames = 0
            session = ScrcpySession(
                self.manager.adb, self.serial, cfg.adb.scrcpy_server, cfg.adb.scrcpy_version, self,
                max_size=cfg.video.max_size, bit_rate=cfg.video.bit_rate, max_fps=cfg.video.max_fps,
                stay_awake=cfg.video.stay_awake, video_encoder=cfg.video.video_encoder,
                on_closed=self._on_closed)
            await session.start()
            self.session = session

    async def stop(self) -> None:
        session, self.session = self.session, None
        if session:
            await session.stop()

    async def send(self, *messages: bytes) -> None:
        if self.session:
            await self.session.send(*messages)

    # --- entrées utilisateur (messages JSON du navigateur) --------------------
    def _pos(self, msg: dict) -> tuple[int, int]:
        x = min(max(float(msg.get("x", 0)), 0.0), 1.0)
        y = min(max(float(msg.get("y", 0)), 0.0), 1.0)
        return round(x * (self.width - 1)), round(y * (self.height - 1))

    async def handle_input(self, msg: dict) -> None:
        t = msg.get("t")
        if t == "touch":
            if not self.width:
                return
            x, y = self._pos(msg)
            pid = int(msg.get("id", C.POINTER_ID_GENERIC_FINGER))
            await self.send(C.inject_touch(int(msg["a"]), pid, x, y, self.width, self.height))
        elif t == "scroll":
            if not self.width:
                return
            x, y = self._pos(msg)
            await self.send(C.inject_scroll(x, y, self.width, self.height,
                                            float(msg.get("h", 0)), float(msg.get("v", 0))))
        elif t == "key":
            code = msg.get("code")
            keycode = C.KEYMAP.get(code) if code else msg.get("k")
            if keycode is None:
                return
            meta = C.meta_from_flags(bool(msg.get("shift")), bool(msg.get("ctrl")), bool(msg.get("alt")))
            await self.send(C.inject_keycode(int(msg["a"]), int(keycode), int(msg.get("r", 0)), meta))
        elif t == "text":
            text = str(msg.get("s", ""))[:5000]
            if text:
                await self.send(*C.inject_text(text))
        elif t == "btn":
            await self.button(str(msg.get("b")))

    async def button(self, name: str) -> None:
        if name == "back":
            await self.send(C.back_or_screen_on(C.ACTION_DOWN), C.back_or_screen_on(C.ACTION_UP))
        elif name == "rotate":
            await self.send(C.rotate_device())
        elif name == "notifications":
            await self.send(C.expand_notification_panel())
        elif name == "screen_off":
            await self.send(C.set_display_power(False))
        elif name == "screen_on":
            await self.send(C.set_display_power(True))
        elif name in C.NAMED_KEYS:
            await self.send(*C.key_press(C.NAMED_KEYS[name]))


@dataclass
class Device:
    serial: str
    state: str
    transport: str
    usb_model: str = ""
    info: dict = field(default_factory=dict)
    first_seen: float = field(default_factory=time.time)

    def to_dict(self, stream: DeviceStream | None) -> dict:
        return {
            "serial": self.serial,
            "state": self.state,
            "transport": self.transport,
            "model": self.info.get("model") or self.usb_model.replace("_", " "),
            "manufacturer": self.info.get("manufacturer", ""),
            "brand": self.info.get("brand", ""),
            "android": self.info.get("android", ""),
            "sdk": self.info.get("sdk", 0),
            "screen": self.info.get("screen"),
            "streaming": bool(stream and stream.session),
            "viewers": len(stream.clients) if stream else 0,
        }


class DeviceManager:
    def __init__(self, adb: Adb, cfg: Config):
        self.adb = adb
        self.cfg = cfg
        self.devices: dict[str, Device] = {}
        self.streams: dict[str, DeviceStream] = {}
        self._task: asyncio.Task | None = None
        self.last_error = ""

    async def start(self) -> None:
        await self.adb.start_server()
        await self.refresh()
        self._task = asyncio.create_task(self._poll())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
        await asyncio.gather(*(s.stop() for s in self.streams.values()), return_exceptions=True)

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.adb.poll_seconds)
            try:
                await self.refresh()
            except Exception as e:  # noqa: BLE001
                self.last_error = str(e)
                log.warning("adb devices : %s", e)

    async def refresh(self) -> None:
        entries: list[DeviceEntry] = await self.adb.devices()
        self.last_error = ""
        seen = set()
        for e in entries:
            seen.add(e.serial)
            dev = self.devices.get(e.serial)
            if dev is None:
                dev = Device(e.serial, e.state, e.transport, e.props.get("model", ""))
                self.devices[e.serial] = dev
                log.info("Téléphone détecté : %s (%s)", e.serial, e.state)
            dev.state = e.state
            if e.state == "device" and not dev.info:
                try:
                    dev.info = await self.adb.device_info(e.serial)
                except AdbError as err:
                    log.warning("[%s] infos indisponibles : %s", e.serial, err)
        for serial in list(self.devices):
            if serial not in seen:
                log.info("Téléphone retiré : %s", serial)
                del self.devices[serial]
                stream = self.streams.pop(serial, None)
                if stream:
                    await stream.stop()

    def list(self) -> list[dict]:
        return [d.to_dict(self.streams.get(s)) for s, d in sorted(self.devices.items())]

    def get_stream(self, serial: str) -> DeviceStream:
        dev = self.devices.get(serial)
        if not dev:
            raise KeyError(serial)
        if dev.state != "device":
            raise ScrcpyError(f"Téléphone pas prêt (état : {dev.state}). "
                              "Autorisez le débogage USB sur l'écran du téléphone.")
        stream = self.streams.get(serial)
        if stream is None:
            stream = DeviceStream(self, serial)
            self.streams[serial] = stream
        return stream
