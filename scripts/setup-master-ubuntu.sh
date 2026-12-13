#!/usr/bin/env bash
# ==============================================================================
# Ubuntu / Debian Master Side-Router Bootstrapper (Mihomo + MosDNS + nftables + Keepalived)
#
# Usage:
#   ./scripts/setup-master-ubuntu.sh             # --dry-run (default: render & preview)
#   ./scripts/setup-master-ubuntu.sh --dry-run   # same as above
#   ./scripts/setup-master-ubuntu.sh --apply     # deploy to MASTER_SSH with automatic backups
#   ./scripts/setup-master-ubuntu.sh --example --dry-run  # test against .env.example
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
require_vars LAN_SUBNET MAIN_ROUTER_IP VIP VRRP_VRID VRRP_AUTH_PASS \
  MASTER_IP MASTER_IFACE MASTER_SSH MASTER_PRIORITY MASTER_PREEMPT_DELAY \
  BACKUP_IP MIHOMO_VERSION MOSDNS_VERSION HEALTH_PROBE_DOMAIN \
  PROXY_DIRECT_IPS TAILSCALE_STATIC_IPS

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

render_template "${DSR_REPO_ROOT}/configs/mosdns.yaml.tmpl" "${TMP_DIR}/mosdns.yaml"
render_template "${DSR_REPO_ROOT}/configs/nftables.conf.tmpl" "${TMP_DIR}/nftables-mihomo.conf"
render_template "${DSR_REPO_ROOT}/configs/keepalived/master.conf.tmpl" "${TMP_DIR}/keepalived.conf"
render_template "${DSR_REPO_ROOT}/scripts/chk_side_router.sh.tmpl" "${TMP_DIR}/chk_side_router.sh"
render_template "${DSR_REPO_ROOT}/scripts/ha-status.sh.tmpl" "${TMP_DIR}/ha-status.sh"
cp "${DSR_REPO_ROOT}/configs/sysctl-side-router.conf" "${TMP_DIR}/99-side-router.conf"

echo "[setup-master-ubuntu] mode=${MODE} target=${MASTER_SSH} vip=${VIP} master=${MASTER_IP}/${MASTER_IFACE}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Rendered all 6 Master artifacts cleanly:"
  ls -lh "${TMP_DIR}"
  echo "[dry-run] On --apply, this script will:"
  echo "  1. Back up existing /etc/{mihomo,mosdns,keepalived,nftables*,sysctl.d/99-side-router.conf} to /root/router-backups/setup-<ts>."
  echo "  2. Install packages (nftables keepalived curl dnsutils python3-yaml iproute2) & apply sysctl (BBR, ip_forward, rp_filter=0)."
  echo "  3. Install Mihomo ${MIHOMO_VERSION} & MosDNS ${MOSDNS_VERSION} (if missing) + systemd units + mihomo-tproxy-route.service."
  echo "  4. Deploy MosDNS, nftables (with China IP list fetch), chk_side_router.sh, ha-status.sh, Keepalived unicast config."
  echo "  5. Configure logrotate & journald 200M cap, then verify services."
  exit 0
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"
TAR_PATH="${TMP_DIR}/master-bundle.tar.gz"
tar -C "${TMP_DIR}" -czf "${TAR_PATH}" \
  mosdns.yaml nftables-mihomo.conf keepalived.conf chk_side_router.sh ha-status.sh 99-side-router.conf

{
  cat <<'REMOTE_HEAD'
set -euo pipefail
REL="$1"
MIHOMO_VER="$2"
MOSDNS_VER="$3"
umask 077
RTMP="$(mktemp -d /tmp/dsr-master-setup.XXXXXX)"
trap 'rm -rf "$RTMP"' EXIT
base64 -d > "$RTMP/bundle.tar.gz" <<'__BUNDLE_B64__'
REMOTE_HEAD
  base64 < "${TAR_PATH}"
  printf '\n__BUNDLE_B64__\n'
  cat <<'REMOTE_BODY'
tar -C "$RTMP" -xzf "$RTMP/bundle.tar.gz"

# 1. Backup existing configs
BK="/root/router-backups/setup-${REL}"
mkdir -p "$BK" && chmod 700 "$BK"
for p in /etc/mihomo/config.yaml /etc/mosdns/config.yaml /etc/keepalived/keepalived.conf \
         /etc/nftables.d/mihomo.conf /etc/sysctl.d/99-side-router.conf; do
  [ -f "$p" ] && cp -a "$p" "$BK/$(basename "$p").bak" || true
done

# 2. Packages & user
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq nftables keepalived curl dnsutils python3-yaml iproute2 logrotate unzip gzip
id -u mihomo >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin mihomo

# 3. Sysctl
install -m 0644 "$RTMP/99-side-router.conf" /etc/sysctl.d/99-side-router.conf
sysctl --system >/dev/null

# 4. Install Mihomo & MosDNS binaries if not already installed
ARCH="$(dpkg --print-architecture)"
if [ ! -x /usr/local/bin/mihomo ]; then
  curl -fsSL "https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VER}/mihomo-linux-${ARCH}-${MIHOMO_VER}.gz" \
    | gzip -d > /usr/local/bin/mihomo
  chmod 0755 /usr/local/bin/mihomo
fi
if [ ! -x /usr/local/bin/mosdns ]; then
  curl -fsSL -o "$RTMP/mosdns.zip" "https://github.com/IrineSistiana/mosdns/releases/download/${MOSDNS_VER}/mosdns-linux-${ARCH}.zip"
  unzip -qo "$RTMP/mosdns.zip" mosdns -d /usr/local/bin/
  chmod 0755 /usr/local/bin/mosdns
fi

# 5. Directories, rules, & China IPv4 nft set
mkdir -p /etc/mihomo/rule_provider /etc/mosdns/rules /etc/nftables.d /etc/keepalived /etc/systemd/journald.conf.d
chown -R mihomo:mihomo /etc/mihomo
if [ ! -s /etc/nftables.d/china_v4.elements ]; then
  curl -fsSL "https://raw.githubusercontent.com/Loyalsoldier/geoip/release/text/cn.txt" \
    | awk 'NF {printf "%s,\n", $1}' > /etc/nftables.d/china_v4.elements
fi
if [ ! -s /etc/mosdns/rules/geoip_cn.txt ]; then
  curl -fsSL "https://raw.githubusercontent.com/Loyalsoldier/geoip/release/text/cn.txt" > /etc/mosdns/rules/geoip_cn.txt
fi
if [ ! -s /etc/mosdns/rules/geosite_cn.txt ]; then
  curl -fsSL "https://raw.githubusercontent.com/Loyalsoldier/v2ray-rules-dat/release/direct-list.txt" > /etc/mosdns/rules/geosite_cn.txt
fi

# 6. Systemd services (mihomo, mosdns, mihomo-tproxy-route)
cat >/etc/systemd/system/mihomo.service <<'EOF'
[Unit]
Description=Mihomo Transparent Proxy
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=mihomo
Group=mihomo
AmbientCapabilities=CAP_NET_BIND_SERVICE CAP_NET_ADMIN CAP_NET_RAW
CapabilityBoundingSet=CAP_NET_BIND_SERVICE CAP_NET_ADMIN CAP_NET_RAW
ExecStart=/usr/local/bin/mihomo -d /etc/mihomo -f /etc/mihomo/config.yaml
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/mosdns.service <<'EOF'
[Unit]
Description=MosDNS v5 Local DNS Forwarder
After=network-online.target nftables.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/mosdns start -c /etc/mosdns/config.yaml
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/mihomo-tproxy-route.service <<'EOF'
[Unit]
Description=Policy routing for Mihomo UDP TPROXY (fwmark 0x1 -> table 100)
After=network-online.target
Before=nftables.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'ip rule show | grep -q "fwmark 0x1 lookup 100" || ip rule add fwmark 0x1 table 100; ip route replace local 0.0.0.0/0 dev lo table 100'
ExecStop=/bin/sh -c 'ip rule del fwmark 0x1 table 100 2>/dev/null || true; ip route flush table 100 2>/dev/null || true'

[Install]
WantedBy=multi-user.target
EOF

# 7. Deploy rendered configs & scripts
install -m 0644 "$RTMP/mosdns.yaml" /etc/mosdns/config.yaml
install -m 0644 "$RTMP/nftables-mihomo.conf" /etc/nftables.d/mihomo.conf
install -m 0600 "$RTMP/keepalived.conf" /etc/keepalived/keepalived.conf
install -m 0755 "$RTMP/chk_side_router.sh" /usr/local/bin/chk_side_router.sh
install -m 0755 "$RTMP/ha-status.sh" /usr/local/bin/ha-status.sh

# 8. Logrotate & journald 200M cap
cat >/etc/logrotate.d/side-router <<'EOF'
/var/log/mosdns.log {
    daily
    rotate 7
    compress
    missingok
    notifempty
    copytruncate
    su root syslog
}
EOF
cat >/etc/systemd/journald.conf.d/99-size.conf <<'EOF'
[Journal]
SystemMaxUse=200M
EOF

systemctl daemon-reload
systemctl restart systemd-journald
systemctl enable --now mihomo-tproxy-route.service
nft -f /etc/nftables.d/mihomo.conf
systemctl enable --now mosdns
if [ -f /etc/mihomo/config.yaml ]; then
  systemctl enable --now mihomo
else
  echo "NOTE: /etc/mihomo/config.yaml not yet deployed; run ./scripts/sync_mihomo_config.sh --apply next."
fi
systemctl enable --now keepalived
echo "MASTER_SETUP_COMPLETE backup=$BK"
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" \
    "bash -s -- '${RELEASE_ID}' '${MIHOMO_VERSION}' '${MOSDNS_VERSION}'"
