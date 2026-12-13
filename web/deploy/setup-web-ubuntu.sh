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

if ! printf '%s' "$FRONTEND_VERSION" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$'; then
  echo "ERROR: invalid --frontend-version '${FRONTEND_VERSION}' (expected semver like v1.0.0)" >&2
  exit 2
fi

load_dsr_env
require_vars LAN_SUBNET MAIN_ROUTER_IP VIP VRRP_VRID VRRP_AUTH_PASS \
  MASTER_IP MASTER_IFACE MASTER_SSH MASTER_PRIORITY MASTER_PREEMPT_DELAY \
  BACKUP_IP BACKUP_IFACE BACKUP_SSH BACKUP_PRIORITY HEALTH_PROBE_DOMAIN
validate_dsr_env

if [ "$MODE" = "apply" ]; then
  reject_placeholders_for_apply ""
fi

DL_PROXY="${CLI_DOWNLOAD_PROXY:-${DOWNLOAD_PROXY:-}}"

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
  echo "  1. Pre-check required Ubuntu commands (python3, venv, sudo, visudo, ssh, logrotate) & existing Keepalived HA (chk_keepalived_master.sh + init_fail)."
  echo "  2. Enforce permissions: /var/lib/dual-siderouter/sentinel (root:root 0755), locks (root:dsr-web 0750, cluster-op.lock 0660 fixed inode), keys (root:dsr-web 0750), venv (umask 022, a+rX)."
  echo "  3. Stage & verify backend + dsr-web import check + visudo -cf + bundle_verify.py BEFORE swapping live backend & current symlink (auto-restore on /api/health failure)."
  echo "  4. Export rendered dsr-backup-agent.sh & dsr-merlin-ro.sh into /opt/dual-siderouter-web/agents/ and generate dedicated SSH keys if absent."
  echo "  5. Distinguish WEB_SETUP_NEEDS_CONFIG (placeholder web.env) vs WEB_SETUP_STARTED_HEALTHY."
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

# Package backend + deploy + rendered remote agents (+ optional local dist bundle & 0600 curl proxy config)
mkdir -p "${TMP_DIR}/stage/backend" "${TMP_DIR}/stage/deploy" "${TMP_DIR}/stage/agents"
cp -R "${REPO_ROOT}/web/backend/app" "${TMP_DIR}/stage/backend/"
cp "${REPO_ROOT}/web/backend/requirements.txt" "${TMP_DIR}/stage/backend/"
cp "${TMP_DIR}/dsr-web-helper" "${TMP_DIR}/dsr-web.sudoers" "${TMP_DIR}/dsr-web.service" \
   "${TMP_DIR}/web.env.example" "${TMP_DIR}/bundle_verify.py" "${TMP_DIR}/stage/deploy/"
cp "${TMP_DIR}/dsr-backup-agent.sh" "${TMP_DIR}/dsr-merlin-ro.sh" "${TMP_DIR}/stage/agents/"

if [ -n "$DL_PROXY" ]; then
  (umask 077; printf 'proxy = "%s"\n' "$DL_PROXY" > "${TMP_DIR}/stage/deploy/curl.proxy.cfg")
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

# 1. Pre-flight dependency & existing HA compatibility checks
for cmd in python3 sudo visudo ssh ssh-keygen logrotate; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: required command missing on Ubuntu host: $cmd" >&2
    exit 1
  fi
done
python3 -m venv --help >/dev/null 2>&1 || { echo "ERROR: python3-venv is required on Ubuntu host" >&2; exit 1; }

if [ ! -x /usr/local/bin/chk_side_router.sh ] || [ ! -f /etc/keepalived/keepalived.conf ]; then
  echo "ERROR: Ubuntu HA base stack not found (/usr/local/bin/chk_side_router.sh or /etc/keepalived/keepalived.conf); run setup-master-ubuntu.sh first!" >&2
  exit 1
fi
if ! grep -Fq "chk_keepalived_master.sh" /etc/keepalived/keepalived.conf || ! grep -Fq "init_fail" /etc/keepalived/keepalived.conf; then
  echo "ERROR: /etc/keepalived/keepalived.conf is missing chk_keepalived_master.sh or init_fail! Upgrade Master HA via setup-master-ubuntu.sh before installing Web." >&2
  exit 1
fi

# 2. Create non-root dsr-web user & enforce exact directory/file permissions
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

# 3. Validate sudoers & install root helper
visudo -cf "$RTMP/deploy/dsr-web.sudoers"
install -o root -g root -m 0755 "$RTMP/deploy/dsr-web-helper" /usr/local/bin/dsr-web-helper
install -o root -g root -m 0440 "$RTMP/deploy/dsr-web.sudoers" /etc/sudoers.d/dsr-web
install -o root -g root -m 0755 "$RTMP/deploy/bundle_verify.py" /opt/dual-siderouter-web/deploy/bundle_verify.py

# 4. Stage backend & build venv with umask 022 so non-root dsr-web can traverse & import
STAGE_BE="/opt/dual-siderouter-web/backend.new.${REL}"
rm -rf "$STAGE_BE"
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
# Verify non-root dsr-web can actually import the staged backend using venv!
su -s /bin/sh dsr-web -c "PYTHONPATH='${STAGE_BE}' /opt/dual-siderouter-web/venv/bin/python -c 'import app.main'"

# 5. Download (via 0600 proxy file if provided) & verify frontend bundle BEFORE touching live dirs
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

# 6. Atomically swap backend + frontend (keeping previous backend for auto-restore!)
PREV_BE="/opt/dual-siderouter-web/backend.prev.${REL}"
HAD_PREV_BE=0
if [ -d /opt/dual-siderouter-web/backend ]; then
  mv /opt/dual-siderouter-web/backend "$PREV_BE"
  HAD_PREV_BE=1
fi
mv "$STAGE_BE" /opt/dual-siderouter-web/backend

python3 - "$TARGET_REL" <<'PYSWAP'
from pathlib import Path
import sys
sys.path.insert(0, "/opt/dual-siderouter-web/deploy")
from bundle_verify import atomic_swap_current
atomic_swap_current(Path("/opt/dual-siderouter-web/releases"), Path(sys.argv[1]), Path("/opt/dual-siderouter-web/current"))
PYSWAP

# 7. Preserve existing web.env; seed example if absent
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

install -o root -g root -m 0644 "$RTMP/deploy/dsr-web.service" /etc/systemd/system/dsr-web.service
systemctl daemon-reload

if grep -q "CHANGE_ME" /etc/dual-siderouter/web.env; then
  rm -rf "$PREV_BE"
  echo "WEB_SETUP_NEEDS_CONFIG"
  echo "Action required: set WEB_PASSWORD_HASH & WEB_ALLOWED_ORIGINS in /etc/dual-siderouter/web.env, then run:"
  echo "  systemctl enable --now dsr-web && tailscale serve --bg 8088"
  exit 0
fi

systemctl enable dsr-web
if ! systemctl restart dsr-web; then
  echo "ERROR: dsr-web failed to start; restoring previous backend & frontend!" >&2
  if [ "$HAD_PREV_BE" -eq 1 ]; then
    rm -rf /opt/dual-siderouter-web/backend
    mv "$PREV_BE" /opt/dual-siderouter-web/backend
  fi
  python3 -c 'from pathlib import Path; import sys; sys.path.insert(0, "/opt/dual-siderouter-web/deploy"); from bundle_verify import rollback_current; rollback_current(Path("/opt/dual-siderouter-web/releases"), Path("/opt/dual-siderouter-web/current"))' || true
  systemctl restart dsr-web || true
  exit 1
fi

HEALTH_OK=0
for _i in $(seq 1 10); do
  if curl -fsS --max-time 2 http://127.0.0.1:8088/api/health >/dev/null 2>&1; then
    HEALTH_OK=1
    break
  fi
  sleep 1
done
if [ "$HEALTH_OK" -ne 1 ]; then
  echo "ERROR: dsr-web /api/health failed after restart; restoring previous release!" >&2
  if [ "$HAD_PREV_BE" -eq 1 ]; then
    rm -rf /opt/dual-siderouter-web/backend
    mv "$PREV_BE" /opt/dual-siderouter-web/backend
  fi
  python3 -c 'from pathlib import Path; import sys; sys.path.insert(0, "/opt/dual-siderouter-web/deploy"); from bundle_verify import rollback_current; rollback_current(Path("/opt/dual-siderouter-web/releases"), Path("/opt/dual-siderouter-web/current"))' || true
  systemctl restart dsr-web || true
  exit 1
fi

rm -rf "$PREV_BE"
echo "WEB_SETUP_STARTED_HEALTHY"
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" \
    "bash -s -- '${RELEASE_ID}' '${FRONTEND_VERSION}' '${HAS_LOCAL_BUNDLE}'"
