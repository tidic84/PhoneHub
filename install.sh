#!/usr/bin/env bash
# Installation de Phone Farm sur Debian / Ubuntu ou Arch Linux (et dérivées).
# Usage : sudo ./install.sh [--tailscale]
#   --tailscale : publie aussi le serveur MCP sur votre réseau Tailscale (scripts/setup-tailscale.sh)
set -euo pipefail

SCRCPY_VERSION="5.0.1"
SCRCPY_SERVER_URL="https://github.com/Genymobile/scrcpy/releases/download/v${SCRCPY_VERSION}/scrcpy-server-v${SCRCPY_VERSION}"
SCRCPY_SERVER_SHA256="764eb6f79811d5211fe9df341120882ba9994c7a61b897d7bf3fb662e53bc536"
# Client scrcpy statique officiel (même version) : sert aux outils d'enregistrement vidéo de Claude.
SCRCPY_CLIENT_URL="https://github.com/Genymobile/scrcpy/releases/download/v${SCRCPY_VERSION}/scrcpy-linux-x86_64-v${SCRCPY_VERSION}.tar.gz"
SCRCPY_CLIENT_SHA256="9f969d30cc574816077edecda65719c1c70b0aee1df1ba5fa00779ac07b8fd6e"

PREFIX=/opt/phone-farm
CONF_DIR=/etc/phone-farm
SRC_DIR="$(cd "$(dirname "$0")" && pwd)"

lan_ip() {
  ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") {print $(i + 1); exit}}' || true
}

WITH_TAILSCALE=0
for arg in "$@"; do
  case "$arg" in
    --tailscale) WITH_TAILSCALE=1 ;;
    *) echo "Argument inconnu : $arg (seul --tailscale est accepté)" >&2; exit 1 ;;
  esac
done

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

# Détection de la distribution
OS_RELEASE="${PHONEFARM_OS_RELEASE:-/etc/os-release}"
DISTRO_ID=""; DISTRO_LIKE=""
if [[ -r "$OS_RELEASE" ]]; then
  # shellcheck source=/dev/null
  DISTRO_ID="$(. "$OS_RELEASE"; echo "${ID:-}")"
  # shellcheck source=/dev/null
  DISTRO_LIKE="$(. "$OS_RELEASE"; echo "${ID_LIKE:-}")"
fi
case " $DISTRO_ID $DISTRO_LIKE " in
  *" arch "*) FAMILY=arch ;;
  *" debian "*|*" ubuntu "*) FAMILY=debian ;;
  *) echo "Distribution non reconnue (${DISTRO_ID:-inconnue}). Ce script gère Debian/Ubuntu et Arch Linux." >&2
     exit 1 ;;
esac
echo "==> Distribution détectée : ${DISTRO_ID} (famille $FAMILY)"

echo "==> Paquets système"
if [[ $FAMILY == debian ]]; then
  apt-get update
  apt-get install -y python3 python3-venv python3-pip adb android-sdk-platform-tools-common \
    openssl curl ca-certificates rsync iproute2 ffmpeg
  USB_GROUP=plugdev
else
  # Pas de « pacman -Sy » seul (mise à jour partielle déconseillée sur Arch) :
  # le système doit être à jour avant (sudo pacman -Syu).
  ARCH_PKGS=(python android-tools openssl curl ca-certificates rsync iproute2 ffmpeg)
  # Les règles udev Android (groupe adbusers) ; ajoutées seulement si le paquet existe.
  if pacman -Si android-udev >/dev/null 2>&1; then
    ARCH_PKGS+=(android-udev)
  fi
  if ! pacman -S --needed --noconfirm "${ARCH_PKGS[@]}"; then
    echo "L'installation des paquets a échoué. Mettez le système à jour (sudo pacman -Syu) puis relancez." >&2
    exit 1
  fi
  USB_GROUP=adbusers
fi

echo "==> Accès USB aux téléphones (règles udev + groupe $USB_GROUP)"
getent group "$USB_GROUP" >/dev/null || groupadd --system "$USB_GROUP"
usermod -aG "$USB_GROUP" "$RUN_USER"
# Règle générique : tout appareil qui expose une interface ADB (classe ff, sous-classe 42,
# protocole 01), quelle que soit la marque, devient accessible au groupe USB_GROUP.
cat > /etc/udev/rules.d/70-phone-farm-adb.rules <<RULES
# Généré par Phone Farm (install.sh)
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ENV{ID_USB_INTERFACES}=="*:ff4201:*", MODE="0660", GROUP="$USB_GROUP", TAG+="uaccess"
RULES
udevadm control --reload-rules || true
udevadm trigger || true

echo "==> Copie du programme dans $PREFIX"
mkdir -p "$PREFIX" "$PREFIX/apks" "$PREFIX/bin" "$PREFIX/recordings"
rsync -a --delete --exclude '.venv' --exclude 'apks' --exclude 'bin' --exclude '__pycache__' \
  --exclude 'scrcpy-server' --exclude 'scrcpy-client' --exclude 'recordings' "$SRC_DIR/" "$PREFIX/"
chown "$RUN_USER:$RUN_GROUP" "$PREFIX/apks" "$PREFIX/recordings"

echo "==> Environnement Python"
python3 -m venv "$PREFIX/.venv"
"$PREFIX/.venv/bin/pip" install --upgrade pip >/dev/null
"$PREFIX/.venv/bin/pip" install -r "$PREFIX/requirements.txt"
# Rend « python -m phonefarm » utilisable depuis n'importe quel dossier (SSH, doctor…).
SITE_PACKAGES="$("$PREFIX/.venv/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
echo "$PREFIX" > "$SITE_PACKAGES/phone-farm.pth"

echo "==> scrcpy-server v$SCRCPY_VERSION"
if ! echo "$SCRCPY_SERVER_SHA256  $PREFIX/scrcpy-server" | sha256sum --check --status 2>/dev/null; then
  curl -fL "$SCRCPY_SERVER_URL" -o "$PREFIX/scrcpy-server.tmp"
  echo "$SCRCPY_SERVER_SHA256  $PREFIX/scrcpy-server.tmp" | sha256sum --check
  mv "$PREFIX/scrcpy-server.tmp" "$PREFIX/scrcpy-server"
fi

echo "==> Client scrcpy v$SCRCPY_VERSION (enregistrement vidéo)"
if [[ "$(uname -m)" == "x86_64" ]]; then
  if [[ "$(cat "$PREFIX/scrcpy-client/VERSION" 2>/dev/null)" != "$SCRCPY_VERSION" ]]; then
    curl -fL "$SCRCPY_CLIENT_URL" -o "$PREFIX/scrcpy-client.tar.gz.tmp"
    echo "$SCRCPY_CLIENT_SHA256  $PREFIX/scrcpy-client.tar.gz.tmp" | sha256sum --check
    rm -rf "$PREFIX/scrcpy-client"
    mkdir -p "$PREFIX/scrcpy-client"
    tar -xzf "$PREFIX/scrcpy-client.tar.gz.tmp" -C "$PREFIX/scrcpy-client" --strip-components=1
    rm -f "$PREFIX/scrcpy-client.tar.gz.tmp"
    echo "$SCRCPY_VERSION" > "$PREFIX/scrcpy-client/VERSION"
  fi
else
  echo "    Pas de version statique pour $(uname -m) : l'enregistrement utilisera screenrecord (vidéo seule)."
  echo "    Pour le son, installez scrcpy $SCRCPY_VERSION et indiquez-le dans [recording] scrcpy_path."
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
  LAN_IP="$(lan_ip)"
  SAN="DNS:$(uname -n),DNS:localhost,IP:127.0.0.1"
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

LAN_IP="$(lan_ip)"
PORT="$(grep -E '^port' "$CONF_DIR/config.toml" | head -1 | grep -Eo '[0-9]+')"
echo
echo "Installation terminée."
echo "  Panneau web : https://${LAN_IP:-<ip-du-linux>}:${PORT:-8443}  (accepter l'avertissement du certificat)"
echo "  Vérification : sudo -u $RUN_USER $PY doctor"
echo "  Serveur MCP HTTP : http://127.0.0.1:8765/mcp (jeton dans $CONF_DIR/config.toml)"
echo "Important : déconnectez-vous puis reconnectez-vous (groupe $USB_GROUP), puis rebranchez les téléphones."

if [[ $WITH_TAILSCALE == 1 ]]; then
  echo
  PHONEFARM_CONFIG="$CONF_DIR/config.toml" bash "$SRC_DIR/scripts/setup-tailscale.sh" private
else
  echo "Accès au serveur MCP depuis un autre PC via Tailscale : sudo ./scripts/setup-tailscale.sh"
fi
