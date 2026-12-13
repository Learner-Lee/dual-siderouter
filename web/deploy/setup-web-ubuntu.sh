#!/usr/bin/env bash
# ==============================================================================
# dual-siderouter Web Control Plane Installer / Upgrader for Ubuntu Master
#
# Usage:
#   ./web/deploy/setup-web-ubuntu.sh                       # --dry-run (default)
#   ./web/deploy/setup-web-ubuntu.sh --dry-run             # preview rendered artifacts
#   ./web/deploy/setup-web-ubuntu.sh --apply --local-dist ./web/frontend/dist
#   ./web/deploy/setup-web-ubuntu.sh --apply --frontend-version v1.0.0
#   ./web/deploy/setup-web-ubuntu.sh --rollback            # switch /opt/.../current to previous release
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
  echo "[dry-run] Rendered all Web control-plane deployment artifacts:"
  ls -lh "${TMP_DIR}"
  echo "[dry-run] On --apply, this script will:"
  echo "  1. Create non-root user 'dsr-web', enforce Codex Addendum #1 lock permissions (/var/lib/dual-siderouter/locks root:dsr-web 0750, cluster-op.lock 0660 without recreating inode)."
  echo "  2. Install /usr/local/bin/dsr-web-helper (root:root 0755) & validate /etc/sudoers.d/dsr-web (0440) via visudo -cf."
  echo "  3. Deploy backend into /opt/dual-siderouter-web/backend + isolated venv + logrotate for audit.jsonl."
  echo "  4. Verify frontend bundle via bundle_verify.py (SHA-256 + tar traversal/symlink/20MB + manifest v1) and atomically swap /opt/dual-siderouter-web/current."
  echo "  5. Preserve existing /etc/dual-siderouter/web.env, SSH keys, and maintenance sentinel; enable & start dsr-web.service."
  exit 0
fi

if [ "$MODE" = "rollback" ]; then
  ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" 'python3 - <<PYRB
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

# Package backend + rendered deploy files (+ optional local dist bundle)
mkdir -p "${TMP_DIR}/stage/backend" "${TMP_DIR}/stage/deploy"
cp -R "${REPO_ROOT}/web/backend/app" "${TMP_DIR}/stage/backend/"
cp "${REPO_ROOT}/web/backend/requirements.txt" "${TMP_DIR}/stage/backend/"
cp "${TMP_DIR}/dsr-web-helper" "${TMP_DIR}/dsr-web.sudoers" "${TMP_DIR}/dsr-web.service" \
   "${TMP_DIR}/web.env.example" "${TMP_DIR}/bundle_verify.py" "${TMP_DIR}/stage/deploy/"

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
tar -C "${TMP_DIR}/stage" -czf "${TAR_PATH}" backend deploy

{
  cat <<'REMOTE_HEAD'
set -euo pipefail
REL="$1"
FE_VER="$2"
HAS_LOCAL="$3"
DL_PROXY="$4"
umask 077
RTMP="$(mktemp -d /tmp/dsr-web-setup.XXXXXX)"
trap 'rm -rf "$RTMP"' EXIT
base64 -d > "$RTMP/deploy.tar.gz" <<'__WEB_B64__'
REMOTE_HEAD
  base64 < "${TAR_PATH}"
  printf '\n__WEB_B64__\n'
  cat <<'REMOTE_BODY'
tar -C "$RTMP" -xzf "$RTMP/deploy.tar.gz"

# 1. Create non-root dsr-web user & enforce exact permissions (Codex Addendum #1)
id -u dsr-web >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -M dsr-web
install -d -o root -g root -m 0755 /var/lib/dual-siderouter
install -d -o root -g dsr-web -m 0750 /var/lib/dual-siderouter/locks
if [ ! -e /var/lib/dual-siderouter/locks/cluster-op.lock ]; then
  : > /var/lib/dual-siderouter/locks/cluster-op.lock
fi
chown root:dsr-web /var/lib/dual-siderouter/locks/cluster-op.lock
chmod 0660 /var/lib/dual-siderouter/locks/cluster-op.lock

install -d -o dsr-web -g dsr-web -m 0700 /var/lib/dual-siderouter/web-state
install -d -o dsr-web -g dsr-web -m 0750 /var/log/dual-siderouter-web
install -d -o root -g dsr-web -m 0750 /etc/dual-siderouter
install -d -o dsr-web -g dsr-web -m 0700 /etc/dual-siderouter/keys
install -d -o root -g root -m 0755 /opt/dual-siderouter-web /opt/dual-siderouter-web/releases /opt/dual-siderouter-web/deploy

# 2. Install root helper & validate sudoers
install -o root -g root -m 0755 "$RTMP/deploy/dsr-web-helper" /usr/local/bin/dsr-web-helper
install -o root -g root -m 0440 "$RTMP/deploy/dsr-web.sudoers" /etc/sudoers.d/dsr-web
visudo -cf /etc/sudoers.d/dsr-web

# 3. Install backend + isolated Python venv
rm -rf /opt/dual-siderouter-web/backend.new
cp -R "$RTMP/backend" /opt/dual-siderouter-web/backend.new
chown -R root:root /opt/dual-siderouter-web/backend.new
chmod -R a+rX /opt/dual-siderouter-web/backend.new
rm -rf /opt/dual-siderouter-web/backend
mv /opt/dual-siderouter-web/backend.new /opt/dual-siderouter-web/backend
install -o root -g root -m 0755 "$RTMP/deploy/bundle_verify.py" /opt/dual-siderouter-web/deploy/bundle_verify.py

if [ ! -x /opt/dual-siderouter-web/venv/bin/uvicorn ]; then
  python3 -m venv /opt/dual-siderouter-web/venv
fi
/opt/dual-siderouter-web/venv/bin/pip install -q -r /opt/dual-siderouter-web/backend/requirements.txt

# 4. Verify & atomically swap frontend release
if [ "$HAS_LOCAL" -eq 1 ]; then
  FE_TAR="$RTMP/deploy/local-frontend.tar.gz"
  FE_SHA="$RTMP/deploy/local-frontend.tar.gz.sha256"
else
  CURL_OPTS=(--fail --silent --show-error --location --connect-timeout 15 --max-time 120)
  [ -n "$DL_PROXY" ] && CURL_OPTS+=(--proxy "$DL_PROXY")
  BASE_URL="https://github.com/Learner-Lee/dual-siderouter/releases/download/${FE_VER}"
  FE_TAR="$RTMP/dsr-web-frontend-${FE_VER}.tar.gz"
  FE_SHA="${FE_TAR}.sha256"
  curl "${CURL_OPTS[@]}" -o "$FE_TAR" "${BASE_URL}/dsr-web-frontend-${FE_VER}.tar.gz"
  curl "${CURL_OPTS[@]}" -o "$FE_SHA" "${BASE_URL}/dsr-web-frontend-${FE_VER}.tar.gz.sha256"
fi

TARGET_REL="/opt/dual-siderouter-web/releases/${FE_VER}-${REL}"
python3 /opt/dual-siderouter-web/deploy/bundle_verify.py \
  --bundle "$FE_TAR" \
  --sha256-file "$FE_SHA" \
  --extract-to "$TARGET_REL" \
  --swap-current /opt/dual-siderouter-web/current
chown -R root:root "$TARGET_REL"
chmod -R a+rX "$TARGET_REL"

# 5. Preserve existing web.env; seed example if absent
if [ ! -f /etc/dual-siderouter/web.env ]; then
  install -o root -g dsr-web -m 0640 "$RTMP/deploy/web.env.example" /etc/dual-siderouter/web.env
  echo "NOTE: Created /etc/dual-siderouter/web.env from template — set WEB_PASSWORD_HASH & WEB_ALLOWED_ORIGINS before starting dsr-web!"
fi

# 6. Logrotate & systemd service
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
systemctl enable dsr-web
if ! grep -q "CHANGE_ME" /etc/dual-siderouter/web.env; then
  systemctl restart dsr-web
fi

echo "=== WEB_SETUP_COMPLETE ==="
echo "Next steps:"
echo "  1. Enable zero-cert HTTPS via Tailscale Serve: tailscale serve --bg 8088"
echo "  2. Bind OpenWrt forced-command SSH key (/etc/dual-siderouter/keys/backup_ed25519) to /usr/local/bin/dsr-backup-agent.sh"
echo "  3. Optional Merlin router: bind router_ed25519 to /jffs/scripts/dsr-merlin-ro.sh"
REMOTE_BODY
} | ssh -o BatchMode=yes -o ConnectTimeout=20 "${MASTER_SSH}" \
    "bash -s -- '${RELEASE_ID}' '${FRONTEND_VERSION}' '${HAS_LOCAL_BUNDLE}' '${DL_PROXY}'"
