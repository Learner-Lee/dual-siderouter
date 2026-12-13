#!/usr/bin/env bash
# Shared helper library for dual-siderouter scripts.
# - Loads .env (or DSR_ENV_FILE / .env.example when USE_EXAMPLE_ENV=1)
# - Strictly validates .env types, subnet containment, VRRP priority math, & derives template vars
# - Rejects known placeholder values in --apply mode BEFORE opening SSH
# - Renders {{VAR}} templates safely via Python and fails fast on any unexpanded {{...}}
# - Shared build_master_mihomo_candidate() for both setup-master-ubuntu.sh and sync_mihomo_config.sh

set -euo pipefail

DSR_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DSR_REPO_ROOT="$(cd "${DSR_LIB_DIR}/../.." && pwd)"

load_dsr_env() {
  local env_file="${DSR_ENV_FILE:-${DSR_REPO_ROOT}/.env}"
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
  export MIHOMO_API_LISTEN="${MIHOMO_API_LISTEN:-127.0.0.1:9090}"
  export ENABLE_TAILSCALE_BYPASS="${ENABLE_TAILSCALE_BYPASS:-true}"
  export PROXY_DIRECT_IPS="${PROXY_DIRECT_IPS:-}"
  export TAILSCALE_STATIC_IPS="${TAILSCALE_STATIC_IPS:-}"
  export MIHOMO_AMD64_VARIANT="${MIHOMO_AMD64_VARIANT:-}"
  export DOWNLOAD_PROXY="${DOWNLOAD_PROXY:-}"
  export EXPECTED_PROXIES="${EXPECTED_PROXIES:-}"
  export BACKUP_SECONDARY_YAML_PATH="${BACKUP_SECONDARY_YAML_PATH:-}"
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

validate_dsr_env() {
  local derived
  derived="$(python3 - <<'PYVAL'
import ipaddress, os, re, shlex, sys

def fail(msg):
    raise SystemExit(f"ERROR: .env validation failed: {msg}")

def get(name, default=""):
    val = os.environ.get(name, default)
    if "\n" in val or "\r" in val:
        fail(f"{name} must not contain newlines")
    return val

lan_subnet_str = get("LAN_SUBNET")
try:
    net = ipaddress.IPv4Network(lan_subnet_str, strict=False)
except Exception as e:
    fail(f"LAN_SUBNET={lan_subnet_str!r} is not a valid IPv4 CIDR: {e}")

ips = {}
for k in ("MAIN_ROUTER_IP", "VIP", "MASTER_IP", "BACKUP_IP"):
    v = get(k)
    try:
        ip = ipaddress.IPv4Address(v)
    except Exception as e:
        fail(f"{k}={v!r} is not a valid IPv4 address: {e}")
    if ip not in net:
        fail(f"{k}={v} is outside LAN_SUBNET={net}")
    ips[k] = ip

if len(set(ips.values())) != 4:
    fail(f"MAIN_ROUTER_IP, VIP, MASTER_IP, and BACKUP_IP must all be distinct: { {k: str(v) for k, v in ips.items()} }")

try:
    vrid = int(get("VRRP_VRID"))
    if not (1 <= vrid <= 255):
        raise ValueError("out of 1..255")
except Exception as e:
    fail(f"VRRP_VRID invalid: {e}")

try:
    mprio = int(get("MASTER_PRIORITY"))
    bprio = int(get("BACKUP_PRIORITY"))
    if not (1 <= mprio <= 254 and 1 <= bprio <= 254):
        raise ValueError("priorities must be 1..254")
    if not (mprio > bprio):
        raise ValueError(f"MASTER_PRIORITY ({mprio}) must be > BACKUP_PRIORITY ({bprio})")
    if not (mprio - 60 < bprio):
        raise ValueError(f"MASTER_PRIORITY - 60 ({mprio - 60}) must be < BACKUP_PRIORITY ({bprio}) so weight -60 triggers failover")
except Exception as e:
    fail(f"VRRP priority invalid: {e}")

try:
    pdelay = int(get("MASTER_PREEMPT_DELAY"))
    if not (0 <= pdelay <= 1000):
        raise ValueError("out of 0..1000")
except Exception as e:
    fail(f"MASTER_PREEMPT_DELAY invalid: {e}")

iface_re = re.compile(r"^[A-Za-z0-9_.:-]+$")
for k in ("MASTER_IFACE", "BACKUP_IFACE"):
    v = get(k)
    if not iface_re.match(v):
        fail(f"{k}={v!r} contains invalid interface characters")

vpass = get("VRRP_AUTH_PASS")
if not vpass or len(vpass) > 8 or any(c.isspace() for c in vpass):
    fail("VRRP_AUTH_PASS must be 1..8 non-whitespace characters")

api_listen = get("MIHOMO_API_LISTEN", "127.0.0.1:9090")
if not re.match(r"^[A-Za-z0-9.:_-]+:[0-9]{1,5}$", api_listen):
    fail(f"MIHOMO_API_LISTEN={api_listen!r} must be host:port")

ts_bypass = get("ENABLE_TAILSCALE_BYPASS", "true").lower()
if ts_bypass not in ("true", "false"):
    fail(f"ENABLE_TAILSCALE_BYPASS must be 'true' or 'false', got {ts_bypass!r}")

def parse_ip_or_cidr_list(name):
    raw = get(name).strip()
    if not raw:
        return []
    out = []
    for item in raw.split(","):
        s = item.strip()
        if not s:
            continue
        try:
            if "/" in s:
                out.append(str(ipaddress.IPv4Network(s, strict=False)))
            else:
                out.append(str(ipaddress.IPv4Address(s)))
        except Exception as e:
            fail(f"{name} entry {s!r} is not a valid IPv4 address or CIDR: {e}")
    return out

proxy_ips = parse_ip_or_cidr_list("PROXY_DIRECT_IPS")
ts_ips = parse_ip_or_cidr_list("TAILSCALE_STATIC_IPS")

sec_path = get("BACKUP_SECONDARY_YAML_PATH").strip()
if sec_path:
    if not sec_path.startswith("/") or any(c.isspace() for c in sec_path):
        fail(f"BACKUP_SECONDARY_YAML_PATH={sec_path!r} must be an absolute path without whitespace")
    if sec_path == "/etc/openclash/config/custom.yaml":
        fail("BACKUP_SECONDARY_YAML_PATH must not duplicate /etc/openclash/config/custom.yaml")

proxy_el = f"        elements = {{ {', '.join(proxy_ips)} }}" if proxy_ips else "        # (no static entries configured)"
ts_el = f"        elements = {{ {', '.join(ts_ips)} }}" if ts_ips else "        # (no static entries configured)"

if ts_bypass == "true":
    ts_nat_iface = '        iifname "tailscale0" return\n        meta mark & 0xff0000 == 0x80000 return'
    ts_nat_out_mark = '        meta mark & 0xff0000 == 0x80000 return'
    ts_nat_bypass = '        ip daddr @tailscale_lan_v4 tcp dport 443 return\n        ip daddr @tailscale_dyn_v4 tcp dport 443 return'
    ts_tproxy_iface = '        iifname "tailscale0" return\n        meta mark & 0xff0000 == 0x80000 return'
    ts_tproxy_bypass = '        ip daddr @tailscale_lan_v4 udp dport 3478 return\n        ip daddr @tailscale_dyn_v4 udp dport 3478 return'
    mosdns_ts = """      # Tailscale domains: resolve directly & dynamically populate nftables bypass sets
      - matches: qname $tailscale_domains
        exec: $forward_local
      - matches:
          - qname $tailscale_domains
          - has_resp
        exec: nftset ip,mihomo_nat,tailscale_dyn_v4,ipv4_addr,32
      - matches:
          - qname $tailscale_domains
          - has_resp
        exec: nftset ip,mihomo,tailscale_dyn_v4,ipv4_addr,32
      - matches:
          - qname $tailscale_domains
          - has_resp
        exec: accept"""
else:
    ts_nat_iface = '        # Tailscale bypass disabled (ENABLE_TAILSCALE_BYPASS=false)'
    ts_nat_out_mark = '        # Tailscale bypass disabled'
    ts_nat_bypass = '        # Tailscale bypass disabled'
    ts_tproxy_iface = '        # Tailscale bypass disabled'
    ts_tproxy_bypass = '        # Tailscale bypass disabled'
    mosdns_ts = '      # Tailscale nftset disabled (ENABLE_TAILSCALE_BYPASS=false)'

exports = {
    "VIP_PREFIX": str(net.prefixlen),
    "PROXY_DIRECT_ELEMENTS_LINE": proxy_el,
    "TAILSCALE_STATIC_ELEMENTS_LINE": ts_el,
    "TAILSCALE_NAT_PREROUTING_IFACE_RULES": ts_nat_iface,
    "TAILSCALE_NAT_OUTPUT_MARK_RULES": ts_nat_out_mark,
    "TAILSCALE_NAT_BYPASS_RULES": ts_nat_bypass,
    "TAILSCALE_TPROXY_PREROUTING_IFACE_RULES": ts_tproxy_iface,
    "TAILSCALE_TPROXY_BYPASS_RULES": ts_tproxy_bypass,
    "MOSDNS_TAILSCALE_RULES": mosdns_ts,
}
for k, v in exports.items():
    print(f"export {k}={shlex.quote(v)}")
PYVAL
)"
  eval "$derived"
}

reject_placeholders_for_apply() {
  local yaml_file="${1:-}"
  python3 - "$yaml_file" <<'PYPH'
import os, re, sys

yaml_file = sys.argv[1]
bad_hits = []

vpass = os.environ.get("VRRP_AUTH_PASS", "")
if vpass == "dsrHA52x" or "CHANGE_ME" in vpass:
    bad_hits.append("VRRP_AUTH_PASS still uses default placeholder 'dsrHA52x'")

for k in ("PROXY_DIRECT_IPS", "TAILSCALE_STATIC_IPS"):
    val = os.environ.get(k, "")
    for ph in ("203.0.113.", "198.51.100.", "192.0.2."):
        if ph in val:
            bad_hits.append(f"{k} still contains RFC-5737 example IP ({ph}x)")

if yaml_file and os.path.isfile(yaml_file):
    with open(yaml_file, "r", encoding="utf-8") as f:
        txt = f.read()
    for pat in ("CHANGE_ME", "YOUR_UUID", "YOUR_REALITY", "REPLACE_WITH_", "example.com", "example.org"):
        if pat in txt:
            bad_hits.append(f"{yaml_file} still contains placeholder '{pat}'")

if bad_hits:
    raise SystemExit("ERROR: refusing --apply with unedited placeholder values:\n  - " + "\n  - ".join(bad_hits))
PYPH
}

render_template() {
  local tmpl_path="$1"
  local out_path="$2"
  python3 - "$tmpl_path" "$out_path" <<'PYRENDER'
import os, re, sys

tmpl_path, out_path = sys.argv[1], sys.argv[2]
with open(tmpl_path, "r", encoding="utf-8") as f:
    text = f.read()

pattern = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")
missing = []

def repl(m):
    key = m.group(1)
    if key in os.environ:
        return os.environ[key]
    missing.append(key)
    return m.group(0)

rendered = pattern.sub(repl, text)
if missing:
    raise SystemExit(f"ERROR: unexpanded template placeholder(s) in {tmpl_path}: {sorted(set(missing))}")
if "{{" in rendered or "}}" in rendered:
    raise SystemExit(f"ERROR: malformed template delimiters remain in {tmpl_path}")

os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
with open(out_path, "w", encoding="utf-8") as f:
    f.write(rendered)
PYRENDER
}

build_master_mihomo_candidate() {
  local src_path="$1"
  local dst_path="$2"
  python3 - "$src_path" "$dst_path" "${EXPECTED_PROXIES:-}" "${MIHOMO_API_LISTEN:-127.0.0.1:9090}" <<'PYBUILD'
import re, sys
try:
    import yaml
except ImportError as e:
    raise SystemExit(f"ERROR: PyYAML is required locally: {e}")

src_path, dst_path, expected_csv, api_listen = sys.argv[1], sys.argv[2], sys.argv[3].strip(), sys.argv[4].strip()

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

header = f"""port: 7890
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
keep-alive-idle: 600
keep-alive-interval: 15
external-controller: {api_listen}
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
PYBUILD
}

sha256_file() {
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  else
    sha256sum "$1" | awk '{print $1}'
  fi
}
