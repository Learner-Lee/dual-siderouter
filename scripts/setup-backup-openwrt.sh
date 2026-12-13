#!/usr/bin/env bash
# ==============================================================================
# OpenWrt Backup Side-Router Bootstrapper (Keepalived Unicast + Local Health Check)
#
# Prerequisites on OpenWrt (verified automatically by pre-flight check):
# - Dedicated static IP already set to BACKUP_IP (never auto-migrated over SSH)
# - OpenClash (clash_meta + :9090 API) & MosDNS (:53 answering HEALTH_PROBE_DOMAIN -> VIP)
#
# Usage:
#   ./scripts/setup-backup-openwrt.sh                      # --dry-run (default)
#   ./scripts/setup-backup-openwrt.sh --dry-run            # render & preview locally
#   ./scripts/setup-backup-openwrt.sh --apply              # deploy to BACKUP_SSH with backups
#   ./scripts/setup-backup-openwrt.sh --example --dry-run  # offline preview with .env.example
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/common.sh
. "${SCRIPT_DIR}/lib/common.sh"

MODE="dry-run"
MODE_SET=0
USE_EXAMPLE_ENV=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags (--dry-run / --apply)" >&2; exit 2; fi
      MODE="dry-run"; MODE_SET=1 ;;
    --apply)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags (--dry-run / --apply)" >&2; exit 2; fi
      MODE="apply"; MODE_SET=1 ;;
    --example)
      USE_EXAMPLE_ENV=1 ;;
    -h|--help)
      sed -n '2,14p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if [ "$USE_EXAMPLE_ENV" -eq 1 ] && [ "$MODE" = "apply" ]; then
  echo "ERROR: --example cannot be combined with --apply" >&2
  exit 2
fi

load_dsr_env
require_vars LAN_SUBNET MAIN_ROUTER_IP VIP VRRP_VRID VRRP_AUTH_PASS \
  MASTER_IP MASTER_IFACE MASTER_PRIORITY MASTER_PREEMPT_DELAY \
  BACKUP_IP BACKUP_IFACE BACKUP_SSH BACKUP_PRIORITY HEALTH_PROBE_DOMAIN
validate_dsr_env

if [ "$MODE" = "apply" ]; then
  reject_placeholders_for_apply ""
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

render_template "${DSR_REPO_ROOT}/configs/keepalived/backup.conf.tmpl" "${TMP_DIR}/keepalived.conf"
DSR_NODE_ROLE="backup" render_template "${DSR_REPO_ROOT}/scripts/chk_side_router.sh.tmpl" "${TMP_DIR}/chk_side_router.sh"

echo "[setup-backup-openwrt] mode=${MODE} target=${BACKUP_SSH} vip=${VIP}/${VIP_PREFIX} backup=${BACKUP_IP}/${BACKUP_IFACE}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Rendered OpenWrt Keepalived & role-baked backup health-check artifacts:"
  ls -lh "${TMP_DIR}"
  echo "[dry-run] On --apply, this script will:"
  echo "  1. Pre-flight check OpenWrt prerequisites (opkg, uci, curl, dig/nslookup, BACKUP_IFACE=${BACKUP_IFACE} L3 IP, OpenClash :9090, local DNS :53)."
  echo "  2. Path-preserving backup of /etc/config/keepalived, /etc/keepalived/keepalived.conf, /usr/local/bin/chk_side_router.sh."
  echo "  3. Install keepalived via opkg (if missing) & configure UCI alt_config_file=/etc/keepalived/keepalived.conf."
  echo "  4. Deploy /usr/local/bin/chk_side_router.sh & /etc/keepalived/keepalived.conf, verify chk_side_router.sh, then enable & start keepalived."
  exit 0
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"
TAR_PATH="${TMP_DIR}/backup-bundle.tar.gz"
tar -C "${TMP_DIR}" -czf "${TAR_PATH}" keepalived.conf chk_side_router.sh

{
  cat <<'REMOTE_HEAD'
set -e
REL="$1"
BACKUP_IFACE="$2"
BACKUP_IP="$3"
VIP="$4"
PROBE_DOMAIN="$5"
umask 077
RTMP="$(mktemp -d /tmp/dsr-backup-setup.XXXXXX)"
trap 'rm -rf "$RTMP"' EXIT
base64 -d > "$RTMP/bundle.tar.gz" <<'__BUNDLE_B64__'
REMOTE_HEAD
  base64 < "${TAR_PATH}"
  printf '\n__BUNDLE_B64__\n'
  cat <<'REMOTE_BODY'
tar -C "$RTMP" -xzf "$RTMP/bundle.tar.gz"

# 1. Pre-flight prerequisite checks (fail fast with actionable instructions)
for cmd in opkg uci curl ip; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: required OpenWrt command missing: $cmd" >&2
    exit 1
  fi
done
if ! command -v dig >/dev/null 2>&1 && ! command -v nslookup >/dev/null 2>&1; then
  echo "ERROR: neither 'dig' nor 'nslookup' found on OpenWrt; install bind-dig or busybox nslookup" >&2
  exit 1
fi
if ! ip -4 addr show dev "$BACKUP_IFACE" 2>/dev/null | grep -Fq "inet ${BACKUP_IP}/"; then
  echo "ERROR: interface '${BACKUP_IFACE}' does not hold expected static IP '${BACKUP_IP}'." >&2
  echo "Hint: Manually configure OpenWrt's dedicated static IP (${BACKUP_IP}) and verify L3 interface name before running setup-backup-openwrt.sh." >&2
  exit 1
fi
if [ ! -x /etc/openclash/core/clash_meta ]; then
  echo "ERROR: /etc/openclash/core/clash_meta not found; install & configure OpenClash on OpenWrt first." >&2
  exit 1
fi
API_CODE="$(curl -s -o /dev/null -w '%{http_code}' --max-time 2 http://127.0.0.1:9090/version 2>/dev/null || echo 000)"
case "$API_CODE" in
  200|401) ;;
  *)
    echo "ERROR: OpenClash API on 127.0.0.1:9090 returned HTTP ${API_CODE}; ensure OpenClash is running first." >&2
    exit 1 ;;
esac
if command -v dig >/dev/null 2>&1; then
  DNS_ANS="$(dig +time=2 +tries=1 +short @127.0.0.1 "$PROBE_DOMAIN" A 2>/dev/null | head -n1)"
else
  DNS_ANS="$(nslookup "$PROBE_DOMAIN" 127.0.0.1 2>/dev/null | awk '/^Address/ && !/127\.0\.0\.1/ {print $NF; exit}')"
fi
if [ "$DNS_ANS" != "$VIP" ]; then
  echo "ERROR: local DNS on 127.0.0.1:53 resolved '${PROBE_DOMAIN}' -> '${DNS_ANS:-<empty>}' (expected '${VIP}')." >&2
  echo "Hint: Configure MosDNS/dnsmasq on OpenWrt to answer '${PROBE_DOMAIN}' with '${VIP}' before joining HA." >&2
  exit 1
fi

# 2. Path-preserving backups (NO || true swallowing errors on existing files)
BK="/root/dsr-backups/setup-${REL}"
mkdir -p "$BK" && chmod 700 "$BK"
for p in /etc/config/keepalived /etc/keepalived/keepalived.conf /usr/local/bin/chk_side_router.sh; do
  if [ -f "$p" ]; then
    mkdir -p "$BK$(dirname "$p")"
    cp -a "$p" "$BK$p"
  fi
done

# 3. Install keepalived if missing & deploy configs
if ! command -v keepalived >/dev/null 2>&1; then
  opkg update
  opkg install keepalived
fi

mkdir -p /etc/keepalived /usr/local/bin
cp "$RTMP/keepalived.conf" /etc/keepalived/keepalived.conf
chmod 600 /etc/keepalived/keepalived.conf
cp "$RTMP/chk_side_router.sh" /usr/local/bin/chk_side_router.sh
chmod 755 /usr/local/bin/chk_side_router.sh

uci set keepalived.globals=globals
uci set keepalived.globals.alt_config_file='/etc/keepalived/keepalived.conf'
uci commit keepalived

# 4. Verify health script BEFORE starting keepalived
if ! /usr/local/bin/chk_side_router.sh >/dev/null 2>&1; then
  echo "ERROR: /usr/local/bin/chk_side_router.sh failed on OpenWrt; NOT starting keepalived!" >&2
  exit 1
fi

/etc/init.d/keepalived enable
/etc/init.d/keepalived restart
echo "BACKUP_SETUP_COMPLETE backup=$BK"
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=25 "${BACKUP_SSH}" \
    "sh -s -- '${RELEASE_ID}' '${BACKUP_IFACE}' '${BACKUP_IP}' '${VIP}' '${HEALTH_PROBE_DOMAIN}'"
