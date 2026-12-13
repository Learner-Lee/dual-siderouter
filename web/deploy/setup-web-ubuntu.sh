#!/usr/bin/env bash
# ==============================================================================
# dual-siderouter Web Control Plane Installer / Upgrader for Ubuntu Master
#
# Usage:
#   ./web/deploy/setup-web-ubuntu.sh                       # --dry-run (default)
#   ./web/deploy/setup-web-ubuntu.sh --dry-run             # preview rendered artifacts
#   ./web/deploy/setup-web-ubuntu.sh --apply --local-dist ./web/frontend/dist
#   ./web/deploy/setup-web-ubuntu.sh --apply --frontend-version v1.0.0
#   ./web/deploy/setup-web-ubuntu.sh --rollback            # switch /opt/.../current to last .verified release
#   ./web/deploy/setup-web-ubuntu.sh --example --dry-run   # offline preview against .env.example
# ==============================================================================
set -euo pipefail

DEPLOY_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${DEPLOY_DIR}/../.." && pwd)"
# shellcheck source=scripts/lib/common.sh
. "${REPO_ROOT}/scripts/lib/common.sh"

MODE="dry-run"
MODE_SET=0
USE_EXAMPLE_ENV=0
LOCAL_DIST=""
FRONTEND_VERSION="v1.0.0"
CLI_DOWNLOAD_PROXY=""

while [ "$#" -gt 0 ]; do
  case "$1" in
    --dry-run)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags" >&2; exit 2; fi
      MODE="dry-run"; MODE_SET=1; shift ;;
    --apply)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags" >&2; exit 2; fi
      MODE="apply"; MODE_SET=1; shift ;;
    --rollback)
      if [ "$MODE_SET" -eq 1 ]; then echo "ERROR: conflicting mode flags" >&2; exit 2; fi
      MODE="rollback"; MODE_SET=1; shift ;;
    --example)
      USE_EXAMPLE_ENV=1; shift ;;
    --local-dist)
      LOCAL_DIST="${2:-}"; shift 2 ;;
    --frontend-version)
      FRONTEND_VERSION="${2:-}"; shift 2 ;;
    --download-proxy)
      CLI_DOWNLOAD_PROXY="${2:-}"; shift 2 ;;
    -h|--help)
      sed -n '2,12p' "$0"; exit 0 ;;
    *)
      echo "ERROR: unknown argument: $1" >&2; exit 2 ;;
  esac
done

if [ "$USE_EXAMPLE_ENV" -eq 1 ] && [ "$MODE" != "dry-run" ]; then
  echo "ERROR: --example cannot be combined with --${MODE}" >&2
  exit 2
fi

load_dsr_env
require_vars LAN_SUBNET MAIN_ROUTER_IP VIP VRRP_VRID VRRP_AUTH_PASS \
  MASTER_IP MASTER_IFACE MASTER_SSH MASTER_PRIORITY MASTER_PREEMPT_DELAY \
  BACKUP_IP BACKUP_IFACE BACKUP_SSH BACKUP_PRIORITY HEALTH_PROBE_DOMAIN
validate_dsr_env

DL_PROXY="${CLI_DOWNLOAD_PROXY:-${DOWNLOAD_PROXY:-}}"

# Whole-value validation rejecting control chars / newlines in FRONTEND_VERSION and DL_PROXY
# Pass DL_PROXY via stdin (never Python argv) so proxy credentials do not appear in ps output.
printf '%s' "$DL_PROXY" | python3 -c '
import re, sys
ver = sys.argv[1]
proxy = sys.stdin.read()
if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?", ver):
    raise SystemExit(f"ERROR: invalid --frontend-version {ver!r} (expected semver like v1.0.0)")
if proxy:
    if any(ord(c) < 32 or ord(c) == 127 for c in proxy) or any(c.isspace() for c in proxy):
        raise SystemExit("ERROR: --download-proxy / DOWNLOAD_PROXY contains control chars or whitespace")
    if not re.match(r"^(https?|socks5h?)://", proxy):
        raise SystemExit("ERROR: --download-proxy must start with http://, https://, socks5://, or socks5h://")
' "$FRONTEND_VERSION"

if [ "$MODE" = "apply" ]; then
  reject_placeholders_for_apply ""
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

render_template "${DEPLOY_DIR}/dsr-web-helper.sh.tmpl" "${TMP_DIR}/dsr-web-helper"
render_template "${DEPLOY_DIR}/dsr-backup-agent.sh.tmpl" "${TMP_DIR}/dsr-backup-agent.sh"
render_template "${DEPLOY_DIR}/dsr-merlin-ro.sh.tmpl" "${TMP_DIR}/dsr-merlin-ro.sh"
render_template "${DEPLOY_DIR}/web.env.example" "${TMP_DIR}/web.env.example"
cp "${DEPLOY_DIR}/dsr-web.sudoers" "${TMP_DIR}/dsr-web.sudoers"
cp "${DEPLOY_DIR}/dsr-web.service.tmpl" "${TMP_DIR}/dsr-web.service"
cp "${DEPLOY_DIR}/bundle_verify.py" "${TMP_DIR}/bundle_verify.py"

echo "[setup-web-ubuntu] mode=${MODE} target=${MASTER_SSH} frontend_version=${FRONTEND_VERSION} local_dist=${LOCAL_DIST:-<release>}"

if [ "$MODE" = "dry-run" ]; then
  echo "[dry-run] Rendered all Web control-plane & remote agent artifacts:"
  ls -lh "${TMP_DIR}"
  echo "[dry-run] On --apply, this script will:"
  echo "  1. Pre-check required Ubuntu commands & existing Keepalived HA (chk_keepalived_master.sh must reference /var/lib/dual-siderouter/sentinel/maintenance + init_fail BEFORE touching any sentinel)."
  echo "  2. Stage & verify backend, venv (umask 022, a+rX, dsr-web import check), visudo -cf, and frontend bundle BEFORE mutating live files."
  echo "  3. Atomically commit backend, current symlink, helper/sudoers/service, restart dsr-web, and verify configured WEB_BIND_HOST:WEB_PORT /api/health JSON ok=true."
  echo "  4. On any commit/restart/health failure, auto-rollback ALL live artifacts and print UPGRADE_ROLLBACK_OK or UPGRADE_ROLLBACK_FAILED."
  echo "  5. Distinguish WEB_SETUP_NEEDS_CONFIG vs WEB_SETUP_STARTED_HEALTHY."
  exit 0
fi

if [ "$MODE" = "rollback" ]; then
  ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" 'set -euo pipefail
python3 - <<PYRB
from pathlib import Path
import sys
sys.path.insert(0, "/opt/dual-siderouter-web/deploy")
from bundle_verify import rollback_current
target = rollback_current(Path("/opt/dual-siderouter-web/releases"), Path("/opt/dual-siderouter-web/current"))
print(f"WEB_ROLLBACK_OK current->{target}")
PYRB
systemctl restart dsr-web'
  exit 0
fi

mkdir -p "${TMP_DIR}/stage/backend" "${TMP_DIR}/stage/deploy" "${TMP_DIR}/stage/agents"
cp -R "${REPO_ROOT}/web/backend/app" "${TMP_DIR}/stage/backend/"
cp "${REPO_ROOT}/web/backend/requirements.txt" "${TMP_DIR}/stage/backend/"
cp "${TMP_DIR}/dsr-web-helper" "${TMP_DIR}/dsr-web.sudoers" "${TMP_DIR}/dsr-web.service" \
   "${TMP_DIR}/web.env.example" "${TMP_DIR}/bundle_verify.py" "${TMP_DIR}/stage/deploy/"
cp "${TMP_DIR}/dsr-backup-agent.sh" "${TMP_DIR}/dsr-merlin-ro.sh" "${TMP_DIR}/stage/agents/"

if [ -n "$DL_PROXY" ]; then
  (
    umask 077
    printf '%s' "$DL_PROXY" | python3 -c '
import json, sys
proxy = sys.stdin.read()
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(f"proxy = {json.dumps(proxy)}\n")
' "${TMP_DIR}/stage/deploy/curl.proxy.cfg"
  )
fi

HAS_LOCAL_BUNDLE=0
if [ -n "$LOCAL_DIST" ]; then
  if [ ! -d "$LOCAL_DIST" ]; then
    echo "ERROR: --local-dist directory not found: $LOCAL_DIST" >&2
    exit 1
  fi
  tar -C "$LOCAL_DIST" -czf "${TMP_DIR}/stage/deploy/local-frontend.tar.gz" .
  sha256_file "${TMP_DIR}/stage/deploy/local-frontend.tar.gz" > "${TMP_DIR}/stage/deploy/local-frontend.tar.gz.sha256"
  HAS_LOCAL_BUNDLE=1
fi

RELEASE_ID="$(date +%Y%m%d-%H%M%S)-$$"
TAR_PATH="${TMP_DIR}/web-deploy.tar.gz"
tar -C "${TMP_DIR}/stage" -czf "${TAR_PATH}" backend deploy agents

{
  cat <<'REMOTE_HEAD'
set -euo pipefail
REL="$1"
FE_VER="$2"
HAS_LOCAL="$3"
umask 077
RTMP="$(mktemp -d /tmp/dsr-web-setup.XXXXXX)"
trap 'rm -rf "$RTMP"' EXIT
base64 -d > "$RTMP/deploy.tar.gz" <<'__WEB_B64__'
REMOTE_HEAD
  base64 < "${TAR_PATH}"
  printf '\n__WEB_B64__\n'
  cat <<'REMOTE_BODY'
tar -C "$RTMP" -xzf "$RTMP/deploy.tar.gz"

# 1. Pre-flight dependency checks
for cmd in python3 sudo visudo ssh ssh-keygen logrotate curl; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: required command missing on Ubuntu host: $cmd" >&2
    exit 1
  fi
done
python3 -m venv --help >/dev/null 2>&1 || { echo "ERROR: python3-venv is required on Ubuntu host" >&2; exit 1; }

# --- BEGIN_HA_WRAPPER_CHECK ---
# 2. Pre-flight existing HA compatibility BEFORE touching legacy sentinel!
if [ ! -x /usr/local/bin/chk_side_router.sh ] || [ ! -f /etc/keepalived/keepalived.conf ]; then
  echo "ERROR: Ubuntu HA base stack not found (/usr/local/bin/chk_side_router.sh or /etc/keepalived/keepalived.conf); run ./scripts/setup-master-ubuntu.sh --apply first!" >&2
  exit 1
fi
if ! grep -Fq "chk_keepalived_master.sh" /etc/keepalived/keepalived.conf || ! grep -Fq "init_fail" /etc/keepalived/keepalived.conf; then
  echo "ERROR: /etc/keepalived/keepalived.conf is missing chk_keepalived_master.sh or init_fail! Run ./scripts/setup-master-ubuntu.sh --apply first." >&2
  exit 1
fi
if [ ! -x /usr/local/bin/chk_keepalived_master.sh ] || ! grep -Fq '/var/lib/dual-siderouter/sentinel/maintenance' /usr/local/bin/chk_keepalived_master.sh; then
  echo "ERROR: /usr/local/bin/chk_keepalived_master.sh does not support /var/lib/dual-siderouter/sentinel/maintenance! Run ./scripts/setup-master-ubuntu.sh --apply first (legacy sentinel left untouched)." >&2
  exit 1
fi
# --- END_HA_WRAPPER_CHECK ---

# 3. Create non-root dsr-web user & enforce exact directory/file permissions
id -u dsr-web >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -M dsr-web
install -d -o root -g root -m 0755 /var/lib/dual-siderouter
install -d -o root -g root -m 0755 /var/lib/dual-siderouter/sentinel
if [ -f /var/lib/dual-siderouter/maintenance ] && [ ! -e /var/lib/dual-siderouter/sentinel/maintenance ]; then
  mv /var/lib/dual-siderouter/maintenance /var/lib/dual-siderouter/sentinel/maintenance
fi

install -d -o root -g dsr-web -m 0750 /var/lib/dual-siderouter/locks
if [ ! -e /var/lib/dual-siderouter/locks/cluster-op.lock ]; then
  : > /var/lib/dual-siderouter/locks/cluster-op.lock
fi
chown root:dsr-web /var/lib/dual-siderouter/locks/cluster-op.lock
chmod 0660 /var/lib/dual-siderouter/locks/cluster-op.lock

install -d -o dsr-web -g dsr-web -m 0700 /var/lib/dual-siderouter/web-state
install -d -o dsr-web -g dsr-web -m 0750 /var/log/dual-siderouter-web
install -d -o root -g dsr-web -m 0750 /etc/dual-siderouter
install -d -o root -g dsr-web -m 0750 /etc/dual-siderouter/keys
if [ ! -e /etc/dual-siderouter/keys/known_hosts ]; then
  : > /etc/dual-siderouter/keys/known_hosts
fi
chown root:dsr-web /etc/dual-siderouter/keys/known_hosts
chmod 0644 /etc/dual-siderouter/keys/known_hosts

if [ ! -f /etc/dual-siderouter/keys/backup_ed25519 ]; then
  ssh-keygen -q -t ed25519 -N "" -C "dsr-web-backup" -f /etc/dual-siderouter/keys/backup_ed25519
  chown dsr-web:dsr-web /etc/dual-siderouter/keys/backup_ed25519 /etc/dual-siderouter/keys/backup_ed25519.pub
  chmod 0600 /etc/dual-siderouter/keys/backup_ed25519
  chmod 0644 /etc/dual-siderouter/keys/backup_ed25519.pub
fi

install -d -o root -g root -m 0755 /opt/dual-siderouter-web /opt/dual-siderouter-web/releases /opt/dual-siderouter-web/deploy /opt/dual-siderouter-web/agents
install -o root -g root -m 0755 "$RTMP/agents/dsr-backup-agent.sh" /opt/dual-siderouter-web/agents/dsr-backup-agent.sh
install -o root -g root -m 0755 "$RTMP/agents/dsr-merlin-ro.sh" /opt/dual-siderouter-web/agents/dsr-merlin-ro.sh

# 4. Validate sudoers, stage backend + venv (umask 022) & verify frontend bundle BEFORE any live mutation
visudo -cf "$RTMP/deploy/dsr-web.sudoers"
install -o root -g root -m 0755 "$RTMP/deploy/bundle_verify.py" /opt/dual-siderouter-web/deploy/bundle_verify.py

STAGE_BE="/opt/dual-siderouter-web/backend.new.${REL}"
rm -rf "$STAGE_BE"
# --- BEGIN_VENV_SETUP ---
(
  umask 022
  cp -R "$RTMP/backend" "$STAGE_BE"
  chown -R root:root "$STAGE_BE"
  chmod -R a+rX "$STAGE_BE"
  if [ ! -x /opt/dual-siderouter-web/venv/bin/uvicorn ]; then
    python3 -m venv /opt/dual-siderouter-web/venv
  fi
  /opt/dual-siderouter-web/venv/bin/pip install -q -r "$STAGE_BE/requirements.txt"
  chown -R root:root /opt/dual-siderouter-web/venv
  chmod -R a+rX /opt/dual-siderouter-web/venv
)
# --- END_VENV_SETUP ---
su -s /bin/sh dsr-web -c "PYTHONPATH='${STAGE_BE}' /opt/dual-siderouter-web/venv/bin/python -c 'import app.main'"

if [ "$HAS_LOCAL" -eq 1 ]; then
  FE_TAR="$RTMP/deploy/local-frontend.tar.gz"
  FE_SHA="$RTMP/deploy/local-frontend.tar.gz.sha256"
  EXP_VER_ARGS=()
else
  CURL_OPTS=(--fail --silent --show-error --location --connect-timeout 15 --max-time 120)
  [ -f "$RTMP/deploy/curl.proxy.cfg" ] && CURL_OPTS+=(--config "$RTMP/deploy/curl.proxy.cfg")
  BASE_URL="https://github.com/Learner-Lee/dual-siderouter/releases/download/${FE_VER}"
  FE_TAR="$RTMP/dsr-web-frontend-${FE_VER}.tar.gz"
  FE_SHA="${FE_TAR}.sha256"
  curl "${CURL_OPTS[@]}" -o "$FE_TAR" "${BASE_URL}/dsr-web-frontend-${FE_VER}.tar.gz"
  curl "${CURL_OPTS[@]}" -o "$FE_SHA" "${BASE_URL}/dsr-web-frontend-${FE_VER}.tar.gz.sha256"
  EXP_VER_ARGS=(--expected-version "$FE_VER")
fi

TARGET_REL="/opt/dual-siderouter-web/releases/${FE_VER}-${REL}"
python3 /opt/dual-siderouter-web/deploy/bundle_verify.py \
  --bundle "$FE_TAR" \
  --sha256-file "$FE_SHA" \
  --extract-to "$TARGET_REL" \
  "${EXP_VER_ARGS[@]}"
chown -R root:root "$TARGET_REL"
chmod -R a+rX "$TARGET_REL"

# Preserve existing web.env; seed example if absent
if [ ! -f /etc/dual-siderouter/web.env ]; then
  install -o root -g dsr-web -m 0640 "$RTMP/deploy/web.env.example" /etc/dual-siderouter/web.env
fi

cat >/etc/logrotate.d/dual-siderouter-web <<'EOF'
/var/log/dual-siderouter-web/audit.jsonl {
    weekly
    rotate 8
    compress
    missingok
    notifempty
    copytruncate
    su dsr-web dsr-web
}
EOF

# --- BEGIN_UPGRADE_COMMIT ---
# 5. Live commit phase with unified rollback of backend, current symlink, helper, sudoers, and service
# Note: venv is upgraded in-place (not duplicated permanently) for home-scale disk simplicity.
PREV_BE="/opt/dual-siderouter-web/backend.prev.${REL}"
BK_CFG="$RTMP/prev_cfg"
mkdir -p "$BK_CFG"
IS_UPGRADE=0
HAD_PREV_BE=0
PREV_CURRENT=""
PREV_VERIFIED_FILE="/opt/dual-siderouter-web/releases/.previous_verified"
HAD_ORIG_PREV_VERIFIED=0
[ -L /opt/dual-siderouter-web/current ] && PREV_CURRENT="$(readlink /opt/dual-siderouter-web/current)"
if [ -f "$PREV_VERIFIED_FILE" ]; then
  cp -a "$PREV_VERIFIED_FILE" "$BK_CFG/previous_verified"
  HAD_ORIG_PREV_VERIFIED=1
fi
[ -d /opt/dual-siderouter-web/backend ] && IS_UPGRADE=1
[ -f /usr/local/bin/dsr-web-helper ] && cp -a /usr/local/bin/dsr-web-helper "$BK_CFG/dsr-web-helper"
[ -f /etc/sudoers.d/dsr-web ] && cp -a /etc/sudoers.d/dsr-web "$BK_CFG/dsr-web.sudoers"
[ -f /etc/systemd/system/dsr-web.service ] && cp -a /etc/systemd/system/dsr-web.service "$BK_CFG/dsr-web.service"

rollback_upgrade() {
  echo "ROLLING BACK Web upgrade (${REL})..." >&2
  local rb_ok=1
  if [ "$HAD_PREV_BE" -eq 1 ] && [ -d "$PREV_BE" ]; then
    rm -rf /opt/dual-siderouter-web/backend || rb_ok=0
    mv "$PREV_BE" /opt/dual-siderouter-web/backend || rb_ok=0
  fi
  if [ -n "${TARGET_REL:-}" ] && [ -d "${TARGET_REL:-}" ]; then
    python3 - "$TARGET_REL" <<'PYFAIL' || rb_ok=0
from pathlib import Path
import sys
sys.path.insert(0, "/opt/dual-siderouter-web/deploy")
from bundle_verify import mark_release_failed
mark_release_failed(Path("/opt/dual-siderouter-web/releases"), Path(sys.argv[1]).name)
PYFAIL
  fi
  if [ -n "$PREV_CURRENT" ] && [ -d "$PREV_CURRENT" ]; then
    python3 - "$PREV_CURRENT" <<'PYRB' || rb_ok=0
from pathlib import Path
import sys
sys.path.insert(0, "/opt/dual-siderouter-web/deploy")
from bundle_verify import atomic_swap_current
atomic_swap_current(
    Path("/opt/dual-siderouter-web/releases"),
    Path(sys.argv[1]),
    Path("/opt/dual-siderouter-web/current"),
    record_previous=False,
)
PYRB
  fi
  if [ "$HAD_ORIG_PREV_VERIFIED" -eq 1 ] && [ -f "$BK_CFG/previous_verified" ]; then
    cp -a "$BK_CFG/previous_verified" "$PREV_VERIFIED_FILE" || rb_ok=0
  else
    rm -f "$PREV_VERIFIED_FILE" || rb_ok=0
  fi
  [ -f "$BK_CFG/dsr-web-helper" ] && { cp -a "$BK_CFG/dsr-web-helper" /usr/local/bin/dsr-web-helper || rb_ok=0; }
  [ -f "$BK_CFG/dsr-web.sudoers" ] && { cp -a "$BK_CFG/dsr-web.sudoers" /etc/sudoers.d/dsr-web || rb_ok=0; }
  [ -f "$BK_CFG/dsr-web.service" ] && { cp -a "$BK_CFG/dsr-web.service" /etc/systemd/system/dsr-web.service || rb_ok=0; }
  systemctl daemon-reload || rb_ok=0
  if [ "$IS_UPGRADE" -eq 1 ]; then
    systemctl restart dsr-web || rb_ok=0
  fi
  if [ "$rb_ok" -eq 1 ]; then
    echo "UPGRADE_ROLLBACK_OK" >&2
  else
    echo "UPGRADE_ROLLBACK_FAILED" >&2
  fi
  exit 1
}

if [ "$IS_UPGRADE" -eq 1 ]; then
  mv /opt/dual-siderouter-web/backend "$PREV_BE" || rollback_upgrade
  HAD_PREV_BE=1
fi
mv "$STAGE_BE" /opt/dual-siderouter-web/backend || rollback_upgrade

python3 - "$TARGET_REL" <<'PYSWAP' || rollback_upgrade
from pathlib import Path
import sys
sys.path.insert(0, "/opt/dual-siderouter-web/deploy")
from bundle_verify import atomic_swap_current
atomic_swap_current(Path("/opt/dual-siderouter-web/releases"), Path(sys.argv[1]), Path("/opt/dual-siderouter-web/current"))
PYSWAP

install -o root -g root -m 0755 "$RTMP/deploy/dsr-web-helper" /usr/local/bin/dsr-web-helper || rollback_upgrade
install -o root -g root -m 0440 "$RTMP/deploy/dsr-web.sudoers" /etc/sudoers.d/dsr-web || rollback_upgrade
install -o root -g root -m 0644 "$RTMP/deploy/dsr-web.service" /etc/systemd/system/dsr-web.service || rollback_upgrade
systemctl daemon-reload || rollback_upgrade

if grep -q "CHANGE_ME" /etc/dual-siderouter/web.env; then
  rm -rf "$PREV_BE"
  echo "WEB_SETUP_NEEDS_CONFIG"
  echo "Action required: set WEB_PASSWORD_HASH & WEB_ALLOWED_ORIGINS in /etc/dual-siderouter/web.env, then run:"
  echo "  systemctl enable --now dsr-web && tailscale serve --bg 8088"
  exit 0
fi

# Read configured WEB_BIND_HOST & WEB_PORT for health check
HEALTH_HOST="$(awk -F= '/^WEB_BIND_HOST=/{gsub(/["'\'' ]/,"",$2); print $2; exit}' /etc/dual-siderouter/web.env || true)"
HEALTH_PORT="$(awk -F= '/^WEB_PORT=/{gsub(/["'\'' ]/,"",$2); print $2; exit}' /etc/dual-siderouter/web.env || true)"
HEALTH_HOST="${HEALTH_HOST:-127.0.0.1}"
HEALTH_PORT="${HEALTH_PORT:-8088}"

systemctl enable dsr-web || rollback_upgrade
systemctl restart dsr-web || rollback_upgrade

HEALTH_OK=0
for _i in $(seq 1 10); do
  BODY="$(curl -fsS --max-time 2 "http://${HEALTH_HOST}:${HEALTH_PORT}/api/health" 2>/dev/null || true)"
  if python3 -c 'import json,sys; d=json.loads(sys.argv[1]); raise SystemExit(0 if d.get("ok") is True else 1)' "$BODY" 2>/dev/null; then
    HEALTH_OK=1
    break
  fi
  sleep 1
done
if [ "$HEALTH_OK" -ne 1 ]; then
  echo "ERROR: dsr-web http://${HEALTH_HOST}:${HEALTH_PORT}/api/health failed after restart!" >&2
  rollback_upgrade
fi

rm -rf "$PREV_BE"
echo "WEB_SETUP_STARTED_HEALTHY"
# --- END_UPGRADE_COMMIT ---
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" \
    "bash -s -- '${RELEASE_ID}' '${FRONTEND_VERSION}' '${HAS_LOCAL_BUNDLE}'"
