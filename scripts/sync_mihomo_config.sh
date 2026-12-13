#!/usr/bin/env bash
# ==============================================================================
# Single-source-of-truth Mihomo config rolling sync script for dual-siderouter.
#
# Safety guarantees:
# - Freezes SRC_YAML into a temp snapshot once (validation, SHA-256 & uploads use identical bytes).
# - Shared PyYAML UniqueKeyLoader structural + duplicate-key + post-build checks
#   (explicit `if ... raise SystemExit(...)`, safe under `python3 -O`).
# - Comment-safe anchored slicing at `proxies:` & scoped `rule-providers:` path rewrite.
# - Rejects `--example --apply`, conflicting `--dry-run --apply`, and placeholder secrets.
# - Strict live VIP probe (`HAS_VIP` / `NO_VIP` + rc==0; distinguishes grep rc=1 vs rc>1).
# - Portable local lockdir (`/tmp/sync-mihomo-config.lock`, cleaned on EXIT).
# - Rolling order: deploys CURRENT STANDBY first -> health check -> re-verify VIP ->
#   deploys CURRENT ACTIVE HOLDER second -> final read-only VIP check (`STATE_UNCERTAIN`).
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
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags (--dry-run / --apply)" >&2; exit 2; fi
      MODE="dry-run"; MODE_SET=1 ;;
    --apply)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags (--dry-run / --apply)" >&2; exit 2; fi
      MODE="apply"; MODE_SET=1 ;;
    --example)
      USE_EXAMPLE_ENV=1 ;;
    -h|--help)
      sed -n '2,25p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown argument: $arg (use --dry-run, --apply, or --example)" >&2
      exit 2 ;;
  esac
done

if [ "$USE_EXAMPLE_ENV" -eq 1 ] && [ "$MODE" = "apply" ]; then
  echo "ERROR: --example cannot be combined with --apply" >&2
  exit 2
fi

load_dsr_env
require_vars LAN_SUBNET MAIN_ROUTER_IP VIP VRRP_VRID VRRP_AUTH_PASS \
  MASTER_IP MASTER_SSH MASTER_IFACE MASTER_PRIORITY MASTER_PREEMPT_DELAY \
  BACKUP_IP BACKUP_SSH BACKUP_IFACE BACKUP_PRIORITY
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
  echo "ERROR: source file not found: $SRC_YAML_PATH" >&2
  echo "Hint: cp configs/custom.example.yaml configs/custom.yaml" >&2
  exit 1
fi

LOCAL_LOCKDIR="/tmp/sync-mihomo-config.lock"
LOCK_ACQUIRED=0
REMOTE_LOCK_PID=""
REMOTE_LOCK_IN_FD=""
REMOTE_LOCK_OUT_FD=""
TMP_DIR="$(mktemp -d)"

cleanup_local() {
  if [ -n "$REMOTE_LOCK_IN_FD" ]; then
    eval "exec ${REMOTE_LOCK_IN_FD}>&-" 2>/dev/null || true
  fi
  if [ -n "$REMOTE_LOCK_OUT_FD" ]; then
    eval "exec ${REMOTE_LOCK_OUT_FD}<&-" 2>/dev/null || true
  fi
  if [ -n "$REMOTE_LOCK_PID" ]; then
    kill "$REMOTE_LOCK_PID" 2>/dev/null || true
    wait "$REMOTE_LOCK_PID" 2>/dev/null || true
  fi
  rm -rf "$TMP_DIR"
  if [ "$LOCK_ACQUIRED" -eq 1 ]; then
    rmdir "$LOCAL_LOCKDIR" 2>/dev/null || true
  fi
}
trap cleanup_local EXIT

# Freeze SRC_YAML once at start so validation, SHA-256, and both node uploads use identical bytes
FROZEN_SRC="${TMP_DIR}/src_frozen.yaml"
cp "$SRC_YAML_PATH" "$FROZEN_SRC"

if [ "$MODE" = "apply" ]; then
  reject_placeholders_for_apply "$FROZEN_SRC"
  if ! mkdir "$LOCAL_LOCKDIR" 2>/dev/null; then
    echo "ERROR: another --apply run holds local lock ${LOCAL_LOCKDIR}; aborting!" >&2
    exit 1
  fi
  LOCK_ACQUIRED=1
fi

MASTER_CANDIDATE="${TMP_DIR}/master_config.yaml"
build_master_mihomo_candidate "$FROZEN_SRC" "$MASTER_CANDIDATE"

SRC_SHA="$(sha256_file "$FROZEN_SRC")"
MASTER_SHA="$(sha256_file "$MASTER_CANDIDATE")"
echo "[sync_mihomo_config] mode=${MODE} src_sha256=${SRC_SHA:0:12} master_sha256=${MASTER_SHA:0:12}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Local PyYAML structural + constraint + post-build validation PASSED."
  echo "[dry-run] On --apply, script will:"
  echo "  1. Acquire local lock ${LOCAL_LOCKDIR} and strictly probe live VIP (${VIP}) on MASTER (${MASTER_SSH}) & BACKUP (${BACKUP_SSH})."
  echo "  2. Deploy to CURRENT STANDBY node FIRST (umask 077, mktemp -d, SHA-256, -t test, atomic staging, restart, health check, verified auto-rollback)."
  echo "  3. Re-verify VIP is still uniquely held by CURRENT ACTIVE HOLDER."
  echo "  4. Deploy to CURRENT ACTIVE HOLDER SECOND with identical backup/verify/auto-rollback flow."
  echo "  5. Run final read-only VIP check after ACTIVE deploy (reports STATE_UNCERTAIN on anomaly)."
  exit 0
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"
CLUSTER_LOCK_FILE="/var/lib/dual-siderouter/locks/cluster-op.lock"
MAINTENANCE_SENTINEL="/var/lib/dual-siderouter/sentinel/maintenance"
LEGACY_SENTINEL="/var/lib/dual-siderouter/maintenance"
WEB_OP_STATE_FILE="/var/lib/dual-siderouter/web-state/op_state.json"

acquire_remote_cluster_lock() {
  local fifo_in="${TMP_DIR}/lock_in.fifo"
  local fifo_out="${TMP_DIR}/lock_out.fifo"
  mkfifo "$fifo_in" "$fifo_out"

  local remote_cmd
  remote_cmd="LOCK_FILE='${CLUSTER_LOCK_FILE}'; SENTINEL='${MAINTENANCE_SENTINEL}'; LEGACY_SENTINEL='${LEGACY_SENTINEL}'; OP_STATE='${WEB_OP_STATE_FILE}'; REL='${RELEASE_ID}'; "
  remote_cmd+='mkdir -p "$(dirname "$LOCK_FILE")" "$(dirname "$OP_STATE")" 2>/dev/null || true; [ -e "$LOCK_FILE" ] || : > "$LOCK_FILE"; '
  remote_cmd+='exec 9>>"$LOCK_FILE"; '
  remote_cmd+='if ! flock -x -n 9; then echo LOCK_BUSY; exit 10; fi; '
  remote_cmd+='if [ -f "$SENTINEL" ] || [ -f "$LEGACY_SENTINEL" ]; then echo MAINTENANCE_ACTIVE; exit 11; fi; '
  remote_cmd+='if ! command -v python3 >/dev/null 2>&1; then echo WEB_OP_BLOCKED:NO_PYTHON3; exit 12; fi; '
  remote_cmd+='if [ -f "$OP_STATE" ]; then '
  remote_cmd+='ST_RES="$(python3 -c "import json,sys; d=json.load(open(sys.argv[1])); s=str(d.get(\"status\",\"\")); print(\"BLOCKED:\"+s if s in (\"running\",\"in_progress\",\"reconciled_unknown\",\"recovery_unverified\",\"maintenance_unverified\",\"uncertain\",\"entering_maintenance\",\"recovering\") else \"OK\")" "$OP_STATE" 2>/dev/null || echo CORRUPT)"; '
  remote_cmd+='if [ "$ST_RES" != "OK" ]; then echo "WEB_OP_BLOCKED:${ST_RES}"; exit 12; fi; fi; '
  remote_cmd+='write_state() { python3 -c "import json,os,sys,tempfile,datetime; p=sys.argv[1]; st=sys.argv[2]; stage=sys.argv[3]; rel=sys.argv[4]; d={\"source\":\"cli\",\"op_id\":\"cli-\"+rel,\"action\":\"cli_sync\",\"target\":\"cluster\",\"status\":st,\"stage\":stage,\"release_id\":rel,\"updated_at\":datetime.datetime.now(datetime.timezone.utc).isoformat()}; dr=os.path.dirname(p) or \".\"; fd,tmp=tempfile.mkstemp(prefix=\".op_state.\",dir=dr); os.chmod(tmp,0o644); os.write(fd,(json.dumps(d)+\"\\n\").encode()); os.fsync(fd); os.close(fd); os.replace(tmp,p)" "$OP_STATE" "$1" "$2" "$REL"; }; '
  remote_cmd+='if ! write_state "in_progress" "locked"; then echo WRITE_STATE_FAILED; exit 13; fi; '
  remote_cmd+='echo LOCK_ACQUIRED; '
  remote_cmd+='FINAL_DONE=0; '
  remote_cmd+='while IFS= read -r cmd; do '
  remote_cmd+='  case "$cmd" in '
  remote_cmd+='    PING) echo PONG ;; '
  remote_cmd+='    STAGE:*) if write_state "in_progress" "${cmd#STAGE:}"; then echo STAGE_OK; else echo WRITE_STATE_FAILED; exit 14; fi ;; '
  remote_cmd+='    DONE) if write_state "completed" "done"; then FINAL_DONE=1; echo DONE_OK; break; else echo WRITE_STATE_FAILED; exit 15; fi ;; '
  remote_cmd+='    ABORT:*) write_state "uncertain" "${cmd#ABORT:}" || true; FINAL_DONE=1; echo ABORT_OK; break ;; '
  remote_cmd+='  esac; '
  remote_cmd+='done; '
  remote_cmd+='if [ "$FINAL_DONE" -eq 0 ]; then write_state "uncertain" "lock_channel_closed" || true; fi; exit 0'

  # Background keepalive SSH process holding exclusive flock on Ubuntu host
  ssh -o BatchMode=yes -o ConnectTimeout=15 -o ServerAliveInterval=10 -o ServerAliveCountMax=3 \
    "$MASTER_SSH" "$remote_cmd" < "$fifo_in" > "$fifo_out" 2>&1 &
  REMOTE_LOCK_PID=$!

  exec 8>"$fifo_in"
  REMOTE_LOCK_IN_FD=8
  exec 7<"$fifo_out"
  REMOTE_LOCK_OUT_FD=7

  local line=""
  if ! IFS= read -r -t 20 line <&7; then
    echo "ERROR: timed out waiting for remote cluster lock confirmation on ${MASTER_SSH}; aborting!" >&2
    return 1
  fi
  line="$(printf '%s' "$line" | tr -d '\r\n')"
  case "$line" in
    LOCK_ACQUIRED)
      echo "[lock] Remote cluster flock acquired on ${MASTER_SSH} (${CLUSTER_LOCK_FILE})"
      return 0
      ;;
    LOCK_BUSY)
      echo "ERROR: remote cluster lock ${CLUSTER_LOCK_FILE} is held by another operation (Web or CLI); aborting!" >&2
      return 1
      ;;
    MAINTENANCE_ACTIVE)
      echo "ERROR: maintenance sentinel ${MAINTENANCE_SENTINEL} is active; exit maintenance mode before rolling sync!" >&2
      return 1
      ;;
    WEB_OP_BLOCKED:*)
      echo "ERROR: Web/cluster op_state blocks sync (${line}); reconcile/complete pending op first!" >&2
      return 1
      ;;
    *)
      echo "ERROR: unexpected remote lock response: '${line}'; aborting!" >&2
      return 1
      ;;
  esac
}

verify_remote_lock_alive() {
  local phase="$1"
  if [ -z "$REMOTE_LOCK_PID" ] || ! kill -0 "$REMOTE_LOCK_PID" 2>/dev/null; then
    echo "ERROR: STATE_UNCERTAIN — remote cluster lock process died before ${phase}; stopping subsequent deploys!" >&2
    return 1
  fi
  if ! printf 'PING\n' >&8 2>/dev/null; then
    echo "ERROR: STATE_UNCERTAIN — failed writing PING to remote lock channel before ${phase}; stopping subsequent deploys!" >&2
    return 1
  fi
  local pong=""
  if ! IFS= read -r -t 10 pong <&7; then
    echo "ERROR: STATE_UNCERTAIN — remote lock channel PING timed out before ${phase}; stopping subsequent deploys!" >&2
    return 1
  fi
  pong="$(printf '%s' "$pong" | tr -d '\r\n')"
  if [ "$pong" != "PONG" ]; then
    echo "ERROR: STATE_UNCERTAIN — remote lock channel returned '${pong}' instead of PONG before ${phase}; stopping subsequent deploys!" >&2
    return 1
  fi
  return 0
}

mark_remote_lock_done() {
  if [ -z "$REMOTE_LOCK_IN_FD" ] || [ -z "$REMOTE_LOCK_PID" ] || ! kill -0 "$REMOTE_LOCK_PID" 2>/dev/null; then
    echo "ERROR: STATE_UNCERTAIN — remote lock channel dead before DONE acknowledgement!" >&2
    return 1
  fi
  if ! printf 'DONE\n' >&8 2>/dev/null; then
    echo "ERROR: STATE_UNCERTAIN — failed sending DONE to remote lock channel!" >&2
    return 1
  fi
  local ack=""
  if ! IFS= read -r -t 10 ack <&7; then
    echo "ERROR: STATE_UNCERTAIN — timed out waiting for DONE_OK acknowledgement!" >&2
    return 1
  fi
  ack="$(printf '%s' "$ack" | tr -d '\r\n')"
  if [ "$ack" != "DONE_OK" ]; then
    echo "ERROR: STATE_UNCERTAIN — unexpected DONE acknowledgement '${ack}' (expected DONE_OK)!" >&2
    return 1
  fi
  return 0
}

probe_node_vip() {
  local host="$1"
  local iface="$2"
  local timeout="$3"
  local out=""
  local rc=0
  out="$(ssh -o BatchMode=yes -o ConnectTimeout="$timeout" "$host" "out=\$(ip -4 addr show dev '${iface}') || exit 2; printf '%s\n' \"\$out\" | grep -Fq 'inet ${VIP}/'; grc=\$?; if [ \"\$grc\" -eq 0 ]; then echo HAS_VIP; elif [ \"\$grc\" -eq 1 ]; then echo NO_VIP; else exit 3; fi")" || rc=$?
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
  if [ -d "$SEC_PATH" ] || [ -L "$SEC_PATH" ]; then
    echo "ERROR: BACKUP_SECONDARY_YAML_PATH ($SEC_PATH) must not be a directory or symlink" >&2
    exit 1
  fi
  if [ ! -d "$(dirname "$SEC_PATH")" ]; then
    echo "ERROR: parent directory of BACKUP_SECONDARY_YAML_PATH ($(dirname "$SEC_PATH")) does not exist" >&2
    exit 1
  fi
  STAGE_SEC="$(dirname "$SEC_PATH")/.$(basename "$SEC_PATH").new.${REL}"
fi
trap 'rm -rf "$RTMP" "$STAGE_OC" "$STAGE_SEC"' EXIT

base64 -d > "$RTMP/custom.yaml" <<'__PAYLOAD_B64__'
REMOTE_BACKUP_HEAD
    base64 < "$FROZEN_SRC"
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

acquire_remote_cluster_lock

ACTIVE_HOLDER="$(detect_vip_holder)"
if [ "$ACTIVE_HOLDER" = "MASTER" ]; then
  STANDBY_NODE="BACKUP"
else
  STANDBY_NODE="MASTER"
fi
echo "[rolling] Live VIP ${VIP} uniquely held by ${ACTIVE_HOLDER}; deploying standby ${STANDBY_NODE} FIRST..."

verify_remote_lock_alive "standby (${STANDBY_NODE}) deploy"
deploy_node "$STANDBY_NODE"

verify_remote_lock_alive "post-standby VIP recheck"
RECHECK_HOLDER="$(detect_vip_holder)"
if [ "$RECHECK_HOLDER" != "$ACTIVE_HOLDER" ]; then
  echo "ERROR: VIP holder changed during standby deploy (was=${ACTIVE_HOLDER}, now=${RECHECK_HOLDER}); aborting before active holder!" >&2
  exit 1
fi
echo "[rolling] VIP still uniquely held by ${ACTIVE_HOLDER}; proceeding to active holder..."

verify_remote_lock_alive "active (${ACTIVE_HOLDER}) deploy"
deploy_node "$ACTIVE_HOLDER"

verify_remote_lock_alive "final VIP check"
FINAL_HOLDER="$(detect_vip_holder)" || {
  echo "ERROR: STATE_UNCERTAIN — final post-MASTER VIP probe failed!" >&2
  exit 1
}
if [ "$FINAL_HOLDER" != "$ACTIVE_HOLDER" ]; then
  echo "ERROR: STATE_UNCERTAIN — VIP holder changed after active deploy (was=${ACTIVE_HOLDER}, now=${FINAL_HOLDER})!" >&2
  exit 1
fi
mark_remote_lock_done
echo "=== ROLLING SYNC COMPLETE (release=${RELEASE_ID}, order=${STANDBY_NODE}->${ACTIVE_HOLDER}, final_holder=${FINAL_HOLDER}) ==="
