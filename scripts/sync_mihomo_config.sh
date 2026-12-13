#!/usr/bin/env bash
# ==============================================================================
# Single-source-of-truth Mihomo config rolling sync script for dual-siderouter.
#
# Safety guarantees:
# - Local PyYAML UniqueKeyLoader structural + duplicate-key + post-build checks
#   (explicit `if ... raise SystemExit(...)`, safe under `python3 -O`).
# - Comment-safe anchored slicing at `proxies:` & scoped `rule-providers:` path rewrite.
# - Strict live VIP probe (`HAS_VIP` / `NO_VIP` + rc==0; aborts on UNKNOWN/split-brain/no-holder).
# - Portable local lockdir (`/tmp/sync-mihomo-config.lock`, cleaned on EXIT).
# - Rolling order: deploys CURRENT BACKUP first -> health check -> re-verify VIP ->
#   deploys CURRENT MASTER second -> final read-only VIP check (`STATE_UNCERTAIN` on anomaly).
# - Remote `umask 077`, `mktemp -d`, SHA-256 verification, strict PyYAML secret preservation
#   on Master, BusyBox `flock` on Backup, same-filesystem atomic staging, and verified
#   auto-rollback (`MASTER_ROLLBACK_OK`/`FAILED`, `BACKUP_ROLLBACK_OK`/`FAILED`).
#
# Usage:
#   ./scripts/sync_mihomo_config.sh                      # --dry-run (default)
#   ./scripts/sync_mihomo_config.sh --dry-run            # local validation + preview
#   ./scripts/sync_mihomo_config.sh --apply              # live BACKUP -> MASTER rolling sync
#   ./scripts/sync_mihomo_config.sh --example --dry-run  # test using .env.example & custom.example.yaml
# ==============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/common.sh
. "${SCRIPT_DIR}/lib/common.sh"

MODE="dry-run"
USE_EXAMPLE_ENV=0
MODE_SET=0
for arg in "$@"; do
  case "$arg" in
    --dry-run)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags" >&2; exit 2; fi
      MODE="dry-run"; MODE_SET=1 ;;
    --apply)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags" >&2; exit 2; fi
      MODE="apply"; MODE_SET=1 ;;
    --example)
      USE_EXAMPLE_ENV=1 ;;
    -h|--help)
      sed -n '2,23p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown argument: $arg (use --dry-run, --apply, or --example)" >&2
      exit 2 ;;
  esac
done

load_dsr_env
require_vars VIP MASTER_SSH MASTER_IFACE BACKUP_SSH BACKUP_IFACE

if [ "$USE_EXAMPLE_ENV" -eq 1 ]; then
  SRC_YAML_PATH="${DSR_REPO_ROOT}/configs/custom.example.yaml"
else
  case "${SRC_YAML:-configs/custom.yaml}" in
    /*) SRC_YAML_PATH="${SRC_YAML}" ;;
    *)  SRC_YAML_PATH="${DSR_REPO_ROOT}/${SRC_YAML:-configs/custom.yaml}" ;;
  esac
fi

if [ ! -f "$SRC_YAML_PATH" ]; then
  echo "ERROR: source file not found: $SRC_YAML_PATH" >&2
  echo "Hint: cp configs/custom.example.yaml configs/custom.yaml" >&2
  exit 1
fi

LOCAL_LOCKDIR="/tmp/sync-mihomo-config.lock"
LOCK_ACQUIRED=0
TMP_DIR="$(mktemp -d)"

cleanup_local() {
  rm -rf "$TMP_DIR"
  if [ "$LOCK_ACQUIRED" -eq 1 ]; then
    rmdir "$LOCAL_LOCKDIR" 2>/dev/null || true
  fi
}
trap cleanup_local EXIT

if [ "$MODE" = "apply" ]; then
  if ! mkdir "$LOCAL_LOCKDIR" 2>/dev/null; then
    echo "ERROR: another --apply run holds local lock ${LOCAL_LOCKDIR}; aborting!" >&2
    exit 1
  fi
  LOCK_ACQUIRED=1
fi

MASTER_CANDIDATE="${TMP_DIR}/master_config.yaml"

# Local strict PyYAML validation + comment-safe anchored slicing + post-build verification
python3 - "$SRC_YAML_PATH" "$MASTER_CANDIDATE" "${EXPECTED_PROXIES:-}" <<'PYEOF'
import re, sys
try:
    import yaml
except ImportError as e:
    raise SystemExit(f"ERROR: PyYAML is required locally: {e}")

src_path, dst_path, expected_csv = sys.argv[1], sys.argv[2], sys.argv[3].strip()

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

with open(src_path, "r", encoding="utf-8") as f:
    raw = f.read()

data = yaml.load(raw, Loader=UniqueKeyLoader)
if not isinstance(data, dict):
    raise SystemExit("ERROR: source YAML root must be a mapping")

required_sections = ("proxies", "proxy-groups", "rule-providers", "rules")
for req in required_sections:
    if req not in data or not data[req]:
        raise SystemExit(f"ERROR: missing or empty required section '{req}' in {src_path}")

proxy_names = [p.get("name") for p in data["proxies"] if isinstance(p, dict) and p.get("name")]
if not proxy_names:
    raise SystemExit("ERROR: no valid named proxies found")

if expected_csv:
    expected_set = {x.strip() for x in expected_csv.split(",") if x.strip()}
    if set(proxy_names) != expected_set or len(proxy_names) != len(expected_set):
        raise SystemExit(f"ERROR: proxy set mismatch: got {proxy_names}, expected {sorted(expected_set)}")

if isinstance(data.get("dns"), dict) and data["dns"].get("enhanced-mode") == "fake-ip":
    raise SystemExit("ERROR: fake-ip mode is forbidden (use redir-host)")

# Line-anchored slice at top-level 'proxies:' (allows trailing comment, ignores '# proxies:')
m = re.search(r"(?m)^proxies:\s*(?:#.*)?$", raw)
if not m:
    raise SystemExit("ERROR: cannot locate line-anchored 'proxies:' header")
body = raw[m.start():]

# Rewrite ONLY path: values under rule-providers (/etc/openclash/rule_provider/ -> /etc/mihomo/rule_provider/)
out_lines = []
in_rp = False
for line in body.splitlines(keepends=True):
    if re.match(r"^rule-providers:\s*(?:#.*)?$", line):
        in_rp = True
    elif in_rp and re.match(r"^[A-Za-z0-9_-]+:", line):
        in_rp = False
    if in_rp and re.match(r"^\s+path:\s*", line):
        line = line.replace("/etc/openclash/rule_provider/", "/etc/mihomo/rule_provider/")
    out_lines.append(line)
body_master = "".join(out_lines)

header = """port: 7890
socks-port: 7891
redir-port: 7892
tproxy-port: 7895
allow-lan: true
bind-address: "*"
mode: rule
log-level: warning
ipv6: false
unified-delay: true
tcp-concurrent: true
external-controller: 0.0.0.0:9090
secret: "__KEEP_SECRET__"
profile:
  store-selected: true
  store-fake-ip: false
sniffer:
  enable: true
  force-dns-mapping: true
  parse-pure-ip: true
  override-destination: false
  sniff:
    HTTP:
      ports: [80, 8080-8880]
      override-destination: true
    TLS:
      ports: [443, 8443]
    QUIC:
      ports: [443, 8443]
  skip-domain:
    - Mijia Cloud
    - dlg.io.mi.com
    - "+.push.apple.com"
    - "+.apple.com"
dns:
  enable: true
  ipv6: false
  listen: 0.0.0.0:7874
  enhanced-mode: redir-host
  respect-rules: false
  default-nameserver:
    - 223.5.5.5:53#disable-ipv6=true
    - 223.6.6.6:53#disable-ipv6=true
  nameserver:
    - 127.0.0.1:53#disable-ipv6=true
  proxy-server-nameserver:
    - 223.5.5.5:53#disable-ipv6=true
    - 223.6.6.6:53#disable-ipv6=true
  direct-nameserver:
    - 223.5.5.5:53#disable-ipv6=true
    - 223.6.6.6:53#disable-ipv6=true
"""

candidate_text = header + body_master
cand_data = yaml.load(candidate_text, Loader=UniqueKeyLoader)
if not isinstance(cand_data, dict):
    raise SystemExit("ERROR: Master candidate YAML root must be a mapping")

# Explicit post-build checks (never stripped by python3 -O)
if not isinstance(cand_data.get("dns"), dict) or cand_data["dns"].get("enhanced-mode") != "redir-host":
    raise SystemExit("ERROR: Master candidate must use dns.enhanced-mode == redir-host")
if "fallback" in cand_data["dns"]:
    raise SystemExit("ERROR: Master candidate must not contain dns.fallback")

# Verify all 4 shared sections survived slicing intact with identical counts
for req in required_sections:
    if req not in cand_data or len(cand_data[req]) != len(data[req]):
        got_len = len(cand_data.get(req, [])) if isinstance(cand_data.get(req), (list, dict)) else "missing"
        raise SystemExit(f"ERROR: section '{req}' mismatch after slicing (source={len(data[req])}, candidate={got_len}; check section order relative to 'proxies:')")

# Verify ZERO rule-providers still point at /etc/openclash/
for rp_name, rp_cfg in cand_data["rule-providers"].items():
    if isinstance(rp_cfg, dict) and "path" in rp_cfg:
        rp_path = str(rp_cfg["path"])
        if "/etc/openclash/" in rp_path:
            raise SystemExit(f"ERROR: rule-provider '{rp_name}' still references /etc/openclash/: {rp_path}")

with open(dst_path, "w", encoding="utf-8") as f:
    f.write(candidate_text)

print(f"VALIDATION_OK: proxies={proxy_names} groups={len(data['proxy-groups'])} providers={len(data['rule-providers'])} rules={len(data['rules'])}")
PYEOF

sha256_file() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    sha256sum "$1" | awk '{print $1}'
  fi
}

SRC_SHA="$(sha256_file "$SRC_YAML_PATH")"
MASTER_SHA="$(sha256_file "$MASTER_CANDIDATE")"
echo "[sync_mihomo_config] mode=${MODE} src_sha256=${SRC_SHA:0:12} master_sha256=${MASTER_SHA:0:12}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Local PyYAML structural + constraint + post-build validation PASSED."
  echo "[dry-run] On --apply, script will:"
  echo "  1. Acquire local lock ${LOCAL_LOCKDIR} and strictly probe live VIP (${VIP}) on MASTER (${MASTER_SSH}) & BACKUP (${BACKUP_SSH})."
  echo "  2. Deploy to CURRENT BACKUP node FIRST (umask 077, mktemp -d, SHA-256, -t test, atomic staging, restart, health check, verified auto-rollback)."
  echo "  3. Re-verify VIP is still uniquely held by CURRENT MASTER."
  echo "  4. Deploy to CURRENT MASTER node SECOND with identical backup/verify/auto-rollback flow."
  echo "  5. Run final read-only VIP check after MASTER deploy (reports STATE_UNCERTAIN on anomaly)."
  exit 0
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"

probe_node_vip() {
  local host="$1"
  local iface="$2"
  local timeout="$3"
  local out=""
  local rc=0
  out="$(ssh -o BatchMode=yes -o ConnectTimeout="$timeout" "$host" "out=\$(ip -4 addr show dev '${iface}') || exit 2; printf '%s\n' \"\$out\" | grep -Fq 'inet ${VIP}/' && echo HAS_VIP || echo NO_VIP")" || rc=$?
  out="$(printf '%s' "$out" | tr -d '\r\n')"
  if [ "$rc" -ne 0 ] || { [ "$out" != "HAS_VIP" ] && [ "$out" != "NO_VIP" ]; }; then
    echo "ERROR: VIP probe UNKNOWN / unreachable on ${host} (${iface}) rc=${rc} out='${out}'" >&2
    return 1
  fi
  printf '%s' "$out"
}

detect_vip_holder() {
  local master_state backup_state
  master_state="$(probe_node_vip "$MASTER_SSH" "$MASTER_IFACE" 15)" || return 1
  backup_state="$(probe_node_vip "$BACKUP_SSH" "$BACKUP_IFACE" 25)" || return 1

  if [ "$master_state" = "HAS_VIP" ] && [ "$backup_state" = "HAS_VIP" ]; then
    echo "ERROR: SPLIT-BRAIN detected (BOTH MASTER and BACKUP hold VIP ${VIP}); aborting!" >&2
    return 1
  elif [ "$master_state" = "NO_VIP" ] && [ "$backup_state" = "NO_VIP" ]; then
    echo "ERROR: NO_HOLDER detected (NEITHER MASTER nor BACKUP holds VIP ${VIP}); aborting!" >&2
    return 1
  elif [ "$master_state" = "HAS_VIP" ]; then
    echo "MASTER"
  else
    echo "BACKUP"
  fi
}

deploy_master() {
  echo "=== Deploying to Ubuntu Master (${MASTER_SSH}, release=${RELEASE_ID}) ==="
  {
    cat <<'REMOTE_MASTER_HEAD'
set -euo pipefail
set +x
REL="$1"
EXP_SHA="$2"
umask 077
RTMP="$(mktemp -d /tmp/mihomo-sync.XXXXXX)"
STAGE_CFG="/etc/mihomo/.config.yaml.new.${REL}"
trap 'rm -rf "$RTMP" "$STAGE_CFG"' EXIT

base64 -d > "$RTMP/candidate.yaml" <<'__PAYLOAD_B64__'
REMOTE_MASTER_HEAD
    base64 < "$MASTER_CANDIDATE"
    printf '\n__PAYLOAD_B64__\n'
    cat <<'REMOTE_MASTER_BODY'
GOT_SHA="$(sha256sum "$RTMP/candidate.yaml" | awk '{print $1}')"
if [ "$GOT_SHA" != "$EXP_SHA" ]; then
  echo "ERROR: Master SHA-256 mismatch (got=$GOT_SHA exp=$EXP_SHA)" >&2
  exit 1
fi

BK="/root/router-backups/sync-${REL}"
mkdir -p "$BK"
chmod 700 "$BK"
cp -a /etc/mihomo/config.yaml "$BK/config.yaml"

# Strict PyYAML secret extraction, injection & re-parse verification (requires python3-yaml)
python3 - /etc/mihomo/config.yaml "$RTMP/candidate.yaml" <<'PYINJ'
import json, sys
try:
    import yaml
except ImportError as e:
    raise SystemExit(f"ERROR: python3-yaml is required on Master for strict secret handling: {e}")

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

with open(cur_path, "r", encoding="utf-8") as f:
    cur_data = yaml.load(f, Loader=UniqueKeyLoader)
if not isinstance(cur_data, dict):
    raise SystemExit(f"ERROR: {cur_path} root is not a YAML mapping")
orig_secret = cur_data.get("secret")
if not isinstance(orig_secret, str) or not orig_secret.strip():
    raise SystemExit(f"ERROR: missing, non-string, or empty 'secret' in {cur_path}")

with open(cand_path, "r", encoding="utf-8") as f:
    txt = f.read()
if 'secret: "__KEEP_SECRET__"' not in txt:
    raise SystemExit("ERROR: placeholder secret not found in candidate")
new_txt = txt.replace('secret: "__KEEP_SECRET__"', f'secret: {json.dumps(orig_secret)}', 1)
with open(cand_path, "w", encoding="utf-8") as f:
    f.write(new_txt)

with open(cand_path, "r", encoding="utf-8") as f:
    cand_data = yaml.load(f, Loader=UniqueKeyLoader)
if not isinstance(cand_data, dict) or cand_data.get("secret") != orig_secret:
    raise SystemExit("ERROR: secret verification mismatch after YAML re-parse")
print("MASTER_SECRET_INJECT_VERIFIED=OK")
PYINJ

chown mihomo:mihomo "$RTMP" "$RTMP/candidate.yaml"
chmod 700 "$RTMP"
chmod 600 "$RTMP/candidate.yaml"
su -s /bin/sh mihomo -c "/usr/local/bin/mihomo -t -d /etc/mihomo -f '$RTMP/candidate.yaml'"

# Stage inside target filesystem before atomic replace
cp -a "$RTMP/candidate.yaml" "$STAGE_CFG"

rollback_master() {
  echo "ROLLING BACK MASTER from $BK/config.yaml ..." >&2
  local rb_ok=0
  if cp -a "$BK/config.yaml" /etc/mihomo/config.yaml && systemctl restart mihomo; then
    for _j in $(seq 1 15); do
      if /usr/local/bin/chk_side_router.sh >/dev/null 2>&1; then
        rb_ok=1
        break
      fi
      sleep 1
    done
  fi
  if [ "$rb_ok" -eq 1 ]; then
    echo "MASTER_ROLLBACK_OK" >&2
  else
    echo "MASTER_ROLLBACK_FAILED" >&2
  fi
  exit 1
}

if ! mv "$STAGE_CFG" /etc/mihomo/config.yaml; then
  rollback_master
fi
if ! systemctl restart mihomo; then
  rollback_master
fi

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
  echo "ERROR: Master failed chk_side_router.sh within 15s!" >&2
  rollback_master
fi
echo "MASTER_DEPLOY_PASS backup=$BK"
REMOTE_MASTER_BODY
  } | ssh -o BatchMode=yes -o ConnectTimeout=15 "$MASTER_SSH" "bash -s -- '${RELEASE_ID}' '${MASTER_SHA}'"
}

deploy_backup() {
  echo "=== Deploying to OpenWrt Backup (${BACKUP_SSH}, release=${RELEASE_ID}) ==="
  {
    cat <<'REMOTE_BACKUP_HEAD'
set -e
set +x
REL="$1"
EXP_SHA="$2"
SEC_PATH="${3:-}"
umask 077
RTMP="$(mktemp -d /tmp/openclash-sync.XXXXXX)"
STAGE_OC="/etc/openclash/config/.custom.yaml.new.${REL}"
STAGE_SEC=""
if [ -n "$SEC_PATH" ]; then
  STAGE_SEC="$(dirname "$SEC_PATH")/.$(basename "$SEC_PATH").new.${REL}"
fi
trap 'rm -rf "$RTMP" "$STAGE_OC" "$STAGE_SEC"' EXIT

base64 -d > "$RTMP/custom.yaml" <<'__PAYLOAD_B64__'
REMOTE_BACKUP_HEAD
    base64 < "$SRC_YAML_PATH"
    printf '\n__PAYLOAD_B64__\n'
    cat <<'REMOTE_BACKUP_BODY'
GOT_SHA="$(sha256sum "$RTMP/custom.yaml" | awk '{print $1}')"
if [ "$GOT_SHA" != "$EXP_SHA" ]; then
  echo "ERROR: Backup SHA-256 mismatch (got=$GOT_SHA exp=$EXP_SHA)" >&2
  exit 1
fi

# Acquire BusyBox-compatible flock so concurrent jobs cannot collide
exec 9>/var/lock/openclash-sync.lock
LOCKED=0
for _i in $(seq 1 30); do
  if flock -x -n 9; then LOCKED=1; break; fi
  sleep 1
done
[ "$LOCKED" -eq 1 ] || { echo "ERROR: failed to acquire /var/lock/openclash-sync.lock" >&2; exit 1; }

EXIST_OC=0; [ -f /etc/openclash/config/custom.yaml ] && EXIST_OC=1
EXIST_SEC=0; [ -n "$SEC_PATH" ] && [ -f "$SEC_PATH" ] && EXIST_SEC=1

BK="/root/dsr-backups/sync-${REL}"
mkdir -p "$BK"
chmod 700 "$BK"
[ "$EXIST_OC" -eq 1 ] && cp -a /etc/openclash/config/custom.yaml "$BK/openclash_custom.yaml"
[ "$EXIST_SEC" -eq 1 ] && cp -a "$SEC_PATH" "$BK/secondary_custom.yaml"

/etc/openclash/core/clash_meta -t -d /etc/openclash -f "$RTMP/custom.yaml"

# Stage target file(s) first & verify SHA-256 before touching any live target
cp "$RTMP/custom.yaml" "$STAGE_OC"
SHA_OC="$(sha256sum "$STAGE_OC" | awk '{print $1}')"
if [ "$SHA_OC" != "$EXP_SHA" ]; then
  echo "ERROR: Backup staged SHA-256 mismatch before commit (0 targets modified)" >&2
  exit 1
fi
if [ -n "$STAGE_SEC" ]; then
  cp "$RTMP/custom.yaml" "$STAGE_SEC"
  SHA_SEC="$(sha256sum "$STAGE_SEC" | awk '{print $1}')"
  if [ "$SHA_SEC" != "$EXP_SHA" ]; then
    echo "ERROR: Backup secondary staged SHA-256 mismatch before commit (0 targets modified)" >&2
    exit 1
  fi
fi

rollback_backup() {
  echo "ROLLING BACK BACKUP from $BK ..." >&2
  rb_ok=1
  if [ "$EXIST_OC" -eq 1 ]; then
    cp -a "$BK/openclash_custom.yaml" /etc/openclash/config/custom.yaml || rb_ok=0
  else
    rm -f /etc/openclash/config/custom.yaml || rb_ok=0
  fi
  if [ -n "$SEC_PATH" ]; then
    if [ "$EXIST_SEC" -eq 1 ]; then
      cp -a "$BK/secondary_custom.yaml" "$SEC_PATH" || rb_ok=0
    else
      rm -f "$SEC_PATH" || rb_ok=0
    fi
  fi
  if [ "$rb_ok" -eq 1 ] && /etc/init.d/openclash restart; then
    rb_h=0
    for _j in $(seq 1 25); do
      if /usr/local/bin/chk_side_router.sh >/dev/null 2>&1; then
        rb_h=1
        break
      fi
      sleep 1
    done
    [ "$rb_h" -eq 1 ] || rb_ok=0
  else
    rb_ok=0
  fi
  if [ "$rb_ok" -eq 1 ]; then
    echo "BACKUP_ROLLBACK_OK" >&2
  else
    echo "BACKUP_ROLLBACK_FAILED" >&2
  fi
  exit 1
}

if ! mv "$STAGE_OC" /etc/openclash/config/custom.yaml; then
  rollback_backup
fi
if [ -n "$STAGE_SEC" ]; then
  if ! mv "$STAGE_SEC" "$SEC_PATH"; then
    rollback_backup
  fi
fi
if ! /etc/init.d/openclash restart; then
  rollback_backup
fi

OK=0
for i in $(seq 1 25); do
  if /usr/local/bin/chk_side_router.sh >/dev/null 2>&1; then
    OK=1
    echo "BACKUP_HEALTH_OK_AFTER=${i}s"
    break
  fi
  sleep 1
done
if [ "$OK" -ne 1 ]; then
  echo "ERROR: Backup failed chk_side_router.sh within 25s!" >&2
  rollback_backup
fi
echo "BACKUP_DEPLOY_PASS backup=$BK"
REMOTE_BACKUP_BODY
  } | ssh -o BatchMode=yes -o ConnectTimeout=25 "$BACKUP_SSH" "sh -s -- '${RELEASE_ID}' '${SRC_SHA}' '${BACKUP_SECONDARY_YAML_PATH:-}'"
}

deploy_node() {
  if [ "$1" = "MASTER" ]; then
    deploy_master
  else
    deploy_backup
  fi
}

ACTIVE_HOLDER="$(detect_vip_holder)"
if [ "$ACTIVE_HOLDER" = "MASTER" ]; then
  STANDBY_NODE="BACKUP"
else
  STANDBY_NODE="MASTER"
fi
echo "[rolling] Live VIP ${VIP} uniquely held by ${ACTIVE_HOLDER}; deploying standby ${STANDBY_NODE} FIRST..."

deploy_node "$STANDBY_NODE"

RECHECK_HOLDER="$(detect_vip_holder)"
if [ "$RECHECK_HOLDER" != "$ACTIVE_HOLDER" ]; then
  echo "ERROR: VIP holder changed during standby deploy (was=${ACTIVE_HOLDER}, now=${RECHECK_HOLDER}); aborting before active holder!" >&2
  exit 1
fi
echo "[rolling] VIP still uniquely held by ${ACTIVE_HOLDER}; proceeding to active holder..."

deploy_node "$ACTIVE_HOLDER"

FINAL_HOLDER="$(detect_vip_holder)" || {
  echo "ERROR: STATE_UNCERTAIN — final post-MASTER VIP probe failed!" >&2
  exit 1
}
if [ "$FINAL_HOLDER" != "$ACTIVE_HOLDER" ]; then
  echo "ERROR: STATE_UNCERTAIN — VIP holder changed after active deploy (was=${ACTIVE_HOLDER}, now=${FINAL_HOLDER})!" >&2
  exit 1
fi
echo "=== ROLLING SYNC COMPLETE (release=${RELEASE_ID}, order=${STANDBY_NODE}->${ACTIVE_HOLDER}, final_holder=${FINAL_HOLDER}) ==="
