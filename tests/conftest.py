import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from phonefarm import auth  # noqa: E402
from phonefarm.config import Config  # noqa: E402

HERE = Path(__file__).resolve().parent


@pytest.fixture(scope="session")
def h264_file(tmp_path_factory) -> Path:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg absent")
    out = tmp_path_factory.mktemp("video") / "test.h264"
    subprocess.run([
        "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x640:rate=30", "-t", "2",
        "-c:v", "libx264", "-profile:v", "baseline", "-pix_fmt", "yuv420p", "-threads", "1",
        "-x264-params", "keyint=30:bframes=0:sliced-threads=0", "-f", "h264", str(out),
    ], check=True)
    return out


@pytest.fixture
def fake_env(tmp_path, h264_file, monkeypatch):
    adb = tmp_path / "adb"
    adb.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_adb.py"}" "$@"\n')
    adb.chmod(adb.stat().st_mode | stat.S_IEXEC)
    log = tmp_path / "adb.log"
    monkeypatch.setenv("FAKE_ADB_LOG", str(log))
    monkeypatch.setenv("FAKE_H264", str(h264_file))
    jar = tmp_path / "scrcpy-server"
    jar.write_bytes(b"fake")
    apks = tmp_path / "apks"
    apks.mkdir()
    (apks / "game.apk").write_bytes(b"PK fake apk")

    cfg = Config()
    cfg.adb.adb_path = str(adb)
    cfg.adb.scrcpy_server = str(jar)
    cfg.adb.poll_seconds = 0.5
    cfg.server.password_hash = auth.hash_password("motdepasse-test")
    cfg.server.secret_key = auth.new_secret()
    cfg.mcp.token = "x" * 32
    cfg.mcp.apk_dir = str(apks)
    yield cfg, log
    subprocess.run(["pkill", "-f", "fake_scrcpy_device.py"], check=False)
    subprocess.run(["pkill", "-f", "fake_adb.py shell"], check=False)
    subprocess.run(["pkill", "-f", "fake_adb.py -s"], check=False)
