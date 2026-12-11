"""Faux client scrcpy (pour les tests d'enregistrement).

Note ses arguments dans FAKE_ADB_LOG, puis écrit FAKE_MP4 dans --record=… quand il reçoit SIGINT (Ctrl+C)
ou à la fin de --time-limit, comme le vrai scrcpy.
"""
import os
import shutil
import signal
import sys
import time

with open(os.environ.get("FAKE_ADB_LOG", "/tmp/fake_adb.log"), "a") as fh:
    fh.write("SCRCPY_CLIENT " + " ".join(sys.argv[1:]) + f" ADB={os.environ.get('ADB', '')}\n")
if os.environ.get("FAKE_SCRCPY_CLIENT_FAIL"):
    print("ERROR: Audio capture failed", flush=True)
    sys.exit(1)
opts = dict(a[2:].split("=", 1) for a in sys.argv[1:] if a.startswith("--") and "=" in a)
stopped = []
signal.signal(signal.SIGINT, lambda *_: stopped.append(1))
t0 = time.time()
while not stopped and time.time() - t0 < int(opts.get("time-limit", "3600")):
    time.sleep(0.05)
shutil.copy(os.environ["FAKE_MP4"], opts["record"])
sys.exit(0)
