"""Enregistrement vidéo de l'écran (start_recording / stop_recording…), avec un faux adb et un faux scrcpy."""
import asyncio
import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from phonefarm.mcp_server import build_http_app, build_server
from phonefarm.recording import link_key_from_token, mp4_duration

HERE = Path(__file__).resolve().parent
PUBLIC = "https://pf.exemple.ts.net"


@pytest.fixture(scope="session")
def mp4_file(tmp_path_factory) -> Path:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg absent")
    out = tmp_path_factory.mktemp("rec") / "sample.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=320x640:rate=30",
                    "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)], check=True)
    return out


@pytest.fixture
def rec_env(fake_env, mp4_file, tmp_path, monkeypatch):
    cfg, log = fake_env
    monkeypatch.setenv("FAKE_MP4", str(mp4_file))
    monkeypatch.setenv("FAKE_DEVICE_DIR", str(tmp_path / "device"))
    client = tmp_path / "scrcpy"
    client.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{HERE / "fake_scrcpy_client.py"}" "$@"\n')
    client.chmod(client.stat().st_mode | stat.S_IEXEC)
    cfg.recording.dir = str(tmp_path / "recordings")
    cfg.recording.scrcpy_path = str(client)
    cfg.recording.min_free_mb = 0
    cfg.mcp.public_url = PUBLIC
    yield cfg, log, tmp_path
    subprocess.run(["pkill", "-f", "fake_scrcpy_client.py"], check=False)


def call(mcp, name, args=None):
    from mcp import Client

    async def run():
        async with Client(mcp) as client:
            return await client.call_tool(name, args or {})
    res = asyncio.run(run())
    text = "\n".join(c.text for c in res.content if getattr(c, "type", "") == "text")
    if res.is_error:
        return {"error": text}
    import json
    return json.loads(text)


def test_mp4_duration(mp4_file, tmp_path):
    assert mp4_duration(mp4_file) == pytest.approx(2.0, abs=0.1)
    junk = tmp_path / "junk.mp4"
    junk.write_bytes(b"\x00\x00\x00\x08free" + os.urandom(100))
    assert mp4_duration(junk) is None


def test_tools_are_listed(rec_env):
    from mcp import Client
    cfg, _, _ = rec_env

    async def run():
        async with Client(build_server(cfg)) as client:
            return [t.name for t in (await client.list_tools()).tools]
    names = asyncio.run(run())
    for n in ("start_recording", "stop_recording", "list_recordings", "get_recording_link", "delete_recording"):
        assert n in names


def test_screenrecord_take(rec_env):
    cfg, log, tmp = rec_env
    mcp = build_server(cfg)
    out = call(mcp, "start_recording", {"device": "samsung", "name": "ep11 plan 03", "backend": "screenrecord"})
    assert out["backend"] == "screenrecord" and out["name"] == "ep11-plan-03.mp4", out
    again = call(mcp, "start_recording", {"device": "samsung", "backend": "screenrecord"})
    assert "already recording" in again["error"]
    info = call(mcp, "stop_recording", {"device": "samsung"})
    assert info["name"] == "ep11-plan-03.mp4" and info["segments"] == 1
    assert info["duration_s"] == pytest.approx(2.0, abs=0.1)
    assert info["download_url"].startswith(PUBLIC + "/recordings/ep11-plan-03.mp4?exp=")
    assert (tmp / "recordings" / "ep11-plan-03.mp4").is_file()
    assert [p.name for p in (tmp / "device").iterdir()] == []      # rien ne reste sur le téléphone
    text = log.read_text()
    assert "SCREENRECORD --time-limit=180 --bit-rate=8000000 /data/local/tmp/phonefarm_rec_" in text
    assert "SHELL pkill -2" in text and "SHELL rm -f /data/local/tmp/phonefarm_rec_" in text
    # même nom une deuxième fois : pas d'écrasement
    call(mcp, "start_recording", {"device": "samsung", "name": "ep11 plan 03", "backend": "screenrecord"})
    assert call(mcp, "stop_recording", {})["name"] == "ep11-plan-03-2.mp4"
    assert "No recording" in call(mcp, "stop_recording", {})["error"]


def test_screenrecord_chains_segments(rec_env):
    cfg, log, _ = rec_env
    mcp = build_server(cfg)
    mcp._phonefarm_recorder.cfg.segment_seconds = 1
    call(mcp, "start_recording", {"name": "long", "max_seconds": 3, "max_side": 1280, "backend": "screenrecord"})
    time.sleep(4)                                    # s'arrête seul à max_seconds
    lst = call(mcp, "list_recordings")
    assert lst["in_progress"][0]["still_recording"] is False
    info = call(mcp, "stop_recording", {})
    assert info["segments"] >= 2
    assert info["duration_s"] == pytest.approx(2.0 * info["segments"], abs=0.3)   # morceaux recollés
    assert "--size=576x1280" in log.read_text()     # 1080x2400 ramené à 1280, multiple de 16


def test_scrcpy_client_take(rec_env):
    cfg, log, _ = rec_env
    mcp = build_server(cfg)
    out = call(mcp, "start_recording", {"name": "plan01", "max_side": 1280, "bit_rate_mbps": 6, "audio": True})
    assert out["backend"] == "scrcpy", out                  # auto : le client scrcpy est installé
    info = call(mcp, "stop_recording", {})
    assert info["name"] == "plan01.mp4" and info["audio"] is True
    line = [ln for ln in log.read_text().splitlines() if ln.startswith("SCRCPY_CLIENT")][-1]
    for flag in ("--serial=R5CT123", "--no-window", "--no-playback", "--no-control", "--record-format=mp4",
                 "--video-bit-rate=6000000", "--max-size=1280", "--time-limit=300", "--audio-source=output",
                 "--require-audio", f"ADB={cfg.adb.adb_path}"):
        assert flag in line, flag


def test_scrcpy_failure(rec_env, monkeypatch):
    cfg, _, _ = rec_env
    monkeypatch.setenv("FAKE_SCRCPY_CLIENT_FAIL", "1")
    mcp = build_server(cfg)
    res = call(mcp, "start_recording", {"audio": True})
    assert "unlock the phone" in res["error"]
    # sans son, en mode auto : on se rabat sur screenrecord
    out = call(mcp, "start_recording", {"name": "secours"})
    assert out["backend"] == "screenrecord" and "scrcpy failed" in out["note"]
    assert call(mcp, "stop_recording", {})["name"] == "secours.mp4"


def test_screenrecord_errors(rec_env, monkeypatch):
    cfg, _, _ = rec_env
    cfg.recording.scrcpy_path = "/nexiste/pas/scrcpy"
    mcp = build_server(cfg)
    assert "no sound" in call(mcp, "start_recording", {"audio": True})["error"]
    assert "not installed" in call(mcp, "start_recording", {"backend": "scrcpy"})["error"]
    monkeypatch.setenv("FAKE_SCREENRECORD_FAIL", "1")
    assert "unable to configure video encoder" in call(mcp, "start_recording", {})["error"]
    assert call(mcp, "list_recordings")["in_progress"] == []


def test_download_link_over_http(rec_env):
    cfg, _, _ = rec_env
    # filmé par un serveur de même configuration (même clé, même dossier) que le serveur HTTP
    mcp = build_server(cfg)
    call(mcp, "start_recording", {"name": "lien", "backend": "screenrecord"})
    url = call(mcp, "stop_recording", {})["download_url"]
    path = url.replace(PUBLIC, "")
    with TestClient(build_http_app(cfg)) as client:
        r = client.get(path)                      # sans jeton MCP : la signature suffit
        assert r.status_code == 200 and r.headers["content-type"] == "video/mp4"
        assert len(r.content) == (Path(cfg.recording.dir) / "lien.mp4").stat().st_size
        assert client.get(path[:-4] + "0000").status_code == 404
        assert client.get("/recordings/lien.mp4").status_code == 404
        assert client.post(path).status_code in (404, 405)
        q = parse_qs(urlparse(url).query)
        other = f"/recordings/autre.mp4?exp={q['exp'][0]}&sig={q['sig'][0]}"
        assert client.get(other).status_code == 404


def test_links_follow_the_token(rec_env):
    cfg, _, _ = rec_env
    mcp = build_server(cfg)
    call(mcp, "start_recording", {"name": "a", "backend": "screenrecord"})
    url = call(mcp, "stop_recording", {})["download_url"]
    q = parse_qs(urlparse(url).query)
    rec = mcp._phonefarm_recorder
    assert rec.check_link("a.mp4", q["exp"][0], q["sig"][0]) is not None
    assert rec.check_link("a.mp4", str(int(time.time()) - 1), q["sig"][0]) is None
    assert rec.check_link("../config.toml", q["exp"][0], q["sig"][0]) is None
    cfg.mcp.token = "y" * 32                        # nouveau jeton (gen-token) : anciens liens invalides
    assert build_server(cfg)._phonefarm_recorder.check_link("a.mp4", q["exp"][0], q["sig"][0]) is None
    assert link_key_from_token("court") == b""
    cfg.mcp.public_url = ""
    assert "public_url" in call(build_server(cfg), "get_recording_link", {"name": "a.mp4"})["error"]
    assert "Invalid" in call(mcp, "delete_recording", {"name": "../a.mp4"})["error"]
    assert call(mcp, "delete_recording", {"name": "a.mp4"}) == {"deleted": "a.mp4"}
