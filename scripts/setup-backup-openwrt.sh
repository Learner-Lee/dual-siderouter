#!/usr/bin/env bash
# ==============================================================================
# OpenWrt Backup Side-Router Bootstrapper (Keepalived Unicast + Local Health Check)
#
# Usage:
#   ./scripts/setup-backup-openwrt.sh             # --dry-run (default: render & preview)
#   ./scripts/setup-backup-openwrt.sh --dry-run   # same as above
#   ./scripts/setup-backup-openwrt.sh --apply     # deploy to BACKUP_SSH with automatic backups
#   ./scripts/setup-backup-openwrt.sh --example --dry-run  # test against .env.example
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/common.sh
. "${SCRIPT_DIR}/lib/common.sh"

MODE="dry-run"
USE_EXAMPLE_ENV=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) MODE="dry-run" ;;
    --apply)   MODE="apply" ;;
    --example) USE_EXAMPLE_ENV=1 ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "ERROR: unknown argument: $arg" >&2; exit 2 ;;
  esac
done

load_dsr_env
require_vars MAIN_ROUTER_IP VIP VRRP_VRID VRRP_AUTH_PASS \
  MASTER_IP BACKUP_IP BACKUP_IFACE BACKUP_SSH BACKUP_PRIORITY HEALTH_PROBE_DOMAIN

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

render_template "${DSR_REPO_ROOT}/configs/keepalived/backup.conf.tmpl" "${TMP_DIR}/keepalived.conf"
render_template "${DSR_REPO_ROOT}/scripts/chk_side_router.sh.tmpl" "${TMP_DIR}/chk_side_router.sh"

echo "[setup-backup-openwrt] mode=${MODE} target=${BACKUP_SSH} vip=${VIP} backup=${BACKUP_IP}/${BACKUP_IFACE} migrate_ip=${BACKUP_MIGRATE_LAN_IP:-false}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Rendered OpenWrt Keepalived & health-check artifacts:"
  ls -lh "${TMP_DIR}"
  echo "[dry-run] On --apply, this script will:"
  echo "  1. Back up /etc/config/network, /etc/config/keepalived, /etc/keepalived/keepalived.conf on OpenWrt."
  echo "  2. Install keepalived via opkg (if missing) and configure UCI alt_config_file=/etc/keepalived/keepalived.conf."
  echo "  3. Deploy /usr/local/bin/chk_side_router.sh and /etc/keepalived/keepalived.conf."
  echo "  4. If BACKUP_MIGRATE_LAN_IP=true, migrate network.lan.ipaddr to ${BACKUP_IP} safely."
  echo "  5. Enable and start keepalived."
  exit 0
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"
TAR_PATH="${TMP_DIR}/backup-bundle.tar.gz"
tar -C "${TMP_DIR}" -czf "${TAR_PATH}" keepalived.conf chk_side_router.sh

{
  cat <<'REMOTE_HEAD'
set -e
REL="$1"
BACKUP_IP="$2"
MIGRATE_IP="$3"
umask 077
RTMP="$(mktemp -d /tmp/dsr-backup-setup.XXXXXX)"
trap 'rm -rf "$RTMP"' EXIT
base64 -d > "$RTMP/bundle.tar.gz" <<'__BUNDLE_B64__'
REMOTE_HEAD
  base64 < "${TAR_PATH}"
  printf '\n__BUNDLE_B64__\n'
  cat <<'REMOTE_BODY'
tar -C "$RTMP" -xzf "$RTMP/bundle.tar.gz"

BK="/root/dsr-backups/setup-${REL}"
mkdir -p "$BK" && chmod 700 "$BK"
for p in /etc/config/network /etc/config/keepalived /etc/keepalived/keepalived.conf /usr/local/bin/chk_side_router.sh; do
  [ -f "$p" ] && cp -a "$p" "$BK/$(basename "$p").bak" || true
done

if ! command -v keepalived >/dev/null 2>&1; then
  opkg update
  opkg install keepalived
fi

mkdir -p /etc/keepalived /usr/local/bin
cp "$RTMP/keepalived.conf" /etc/keepalived/keepalived.conf
chmod 600 /etc/keepalived/keepalived.conf
cp "$RTMP/chk_side_router.sh" /usr/local/bin/chk_side_router.sh
chmod 755 /usr/local/bin/chk_side_router.sh

# Point OpenWrt keepalived init script to our custom unicast config
uci set keepalived.globals=globals
uci set keepalived.globals.alt_config_file='/etc/keepalived/keepalived.conf'
uci commit keepalived

if [ "$MIGRATE_IP" = "true" ]; then
  CUR_IP="$(uci -q get network.lan.ipaddr || true)"
  if [ "$CUR_IP" != "$BACKUP_IP" ]; then
    echo "Migrating OpenWrt network.lan.ipaddr from ${CUR_IP} -> ${BACKUP_IP}..."
    uci set network.lan.ipaddr="$BACKUP_IP"
    uci commit network
    ubus call network reload
  fi
fi

/etc/init.d/keepalived enable
/etc/init.d/keepalived restart
echo "BACKUP_SETUP_COMPLETE backup=$BK"
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=25 "${BACKUP_SSH}" \
    "sh -s -- '${RELEASE_ID}' '${BACKUP_IP}' '${BACKUP_MIGRATE_LAN_IP:-false}'"
