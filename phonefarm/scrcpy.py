"""Client minimal du serveur scrcpy (v5.0.1) : vidéo H.264 + contrôle.

Le fichier `scrcpy-server` (le même que celui de scrcpy) est envoyé sur le
téléphone puis lancé avec `app_process`. On utilise un tunnel `adb forward`
(le PC se connecte au téléphone), ce qui marche aussi avec les téléphones en
ADB Wi-Fi. Format du flux : voir doc/develop.md dans le dépôt scrcpy.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import random
import socket
import struct
from typing import Awaitable, Callable, Protocol

from .adb import Adb, AdbError

log = logging.getLogger("phonefarm.scrcpy")

DEVICE_JAR = "/data/local/tmp/phonefarm-scrcpy-server.jar"

CODEC_H264 = 0x68323634
CODEC_NAMES = {0x68323634: "h264", 0x68323635: "h265", 0x00617631: "av1"}

PACKET_FLAG_SESSION = 1 << 63
PACKET_FLAG_CONFIG = 1 << 62
PACKET_FLAG_KEY_FRAME = 1 << 61
PTS_MASK = PACKET_FLAG_KEY_FRAME - 1


class ScrcpyError(RuntimeError):
    pass


class StreamListener(Protocol):
    def on_session(self, width: int, height: int) -> None: ...
    def on_packet(self, pts: int, config: bool, key: bool, data: bytes) -> None: ...


async def read_video_stream(reader: asyncio.StreamReader, listener: StreamListener) -> None:
    """Lit le flux vidéo à partir de l'en-tête 12 octets (après le codec id).

    Paquet de session : 1er bit à 1, puis largeur u32 et hauteur u32.
    Paquet média : PTS+drapeaux u64, taille u32, puis les données.
    """
    while True:
        header = await reader.readexactly(12)
        first = struct.unpack(">Q", header[:8])[0]
        if first & PACKET_FLAG_SESSION:
            width, height = struct.unpack(">II", header[4:12])
            listener.on_session(width, height)
            continue
        size = struct.unpack(">I", header[8:12])[0]
        if size > 32 * 1024 * 1024:
            raise ScrcpyError(f"Taille de paquet invalide : {size}")
        data = await reader.readexactly(size)
        config = bool(first & PACKET_FLAG_CONFIG)
        key = bool(first & PACKET_FLAG_KEY_FRAME)
        listener.on_packet(first & PTS_MASK, config, key, data)


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ScrcpySession:
    """Une session scrcpy sur un téléphone (vidéo + canal de contrôle)."""

    def __init__(self, adb: Adb, serial: str, server_path: str, version: str,
                 listener: StreamListener, *, max_size: int = 1024, bit_rate: int = 4_000_000,
                 max_fps: int = 30, stay_awake: bool = True, video_encoder: str = "",
                 on_closed: Callable[[str | None], Awaitable[None] | None] | None = None):
        self.adb = adb
        self.serial = serial
        self.server_path = server_path
        self.version = version
        self.listener = listener
        self.options = dict(max_size=max_size, bit_rate=bit_rate, max_fps=max_fps,
                            stay_awake=stay_awake, video_encoder=video_encoder)
        self.on_closed = on_closed
        self.device_name = ""
        self.codec = 0
        self._proc: asyncio.subprocess.Process | None = None
        self._port = 0
        self._video: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._control: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        self._tasks: list[asyncio.Task] = []
        self._logs: collections.deque[str] = collections.deque(maxlen=40)
        self._send_lock = asyncio.Lock()
        self._closed = False

    def server_args(self, scid: int) -> list[str]:
        o = self.options
        args = [
            self.version,
            f"scid={scid:08x}",
            "log_level=info",
            "tunnel_forward=true",
            "audio=false",
            "control=true",
            "video_codec=h264",
            f"video_bit_rate={int(o['bit_rate'])}",
            "clipboard_autosync=false",
            "cleanup=true",
        ]
        if o["max_size"]:
            args.append(f"max_size={int(o['max_size'])}")
        if o["max_fps"]:
            args.append(f"max_fps={int(o['max_fps'])}")
        if o["stay_awake"]:
            args.append("stay_awake=true")
        if o["video_encoder"]:
            args.append(f"video_encoder={o['video_encoder']}")
        return args

    @property
    def recent_logs(self) -> str:
        return "\n".join(self._logs)

    async def start(self, timeout: float = 15.0) -> None:
        scid = random.randint(0, 0x7FFFFFFF)
        socket_name = f"scrcpy_{scid:08x}"
        try:
            await self.adb.push(self.serial, self.server_path, DEVICE_JAR)
        except AdbError as e:
            raise ScrcpyError(f"Impossible d'envoyer scrcpy-server sur le téléphone : {e}") from e
        self._port = free_port()
        await self.adb.forward(self.serial, f"tcp:{self._port}", f"localabstract:{socket_name}")

        cmd = [self.adb.adb_path, "-s", self.serial, "shell", f"CLASSPATH={DEVICE_JAR}",
               "app_process", "/", "com.genymobile.scrcpy.Server", *self.server_args(scid)]
        self._proc = await asyncio.create_subprocess_exec(
            *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        self._tasks.append(asyncio.create_task(self._read_logs()))

        try:
            self._video = await self._connect_first(timeout)
            self._control = await asyncio.open_connection("127.0.0.1", self._port)
            reader = self._video[0]
            meta = await asyncio.wait_for(reader.readexactly(64), timeout)
            self.device_name = meta.split(b"\0", 1)[0].decode("utf-8", "replace")
            self.codec = struct.unpack(">I", await asyncio.wait_for(reader.readexactly(4), timeout))[0]
            if self.codec in (0, 1):
                raise ScrcpyError("Le téléphone a refusé de démarrer la vidéo (encodeur indisponible ?).\n"
                                  + self.recent_logs)
            if self.codec != CODEC_H264:
                raise ScrcpyError(f"Codec inattendu : {self.codec:#x}")
        except BaseException:
            await self.stop()
            raise

        self._tasks.append(asyncio.create_task(self._video_loop()))
        self._tasks.append(asyncio.create_task(self._drain_control()))
        log.info("[%s] flux scrcpy démarré (%s)", self.serial, self.device_name)

    async def _connect_first(self, timeout: float):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_err: Exception | None = None
        while loop.time() < deadline:
            if self._proc and self._proc.returncode is not None:
                await asyncio.sleep(0.2)
                raise ScrcpyError("scrcpy-server s'est arrêté au démarrage :\n" + self.recent_logs)
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", self._port)
            except OSError as e:
                last_err = e
                await asyncio.sleep(0.2)
                continue
            try:
                await asyncio.wait_for(reader.readexactly(1), 2.0)  # octet "dummy"
                return reader, writer
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError) as e:
                last_err = e
                writer.close()
                await asyncio.sleep(0.2)
        raise ScrcpyError(f"Pas de réponse de scrcpy-server ({last_err}).\n" + self.recent_logs)

    async def _read_logs(self) -> None:
        assert self._proc and self._proc.stdout
        async for raw in self._proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if line:
                self._logs.append(line)
                log.debug("[%s] %s", self.serial, line)

    async def _video_loop(self) -> None:
        error = None
        try:
            await read_video_stream(self._video[0], self.listener)
        except asyncio.IncompleteReadError:
            error = "Flux vidéo terminé (téléphone débranché ou verrouillé ?)"
        except asyncio.CancelledError:
            return
        except Exception as e:  # noqa: BLE001
            error = f"Erreur du flux vidéo : {e}"
        log.info("[%s] %s", self.serial, error)
        await self.stop()
        if self.on_closed:
            res = self.on_closed(error)
            if asyncio.iscoroutine(res):
                await res

    async def _drain_control(self) -> None:
        # Le téléphone peut envoyer des messages (presse-papiers…) : on les lit et on les ignore.
        try:
            while True:
                data = await self._control[0].read(65536)
                if not data:
                    return
        except (asyncio.CancelledError, ConnectionError):
            return

    async def send(self, *messages: bytes) -> None:
        if self._closed or not self._control:
            return
        async with self._send_lock:
            writer = self._control[1]
            for m in messages:
                writer.write(m)
            try:
                await writer.drain()
            except ConnectionError:
                pass

    async def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        current = asyncio.current_task()
        for t in self._tasks:
            if t is not current:
                t.cancel()
        for conn in (self._video, self._control):
            if conn:
                conn[1].close()
        if self._proc and self._proc.returncode is None:
            try:
                self._proc.terminate()
                await asyncio.wait_for(self._proc.wait(), 3)
            except (ProcessLookupError, asyncio.TimeoutError):
                try:
                    self._proc.kill()
                except ProcessLookupError:
                    pass
        if self._port:
            try:
                await self.adb.forward_remove(self.serial, f"tcp:{self._port}")
            except Exception:  # noqa: BLE001
                pass
