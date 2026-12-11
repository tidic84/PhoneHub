"""Chargement de la configuration (fichier TOML)."""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover
    import tomli as tomllib

DEFAULT_PATHS = [
    Path(os.environ.get("PHONEFARM_CONFIG", "")) if os.environ.get("PHONEFARM_CONFIG") else None,
    Path("config.toml"),
    Path("/etc/phone-farm/config.toml"),
]

SCRCPY_VERSION = "5.0.1"


@dataclass
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8443
    tls_cert: str = ""
    tls_key: str = ""
    password_hash: str = ""   # généré par `python -m phonefarm set-password`
    secret_key: str = ""      # clé de signature des cookies de session
    session_hours: int = 72
    allow_shell: bool = True  # zone "commande adb shell" du panneau web


@dataclass
class AdbConfig:
    adb_path: str = "adb"
    scrcpy_server: str = "/opt/phone-farm/scrcpy-server"
    scrcpy_version: str = SCRCPY_VERSION
    poll_seconds: float = 2.0


@dataclass
class VideoConfig:
    max_size: int = 1024        # plus grand côté de la vidéo, en pixels (0 = natif)
    bit_rate: int = 4_000_000
    max_fps: int = 30
    stay_awake: bool = True
    idle_stop_seconds: int = 30  # arrête le flux d'un téléphone 30 s après le dernier spectateur
    video_encoder: str = ""      # laisser vide sauf problème d'encodeur sur un modèle


@dataclass
class McpConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""             # obligatoire pour le mode HTTP
    allow_shell: bool = False   # outil `adb_shell` pour Claude (désactivé par défaut)
    screenshot_max_side: int = 1280
    apk_dir: str = "/opt/phone-farm/apks"  # dossier autorisé pour install_apk(path=...)
    # Adresse HTTPS publique du serveur (ex. https://machine.reseau.ts.net), sans /mcp.
    # Renseignée : active la connexion OAuth (connecteur personnalisé Claude Duet / claude.ai).
    public_url: str = ""
    # Dossier où garder les connexions OAuth (clients, jetons) entre deux redémarrages.
    state_dir: str = "/var/lib/phone-farm"


@dataclass
class RecordingConfig:
    # Dossier des vidéos filmées par Claude (outils start_recording / stop_recording).
    dir: str = "/opt/phone-farm/recordings"
    # auto = client scrcpy s'il est installé, sinon screenrecord (intégré à Android, vidéo seule).
    backend: str = "auto"
    # Client scrcpy statique installé par install.sh (même version que scrcpy-server).
    scrcpy_path: str = "/opt/phone-farm/scrcpy-client/scrcpy"
    ffmpeg_path: str = "ffmpeg"
    ffprobe_path: str = "ffprobe"
    max_seconds: int = 1800     # durée maximale d'une prise
    min_free_mb: int = 500      # refuse de filmer s'il reste moins de place
    link_minutes: int = 60      # validité par défaut d'un lien de téléchargement


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    adb: AdbConfig = field(default_factory=AdbConfig)
    video: VideoConfig = field(default_factory=VideoConfig)
    mcp: McpConfig = field(default_factory=McpConfig)
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    path: str = ""


def _apply(obj, data: dict) -> None:
    names = {f.name: f for f in fields(obj)}
    for key, value in data.items():
        if key not in names:
            raise ValueError(f"Option inconnue dans la configuration : {key}")
        setattr(obj, key, value)


def load_config(path: str | None = None) -> Config:
    cfg = Config()
    candidates = [Path(path)] if path else [p for p in DEFAULT_PATHS if p]
    for p in candidates:
        if p.is_file():
            with open(p, "rb") as fh:
                data = tomllib.load(fh)
            for section in ("server", "adb", "video", "mcp", "recording"):
                if section in data:
                    _apply(getattr(cfg, section), data[section])
            cfg.path = str(p)
            break
    else:
        if path:
            raise FileNotFoundError(path)
    return cfg
