#!/usr/bin/env bash
# Publie le serveur MCP de Phone Farm via Tailscale.
#
# Usage : sudo ./scripts/setup-tailscale.sh [private|public|off|status] [--tag]
#
#   private  (par défaut) HTTPS accessible seulement aux appareils de votre réseau Tailscale
#            (tailscale serve). Pour Claude Code sur un autre PC.
#   public   HTTPS public sur Internet (tailscale funnel). Nécessaire pour un connecteur
#            personnalisé Claude Duet / claude.ai. Le jeton MCP reste obligatoire.
#   off      retire la publication du serveur MCP (Tailscale reste installé et connecté).
#   status   affiche la configuration actuelle.
#   --tag    à la première connexion, annonce la machine avec l'étiquette tag:phonefarm
#            (voir docs/tailscale-acl.hujson).
#
# Variable facultative : TS_AUTHKEY=tskey-... pour se connecter sans navigateur.
set -euo pipefail

CONF="${PHONEFARM_CONFIG:-/etc/phone-farm/config.toml}"
HTTPS_PORT=443
MODE=private
TAG=""
for arg in "$@"; do
  case "$arg" in
    private|public|off|status) MODE="$arg" ;;
    --tag) TAG="tag:phonefarm" ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "Argument inconnu : $arg (voir --help)" >&2; exit 1 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "Lancez ce script avec sudo." >&2
  exit 1
fi
if [[ ! -f "$CONF" ]]; then
  echo "Configuration introuvable ($CONF). Lancez d'abord sudo ./install.sh" >&2
  exit 1
fi

# Lit une valeur de la section [mcp] du fichier de configuration.
mcp_value() {
  awk -v key="$1" '
    /^\[/ { in_mcp = ($0 == "[mcp]") ; next }
    in_mcp && $0 ~ "^"key"[[:space:]]*=" {
      sub(/^[^=]*=[[:space:]]*/, ""); gsub(/"/, ""); sub(/[[:space:]]*#.*$/, ""); print; exit
    }' "$CONF"
}

# Écrit (ou ajoute) key = "value" dans la section [mcp].
set_mcp_value() {
  awk -v key="$1" -v val="$2" '
    function flush() { if (in_mcp && !done) { print key " = \"" val "\""; done = 1 } }
    /^\[/ { flush(); in_mcp = ($0 == "[mcp]") ; print; next }
    in_mcp && $0 ~ "^"key"[[:space:]]*=" { print key " = \"" val "\""; done = 1; next }
    { print }
    END { flush() }' "$CONF" > "$CONF.tmp"
  cat "$CONF.tmp" > "$CONF" && rm -f "$CONF.tmp"
}

MCP_PORT="$(mcp_value port)"; MCP_PORT="${MCP_PORT:-8765}"
TARGET="http://127.0.0.1:$MCP_PORT"

if [[ $MODE == status ]]; then
  command -v tailscale >/dev/null || { echo "Tailscale n'est pas installé."; exit 0; }
  tailscale status || true
  echo; tailscale serve status || true
  exit 0
fi

if [[ $MODE == off ]]; then
  if command -v tailscale >/dev/null; then
    tailscale funnel --https="$HTTPS_PORT" off >/dev/null 2>&1 || true
    tailscale serve --https="$HTTPS_PORT" off >/dev/null 2>&1 || true
  fi
  echo "Le serveur MCP n'est plus publié via Tailscale."
  exit 0
fi

# --- Installation de Tailscale -------------------------------------------------------
if ! command -v tailscale >/dev/null; then
  echo "==> Installation de Tailscale"
  # shellcheck source=/dev/null
  DISTRO="$(. /etc/os-release; echo " ${ID:-} ${ID_LIKE:-} ")"
  case "$DISTRO" in
    *" arch "*) pacman -S --needed --noconfirm tailscale ;;
    *" debian "*|*" ubuntu "*) curl -fsSL https://tailscale.com/install.sh | sh ;;
    *) echo "Distribution non gérée : installez Tailscale (https://tailscale.com/download) puis relancez." >&2
       exit 1 ;;
  esac
fi
systemctl enable --now tailscaled

# --- Connexion au réseau Tailscale ---------------------------------------------------
backend_state() {
  tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin).get("BackendState",""))' 2>/dev/null || true
}
if [[ "$(backend_state)" != "Running" ]]; then
  echo "==> Connexion à Tailscale"
  UP_ARGS=()
  [[ -n "$TAG" ]] && UP_ARGS+=("--advertise-tags=$TAG")
  [[ -n "${TS_AUTHKEY:-}" ]] && UP_ARGS+=("--auth-key=$TS_AUTHKEY")
  echo "Si un lien s'affiche, ouvrez-le dans votre navigateur pour autoriser cette machine."
  tailscale up "${UP_ARGS[@]}"
elif [[ -n "$TAG" ]]; then
  echo "Machine déjà connectée : ajoutez l'étiquette $TAG dans la console Tailscale (Machines > Edit ACL tags)."
fi

# --- Le serveur MCP n'écoute qu'en local ; Tailscale fait le relais HTTPS -------------
MCP_HOST="$(mcp_value host)"
if [[ "$MCP_HOST" != "127.0.0.1" && "$MCP_HOST" != "localhost" ]]; then
  echo "==> Le serveur MCP est remis en écoute locale (127.0.0.1)"
  awk '
    /^\[/ { in_mcp = ($0 == "[mcp]") }
    in_mcp && /^host[[:space:]]*=/ { print "host = \"127.0.0.1\""; next }
    { print }' "$CONF" > "$CONF.tmp"
  cat "$CONF.tmp" > "$CONF" && rm -f "$CONF.tmp"
  systemctl restart phone-farm-mcp.service || true
fi

TOKEN="$(mcp_value token)"
if [[ ${#TOKEN} -lt 24 ]]; then
  echo "Aucun jeton MCP dans $CONF. Lancez : sudo /opt/phone-farm/.venv/bin/python -m phonefarm -c $CONF gen-token" >&2
  exit 1
fi
systemctl is-active --quiet phone-farm-mcp.service || systemctl restart phone-farm-mcp.service || true

# --- Publication (la configuration est conservée par tailscaled après un redémarrage) --
if [[ $MODE == private ]]; then
  echo "==> Publication privée (réseau Tailscale seulement)"
  tailscale funnel --https="$HTTPS_PORT" off >/dev/null 2>&1 || true
  tailscale serve --bg --https="$HTTPS_PORT" "$TARGET"
else
  echo "==> Publication PUBLIQUE sur Internet (Tailscale Funnel)"
  tailscale funnel --bg --https="$HTTPS_PORT" "$TARGET"
fi

DNS_NAME="$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || true)"
if [[ -n "$DNS_NAME" ]]; then
  # Adresse publique du serveur : active la connexion OAuth (connecteur Claude Duet / claude.ai).
  if [[ "$(mcp_value public_url)" != "https://$DNS_NAME" ]]; then
    set_mcp_value public_url "https://$DNS_NAME"
    systemctl restart phone-farm-mcp.service || true
  fi
fi
DNS_NAME="${DNS_NAME:-<machine>.<reseau>.ts.net}"

echo
echo "Serveur MCP : https://$DNS_NAME/mcp"
echo
echo "Claude Code (sur un PC de votre réseau Tailscale) :"
echo "  claude mcp add --transport http phone-farm https://$DNS_NAME/mcp --header \"Authorization: Bearer <JETON>\""
if [[ $MODE == public ]]; then
  echo
  echo "Connecteur personnalisé Claude Duet / claude.ai :"
  echo "  URL : https://$DNS_NAME/mcp   (laisser l'ID et le secret client OAuth vides)"
  echo "  À la connexion, une page Phone Farm demande le mot de passe du panneau web."
  echo
  echo "Attention : cette adresse est joignable depuis Internet. Le mot de passe et le jeton protègent l'accès."
  echo "Pour revenir en privé : sudo $0 private   |   tout couper : sudo $0 off"
fi
echo
echo "Le jeton est la ligne « token » de la section [mcp] de $CONF :"
echo "  sudo grep '^token' $CONF"
echo
echo "Si Tailscale signale que HTTPS ou Funnel n'est pas activé, suivez le lien qu'il affiche"
echo "(console Tailscale > DNS : activer MagicDNS et les certificats HTTPS), puis relancez ce script."
