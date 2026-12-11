"""Enregistrement vidéo de l'écran des téléphones (outils MCP start_recording / stop_recording…).

Deux façons de filmer :
  * client scrcpy (recommandé) : pas de limite de durée, son du téléphone en option (Android 11+).
    install.sh installe la version statique officielle (même version que scrcpy-server) dans
    /opt/phone-farm/scrcpy-client/. Il utilise le même `adb` que Phone Farm (variable ADB).
  * screenrecord (intégré à Android) : vidéo seule, 180 s par fichier ; les prises plus longues sont
    enregistrées en morceaux puis recollées avec ffmpeg.

La vidéo arrive dans [recording] dir sur le Linux. Pour la récupérer à distance, le serveur MCP HTTP sert
/recordings/<nom>.mp4?exp=…&sig=… : un lien signé (HMAC-SHA256, clé dérivée du jeton MCP) valable un temps
limité, qui ne donne accès qu'à ce fichier.

Le travail lent (adb, ffmpeg, attente de fin de fichier) tourne dans des fils à part : les outils MCP
appellent ces méthodes via asyncio.to_thread.
"""
from __future__ import annotations

import atexit
import hashlib
import hmac
import logging
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("phonefarm.recording")

# screenrecord s'arrête de lui-même au bout de 180 s : les prises plus longues sont enchaînées.
SCREENRECORD_SEGMENT_SECONDS = 180
# Dossier temporaire sur le téléphone (réservé à adb, jamais visible dans la galerie).
REMOTE_DIR = "/data/local/tmp"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.mp4$")


class RecordingError(ValueError):
    """Erreur prévue : son message est montré tel quel à Claude."""


@dataclass
class RecorderSettings:
    adb: str = "adb"
    scrcpy: str = "/opt/phone-farm/scrcpy-client/scrcpy"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    recordings_dir: Path = Path("/opt/phone-farm/recordings")
    backend: str = "auto"            # auto | scrcpy | screenrecord
    max_seconds: int = 1800
    min_free_mb: int = 500
    link_minutes: int = 60
    public_url: str = ""             # https://machine.reseau.ts.net (sans / final) ; vide = pas de lien
    link_key: bytes = b""            # clé HMAC des liens ; vide = pas de lien
    segment_seconds: int = SCREENRECORD_SEGMENT_SECONDS


def link_key_from_token(token: str) -> bytes:
    """Clé des liens de téléchargement, dérivée du jeton MCP (rien de plus à configurer).
    Changer le jeton (gen-token) invalide donc aussi les liens déjà donnés."""
    if len(token or "") < 24:
        return b""
    return hmac.new(token.encode(), b"phonefarm-recordings-v1", hashlib.sha256).digest()


# --------------------------------------------------------------------------- outils


def _slug(text: str) -> str:
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    return s[:60] or "video"


def _which(binary: str) -> str | None:
    if os.path.sep in binary:
        return binary if os.path.isfile(binary) and os.access(binary, os.X_OK) else None
    return shutil.which(binary)


def _run(cmd: list[str], timeout: float = 30) -> str:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        raise RecordingError(f"Program not found: {cmd[0]}")
    except subprocess.TimeoutExpired:
        raise RecordingError(f"Timed out: {' '.join(cmd[:4])}")
    if p.returncode != 0:
        msg = (p.stderr or p.stdout).strip()[-400:]
        raise RecordingError(f"{' '.join(cmd[:4])} failed: {msg}")
    return p.stdout


def _tail(path: Path, n: int = 600) -> str:
    try:
        return path.read_text(errors="replace")[-n:].strip()
    except OSError:
        return ""


def _iter_boxes(f, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            return
        size, typ = struct.unpack(">I4s", hdr)
        hl = 8
        if size == 1:
            ext = f.read(8)
            if len(ext) < 8:
                return
            size, hl = struct.unpack(">Q", ext)[0], 16
        elif size == 0:
            size = end - pos
        if size < hl:
            return
        yield typ, pos, hl, size
        pos += size


def mp4_duration(path: Path) -> float | None:
    """Durée en secondes lue dans la boîte « mvhd » du mp4 (sans ffprobe). None si illisible
    (par exemple un fichier coupé avant d'être finalisé)."""
    try:
        with open(path, "rb") as f:
            end = os.fstat(f.fileno()).st_size
            for typ, pos, hl, size in _iter_boxes(f, 0, end):
                if typ != b"moov":
                    continue
                for t2, p2, hl2, _s2 in _iter_boxes(f, pos + hl, pos + size):
                    if t2 != b"mvhd":
                        continue
                    f.seek(p2 + hl2)
                    version = f.read(4)[0]
                    if version == 1:
                        f.read(16)
                        timescale, duration = struct.unpack(">IQ", f.read(12))
                    else:
                        f.read(8)
                        timescale, duration = struct.unpack(">II", f.read(8))
                    return round(duration / timescale, 2) if timescale else None
    except (OSError, IndexError, struct.error):
        return None
    return None


# --------------------------------------------------------------------------- état


@dataclass
class Recording:
    serial: str
    label: str
    name: str                      # nom final, ex. ep11_plan03.mp4
    backend: str
    audio: bool
    max_seconds: int
    bit_rate: int
    max_side: int
    started_at: float
    log_path: Path
    token: str
    proc: subprocess.Popen | None = None          # scrcpy, ou le morceau screenrecord en cours
    thread: threading.Thread | None = None        # boucle des morceaux screenrecord
    stop_event: threading.Event = field(default_factory=threading.Event)
    remote_parts: list[str] = field(default_factory=list)
    error: str | None = None
    note: str | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def running(self) -> bool:
        if self.backend == "scrcpy":
            return self.proc is not None and self.proc.poll() is None
        return self.thread is not None and self.thread.is_alive()

    def summary(self) -> dict:
        out = {
            "device": self.label,
            "serial": self.serial,
            "name": self.name,
            "backend": self.backend,
            "audio": self.audio,
            "elapsed_s": round(time.time() - self.started_at, 1),
            "max_seconds": self.max_seconds,
            "still_recording": self.running(),
        }
        if self.error:
            out["error"] = self.error
        if self.note:
            out["note"] = self.note
        return out


class Recorder:
    """Enregistrements en cours (un par téléphone) et dossier des vidéos."""

    def __init__(self, settings: RecorderSettings):
        self.cfg = settings
        self._active: dict[str, Recording] = {}
        self._lock = threading.Lock()
        atexit.register(self._shutdown)

    @property
    def links_enabled(self) -> bool:
        return bool(self.cfg.link_key and self.cfg.public_url)

    def _dir(self) -> Path:
        d = self.cfg.recordings_dir
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _adb(self, serial: str, *args: str, timeout: float = 30) -> str:
        return _run([self.cfg.adb, "-s", serial, *args], timeout=timeout)

    def _screen_size(self, serial: str) -> tuple[int, int]:
        out = self._adb(serial, "shell", "wm", "size", timeout=10)
        sizes = re.findall(r"(\d+)x(\d+)", out)
        if not sizes:
            raise RecordingError(f"Could not read the screen size: {out.strip()}")
        w, h = sizes[-1]          # « Override size » vient après « Physical size »
        return int(w), int(h)

    # ---- fichiers

    def _unique_name(self, wanted: str | None, label: str) -> str:
        if wanted and wanted.lower().endswith(".mp4"):
            wanted = wanted[:-4]
        base = _slug(wanted) if wanted else f"{_slug(label)}_{time.strftime('%Y%m%d-%H%M%S')}"
        taken = {r.name for r in self._active.values()}
        name, i = f"{base}.mp4", 2
        while (self._dir() / name).exists() or name in taken:
            name, i = f"{base}-{i}.mp4", i + 1
        return name

    def _path(self, name: str) -> Path:
        if not NAME_RE.match(name or ""):
            raise RecordingError("Invalid recording name.")
        d = self._dir().resolve()
        p = (d / name).resolve()
        if p.parent != d:
            raise RecordingError("Invalid recording name.")
        return p

    def _duration(self, path: Path) -> float | None:
        if _which(self.cfg.ffprobe):
            try:
                out = _run([self.cfg.ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "csv=p=0", str(path)], timeout=30).strip()
                return round(float(out), 2)
            except (RecordingError, ValueError):
                pass
        return mp4_duration(path)

    def _file_info(self, path: Path, fast: bool = False) -> dict:
        st = path.stat()
        return {
            "name": path.name,
            "size_mb": round(st.st_size / 1e6, 2),
            "duration_s": mp4_duration(path) if fast else self._duration(path),
            "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
        }

    # ---- démarrage

    def start(self, serial: str, label: str, name: str | None = None, max_seconds: int = 300,
              bit_rate_mbps: float = 8.0, max_side: int = 0, audio: bool = False,
              backend: str | None = None) -> dict:
        wanted = (backend or self.cfg.backend or "auto").lower()
        if wanted not in ("auto", "scrcpy", "screenrecord"):
            raise RecordingError("backend must be auto, scrcpy or screenrecord.")
        has_scrcpy = _which(self.cfg.scrcpy) is not None
        if wanted == "scrcpy" and not has_scrcpy:
            raise RecordingError(f"The scrcpy client is not installed ({self.cfg.scrcpy}); "
                                 "use backend='screenrecord' or re-run install.sh.")
        chosen = "scrcpy" if wanted == "scrcpy" or (wanted == "auto" and has_scrcpy) else "screenrecord"
        if audio and chosen == "screenrecord":
            raise RecordingError("screenrecord records no sound; the scrcpy client (Android 11+) is needed "
                                 "for audio.")
        max_seconds = int(max(1, min(int(max_seconds), self.cfg.max_seconds)))
        bit_rate = int(max(0.5, min(float(bit_rate_mbps), 40.0)) * 1_000_000)
        max_side = int(max(0, int(max_side)))
        d = self._dir()
        free_mb = shutil.disk_usage(d).free / 1e6
        if free_mb < self.cfg.min_free_mb:
            raise RecordingError(f"Only {free_mb:.0f} MB free in {d}; delete old recordings first.")

        with self._lock:
            old = self._active.get(serial)
            if old is not None and old.running():
                raise RecordingError(f"{label} is already recording '{old.name}'; call stop_recording first.")
            if old is not None:
                raise RecordingError(f"'{old.name}' on {label} ended by itself but was not collected; "
                                     "call stop_recording first.")
            final = self._unique_name(name, label)
            rec = Recording(serial=serial, label=label, name=final, backend=chosen, audio=audio,
                            max_seconds=max_seconds, bit_rate=bit_rate, max_side=max_side,
                            started_at=time.time(), log_path=d / f".{final}.log",
                            token=hashlib.sha1(f"{serial}{time.time()}".encode()).hexdigest()[:10])
            self._active[serial] = rec

        try:
            if chosen == "scrcpy":
                try:
                    self._start_scrcpy(rec)
                except RecordingError as e:
                    if wanted != "auto" or audio:
                        raise
                    # scrcpy n'a pas démarré : on se rabat sur l'enregistreur intégré.
                    log.warning("scrcpy failed on %s, falling back to screenrecord: %s", serial, e)
                    rec.backend = "screenrecord"
                    rec.proc = None
                    rec.note = f"scrcpy failed ({str(e)[:200]}), recording with screenrecord instead"
                    self._start_screenrecord(rec)
            else:
                self._start_screenrecord(rec)
        except Exception:
            with self._lock:
                self._active.pop(serial, None)
            self._kill(rec)
            raise
        out = rec.summary()
        out["next"] = "Recording. Do the gestures, then call stop_recording(device) to get the file."
        return out

    def _tmp_path(self, rec: Recording) -> Path:
        return self._dir() / f".part-{rec.name}"

    def _start_scrcpy(self, rec: Recording) -> None:
        cmd = [self.cfg.scrcpy, f"--serial={rec.serial}", "--no-window", "--no-playback", "--no-control",
               f"--record={self._tmp_path(rec)}", "--record-format=mp4",
               f"--video-bit-rate={rec.bit_rate}", f"--time-limit={rec.max_seconds}"]
        if rec.max_side:
            cmd.append(f"--max-size={rec.max_side}")
        cmd += ["--audio-source=output", "--require-audio"] if rec.audio else ["--no-audio"]
        # Même adb que Phone Farm : un adb d'une autre version redémarrerait le serveur adb
        # et couperait le panneau web.
        env = dict(os.environ, ADB=_which(self.cfg.adb) or self.cfg.adb)
        with open(rec.log_path, "wb") as logf:
            rec.proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                        env=env, start_new_session=True)
        # scrcpy met une seconde à démarrer sur le téléphone : on vérifie qu'il tient.
        deadline = time.time() + 3
        while time.time() < deadline:
            if rec.proc.poll() is not None:
                hint = " (Android 11: unlock the phone before starting with audio)" if rec.audio else ""
                raise RecordingError(f"scrcpy stopped at once{hint}: {_tail(rec.log_path)}")
            time.sleep(0.2)

    def _start_screenrecord(self, rec: Recording) -> None:
        size_args: list[str] = []
        if rec.max_side:
            w, h = self._screen_size(rec.serial)
            scale = min(1.0, rec.max_side / max(w, h))
            w, h = int(round(w * scale / 16)) * 16, int(round(h * scale / 16)) * 16
            size_args = [f"--size={w}x{h}"]
        rec.thread = threading.Thread(target=self._screenrecord_loop, args=(rec, size_args), daemon=True,
                                      name=f"screenrecord-{rec.serial}")
        rec.thread.start()
        deadline = time.time() + 2
        while time.time() < deadline:
            if rec.error:
                raise RecordingError(rec.error)
            time.sleep(0.2)

    def _screenrecord_loop(self, rec: Recording, size_args: list[str]) -> None:
        t0 = time.monotonic()
        n = 0
        with open(rec.log_path, "ab") as logf:
            while not rec.stop_event.is_set():
                remaining = rec.max_seconds - (time.monotonic() - t0)
                if remaining < 1:
                    break
                seg = int(min(self.cfg.segment_seconds, math.ceil(remaining)))
                remote = f"{REMOTE_DIR}/phonefarm_rec_{rec.token}_{n:03d}.mp4"
                cmd = [self.cfg.adb, "-s", rec.serial, "shell", "screenrecord",
                       f"--time-limit={seg}", f"--bit-rate={rec.bit_rate}", *size_args, remote]
                with rec.lock:
                    if rec.stop_event.is_set():
                        break
                    rec.remote_parts.append(remote)
                    rec.proc = subprocess.Popen(cmd, stdout=logf, stderr=subprocess.STDOUT,
                                                stdin=subprocess.DEVNULL, start_new_session=True)
                rc = rec.proc.wait()
                if rc != 0 and not rec.stop_event.is_set():
                    rec.error = f"screenrecord exited with code {rc}: {_tail(rec.log_path)}"
                    break
                n += 1

    # ---- arrêt

    def stop(self, serial: str, label: str) -> dict:
        with self._lock:
            rec = self._active.get(serial)
        if rec is None:
            raise RecordingError(f"No recording on {label}.")
        try:
            if rec.backend == "scrcpy":
                return self._stop_scrcpy(rec)
            return self._stop_screenrecord(rec)
        finally:
            with self._lock:
                self._active.pop(serial, None)

    def _stop_scrcpy(self, rec: Recording) -> dict:
        p = rec.proc
        if p is not None and p.poll() is None:
            p.send_signal(signal.SIGINT)          # comme Ctrl+C : scrcpy termine le mp4 proprement
            try:
                p.wait(timeout=20)
            except subprocess.TimeoutExpired:
                p.terminate()
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        tmp = self._tmp_path(rec)
        if not tmp.exists() or tmp.stat().st_size == 0 or mp4_duration(tmp) is None:
            raise RecordingError(f"scrcpy produced no usable file: {_tail(rec.log_path)}")
        final = self._dir() / rec.name
        tmp.replace(final)
        return self._finish(rec, final, parts=1)

    def _signal_remote(self, rec: Recording) -> None:
        # SIGINT : screenrecord écrit la fin du mp4 (tuer adb laisserait un fichier illisible).
        try:
            self._adb(rec.serial, "shell", "pkill -2 -x screenrecord || kill -2 $(pidof screenrecord)",
                      timeout=10)
        except RecordingError:
            pass

    def _stop_screenrecord(self, rec: Recording) -> dict:
        with rec.lock:
            rec.stop_event.set()
        deadline = time.time() + 15
        while rec.thread is not None and rec.thread.is_alive() and time.time() < deadline:
            if rec.proc is not None and rec.proc.poll() is None:
                self._signal_remote(rec)
            rec.thread.join(timeout=0.5)
        if rec.thread is not None and rec.thread.is_alive() and rec.proc is not None:
            rec.proc.kill()
            rec.thread.join(timeout=5)

        d = self._dir()
        local_parts: list[Path] = []
        for i, remote in enumerate(rec.remote_parts):
            local = d / f".part{i:03d}-{rec.name}"
            try:
                self._adb(rec.serial, "pull", remote, str(local), timeout=300)
            except RecordingError:
                continue
            if local.exists() and (mp4_duration(local) or 0) >= 0.3:
                local_parts.append(local)
            elif local.exists():
                local.unlink()
        if rec.remote_parts:
            try:
                self._adb(rec.serial, "shell", "rm", "-f", *rec.remote_parts, timeout=20)
            except RecordingError:
                pass
        if not local_parts:
            raise RecordingError(f"No usable video came back from the phone: {rec.error or _tail(rec.log_path)}")

        final = d / rec.name
        if len(local_parts) == 1:
            local_parts[0].replace(final)
            return self._finish(rec, final, parts=1)
        if _which(self.cfg.ffmpeg):
            listing = d / f".concat-{rec.name}.txt"
            listing.write_text("".join(f"file '{p}'\n" for p in local_parts))
            try:
                _run([self.cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
                      "-i", str(listing), "-c", "copy", "-movflags", "+faststart", str(final)], timeout=600)
                for p in local_parts:
                    p.unlink()
                return self._finish(rec, final, parts=len(local_parts))
            except RecordingError as e:
                rec.error = f"Could not join the segments ({e}); kept them as separate files."
            finally:
                listing.unlink(missing_ok=True)
        # Pas de ffmpeg (ou échec) : on garde les morceaux numérotés.
        names = []
        for i, p in enumerate(local_parts, 1):
            target = d / self._unique_name(f"{rec.name[:-4]}_part{i}", rec.label)
            p.replace(target)
            names.append(target.name)
        info = self._finish(rec, d / names[0], parts=len(names))
        info["files"] = names
        info["warning"] = rec.error or "ffmpeg not found: the take is split in several files."
        return info

    def _finish(self, rec: Recording, final: Path, parts: int) -> dict:
        info = self._file_info(final)
        info.update({"device": rec.label, "backend": rec.backend, "audio": rec.audio,
                     "path": str(final), "segments": parts})
        if parts > 1 and rec.backend == "screenrecord":
            info["note"] = "Joined from 180 s segments: there can be a short jump at each join."
        if rec.note:
            info["note"] = rec.note
        if not rec.error:
            rec.log_path.unlink(missing_ok=True)
        if self.links_enabled:
            info["download_url"] = self.link(final.name)["url"]
        return info

    def _kill(self, rec: Recording) -> None:
        rec.stop_event.set()
        if rec.proc is not None and rec.proc.poll() is None:
            if rec.backend == "screenrecord":
                self._signal_remote(rec)
            try:
                rec.proc.send_signal(signal.SIGINT)
                rec.proc.wait(timeout=10)
            except Exception:
                rec.proc.kill()

    def _shutdown(self) -> None:
        for rec in list(self._active.values()):
            try:
                self._kill(rec)
            except Exception:
                pass

    # ---- liste, liens, suppression

    def listing(self) -> dict:
        d = self._dir()
        files = sorted(d.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        with self._lock:
            active = [r.summary() for r in self._active.values()]
        for a in active:
            if not a["still_recording"]:
                a["next"] = "Ended by itself (time limit): call stop_recording to collect the file."
        return {"in_progress": active,
                "files": [self._file_info(p, fast=True) for p in files[:50]],
                "total_files": len(files),
                "folder": str(d),
                "download_links": self.links_enabled}

    def _sign(self, name: str, exp: int) -> str:
        return hmac.new(self.cfg.link_key, f"{name}\n{exp}".encode(), hashlib.sha256).hexdigest()

    def link(self, name: str, valid_minutes: int | None = None) -> dict:
        if not self.links_enabled:
            raise RecordingError("Download links need the HTTP MCP server with [mcp] token and public_url set. "
                                 f"The file is on the Linux box in {self.cfg.recordings_dir}.")
        path = self._path(name)
        if not path.is_file():
            raise RecordingError(f"No recording named {name}.")
        minutes = int(max(1, min(int(valid_minutes or self.cfg.link_minutes), 24 * 60)))
        exp = int(time.time()) + minutes * 60
        q = urllib.parse.urlencode({"exp": exp, "sig": self._sign(name, exp)})
        return {"name": name, "url": f"{self.cfg.public_url}/recordings/{urllib.parse.quote(name)}?{q}",
                "expires": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp)),
                "size_mb": round(path.stat().st_size / 1e6, 2)}

    def check_link(self, name: str, exp: str, sig: str) -> Path | None:
        """Chemin du fichier si le lien signé est valide, sinon None."""
        if not self.cfg.link_key:
            return None
        if not NAME_RE.match(name or "") or not (exp or "").isdigit() or int(exp) < time.time():
            return None
        if not hmac.compare_digest(self._sign(name, int(exp)), sig or ""):
            return None
        try:
            path = self._path(name)
        except RecordingError:
            return None
        return path if path.is_file() else None

    def delete(self, name: str) -> dict:
        path = self._path(name)
        if not path.is_file():
            raise RecordingError(f"No recording named {name}.")
        path.unlink()
        return {"deleted": name}


def settings_from_config(cfg) -> RecorderSettings:
    """Réglages à partir de la configuration Phone Farm ([recording], [adb], [mcp])."""
    r = cfg.recording
    return RecorderSettings(
        adb=cfg.adb.adb_path,
        scrcpy=r.scrcpy_path,
        ffmpeg=r.ffmpeg_path,
        ffprobe=r.ffprobe_path,
        recordings_dir=Path(r.dir),
        backend=r.backend,
        max_seconds=int(r.max_seconds),
        min_free_mb=int(r.min_free_mb),
        link_minutes=int(r.link_minutes),
        public_url=(cfg.mcp.public_url or "").rstrip("/"),
        link_key=link_key_from_token(cfg.mcp.token),
    )
