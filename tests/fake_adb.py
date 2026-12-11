"""Faux `adb` pour les tests (aucun vrai téléphone n'est nécessaire).

Simule deux téléphones : un Samsung prêt (R5CT123) et un Redmi non autorisé.
Les commandes `input` et les messages de contrôle scrcpy sont écrits dans FAKE_ADB_LOG.
"""
import io
import os
import shutil
import signal
import subprocess
import sys
import time

LOG = os.environ.get("FAKE_ADB_LOG", "/tmp/fake_adb.log")
HERE = os.path.dirname(os.path.abspath(__file__))

DEVICES = """List of devices attached
R5CT123                device usb:1-1 product:a54xnseea model:SM_A546B device:a54x transport_id:1
4f3c2b1a               unauthorized usb:1-2 transport_id:2

"""

PROPS = {
    "ro.product.manufacturer": "samsung", "ro.product.model": "SM-A546B", "ro.product.brand": "samsung",
    "ro.build.version.release": "14", "ro.build.version.sdk": "34", "ro.product.marketname": "",
    "ro.product.vendor.marketname": "Galaxy A54 5G",
}

UI_XML = """UI hierchary dumped to: /sdcard/phonefarm_ui.xml
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.studio.game" content-desc="" clickable="false" enabled="true" bounds="[0,0][1080,2400]">
<node index="0" text="JOUER" resource-id="com.studio.game:id/play" class="android.widget.Button" package="com.studio.game" content-desc="" clickable="true" enabled="true" bounds="[340,1500][740,1700]" />
<node index="1" text="" resource-id="" class="android.widget.ImageView" package="com.studio.game" content-desc="Réglages" clickable="true" enabled="true" bounds="[960,80][1060,180]" />
</node></hierarchy>"""


def log(line: str) -> None:
    with open(LOG, "a") as fh:
        fh.write(line + "\n")


def png() -> bytes:
    from PIL import Image
    img = Image.new("RGB", (1080, 2400), (20, 120, 200))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def device_dir() -> str:
    """Faux /data/local/tmp du téléphone (pour screenrecord)."""
    d = os.environ.get("FAKE_DEVICE_DIR") or os.path.join(os.path.dirname(LOG), "device")
    os.makedirs(d, exist_ok=True)
    return d


def screenrecord(args: list[str]) -> int:
    """Faux screenrecord : « filme » jusqu'à SIGINT ou --time-limit, puis écrit FAKE_MP4."""
    if os.environ.get("FAKE_SCREENRECORD_FAIL"):
        print("ERROR: unable to configure video encoder", flush=True)
        return 1
    log("SCREENRECORD " + " ".join(args))
    limit = int([a for a in args if a.startswith("--time-limit=")][0].split("=")[1])
    pidfile = os.path.join(device_dir(), "screenrecord.pid")
    with open(pidfile, "w") as fh:
        fh.write(str(os.getpid()))
    stopped = []
    signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
    t0 = time.time()
    while not stopped and time.time() - t0 < limit:
        time.sleep(0.05)
    shutil.copy(os.environ["FAKE_MP4"], os.path.join(device_dir(), os.path.basename(args[-1])))
    os.unlink(pidfile)
    return 0


def shell(cmd: str) -> int:
    if cmd.startswith("pkill -2"):
        log("SHELL " + cmd)
        try:
            with open(os.path.join(device_dir(), "screenrecord.pid")) as fh:
                os.kill(int(fh.read()), signal.SIGINT)
            return 0
        except (OSError, ValueError):
            return 1
    if cmd == "wm size":
        print("Physical size: 1080x2400")
        return 0
    if cmd.startswith("rm -f /data/local/tmp/"):
        log("SHELL " + cmd)
        for path in cmd.split()[2:]:
            target = os.path.join(device_dir(), os.path.basename(path))
            if os.path.exists(target):
                os.unlink(target)
        return 0
    if "getprop" in cmd:
        for k, v in PROPS.items():
            print(f"{k}={v}")
        print("Physical size: 1080x2400")
        print("Physical density: 450")
    elif cmd.startswith("input ") or "input tap" in cmd:
        log("SHELL " + cmd)
    elif cmd.startswith("pm list packages"):
        print("package:com.studio.game\npackage:com.whatsapp")
    elif cmd.startswith("monkey"):
        log("SHELL " + cmd)
        print("Events injected: 1")
    elif cmd.startswith("am force-stop") or cmd.startswith("pm clear"):
        log("SHELL " + cmd)
        print("Success")
    elif cmd.startswith("pidof"):
        print("4242")
    elif "uiautomator dump" in cmd:
        print(UI_XML)
    elif "dumpsys window" in cmd:
        print("  mCurrentFocus=Window{1a2b u0 com.studio.game/com.unity3d.player.UnityPlayerActivity}")
    elif cmd.startswith("CLASSPATH="):
        log("SCRCPY " + cmd)
        print("[server] INFO: Device: [samsung] samsung SM-A546B (Android 14)", flush=True)
        time.sleep(3600)
    elif "ip route" in cmd:
        print("192.168.1.0/24 dev wlan0 proto kernel scope link src 192.168.1.42")
    else:
        log("SHELL " + cmd)
        print(f"(fake) {cmd}")
    return 0


def main(argv: list[str]) -> int:
    serial = None
    if argv[:1] == ["-s"]:
        serial, argv = argv[1], argv[2:]
    if not argv:
        return 1
    cmd, args = argv[0], argv[1:]
    if serial == "4f3c2b1a" and cmd not in ("devices",):
        print("error: device unauthorized.", file=sys.stderr)
        return 1
    if cmd in ("start-server", "kill-server"):
        return 0
    if cmd == "version":
        print("Android Debug Bridge version 1.0.41 (fake)")
        return 0
    if cmd == "devices":
        sys.stdout.write(DEVICES)
        return 0
    if cmd == "shell" and args[:1] == ["screenrecord"]:
        return screenrecord(args[1:])
    if cmd == "shell":
        return shell(" ".join(args))
    if cmd == "pull":
        src = os.path.join(device_dir(), os.path.basename(args[0]))
        if not os.path.exists(src):
            print(f"adb: error: failed to stat remote object '{args[0]}': No such file or directory",
                  file=sys.stderr)
            return 1
        shutil.copy(src, args[1])
        return 0
    if cmd == "exec-out" and args[:2] == ["screencap", "-p"]:
        sys.stdout.buffer.write(png())
        return 0
    if cmd == "install":
        log("INSTALL " + " ".join(args))
        print("Performing Streamed Install\nSuccess")
        return 0
    if cmd == "push":
        return 0
    if cmd == "forward":
        if args[0] == "--remove":
            return 0
        port = args[0].split(":")[1]
        subprocess.Popen([sys.executable, os.path.join(HERE, "fake_scrcpy_device.py"), port],
                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return 0
    if cmd == "logcat":
        if "-c" in args:
            log("LOGCAT_CLEAR")
            return 0
        print("12-11 15:00:00.000  4242  4242 I Unity   : Game started")
        print("12-11 15:00:01.000  4242  4242 E AndroidRuntime: FATAL EXCEPTION: main")
        return 0
    if cmd in ("connect", "disconnect", "tcpip"):
        print(f"{cmd} {' '.join(args)} (fake)")
        return 0
    print(f"fake adb: commande non gérée {argv}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
