#!/usr/bin/env bash
# Shared helper library for dual-siderouter scripts.
# - Loads .env (or .env.example when USE_EXAMPLE_ENV=1)
# - Validates required environment variables
# - Renders ${VAR} templates safely via Python (no shell eval / sed escaping bugs)

set -euo pipefail

DSR_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DSR_REPO_ROOT="$(cd "${DSR_LIB_DIR}/../.." && pwd)"

load_dsr_env() {
  local env_file="${DSR_REPO_ROOT}/.env"
  if [ "${USE_EXAMPLE_ENV:-0}" = "1" ]; then
    env_file="${DSR_REPO_ROOT}/.env.example"
  fi
  if [ ! -f "$env_file" ]; then
    echo "ERROR: configuration file not found: ${env_file}" >&2
    echo "Hint: cp .env.example .env && edit .env" >&2
    exit 1
  fi
  set -a
  # shellcheck disable=SC1090
  . "$env_file"
  set +a
}

require_vars() {
  local missing=0
  local v
  for v in "$@"; do
    if [ -z "${!v:-}" ]; then
      echo "ERROR: required variable '${v}' is empty or unset in .env" >&2
      missing=1
    fi
  done
  if [ "$missing" -ne 0 ]; then
    exit 1
  fi
}

render_template() {
  local tmpl_path="$1"
  local out_path="$2"
  python3 - "$tmpl_path" "$out_path" <<'PYRENDER'
import os, re, sys

tmpl_path, out_path = sys.argv[1], sys.argv[2]
with open(tmpl_path, "r", encoding="utf-8") as f:
    text = f.read()

# Substitute ${VAR_NAME} only when VAR_NAME exists in environment; leave shell vars like ${1:-master} untouched
pattern = re.compile(r"\$\{([A-Z][A-Z0-9_]*)\}")

def repl(m):
    key = m.group(1)
    if key in os.environ:
        return os.environ[key]
    return m.group(0)

rendered = pattern.sub(repl, text)
os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write(rendered)
PYRENDER
}
