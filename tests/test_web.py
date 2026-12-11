"""Test de bout en bout du panneau web avec un faux adb et un faux scrcpy-server."""
import json
import struct
import time

from starlette.testclient import TestClient

from phonefarm.web import create_app


def login(client):
    r = client.post("/login", data={"password": "motdepasse-test"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    return r


def test_login_required(fake_env):
    cfg, _ = fake_env
    with TestClient(create_app(cfg)) as client:
        assert client.get("/api/devices").status_code == 401
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/login"
        r = client.post("/login", data={"password": "mauvais"}, follow_redirects=False)
        assert r.headers["location"] == "/login?erreur=1"
        assert client.get("/api/devices").status_code == 401


def test_devices_and_actions(fake_env):
    cfg, log = fake_env
    with TestClient(create_app(cfg)) as client:
        login(client)
        devs = client.get("/api/devices").json()["devices"]
        by = {d["serial"]: d for d in devs}
        assert by["R5CT123"]["state"] == "device"
        assert by["R5CT123"]["model"] == "Galaxy A54 5G"
        assert by["R5CT123"]["android"] == "14"
        assert by["4f3c2b1a"]["state"] == "unauthorized"

        r = client.get("/api/devices/R5CT123/screenshot")
        assert r.status_code == 200 and r.content.startswith(b"\x89PNG")

        r = client.post("/api/apps/launch", json={"package": "com.studio.game", "serials": "all"})
        assert r.json()["results"]["R5CT123"]["ok"]
        r = client.post("/api/apps/launch", json={"package": "x; rm -rf /", "serials": "all"})
        assert r.status_code == 400

        r = client.post("/api/apps/install", files={"apk": ("game.apk", b"PK", "application/octet-stream")},
                        data={"serials": "R5CT123"})
        assert r.json()["results"]["R5CT123"]["ok"]
        assert "INSTALL -r -g" in log.read_text()

        assert client.get("/api/devices/R5CT123/packages").json()["packages"] == ["com.studio.game", "com.whatsapp"]


def test_cross_site_websocket_is_refused(fake_env):
    cfg, _ = fake_env
    with TestClient(create_app(cfg)) as client:
        login(client)
        try:
            with client.websocket_connect("/ws/stream/R5CT123", headers={"origin": "https://evil.example"}) as ws:
                ws.receive_text()
            raise AssertionError("aurait dû être refusé")
        except Exception as e:  # WebSocketDisconnect
            assert getattr(e, "code", None) == 4401


def test_video_stream_and_touch(fake_env):
    cfg, log = fake_env
    with TestClient(create_app(cfg)) as client:
        login(client)
        with client.websocket_connect("/ws/stream/R5CT123") as ws:
            texts, frames = [], []
            deadline = time.time() + 20
            while len(frames) < 40 and time.time() < deadline:
                msg = ws.receive()
                if msg.get("text"):
                    texts.append(json.loads(msg["text"]))
                elif msg.get("bytes"):
                    frames.append(msg["bytes"])
            assert {"type": "session", "width": 320, "height": 640} in texts
            assert frames, "aucune image reçue"
            first = frames[0]
            assert first[0] & 1, "la première image doit être une image clé"
            payload = first[9:]
            # SPS (NAL 7) collé devant l'image clé, comme attendu par WebCodecs (Annex B)
            i = payload.find(b"\x00\x00\x01")
            assert payload[i + 3] & 0x1F == 7
            assert payload[i + 4] == 66  # profil baseline
            # Geste : toucher au milieu de l'écran
            ws.send_text(json.dumps({"t": "touch", "a": 0, "id": -2, "x": 0.5, "y": 0.25}))
            ws.send_text(json.dumps({"t": "key", "a": 0, "k": 29}))
            ws.send_text(json.dumps({"t": "btn", "b": "home"}))
            time.sleep(1.0)
        control = (log.parent / (log.name + ".control")).read_bytes()
        touch = control[:32]
        assert touch[0] == 2 and touch[1] == 0
        x, y, w, h = struct.unpack(">iiHH", touch[10:22])
        assert (x, y, w, h) == (160, 160, 320, 640)
        key = control[32:46]
        assert key == bytes([0, 0, 0, 0, 0, 29, 0, 0, 0, 0, 0, 0, 0, 0])
        assert control[46:60][5] == 3  # KEYCODE_HOME (appui)
        assert "SCRCPY CLASSPATH=/data/local/tmp/phonefarm-scrcpy-server.jar app_process / " \
               "com.genymobile.scrcpy.Server 5.0.1 " in log.read_text()


def test_logcat_websocket(fake_env):
    cfg, _ = fake_env
    with TestClient(create_app(cfg)) as client:
        login(client)
        with client.websocket_connect("/ws/logcat/R5CT123?pkg=com.studio.game&level=I") as ws:
            text = ""
            while "FATAL" not in text:
                text += ws.receive_text()
        assert "pid 4242" in text
