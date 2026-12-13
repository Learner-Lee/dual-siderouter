#!/usr/bin/env bash
# ==============================================================================
# Ubuntu / Debian Master Side-Router Bootstrapper
# (Mihomo + MosDNS v5 + scoped nftables + Keepalived Unicast)
#
# Usage:
#   ./scripts/setup-master-ubuntu.sh                      # --dry-run (default)
#   ./scripts/setup-master-ubuntu.sh --dry-run            # render & validate locally
#   ./scripts/setup-master-ubuntu.sh --apply              # deploy to MASTER_SSH with backups
#   ./scripts/setup-master-ubuntu.sh --example --dry-run  # offline preview with .env.example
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
      sed -n '2,10p' "$0"; exit 0 ;;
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
  MASTER_IP MASTER_IFACE MASTER_SSH MASTER_PRIORITY MASTER_PREEMPT_DELAY \
  BACKUP_IP BACKUP_IFACE BACKUP_PRIORITY MIHOMO_VERSION MOSDNS_VERSION HEALTH_PROBE_DOMAIN
validate_dsr_env

if [ "$USE_EXAMPLE_ENV" -eq 1 ]; then
  SRC_YAML_PATH="${DSR_REPO_ROOT}/configs/custom.example.yaml"
else
  case "${SRC_YAML:-configs/custom.yaml}" in
    /*) SRC_YAML_PATH="${SRC_YAML}" ;;
    *)  SRC_YAML_PATH="${DSR_REPO_ROOT}/${SRC_YAML:-configs/custom.yaml}" ;;
  esac
fi

if [ ! -f "$SRC_YAML_PATH" ]; then
  echo "ERROR: source Mihomo YAML not found: ${SRC_YAML_PATH}" >&2
  echo "Hint: cp configs/custom.example.yaml configs/custom.yaml" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# Freeze source YAML once so validation and upload see identical bytes
FROZEN_SRC="${TMP_DIR}/src_frozen.yaml"
cp "$SRC_YAML_PATH" "$FROZEN_SRC"

if [ "$MODE" = "apply" ]; then
  reject_placeholders_for_apply "$FROZEN_SRC"
fi

# Build & strictly validate Master Mihomo candidate (reuses shared PyYAML UniqueKeyLoader logic)
build_master_mihomo_candidate "$FROZEN_SRC" "${TMP_DIR}/mihomo_candidate.yaml"

render_template "${DSR_REPO_ROOT}/configs/mosdns.yaml.tmpl" "${TMP_DIR}/mosdns.yaml"
render_template "${DSR_REPO_ROOT}/configs/nftables.conf.tmpl" "${TMP_DIR}/nftables-mihomo.conf"
render_template "${DSR_REPO_ROOT}/configs/keepalived/master.conf.tmpl" "${TMP_DIR}/keepalived.conf"
DSR_NODE_ROLE="master" render_template "${DSR_REPO_ROOT}/scripts/chk_side_router.sh.tmpl" "${TMP_DIR}/chk_side_router.sh"
render_template "${DSR_REPO_ROOT}/scripts/chk_keepalived_master.sh.tmpl" "${TMP_DIR}/chk_keepalived_master.sh"
render_template "${DSR_REPO_ROOT}/scripts/ha-status.sh.tmpl" "${TMP_DIR}/ha-status.sh"
cp "${DSR_REPO_ROOT}/configs/sysctl-side-router.conf" "${TMP_DIR}/99-side-router.conf"

echo "[setup-master-ubuntu] mode=${MODE} target=${MASTER_SSH} vip=${VIP}/${VIP_PREFIX} master=${MASTER_IP}/${MASTER_IFACE} api=${MIHOMO_API_LISTEN}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Rendered & validated all 7 Master artifacts cleanly:"
  ls -lh "${TMP_DIR}"
  echo "[dry-run] On --apply, this script will:"
  echo "  1. Pre-flight check port :53 conflict (e.g. systemd-resolved) BEFORE mutating host."
  echo "  2. Download Mihomo ${MIHOMO_VERSION}, MosDNS ${MOSDNS_VERSION}, and IPv4-filtered CN CIDR rules to temp dir BEFORE mutating."
  echo "  3. Path-preserving backup of existing configs & systemd units to /root/router-backups/setup-<ts>."
  echo "  4. Initialize /etc/mihomo/config.yaml (random secret on fresh install, strictly preserve existing secret on re-run) & validate via mihomo -t."
  echo "  5. Validate nft -c -f before committing /etc/nftables.d/mihomo.conf & china_v4.elements; enable mihomo-nftables.service & mihomo-tproxy-route.service."
  echo "  6. Start mosdns & mihomo, verify chk_side_router.sh PASSES, and ONLY THEN enable & start keepalived."
  exit 0
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"
TAR_PATH="${TMP_DIR}/master-bundle.tar.gz"
tar -C "${TMP_DIR}" -czf "${TAR_PATH}" \
  mihomo_candidate.yaml mosdns.yaml nftables-mihomo.conf keepalived.conf \
  chk_side_router.sh chk_keepalived_master.sh ha-status.sh 99-side-router.conf

{
  cat <<'REMOTE_HEAD'
set -euo pipefail
REL="$1"
MIHOMO_VER="$2"
MOSDNS_VER="$3"
AMD64_VARIANT="$4"
DL_PROXY="$5"
umask 077
RTMP="$(mktemp -d /tmp/dsr-master-setup.XXXXXX)"
trap 'rm -rf "$RTMP"' EXIT
base64 -d > "$RTMP/bundle.tar.gz" <<'__BUNDLE_B64__'
REMOTE_HEAD
  base64 < "${TAR_PATH}"
  printf '\n__BUNDLE_B64__\n'
  cat <<'REMOTE_BODY'
tar -C "$RTMP" -xzf "$RTMP/bundle.tar.gz"

# 1. Pre-flight check: ensure port :53 is not occupied by systemd-resolved or another non-mosdns daemon
if command -v ss >/dev/null 2>&1; then
  P53_CONFLICT="$(ss -H -tulnp 'sport = :53' 2>/dev/null | grep -v 'mosdns' || true)"
  if [ -n "$P53_CONFLICT" ]; then
    echo "ERROR: Port :53 is already in use by another process:" >&2
    printf '%s\n' "$P53_CONFLICT" >&2
    echo "Hint: If systemd-resolved is active, disable its stub listener first:" >&2
    echo "  mkdir -p /etc/systemd/resolved.conf.d && printf '[Resolve]\nDNSStubListener=no\n' >/etc/systemd/resolved.conf.d/99-no-stub.conf && systemctl restart systemd-resolved" >&2
    exit 1
  fi
fi

# 2. Install base packages
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq nftables keepalived curl dnsutils python3-yaml iproute2 logrotate unzip gzip

# 3. Download ALL remote artifacts to $RTMP BEFORE mutating system configs
CURL_OPTS=(--fail --silent --show-error --location --connect-timeout 15 --max-time 120)
if [ -n "$DL_PROXY" ]; then
  CURL_OPTS+=(--proxy "$DL_PROXY")
fi

ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
  amd64)
    if [ -n "$AMD64_VARIANT" ]; then
      MIHOMO_ASSET="mihomo-linux-amd64-${AMD64_VARIANT}-${MIHOMO_VER}.gz"
    else
      MIHOMO_ASSET="mihomo-linux-amd64-${MIHOMO_VER}.gz"
    fi
    MOSDNS_ASSET="mosdns-linux-amd64.zip"
    ;;
  arm64)
    MIHOMO_ASSET="mihomo-linux-arm64-${MIHOMO_VER}.gz"
    MOSDNS_ASSET="mosdns-linux-arm64.zip"
    ;;
  *)
    echo "ERROR: unsupported architecture: $ARCH (supported: amd64, arm64)" >&2
    exit 1
    ;;
esac

if [ ! -x /usr/local/bin/mihomo ]; then
  curl "${CURL_OPTS[@]}" -o "$RTMP/mihomo.gz" \
    "https://github.com/MetaCubeX/mihomo/releases/download/${MIHOMO_VER}/${MIHOMO_ASSET}"
  gzip -dc "$RTMP/mihomo.gz" > "$RTMP/mihomo.bin"
  chmod 0755 "$RTMP/mihomo.bin"
fi

if [ ! -x /usr/local/bin/mosdns ]; then
  curl "${CURL_OPTS[@]}" -o "$RTMP/mosdns.zip" \
    "https://github.com/IrineSistiana/mosdns/releases/download/${MOSDNS_VER}/${MOSDNS_ASSET}"
  unzip -qo "$RTMP/mosdns.zip" mosdns -d "$RTMP/"
  chmod 0755 "$RTMP/mosdns"
fi

# Rebuild china_v4.elements if missing OR if existing file does not start with valid `elements = {`
NEED_CN_NFT=0
if [ ! -s /etc/nftables.d/china_v4.elements ] || ! head -n 1 /etc/nftables.d/china_v4.elements | grep -q '^elements = {'; then
  NEED_CN_NFT=1
fi
if [ "$NEED_CN_NFT" -eq 1 ] || [ ! -s /etc/mosdns/rules/geoip_cn.txt ]; then
  curl "${CURL_OPTS[@]}" -o "$RTMP/cn_raw.txt" \
    "https://raw.githubusercontent.com/Loyalsoldier/geoip/release/text/cn.txt"
  python3 - "$RTMP/cn_raw.txt" "$RTMP/china_v4.elements" "$RTMP/geoip_cn.txt" <<'PYCN'
import ipaddress, sys
raw_p, nft_p, geo_p = sys.argv[1], sys.argv[2], sys.argv[3]
v4_cidrs = []
with open(raw_p, "r", encoding="utf-8") as f:
    for line in f:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        try:
            net = ipaddress.IPv4Network(s, strict=False)
            v4_cidrs.append(str(net))
        except ValueError:
            # Skip IPv6 or malformed entries
            continue
if not v4_cidrs:
    raise SystemExit("ERROR: filtered IPv4 China CIDR list is empty")
with open(geo_p, "w", encoding="utf-8") as f:
    f.write("\n".join(v4_cidrs) + "\n")
with open(nft_p, "w", encoding="utf-8") as f:
    f.write("elements = {\n")
    for idx, cidr in enumerate(v4_cidrs):
        sep = "," if idx < len(v4_cidrs) - 1 else ""
        f.write(f"    {cidr}{sep}\n")
    f.write("}\n")
print(f"CN_IPV4_CIDRS_READY count={len(v4_cidrs)}")
PYCN
fi

if [ ! -s /etc/mosdns/rules/geosite_cn.txt ]; then
  curl "${CURL_OPTS[@]}" -o "$RTMP/geosite_cn.txt" \
    "https://raw.githubusercontent.com/Loyalsoldier/v2ray-rules-dat/release/direct-list.txt"
fi

# 4. Path-preserving backup of ALL existing configs & systemd units (NO || true swallowing errors)
BK="/root/router-backups/setup-${REL}"
mkdir -p "$BK" && chmod 700 "$BK"
for p in \
  /etc/mihomo/config.yaml \
  /etc/mosdns/config.yaml \
  /etc/keepalived/keepalived.conf \
  /etc/nftables.d/mihomo.conf \
  /etc/nftables.d/china_v4.elements \
  /etc/sysctl.d/99-side-router.conf \
  /etc/logrotate.d/side-router \
  /etc/systemd/journald.conf.d/99-size.conf \
  /etc/systemd/system/mihomo.service \
  /etc/systemd/system/mosdns.service \
  /etc/systemd/system/mihomo-tproxy-route.service \
  /etc/systemd/system/mihomo-nftables.service; do
  if [ -f "$p" ]; then
    mkdir -p "$BK$(dirname "$p")"
    cp -a "$p" "$BK$p"
  fi
done

# 5. Install binaries, user, directories, and rules atomically
id -u mihomo >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin mihomo
[ -f "$RTMP/mihomo.bin" ] && install -m 0755 "$RTMP/mihomo.bin" /usr/local/bin/mihomo
[ -f "$RTMP/mosdns" ] && install -m 0755 "$RTMP/mosdns" /usr/local/bin/mosdns

mkdir -p /etc/mihomo/rule_provider /etc/mosdns/rules /etc/nftables.d /etc/keepalived /etc/systemd/journald.conf.d
chown -R mihomo:mihomo /etc/mihomo
[ -f "$RTMP/geoip_cn.txt" ] && install -m 0644 "$RTMP/geoip_cn.txt" /etc/mosdns/rules/geoip_cn.txt
[ -f "$RTMP/geosite_cn.txt" ] && install -m 0644 "$RTMP/geosite_cn.txt" /etc/mosdns/rules/geosite_cn.txt

# 6. Validate nftables config BEFORE moving into /etc/nftables.d/
if [ -f "$RTMP/china_v4.elements" ]; then
  STAGE_CN="$RTMP/china_v4.elements"
else
  cp -a /etc/nftables.d/china_v4.elements "$RTMP/china_v4.elements"
  STAGE_CN="$RTMP/china_v4.elements"
fi
sed "s|/etc/nftables.d/china_v4.elements|${STAGE_CN}|g" "$RTMP/nftables-mihomo.conf" > "$RTMP/nftables-check.conf"
nft -c -f "$RTMP/nftables-check.conf"
install -m 0644 "$STAGE_CN" /etc/nftables.d/china_v4.elements
install -m 0644 "$RTMP/nftables-mihomo.conf" /etc/nftables.d/mihomo.conf

# 7. Initialize /etc/mihomo/config.yaml (random secret on fresh install; preserve existing secret on re-run)
python3 - /etc/mihomo/config.yaml "$RTMP/mihomo_candidate.yaml" <<'PYSECRET'
import json, os, secrets, sys, yaml

cur_path, cand_path = sys.argv[1], sys.argv[2]

class UniqueKeyLoader(yaml.SafeLoader):
    pass

def construct_mapping(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"Duplicate YAML key detected: {key!r}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping

UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_mapping)

if os.path.isfile(cur_path):
    with open(cur_path, "r", encoding="utf-8") as f:
        cur_data = yaml.load(f, Loader=UniqueKeyLoader)
    if not isinstance(cur_data, dict):
        raise SystemExit(f"ERROR: existing {cur_path} is not a YAML mapping")
    secret_val = cur_data.get("secret")
    if not isinstance(secret_val, str) or not secret_val.strip():
        raise SystemExit(f"ERROR: existing {cur_path} has missing/invalid 'secret'")
    mode = "PRESERVED"
else:
    secret_val = secrets.token_hex(16)
    mode = "GENERATED"

with open(cand_path, "r", encoding="utf-8") as f:
    txt = f.read()
if 'secret: "__KEEP_SECRET__"' not in txt:
    raise SystemExit("ERROR: placeholder secret missing in mihomo_candidate.yaml")
new_txt = txt.replace('secret: "__KEEP_SECRET__"', f'secret: {json.dumps(secret_val)}', 1)
with open(cand_path, "w", encoding="utf-8") as f:
    f.write(new_txt)

with open(cand_path, "r", encoding="utf-8") as f:
    cand_data = yaml.load(f, Loader=UniqueKeyLoader)
if not isinstance(cand_data, dict) or cand_data.get("secret") != secret_val:
    raise SystemExit("ERROR: secret verification mismatch after YAML re-parse")
print(f"MASTER_MIHOMO_SECRET={mode}")
PYSECRET

chown mihomo:mihomo "$RTMP" "$RTMP/mihomo_candidate.yaml"
chmod 700 "$RTMP"
chmod 600 "$RTMP/mihomo_candidate.yaml"
su -s /bin/sh mihomo -c "/usr/local/bin/mihomo -t -d /etc/mihomo -f '$RTMP/mihomo_candidate.yaml'"
install -o mihomo -g mihomo -m 0600 "$RTMP/mihomo_candidate.yaml" /etc/mihomo/config.yaml

# 8. Sysctl
install -m 0644 "$RTMP/99-side-router.conf" /etc/sysctl.d/99-side-router.conf
sysctl --system >/dev/null

# 9. Systemd services (cycle-free ordering + boot-persistent mihomo-nftables.service)
cat >/etc/systemd/system/mihomo-tproxy-route.service <<'EOF'
[Unit]
Description=Policy routing for Mihomo UDP TPROXY (fwmark 0x1 -> table 100)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c 'ip rule show | grep -q "fwmark 0x1 lookup 100" || ip rule add fwmark 0x1 table 100; ip route replace local 0.0.0.0/0 dev lo table 100'
ExecStop=/bin/sh -c 'ip rule del fwmark 0x1 table 100 2>/dev/null || true; ip route del local 0.0.0.0/0 dev lo table 100 2>/dev/null || true'

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/mihomo-nftables.service <<'EOF'
[Unit]
Description=Scoped nftables rules for Mihomo side-router (mihomo_nat & mihomo)
After=network-online.target mihomo-tproxy-route.service
Wants=network-online.target
Before=mosdns.service mihomo.service keepalived.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/nftables.d/mihomo.conf
ExecReload=/usr/sbin/nft -f /etc/nftables.d/mihomo.conf

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/mihomo.service <<'EOF'
[Unit]
Description=Mihomo Transparent Proxy
After=network-online.target mihomo-nftables.service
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
After=network-online.target mihomo-nftables.service
Wants=network-online.target

[Service]
Type=simple
ExecStart=/usr/local/bin/mosdns start -c /etc/mosdns/config.yaml
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

# 10. Deploy remaining rendered configs & scripts + shared lockfile (never unlink/recreate existing lock inode)
install -m 0644 "$RTMP/mosdns.yaml" /etc/mosdns/config.yaml
install -m 0600 "$RTMP/keepalived.conf" /etc/keepalived/keepalived.conf
install -m 0755 "$RTMP/chk_side_router.sh" /usr/local/bin/chk_side_router.sh
install -m 0755 "$RTMP/chk_keepalived_master.sh" /usr/local/bin/chk_keepalived_master.sh
install -m 0755 "$RTMP/ha-status.sh" /usr/local/bin/ha-status.sh

LOCK_GRP="root"
if getent group dsr-web >/dev/null 2>&1; then
  LOCK_GRP="dsr-web"
fi
install -d -o root -g root -m 0755 /var/lib/dual-siderouter
install -d -o root -g root -m 0755 /var/lib/dual-siderouter/sentinel
if [ -f /var/lib/dual-siderouter/maintenance ] && [ ! -e /var/lib/dual-siderouter/sentinel/maintenance ]; then
  mv /var/lib/dual-siderouter/maintenance /var/lib/dual-siderouter/sentinel/maintenance
fi
install -d -o root -g "$LOCK_GRP" -m 0750 /var/lib/dual-siderouter/locks
if [ ! -e /var/lib/dual-siderouter/locks/cluster-op.lock ]; then
  : > /var/lib/dual-siderouter/locks/cluster-op.lock
fi
chown "root:${LOCK_GRP}" /var/lib/dual-siderouter/locks/cluster-op.lock
chmod 0660 /var/lib/dual-siderouter/locks/cluster-op.lock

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
systemctl enable --now mihomo-nftables.service
systemctl restart mihomo-nftables.service
systemctl enable --now mosdns
systemctl restart mosdns
systemctl enable --now mihomo
systemctl restart mihomo

# Verify full data-plane & DNS health BEFORE enabling/starting Keepalived
OK=0
for i in $(seq 1 15); do
  if /usr/local/bin/chk_side_router.sh >/dev/null 2>&1; then
    OK=1
    echo "MASTER_HEALTH_OK_AFTER=${i}s"
    break
  fi
  sleep 1
done
if [ "$OK" -ne 1 ]; then
  echo "ERROR: Master failed /usr/local/bin/chk_side_router.sh within 15s; NOT starting keepalived!" >&2
  exit 1
fi

systemctl enable --now keepalived
systemctl restart keepalived
echo "MASTER_SETUP_COMPLETE backup=$BK"
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" \
    "bash -s -- '${RELEASE_ID}' '${MIHOMO_VERSION}' '${MOSDNS_VERSION}' '${MIHOMO_AMD64_VARIANT}' '${DOWNLOAD_PROXY}'"
