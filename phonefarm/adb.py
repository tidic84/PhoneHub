"""Petite couche asynchrone au-dessus de la commande `adb`."""
from __future__ import annotations

import asyncio
import logging
import re
import shlex
from dataclasses import dataclass, field

log = logging.getLogger("phonefarm.adb")


class AdbError(RuntimeError):
    pass


@dataclass
class DeviceEntry:
    serial: str
    state: str                      # device, unauthorized, offline, no permissions...
    props: dict = field(default_factory=dict)  # model, product, device, transport_id, usb

    @property
    def transport(self) -> str:
        if re.match(r"^[\d.]+:\d+$", self.serial) or "._adb-tls-connect." in self.serial:
            return "wifi"
        return "usb"


def parse_devices(output: str) -> list[DeviceEntry]:
    """Analyse la sortie de `adb devices -l`."""
    devices = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*") or line.startswith("adb "):
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        serial = parts[0]
        rest = line[len(serial):].strip()
        if rest.startswith("no permissions"):
            devices.append(DeviceEntry(serial, "no permissions"))
            continue
        state = parts[1]
        props = {}
        for token in parts[2:]:
            if ":" in token:
                k, v = token.split(":", 1)
                props[k] = v
        devices.append(DeviceEntry(serial, state, props))
    return devices


class Adb:
    def __init__(self, adb_path: str = "adb"):
        self.adb_path = adb_path

    async def run(self, *args: str, serial: str | None = None, timeout: float = 60,
                  stdin: bytes | None = None) -> tuple[int, bytes, bytes]:
        cmd = [self.adb_path]
        if serial:
            cmd += ["-s", serial]
        cmd += list(args)
        log.debug("adb %s", " ".join(cmd[1:]))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(stdin), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise AdbError(f"adb {' '.join(args[:3])}… : délai dépassé ({timeout:.0f} s)")
        return proc.returncode, out, err

    async def check(self, *args: str, serial: str | None = None, timeout: float = 60) -> bytes:
        rc, out, err = await self.run(*args, serial=serial, timeout=timeout)
        if rc != 0:
            msg = (err or out).decode("utf-8", "replace").strip()
            raise AdbError(msg or f"adb {' '.join(args)} a échoué (code {rc})")
        return out

    async def shell(self, serial: str, command: str, timeout: float = 60) -> str:
        out = await self.check("shell", command, serial=serial, timeout=timeout)
        return out.decode("utf-8", "replace")

    async def start_server(self) -> None:
        await self.run("start-server", timeout=30)

    async def devices(self) -> list[DeviceEntry]:
        out = await self.check("devices", "-l", timeout=20)
        return parse_devices(out.decode("utf-8", "replace"))

    async def device_info(self, serial: str) -> dict:
        props = ["ro.product.manufacturer", "ro.product.model", "ro.product.brand",
                 "ro.build.version.release", "ro.build.version.sdk", "ro.product.marketname",
                 "ro.product.vendor.marketname"]
        cmd = "; ".join(f"echo \"{p}=$(getprop {p})\"" for p in props) + "; wm size; wm density"
        text = await self.shell(serial, cmd, timeout=20)
        info: dict = {}
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("ro.") and "=" in line:
                k, v = line.split("=", 1)
                info[k] = v
            m = re.match(r"(Physical|Override) size: (\d+)x(\d+)", line)
            if m:
                info["size_" + m.group(1).lower()] = [int(m.group(2)), int(m.group(3))]
            m = re.match(r"(Physical|Override) density: (\d+)", line)
            if m:
                info["density_" + m.group(1).lower()] = int(m.group(2))
        market = info.get("ro.product.marketname") or info.get("ro.product.vendor.marketname")
        return {
            "manufacturer": info.get("ro.product.manufacturer", ""),
            "brand": info.get("ro.product.brand", ""),
            "model": market or info.get("ro.product.model", ""),
            "android": info.get("ro.build.version.release", ""),
            "sdk": int(info.get("ro.build.version.sdk", "0") or 0),
            "screen": info.get("size_override") or info.get("size_physical"),
            "density": info.get("density_override") or info.get("density_physical"),
        }

    async def screenshot_png(self, serial: str) -> bytes:
        out = await self.check("exec-out", "screencap", "-p", serial=serial, timeout=30)
        if not out.startswith(b"\x89PNG"):
            raise AdbError("La capture d'écran n'a pas renvoyé d'image PNG "
                           "(écran sécurisé, ou téléphone verrouillé ?)")
        return out

    async def install(self, serial: str, apk_path: str) -> str:
        out = await self.check("install", "-r", "-g", apk_path, serial=serial, timeout=600)
        return out.decode("utf-8", "replace").strip()

    async def push(self, serial: str, local: str, remote: str) -> None:
        await self.check("push", local, remote, serial=serial, timeout=120)

    async def forward(self, serial: str, local: str, remote: str) -> None:
        await self.check("forward", local, remote, serial=serial, timeout=20)

    async def forward_remove(self, serial: str, local: str) -> None:
        await self.run("forward", "--remove", local, serial=serial, timeout=20)

    async def list_packages(self, serial: str, third_party: bool = True, filter_text: str = "") -> list[str]:
        cmd = "pm list packages" + (" -3" if third_party else "")
        text = await self.shell(serial, cmd, timeout=30)
        pkgs = sorted(line[8:].strip() for line in text.splitlines() if line.startswith("package:"))
        if filter_text:
            pkgs = [p for p in pkgs if filter_text.lower() in p.lower()]
        return pkgs

    async def launch_app(self, serial: str, package: str, activity: str | None = None) -> str:
        if activity:
            comp = activity if "/" in activity else f"{package}/{activity}"
            return await self.shell(serial, f"am start -n {shlex.quote(comp)}")
        return await self.shell(
            serial, f"monkey -p {shlex.quote(package)} -c android.intent.category.LAUNCHER 1")

    async def stop_app(self, serial: str, package: str) -> str:
        return await self.shell(serial, f"am force-stop {shlex.quote(package)}")

    async def clear_app(self, serial: str, package: str) -> str:
        return await self.shell(serial, f"pm clear {shlex.quote(package)}")

    async def pid_of(self, serial: str, package: str) -> str | None:
        try:
            out = await self.shell(serial, f"pidof -s {shlex.quote(package)}", timeout=10)
        except AdbError:
            return None
        out = out.strip()
        return out if out.isdigit() else None

    async def foreground_app(self, serial: str) -> str:
        text = await self.shell(serial, "dumpsys window | grep -E 'mCurrentFocus|mFocusedApp'", timeout=15)
        m = re.search(r"([a-zA-Z0-9_.]+)/([a-zA-Z0-9_.$]+)", text)
        return m.group(0) if m else text.strip()

    async def wifi_connect(self, serial: str, port: int = 5555) -> str:
        """Passe un téléphone branché en USB en mode ADB Wi-Fi et s'y connecte."""
        route = await self.shell(serial, "ip route", timeout=15)
        ip = None
        for line in route.splitlines():
            m = re.search(r"src (\d+\.\d+\.\d+\.\d+)", line)
            if m and "wlan" in line:
                ip = m.group(1)
                break
        if not ip:
            raise AdbError("Adresse Wi-Fi introuvable : le téléphone est-il connecté au Wi-Fi ?")
        await self.check("tcpip", str(port), serial=serial, timeout=20)
        await asyncio.sleep(2)
        out = await self.check("connect", f"{ip}:{port}", timeout=20)
        return out.decode().strip()

    async def connect(self, address: str) -> str:
        out = await self.check("connect", address, timeout=20)
        return out.decode().strip()

    async def disconnect(self, address: str) -> str:
        out = await self.check("disconnect", address, timeout=20)
        return out.decode().strip()
