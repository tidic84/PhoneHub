"""Faux scrcpy-server : écoute sur un port TCP et parle le protocole de scrcpy v5.

1re connexion = vidéo : octet "dummy", nom (64 o), codec "h264", paquet de session,
puis les images d'un fichier H.264 (FAKE_H264) découpées comme le ferait MediaCodec.
2e connexion = contrôle : tout ce qui est reçu est écrit dans FAKE_ADB_LOG + ".control".
"""
import os
import socket
import struct
import sys
import threading
import time

FLAG_SESSION = 1 << 63
FLAG_CONFIG = 1 << 62
FLAG_KEY = 1 << 61


def split_access_units(data: bytes):
    """Renvoie [(config, key, bytes)] : SPS/PPS séparés, puis une image par paquet."""
    starts = []
    i = 0
    while True:
        i = data.find(b"\x00\x00\x01", i)
        if i < 0:
            break
        s = i - 1 if i > 0 and data[i - 1] == 0 else i
        starts.append((s, i + 3))
        i += 3
    nals = []
    for n, (s, body) in enumerate(starts):
        end = starts[n + 1][0] if n + 1 < len(starts) else len(data)
        nals.append((data[body] & 0x1F, data[s:end]))
    out, config, pending = [], b"", b""
    for typ, nal in nals:
        if typ in (7, 8):
            config += nal
        elif typ in (1, 5):
            if config:
                out.append((True, False, config))
                config = b""
            out.append((False, typ == 5, pending + nal))
            pending = b""
        else:
            pending += nal
    return out


def serve_video(conn, packets, width, height):
    conn.sendall(b"\x00")
    conn.sendall(b"Galaxy A54 (fake)".ljust(64, b"\x00"))
    conn.sendall(struct.pack(">I", 0x68323634))
    conn.sendall(struct.pack(">III", FLAG_SESSION >> 32, width, height))
    pts = 0
    try:
        while True:
            for config, key, payload in packets:
                flags = FLAG_CONFIG if config else (pts | (FLAG_KEY if key else 0))
                conn.sendall(struct.pack(">QI", flags, len(payload)) + payload)
                if not config:
                    pts += 33_333
                    time.sleep(1 / 30)
    except OSError:
        pass


def serve_control(conn, path):
    with open(path, "ab") as fh:
        while True:
            data = conn.recv(4096)
            if not data:
                return
            fh.write(data)
            fh.flush()


def main():
    port = int(sys.argv[1])
    h264 = open(os.environ["FAKE_H264"], "rb").read()
    packets = split_access_units(h264)
    width, height = int(os.environ.get("FAKE_W", "320")), int(os.environ.get("FAKE_H", "640"))
    srv = socket.socket()
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(2)
    video, _ = srv.accept()
    threading.Thread(target=serve_video, args=(video, packets, width, height), daemon=True).start()
    control, _ = srv.accept()
    serve_control(control, os.environ.get("FAKE_ADB_LOG", "/tmp/fake_adb.log") + ".control")
    video.close()


if __name__ == "__main__":
    main()
