"""Vérifie l'encodage des messages et la lecture du flux contre les vecteurs de test de scrcpy v5.0.1."""
import asyncio
import struct

from phonefarm import control as C
from phonefarm.adb import parse_devices
from phonefarm.devices import Client, DeviceStream
from phonefarm.scrcpy import read_video_stream


def test_keycode_matches_scrcpy_vector():
    # app/tests/test_control_msg_serialize.c : test_serialize_inject_keycode
    msg = C.inject_keycode(C.ACTION_UP, 66, 5, 0x41)
    assert msg == bytes([0, 0x01, 0, 0, 0, 0x42, 0, 0, 0, 5, 0, 0, 0, 0x41])


def test_text_matches_scrcpy_vector():
    assert C.inject_text("hello, world!") == [bytes([1, 0, 0, 0, 0x0D]) + b"hello, world!"]


def test_text_is_split_at_300_bytes_on_char_boundary():
    msgs = C.inject_text("é" * 400)  # 800 octets
    assert [len(m) - 5 for m in msgs] == [300, 300, 200]
    assert b"".join(m[5:] for m in msgs).decode() == "é" * 400


def test_touch_matches_scrcpy_vector():
    msg = C.inject_touch(C.ACTION_DOWN, 0x1234567887654321, 100, 200, 1080, 1920, 1.0, 1, 1)
    assert msg == bytes([
        2, 0x00, 0x12, 0x34, 0x56, 0x78, 0x87, 0x65, 0x43, 0x21,
        0, 0, 0, 0x64, 0, 0, 0, 0xC8, 0x04, 0x38, 0x07, 0x80, 0xFF, 0xFF,
        0, 0, 0, 1, 0, 0, 0, 1,
    ])


def test_scroll_matches_scrcpy_vector():
    msg = C.inject_scroll(260, 1026, 1080, 1920, 16, -16, 1)
    assert msg == bytes([3, 0, 0, 1, 4, 0, 0, 4, 2, 4, 0x38, 7, 0x80, 0x7F, 0xFF, 0x80, 0, 0, 0, 0, 1])


def test_negative_pointer_ids():
    msg = C.inject_touch(C.ACTION_DOWN, C.POINTER_ID_GENERIC_FINGER, 1, 2, 10, 20)
    assert msg[2:10] == b"\xff" * 7 + b"\xfe"


def test_parse_devices():
    out = """List of devices attached
R5CT123   device usb:1-1 product:a54 model:SM_A546B device:a54x transport_id:1
192.168.1.42:5555 device product:x model:Redmi_Note_12 device:y transport_id:5
ABC unauthorized usb:1-2 transport_id:2
0123456789 no permissions (missing udev rules? user is in the plugdev group); see [http://developer.android.com/tools/device.html]
"""
    devs = parse_devices(out)
    assert [(d.serial, d.state, d.transport) for d in devs] == [
        ("R5CT123", "device", "usb"), ("192.168.1.42:5555", "device", "wifi"),
        ("ABC", "unauthorized", "usb"), ("0123456789", "no permissions", "usb")]
    assert devs[1].props["model"] == "Redmi_Note_12"


class Rec:
    def __init__(self):
        self.events = []

    def on_session(self, w, h):
        self.events.append(("session", w, h))

    def on_packet(self, pts, config, key, data):
        self.events.append(("packet", pts, config, key, data))


def test_read_video_stream():
    rec = Rec()

    async def run():
        reader = asyncio.StreamReader()
        reader.feed_data(struct.pack(">III", 0x80000000, 1080, 2400))
        reader.feed_data(struct.pack(">QI", 1 << 62, 3) + b"SPS")
        reader.feed_data(struct.pack(">QI", (1 << 61) | 1000, 4) + b"IDR!")
        reader.feed_data(struct.pack(">QI", 2000, 2) + b"P1")
        reader.feed_eof()
        try:
            await read_video_stream(reader, rec)
        except asyncio.IncompleteReadError:
            pass

    asyncio.run(run())
    assert rec.events == [("session", 1080, 2400), ("packet", 0, True, False, b"SPS"),
                          ("packet", 1000, False, True, b"IDR!"), ("packet", 2000, False, False, b"P1")]


def test_stream_merges_config_and_caches_gop():
    class M:
        class cfg:
            class video:
                idle_stop_seconds = 1

    async def run():
        s = DeviceStream(M(), "X")
        c = Client()
        s.clients.add(c)
        s.on_session(320, 640)
        s.on_packet(0, True, False, b"CFG")
        s.on_packet(10, False, True, b"KEY")
        s.on_packet(20, False, False, b"P")
        msgs = []
        while not c.queue.empty():
            msgs.append(c.queue.get_nowait())
        assert msgs[0] == '{"type": "session", "width": 320, "height": 640}'
        assert msgs[1] == struct.pack(">BQ", 1, 10) + b"CFGKEY"
        assert msgs[2] == struct.pack(">BQ", 0, 20) + b"P"
        assert len(s._gop) == 2
        # coordonnées normalisées -> pixels de la vidéo courante
        assert s._pos({"x": 1, "y": 0.5}) == (319, 320)

    asyncio.run(run())


def test_slow_client_waits_for_next_keyframe():
    c = Client()
    for i in range(400):
        c.put(b"delta%d" % i)
    assert c.need_key
    c.put(b"delta-late")
    assert c.queue.empty()
    c.put(b"key", key=True)
    assert not c.need_key and c.queue.get_nowait() == b"key"
