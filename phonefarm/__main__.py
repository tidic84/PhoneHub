"""Point d'entrée : python -m phonefarm <commande>."""
from __future__ import annotations

import argparse
import asyncio
import getpass
import logging
import os
import re
import secrets
import shutil
import sys

from . import auth
from .config import load_config


def _set_key(path: str, key: str, value: str) -> bool:
    """Remplace `key = "..."` dans le fichier de config. Renvoie False si la ligne n'existe pas."""
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    pattern = re.compile(rf'^{key}\s*=.*$', re.M)
    if not pattern.search(text):
        return False
    text = pattern.sub(f'{key} = "{value}"', text, count=1)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return True


async def _doctor(cfg) -> int:
    from .adb import Adb, AdbError

    ok = True
    adb_bin = shutil.which(cfg.adb.adb_path) or (cfg.adb.adb_path if os.path.exists(cfg.adb.adb_path) else None)
    print(f"[{'OK' if adb_bin else '!!'}] adb : {adb_bin or 'introuvable'}")
    ok &= bool(adb_bin)
    exists = os.path.isfile(cfg.adb.scrcpy_server)
    print(f"[{'OK' if exists else '!!'}] scrcpy-server v{cfg.adb.scrcpy_version} : {cfg.adb.scrcpy_server}")
    ok &= exists
    print(f"[{'OK' if cfg.server.password_hash else '!!'}] mot de passe du panneau web défini")
    print(f"[{'OK' if cfg.server.tls_cert else '--'}] HTTPS : {cfg.server.tls_cert or 'non (vidéo seulement via localhost)'}")
    rec = cfg.recording
    client = shutil.which(rec.scrcpy_path) if os.path.sep not in rec.scrcpy_path else (
        rec.scrcpy_path if os.access(rec.scrcpy_path, os.X_OK) else None)
    print(f"[{'OK' if client else '--'}] enregistrement vidéo : "
          + (f"client scrcpy {client}" if client else "screenrecord (client scrcpy absent : vidéo seule, morceaux de 180 s)"))
    ffmpeg = shutil.which(rec.ffmpeg_path)
    print(f"[{'OK' if ffmpeg else '--'}] ffmpeg : {ffmpeg or 'absent (les longues prises screenrecord resteront en morceaux)'}")
    if adb_bin:
        adb = Adb(cfg.adb.adb_path)
        try:
            ver = (await adb.check("version")).decode().splitlines()[0]
            print(f"[OK] {ver}")
            for d in await adb.devices():
                line = f"     - {d.serial} : {d.state}"
                if d.state == "device":
                    info = await adb.device_info(d.serial)
                    line += f" · {info['brand']} {info['model']} · Android {info['android']} · écran {info['screen']}"
                elif d.state == "unauthorized":
                    line += "  → acceptez l'autorisation de débogage sur le téléphone"
                elif d.state == "no permissions":
                    line += "  → règles udev / groupe plugdev (voir README)"
                print(line)
        except AdbError as e:
            print(f"[!!] adb : {e}")
            ok = False
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="phonefarm", description="Ferme de téléphones Android (scrcpy + ADB)")
    parser.add_argument("-c", "--config", help="chemin du fichier config.toml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve", help="lance le panneau web")
    p_mcp = sub.add_parser("mcp", help="lance le serveur MCP (stdio par défaut)")
    p_mcp.add_argument("--http", action="store_true", help="mode HTTP (Streamable HTTP) protégé par jeton")
    sub.add_parser("set-password", help="définit le mot de passe du panneau web")
    sub.add_parser("gen-token", help="génère un jeton pour le serveur MCP HTTP")
    sub.add_parser("doctor", help="vérifie l'installation et liste les téléphones")
    args = parser.parse_args(argv)

    # En mode MCP stdio, stdout est réservé au protocole : les logs vont sur stderr.
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)

    if args.cmd == "serve":
        from .web import serve
        serve(cfg)
    elif args.cmd == "mcp":
        from . import mcp_server
        if args.http:
            mcp_server.run_http(cfg)
        else:
            mcp_server.run_stdio(cfg)
    elif args.cmd == "set-password":
        pw = os.environ.get("PHONEFARM_PASSWORD") or getpass.getpass("Nouveau mot de passe : ")
        if len(pw) < 8:
            print("Choisissez au moins 8 caractères.", file=sys.stderr)
            return 1
        if not os.environ.get("PHONEFARM_PASSWORD") and getpass.getpass("Confirmez : ") != pw:
            print("Les deux saisies ne correspondent pas.", file=sys.stderr)
            return 1
        h = auth.hash_password(pw)
        if cfg.path and _set_key(cfg.path, "password_hash", h):
            if not cfg.server.secret_key:
                _set_key(cfg.path, "secret_key", auth.new_secret())
            print(f"Mot de passe enregistré dans {cfg.path}. Redémarrez le service : sudo systemctl restart phone-farm")
        else:
            print(f'Ajoutez dans la section [server] : password_hash = "{h}"')
    elif args.cmd == "gen-token":
        token = secrets.token_urlsafe(32)
        if cfg.path and _set_key(cfg.path, "token", token):
            print(f"Jeton MCP enregistré dans {cfg.path} :\n{token}")
        else:
            print(token)
    elif args.cmd == "doctor":
        return asyncio.run(_doctor(cfg))
    return 0


if __name__ == "__main__":
    sys.exit(main())
