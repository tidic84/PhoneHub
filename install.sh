#!/usr/bin/env bash
# Installation de Phone Farm sur Debian / Ubuntu.
# Usage : sudo ./install.sh
set -euo pipefail

SCRCPY_VERSION="5.0.1"
SCRCPY_SERVER_URL="https://github.com/Genymobile/scrcpy/releases/download/v${SCRCPY_VERSION}/scrcpy-server-v${SCRCPY_VERSION}"
SCRCPY_SERVER_SHA256="764eb6f79811d5211fe9df341120882ba9994c7a61b897d7bf3fb662e53bc536"

PREFIX=/opt/phone-farm
CONF_DIR=/etc/phone-farm
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ $EUID -ne 0 ]]; then
  echo "Lancez ce script avec sudo : sudo ./install.sh" >&2
  exit 1
fi
RUN_USER="${SUDO_USER:-}"
if [[ -z "$RUN_USER" || "$RUN_USER" == "root" ]]; then
  read -rp "Nom de l'utilisateur Linux qui fera tourner le service : " RUN_USER
fi
id "$RUN_USER" >/dev/null
RUN_GROUP="$(id -gn "$RUN_USER")"

echo "==> Paquets système"
apt-get update
apt-get install -y python3 python3-venv python3-pip adb android-sdk-platform-tools-common \
  openssl curl ca-certificates rsync

echo "==> Accès USB aux téléphones (règles udev + groupe plugdev)"
getent group plugdev >/dev/null || groupadd plugdev
usermod -aG plugdev "$RUN_USER"
udevadm control --reload-rules || true
udevadm trigger || true

echo "==> Copie du programme dans $PREFIX"
mkdir -p "$PREFIX" "$PREFIX/apks" "$PREFIX/bin"
rsync -a --delete --exclude '.venv' --exclude 'apks' --exclude 'bin' --exclude '__pycache__' \
  --exclude 'scrcpy-server' "$SRC_DIR/" "$PREFIX/"
chown "$RUN_USER:$RUN_GROUP" "$PREFIX/apks"

echo "==> Environnement Python"
python3 -m venv "$PREFIX/.venv"
"$PREFIX/.venv/bin/pip" install --upgrade pip >/dev/null
"$PREFIX/.venv/bin/pip" install -r "$PREFIX/requirements.txt"

echo "==> scrcpy-server v$SCRCPY_VERSION"
if ! echo "$SCRCPY_SERVER_SHA256  $PREFIX/scrcpy-server" | sha256sum --check --status 2>/dev/null; then
  curl -fL "$SCRCPY_SERVER_URL" -o "$PREFIX/scrcpy-server.tmp"
  echo "$SCRCPY_SERVER_SHA256  $PREFIX/scrcpy-server.tmp" | sha256sum --check
  mv "$PREFIX/scrcpy-server.tmp" "$PREFIX/scrcpy-server"
fi

echo "==> Configuration dans $CONF_DIR"
mkdir -p "$CONF_DIR/tls"
if [[ ! -f "$CONF_DIR/config.toml" ]]; then
  cp "$PREFIX/config.example.toml" "$CONF_DIR/config.toml"
fi
chown root:"$RUN_GROUP" "$CONF_DIR" "$CONF_DIR/config.toml"
chmod 750 "$CONF_DIR"
chmod 640 "$CONF_DIR/config.toml"

if [[ ! -f "$CONF_DIR/tls/cert.pem" ]]; then
  echo "==> Certificat HTTPS auto-signé"
  LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
  SAN="DNS:$(hostname),DNS:localhost,IP:127.0.0.1"
  [[ -n "$LAN_IP" ]] && SAN="$SAN,IP:$LAN_IP"
  openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=phone-farm" \
    -addext "subjectAltName=$SAN" \
    -keyout "$CONF_DIR/tls/key.pem" -out "$CONF_DIR/tls/cert.pem" 2>/dev/null
fi
chown -R root:"$RUN_GROUP" "$CONF_DIR/tls"
chmod 750 "$CONF_DIR/tls"
chmod 640 "$CONF_DIR/tls/"*.pem

PY="$PREFIX/.venv/bin/python -m phonefarm -c $CONF_DIR/config.toml"
if ! grep -q '^password_hash = "pbkdf2' "$CONF_DIR/config.toml"; then
  echo "==> Mot de passe du panneau web"
  (cd "$PREFIX" && $PY set-password)
fi
if ! grep -Eq '^token = ".{24,}"' "$CONF_DIR/config.toml"; then
  echo "==> Jeton du serveur MCP"
  (cd "$PREFIX" && $PY gen-token >/dev/null)
fi

echo "==> Services systemd"
for unit in phone-farm phone-farm-mcp; do
  sed -e "s/__USER__/$RUN_USER/" -e "s/__GROUP__/$RUN_GROUP/" \
    "$PREFIX/systemd/$unit.service" > "/etc/systemd/system/$unit.service"
done
systemctl daemon-reload
systemctl enable --now phone-farm.service
systemctl enable --now phone-farm-mcp.service
systemctl restart phone-farm.service phone-farm-mcp.service

LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
PORT="$(grep -E '^port' "$CONF_DIR/config.toml" | head -1 | grep -Eo '[0-9]+')"
echo
echo "Installation terminée."
echo "  Panneau web : https://${LAN_IP:-<ip-du-linux>}:${PORT:-8443}  (accepter l'avertissement du certificat)"
echo "  Vérification : sudo -u $RUN_USER $PY doctor"
echo "  Serveur MCP HTTP : http://127.0.0.1:8765/mcp (jeton dans $CONF_DIR/config.toml)"
echo "Important : déconnectez-vous puis reconnectez-vous (groupe plugdev), puis rebranchez les téléphones."
