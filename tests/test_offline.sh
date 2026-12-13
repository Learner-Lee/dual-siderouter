#!/usr/bin/env bash
# ==============================================================================
# 100% Offline Regression Suite for dual-siderouter (zero SSH / zero network)
# Uses explicit `if ...: raise SystemExit(...)` (NEVER Python `assert`) so all
# checks remain enforced even under `python3 -O` / `PYTHONOPTIMIZE=1`.
# ==============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
echo "=== dual-siderouter Offline Regression Suite ==="

# 1. Shell syntax checks on all scripts
for shfile in \
  "${REPO_ROOT}/scripts/lib/common.sh" \
  "${REPO_ROOT}/scripts/setup-master-ubuntu.sh" \
  "${REPO_ROOT}/scripts/setup-backup-openwrt.sh" \
  "${REPO_ROOT}/scripts/sync_mihomo_config.sh" \
  "${REPO_ROOT}/tests/test_offline.sh"; do
  bash -n "$shfile"
done
echo "[PASS] bash -n syntax check on all scripts"

# 2. CLI safety guards across ALL 3 entry scripts (--example --apply & --dry-run --apply)
for s in setup-master-ubuntu.sh setup-backup-openwrt.sh sync_mihomo_config.sh; do
  if "${REPO_ROOT}/scripts/${s}" --example --apply >/dev/null 2>&1; then
    echo "FAIL: ${s} allowed --example --apply" >&2; exit 1
  fi
  if "${REPO_ROOT}/scripts/${s}" --dry-run --apply >/dev/null 2>&1; then
    echo "FAIL: ${s} allowed --dry-run --apply" >&2; exit 1
  fi
done
echo "[PASS] --example --apply and --dry-run --apply rejected on all 3 scripts"

# 3. Default --example --dry-run checks (normal & PYTHONOPTIMIZE=1)
"${REPO_ROOT}/scripts/setup-master-ubuntu.sh" --example --dry-run >/dev/null
"${REPO_ROOT}/scripts/setup-backup-openwrt.sh" --example --dry-run >/dev/null
"${REPO_ROOT}/scripts/sync_mihomo_config.sh" --example --dry-run >/dev/null
PYTHONOPTIMIZE=1 "${REPO_ROOT}/scripts/sync_mihomo_config.sh" --example --dry-run >/dev/null
echo "[PASS] All 3 scripts pass --example --dry-run (including PYTHONOPTIMIZE=1)"

# 4. Deep Python-driven offline tests (zero `assert` — works under python3 -O!)
python3 -O - "${REPO_ROOT}" <<'PYTEST'
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, textwrap
import yaml

repo = sys.argv[1]
sync_script = os.path.join(repo, "scripts/sync_mihomo_config.sh")
master_script = os.path.join(repo, "scripts/setup-master-ubuntu.sh")
backup_script = os.path.join(repo, "scripts/setup-backup-openwrt.sh")

def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL: {msg}")

def run(cmd, env=None, input_text=None):
    return subprocess.run(cmd, env=env, input=input_text, text=True, capture_output=True)

tmp = tempfile.mkdtemp(prefix="dsr-offline-")
try:
    # -------------------------------------------------------------------------
    # 4a. Placeholder rejection in --apply mode (before any SSH!)
    # -------------------------------------------------------------------------
    ph_env = os.path.join(tmp, "ph.env")
    with open(os.path.join(repo, ".env.example"), "r", encoding="utf-8") as f:
        env_txt = f.read()
    with open(ph_env, "w", encoding="utf-8") as f:
        f.write(env_txt.replace('SRC_YAML="configs/custom.yaml"', f'SRC_YAML="{os.path.join(repo, "configs/custom.example.yaml")}"'))
    for label, sc in [("master", master_script), ("backup", backup_script), ("sync", sync_script)]:
        r = run([sc, "--apply"], env=dict(os.environ, DSR_ENV_FILE=ph_env))
        check(r.returncode != 0 and "refusing --apply with unedited placeholder values" in r.stderr,
              f"{label} did not reject placeholders in --apply: rc={r.returncode} err={r.stderr}")
    print("[PASS] Placeholder VRRP_AUTH_PASS / RFC-5737 / YAML secrets rejected in --apply on all 3 scripts")

    # -------------------------------------------------------------------------
    # 4b. Custom non-192.168.50.x /23 subnet, ens18, empty IP lists, Tailscale=false
    # -------------------------------------------------------------------------
    custom_env = os.path.join(tmp, "custom23.env")
    custom_yaml = os.path.join(tmp, "real_custom.yaml")
    with open(custom_yaml, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent("""\
            port: 7890
            dns:
              enable: true
              enhanced-mode: redir-host
            proxies: # trailing comment test
              - {name: Real-Node-1, type: vless, server: 198.18.1.10, port: 443}
            proxy-groups:
              - name: Proxy
                type: select
                proxies: [Real-Node-1, DIRECT]
            rule-providers: # trailing comment test
              direct:
                type: file
                behavior: domain
                path: /etc/openclash/rule_provider/direct.yaml
            rules:
              - MATCH,Proxy
        """))

    with open(custom_env, "w", encoding="utf-8") as f:
        f.write(textwrap.dedent(f"""\
            LAN_SUBNET="10.20.0.0/23"
            MAIN_ROUTER_IP="10.20.0.1"
            VIP="10.20.1.2"
            VRRP_VRID="77"
            VRRP_AUTH_PASS="Pr0dKey9"
            MASTER_IP="10.20.0.210"
            MASTER_IFACE="ens18"
            MASTER_SSH="root@10.20.0.210"
            MASTER_PRIORITY="150"
            MASTER_PREEMPT_DELAY="30"
            MIHOMO_API_LISTEN="127.0.0.1:9090"
            BACKUP_IP="10.20.0.3"
            BACKUP_IFACE="br-lan"
            BACKUP_SSH="root@10.20.0.3"
            BACKUP_PRIORITY="100"
            MIHOMO_VERSION="v1.19.10"
            MOSDNS_VERSION="v5.3.3"
            HEALTH_PROBE_DOMAIN="health.home.arpa"
            PROXY_DIRECT_IPS=""
            ENABLE_TAILSCALE_BYPASS="false"
            TAILSCALE_STATIC_IPS=""
            SRC_YAML="{custom_yaml}"
        """))

    # Render all templates with custom /23 env via common.sh
    render_dir = os.path.join(tmp, "rendered")
    os.makedirs(render_dir)
    render_sh = textwrap.dedent(f"""\
        set -euo pipefail
        export DSR_ENV_FILE="{custom_env}"
        . "{repo}/scripts/lib/common.sh"
        load_dsr_env
        validate_dsr_env
        render_template "{repo}/configs/nftables.conf.tmpl" "{render_dir}/nft.conf"
        render_template "{repo}/configs/mosdns.yaml.tmpl" "{render_dir}/mosdns.yaml"
        render_template "{repo}/configs/keepalived/master.conf.tmpl" "{render_dir}/ka-master.conf"
        render_template "{repo}/configs/keepalived/backup.conf.tmpl" "{render_dir}/ka-backup.conf"
        DSR_NODE_ROLE="master" render_template "{repo}/scripts/chk_side_router.sh.tmpl" "{render_dir}/chk-master.sh"
        DSR_NODE_ROLE="backup" render_template "{repo}/scripts/chk_side_router.sh.tmpl" "{render_dir}/chk-backup.sh"
        render_template "{repo}/scripts/ha-status.sh.tmpl" "{render_dir}/ha-status.sh"
        build_master_mihomo_candidate "{custom_yaml}" "{render_dir}/mihomo-master.yaml"
    """)
    r = run(["bash", "-c", render_sh])
    check(r.returncode == 0, f"custom /23 render failed: {r.stderr}")

    nft_txt = open(f"{render_dir}/nft.conf").read()
    ka_m = open(f"{render_dir}/ka-master.conf").read()
    ka_b = open(f"{render_dir}/ka-backup.conf").read()
    mos_txt = open(f"{render_dir}/mosdns.yaml").read()
    chk_m = open(f"{render_dir}/chk-master.sh").read()
    chk_b = open(f"{render_dir}/chk-backup.sh").read()
    mih_cfg = yaml.safe_load(open(f"{render_dir}/mihomo-master.yaml"))
    mos_cfg = yaml.safe_load(mos_txt)

    check(mih_cfg.get("keep-alive-idle") == 600 and mih_cfg.get("keep-alive-interval") == 15,
          f"master mihomo missing keep-alive 600/15: {mih_cfg.get('keep-alive-idle')}/{mih_cfg.get('keep-alive-interval')}")
    check("external-ui" not in mih_cfg, "master mihomo should not force external-ui by default")

    plugins_by_tag = {p.get("tag"): p for p in mos_cfg.get("plugins", [])}
    check(plugins_by_tag["lazy_cache"]["args"].get("lazy_cache_ttl") == 86400, "mosdns lazy_cache_ttl != 86400")
    rem_ups = plugins_by_tag["forward_remote"]["args"].get("upstreams", [])
    rem_addrs = {u.get("addr") for u in rem_ups}
    check(rem_addrs == {"tls://8.8.8.8", "tls://1.1.1.1"}, f"mosdns forward_remote addrs mismatch: {rem_addrs}")
    check(all(u.get("socks5") == "127.0.0.1:7891" and u.get("enable_pipeline") is False for u in rem_ups),
          f"mosdns forward_remote socks5/enable_pipeline mismatch: {rem_ups}")
    seq_execs = [s.get("exec") for s in plugins_by_tag["main_sequence"]["args"]]
    check(seq_execs.index("$local_hosts") < seq_execs.index("$lazy_cache"),
          "mosdns local_hosts must run before lazy_cache")

    check("10.20.1.2/23 dev ens18" in ka_m and "chk_keepalived_master.sh" in ka_m and "init_fail" in ka_m,
          "master keepalived missing /23 VIP_PREFIX, ens18, chk_keepalived_master.sh, or init_fail")
    check("10.20.1.2/23 dev br-lan" in ka_b, "backup keepalived missing /23 VIP_PREFIX or br-lan")
    check("elements = {  }" not in nft_txt and "elements = {}" not in nft_txt, "empty elements block leaked into nft.conf")
    check("tproxy to :7895 accept" in nft_txt and "tproxy ip to 127.0.0.1:7895" not in nft_txt, "nftables TPROXY syntax incorrect")
    check("socket transparent 1 meta mark set 0x1 accept" in nft_txt, "missing socket transparent 1 rule")
    check("udp dport 53 return" in nft_txt, "missing udp dport 53 return before TPROXY")
    check("chain forward {" in nft_txt and "tcp flags syn tcp option maxseg size set rt mtu" in nft_txt,
          "nftables missing forward chain TCPMSS clamping")
    check("Tailscale bypass disabled" in nft_txt and "tcp dport 443 return" not in nft_txt, "ENABLE_TAILSCALE_BYPASS=false not honored in nftables")
    check("Tailscale nftset disabled" in mos_txt and "nftset ip,mihomo_nat" not in mos_txt, "ENABLE_TAILSCALE_BYPASS=false not honored in mosdns")
    check('NODE_ROLE="master"' in chk_m and 'NODE_ROLE="backup"' in chk_b, "chk_side_router.sh role baking failed")
    check("via ${MAIN_ROUTER_IP}" in chk_m and "nft list table ip mihomo_nat" in chk_m, "chk_side_router.sh missing mandatory checks")
    print("[PASS] Custom /23 subnet, ens18/br-lan, empty IP sets, ENABLE_TAILSCALE_BYPASS=false & TPROXY fixes verified")

    # -------------------------------------------------------------------------
    # 4c. Rendered chk_side_router.sh role behavior (master MUST fail if nft table missing!)
    # -------------------------------------------------------------------------
    sim_chk_bin = os.path.join(tmp, "chk_bin")
    os.makedirs(sim_chk_bin)
    def mkstub(p, body):
        with open(p, "w") as f: f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, 0o755)
    mkstub(f"{sim_chk_bin}/ip", 'echo "default via 10.20.0.1 dev ens18"')
    mkstub(f"{sim_chk_bin}/ping", 'exit 0')
    mkstub(f"{sim_chk_bin}/dig", 'echo "10.20.1.2"')
    mkstub(f"{sim_chk_bin}/curl", 'echo "200"')
    mkstub(f"{sim_chk_bin}/ss", 'echo "LISTEN 0 128 0.0.0.0:7892 0.0.0.0:*"')
    mkstub(f"{sim_chk_bin}/nft", 'exit 1')  # Simulate missing mihomo_nat table!
    # Patch /proc/sys/net/ipv4/ip_forward path for macOS test
    ipfwd_file = os.path.join(tmp, "ip_forward")
    with open(ipfwd_file, "w") as f: f.write("1\n")
    chk_m_test = os.path.join(tmp, "chk-master-test.sh")
    chk_b_test = os.path.join(tmp, "chk-backup-test.sh")
    open(chk_m_test, "w").write(chk_m.replace("/proc/sys/net/ipv4/ip_forward", ipfwd_file))
    open(chk_b_test, "w").write(chk_b.replace("/proc/sys/net/ipv4/ip_forward", ipfwd_file))
    os.chmod(chk_m_test, 0o755); os.chmod(chk_b_test, 0o755)

    chk_env = dict(os.environ, PATH=sim_chk_bin + ":" + os.environ["PATH"])
    r_m = run([chk_m_test], env=chk_env)
    r_b = run([chk_b_test], env=chk_env)
    check(r_m.returncode != 0, "master chk_side_router.sh MUST fail when nft table is missing!")
    check(r_b.returncode == 0, f"backup chk_side_router.sh should pass without nft table: {r_b.stderr}")
    mkstub(f"{sim_chk_bin}/nft", 'exit 0')
    r_m_ok = run([chk_m_test], env=chk_env)
    check(r_m_ok.returncode == 0, f"master chk_side_router.sh should pass when nft tables exist: {r_m_ok.stderr}")
    r_m_verb = run([chk_m_test, "--verbose"], env=chk_env)
    check(r_m_verb.returncode == 0 and "CHECK_DEFAULT_ROUTE=PASS" in r_m_verb.stdout and "CHECK_NFT_MIHOMO_NAT=PASS" in r_m_verb.stdout,
          f"chk_side_router.sh --verbose failed: {r_m_verb.stdout}")
    print("[PASS] Role-baked chk_side_router.sh enforces mandatory nftables check on master only & --verbose works")

    # -------------------------------------------------------------------------
    # 4d. Mixed IPv4 + IPv6 CN CIDR filter test (extracted from setup-master-ubuntu.sh)
    # -------------------------------------------------------------------------
    master_src = open(master_script, "r", encoding="utf-8").read()
    m_pycn = re.search(r"python3 - \"\$RTMP/cn_raw\.txt\" \"\$RTMP/china_v4\.elements\" \"\$RTMP/geoip_cn\.txt\" <<'PYCN'\n(.*?)\nPYCN", master_src, re.S)
    check(m_pycn is not None, "PYCN block not found in setup-master-ubuntu.sh")
    cn_raw = os.path.join(tmp, "cn_raw.txt")
    cn_nft = os.path.join(tmp, "china_v4.elements")
    cn_geo = os.path.join(tmp, "geoip_cn.txt")
    with open(cn_raw, "w") as f:
        f.write("# comment\n1.0.1.0/24\n2400:3200::/32\n223.5.5.0/24\nnot-an-ip\n")
    r = run(["python3", "-O", "-", cn_raw, cn_nft, cn_geo], input_text=m_pycn.group(1))
    check(r.returncode == 0 and "CN_IPV4_CIDRS_READY count=2" in r.stdout, f"PYCN filter failed: {r.stdout} {r.stderr}")
    nft_el = open(cn_nft).read()
    check(nft_el.startswith("elements = {\n") and "2400:3200" not in nft_el and "1.0.1.0/24," in nft_el and "223.5.5.0/24\n}" in nft_el,
          f"invalid china_v4.elements format:\n{nft_el}")
    print("[PASS] Mixed IPv4 + IPv6 CN CIDR filter drops IPv6 & emits valid nftables elements block")

    # -------------------------------------------------------------------------
    # 4e. Strict PyYAML secret extraction, round-trip & invalid-input rejection
    # -------------------------------------------------------------------------
    sync_src = open(sync_script, "r", encoding="utf-8").read()
    m_pyinj = re.search(r"python3 - /etc/mihomo/config\.yaml \"\$RTMP/candidate\.yaml\" <<'PYINJ'\n(.*?)\nPYINJ", sync_src, re.S)
    check(m_pyinj is not None, "PYINJ block not found in sync_mihomo_config.sh")
    pyinj = m_pyinj.group(1)

    for label, ytxt, exp in [
        ("quoted", 'port: 7890\nsecret: "demo-1" # note\n', "demo-1"),
        ("single", "port: 7890\nsecret: 'x''y/z&1' # note\n", "x'y/z&1"),
        ("special", 'port: 7890\nsecret: "a/b&c\\\\d\'e\\"f"\n', "a/b&c\\d'e\"f"),
    ]:
        cur = os.path.join(tmp, f"cur_{label}.yaml")
        cand = os.path.join(tmp, f"cand_{label}.yaml")
        open(cur, "w").write(ytxt)
        open(cand, "w").write('port: 7890\nsecret: "__KEEP_SECRET__"\n')
        r = run(["python3", "-O", "-", cur, cand], input_text=pyinj)
        check(r.returncode == 0, f"PYINJ {label} failed: {r.stderr}")
        got = yaml.safe_load(open(cand)).get("secret")
        check(got == exp, f"PYINJ {label}: got {got!r} != {exp!r}")

    for label, ytxt in [
        ("missing", "port: 7890\n"),
        ("empty", 'port: 7890\nsecret: ""\n'),
        ("int", "port: 7890\nsecret: 12345\n"),
        ("duplicate", 'port: 7890\nsecret: "a"\nsecret: "b"\n'),
    ]:
        cur = os.path.join(tmp, f"bad_{label}.yaml")
        cand = os.path.join(tmp, f"badcand_{label}.yaml")
        open(cur, "w").write(ytxt)
        open(cand, "w").write('port: 7890\nsecret: "__KEEP_SECRET__"\n')
        r = run(["python3", "-O", "-", cur, cand], input_text=pyinj)
        check(r.returncode != 0, f"PYINJ bad {label} should have failed")
    print("[PASS] Strict PyYAML UniqueKeyLoader secret round-trip & invalid-input rejection")

    # -------------------------------------------------------------------------
    # 4f. Mock-SSH shared cluster lock, VIP detection, rolling order & STATE_UNCERTAIN
    # -------------------------------------------------------------------------
    mock_bin = os.path.join(tmp, "mock_bin")
    os.makedirs(mock_bin)
    mock_ssh = os.path.join(mock_bin, "ssh")
    with open(mock_ssh, "w") as f:
        f.write(textwrap.dedent("""\
            #!/usr/bin/env python3
            import json, os, sys
            args = sys.argv[1:]
            i = 0
            while i < len(args) and args[i].startswith("-"):
                i += 2 if args[i] == "-o" else 1
            host = args[i]
            cmd = " ".join(args[i+1:])
            st_path = os.environ["MOCK_SSH_STATE"]
            st = json.load(open(st_path))
            node = "MASTER" if "10.20.0.210" in host else "BACKUP"
            if "cluster-op.lock" in cmd:
                mode = st.get("lock_mode", "OK")
                if mode == "BUSY":
                    sys.stdout.write("LOCK_BUSY\\n")
                    sys.stdout.flush()
                    sys.exit(10)
                if mode == "MAINT":
                    sys.stdout.write("MAINTENANCE_ACTIVE\\n")
                    sys.stdout.flush()
                    sys.exit(11)
                sys.stdout.write("LOCK_ACQUIRED\\n")
                sys.stdout.flush()
                if mode == "DROP_IMMEDIATELY":
                    sys.exit(1)
                pings = 0
                while True:
                    raw_line = sys.stdin.readline()
                    if not raw_line:
                        break
                    w = raw_line.strip()
                    if w == "PING":
                        pings += 1
                        if mode == "DROP_ON_SECOND_PING" and pings >= 2:
                            cur_st = json.load(open(st_path))
                            cur_st["op_state"] = "uncertain"
                            json.dump(cur_st, open(st_path, "w"))
                            sys.exit(1)
                        sys.stdout.write("PONG\\n")
                        sys.stdout.flush()
                    elif w == "DONE":
                        if mode == "DROP_ON_DONE":
                            sys.exit(1)
                        cur_st = json.load(open(st_path))
                        cur_st["op_state"] = "completed"
                        json.dump(cur_st, open(st_path, "w"))
                        sys.stdout.write("DONE_OK\\n")
                        sys.stdout.flush()
                        break
                sys.exit(0)
            if "ip -4 addr show" in cmd:
                idx = st["idx"][node]
                st["idx"][node] = idx + 1
                item = st["probes"][node][min(idx, len(st["probes"][node])-1)]
                st["log"].append(f"PROBE:{node}")
                json.dump(st, open(st_path, "w"))
                if isinstance(item, dict):
                    sys.stdout.write(item.get("out", ""))
                    sys.exit(item.get("rc", 0))
                sys.stdout.write(item + "\\n")
                sys.exit(0)
            _ = sys.stdin.read()
            st["log"].append(f"DEPLOY:{node}")
            json.dump(st, open(st_path, "w"))
            sys.exit(0)
        """))
    os.chmod(mock_ssh, 0o755)

    def run_mock(p_m, p_b, lock_mode="OK"):
        st_path = os.path.join(tmp, "st.json")
        json.dump({"probes": {"MASTER": p_m, "BACKUP": p_b}, "idx": {"MASTER": 0, "BACKUP": 0}, "log": [], "lock_mode": lock_mode}, open(st_path, "w"))
        env = dict(os.environ, PATH=mock_bin + ":" + os.environ["PATH"], MOCK_SSH_STATE=st_path, DSR_ENV_FILE=custom_env)
        r = run([sync_script, "--apply"], env=env)
        deploys = [x.split(":")[1] for x in json.load(open(st_path))["log"] if x.startswith("DEPLOY:")]
        return r, deploys

    r, d = run_mock(["HAS_VIP", "HAS_VIP", "HAS_VIP"], ["NO_VIP", "NO_VIP", "NO_VIP"])
    check(r.returncode == 0 and d == ["BACKUP", "MASTER"], f"normal rolling failed: {r.stderr} {d}")

    r, d = run_mock(["HAS_VIP"], ["NO_VIP"], lock_mode="BUSY")
    check(r.returncode != 0 and d == [] and "held by another operation" in r.stderr, f"LOCK_BUSY not rejected: {r.stderr}")

    r, d = run_mock(["HAS_VIP"], ["NO_VIP"], lock_mode="MAINT")
    check(r.returncode != 0 and d == [] and "maintenance sentinel" in r.stderr, f"MAINTENANCE_ACTIVE not rejected: {r.stderr}")

    r, d = run_mock(["HAS_VIP", "HAS_VIP"], ["NO_VIP", "NO_VIP"], lock_mode="DROP_IMMEDIATELY")
    check(r.returncode != 0 and d == [] and "STATE_UNCERTAIN" in r.stderr, f"Lock channel drop did not trigger STATE_UNCERTAIN: {r.stderr}")

    r, d = run_mock(["HAS_VIP", "HAS_VIP", "HAS_VIP"], ["NO_VIP", "NO_VIP", "NO_VIP"], lock_mode="DROP_ON_SECOND_PING")
    check(r.returncode != 0 and d == ["BACKUP"] and "STATE_UNCERTAIN" in r.stderr, f"PING drop between nodes did not halt active deploy: {r.stderr} {d}")

    r, d = run_mock(["HAS_VIP", "HAS_VIP", "HAS_VIP"], ["NO_VIP", "NO_VIP", "NO_VIP"], lock_mode="DROP_ON_DONE")
    check(r.returncode != 0 and "STATE_UNCERTAIN" in r.stderr and "ROLLING SYNC COMPLETE" not in r.stdout,
          f"Missing DONE_OK ACK did not fail with STATE_UNCERTAIN: rc={r.returncode} out={r.stdout} err={r.stderr}")

    # Scenario 9b: Execute REAL remote lock protocol logic from sync_mihomo_config.sh locally!
    m_rcmd = re.search(r"local remote_cmd\n(.*?)\n\s*# Background keepalive SSH", sync_src, re.S)
    check(m_rcmd is not None, "Could not extract remote_cmd from sync_mihomo_config.sh")
    real_lock_sim = os.path.join(tmp, "real_lock_sim")
    os.makedirs(real_lock_sim)
    # Stub flock on macOS (uses real Python fcntl.flock)
    flock_stub = os.path.join(mock_bin, "flock")
    with open(flock_stub, "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(flock_stub, 0o755)
    real_op_state = os.path.join(real_lock_sim, "op_state.json")
    real_lock_file = os.path.join(real_lock_sim, "cluster-op.lock")
    real_sentinel = os.path.join(real_lock_sim, "maintenance")
    real_legacy = os.path.join(real_lock_sim, "legacy_maint")
    builder_sh = (
        f'CLUSTER_LOCK_FILE="{real_lock_file}"\n'
        f'MAINTENANCE_SENTINEL="{real_sentinel}"\n'
        f'LEGACY_SENTINEL="{real_legacy}"\n'
        f'WEB_OP_STATE_FILE="{real_op_state}"\n'
        f'RELEASE_ID="rel-real-1"\n'
        + m_rcmd.group(1).replace("local remote_cmd", "remote_cmd=''")
        + '\nprintf "%s" "$remote_cmd"\n'
    )
    rcmd_out = run(["bash", "-c", builder_sh]).stdout
    env_lock = dict(os.environ, PATH=mock_bin + ":" + os.environ["PATH"])
    # 1) Normal PING -> PONG -> DONE -> DONE_OK -> op_state.json == completed
    r_rl = run(["sh", "-c", rcmd_out], env=env_lock, input_text="PING\nDONE\n")
    check(r_rl.returncode == 0 and "LOCK_ACQUIRED" in r_rl.stdout and "PONG" in r_rl.stdout and "DONE_OK" in r_rl.stdout,
          f"Real remote lock protocol normal flow failed: {r_rl.stdout} {r_rl.stderr}")
    check(json.load(open(real_op_state))["status"] == "completed", "Real lock protocol did not write completed")
    # 2) Unexpected EOF before DONE -> real script writes status == uncertain!
    r_rl2 = run(["sh", "-c", rcmd_out], env=env_lock, input_text="PING\n")
    check(json.load(open(real_op_state))["status"] == "uncertain",
          f"Real lock protocol did not write uncertain on channel drop: {open(real_op_state).read()}")
    # 3) Subsequent lock attempt sees status == uncertain and rejects WEB_OP_BLOCKED:BLOCKED:uncertain!
    r_rl3 = run(["sh", "-c", rcmd_out], env=env_lock, input_text="")
    check(r_rl3.returncode == 12 and "WEB_OP_BLOCKED:BLOCKED:uncertain" in r_rl3.stdout,
          f"Real lock protocol did not block on uncertain op_state: rc={r_rl3.returncode} out={r_rl3.stdout}")
    # 4) op_state.json write failure (unwritable dir) -> WRITE_STATE_FAILED & never LOCK_ACQUIRED!
    bad_op_state = os.path.join(real_lock_sim, "nonexistent_dir/op_state.json")
    os.unlink(real_op_state)
    rcmd_bad = rcmd_out.replace(real_op_state, bad_op_state).replace('mkdir -p "$(dirname "$LOCK_FILE")" "$(dirname "$OP_STATE")"', 'mkdir -p "$(dirname "$LOCK_FILE")"')
    r_rl4 = run(["sh", "-c", rcmd_bad], env=env_lock, input_text="")
    check(r_rl4.returncode == 13 and "WRITE_STATE_FAILED" in r_rl4.stdout and "LOCK_ACQUIRED" not in r_rl4.stdout,
          f"Real lock protocol did not fail fast on op_state write error: rc={r_rl4.returncode} out={r_rl4.stdout}")

    r, d = run_mock(["HAS_VIP"], ["HAS_VIP"])
    check(r.returncode != 0 and d == [] and "SPLIT-BRAIN" in r.stderr, "split-brain not aborted")

    r, d = run_mock([{"rc": 3, "out": ""}], ["HAS_VIP"])
    check(r.returncode != 0 and d == [] and "UNKNOWN / unreachable" in r.stderr, "grep/ssh error rc=3 not aborted")

    r, d = run_mock(["HAS_VIP", "NO_VIP"], ["NO_VIP", "HAS_VIP"])
    check(r.returncode != 0 and d == ["BACKUP"], "role flip did not abort before active holder")

    r, d = run_mock(["HAS_VIP", "HAS_VIP", "NO_VIP"], ["NO_VIP", "NO_VIP", "HAS_VIP"])
    check(r.returncode != 0 and d == ["BACKUP", "MASTER"] and "STATE_UNCERTAIN" in r.stderr, "final role flip did not report STATE_UNCERTAIN")
    print("[PASS] Mock-SSH shared flock, maintenance rejection, lock-drop STATE_UNCERTAIN, VIP & rolling order")

    # -------------------------------------------------------------------------
    # 4g. Actual offline Master rollback simulation (health fail -> MASTER_ROLLBACK_OK / FAILED)
    # -------------------------------------------------------------------------
    m_rm = re.search(r"cat <<'REMOTE_MASTER_BODY'\n(.*?)\nREMOTE_MASTER_BODY", sync_src, re.S)
    check(m_rm is not None, "REMOTE_MASTER_BODY not found")
    rm_body = m_rm.group(1)

    def sim_master_rb(fail_rb_restart=False):
        sim = tempfile.mkdtemp(dir=tmp, prefix="sim-m-")
        sbin = os.path.join(sim, "bin")
        os.makedirs(sbin)
        for sub in ("etc/mihomo", "root/router-backups", "usr/local/bin", "tmp"):
            os.makedirs(os.path.join(sim, sub))
        cfg = os.path.join(sim, "etc/mihomo/config.yaml")
        open(cfg, "w").write('port: 7890\nsecret: "orig-keep-secret"\nmode: rule\n')
        cand_b = b'port: 7890\nsecret: "__KEEP_SECRET__"\nmode: rule\n# NEW_VER\n'
        open(os.path.join(sim, "tmp/candidate.yaml"), "wb").write(cand_b)
        exp_sha = hashlib.sha256(cand_b).hexdigest()

        mkstub(f"{sbin}/sha256sum", 'shasum -a 256 "$@"')
        mkstub(f"{sbin}/sleep", 'exit 0')
        mkstub(f"{sbin}/chown", 'exit 0')
        mkstub(f"{sbin}/su", 'exit 0')
        rcnt = f"{sim}/rcnt"
        mkstub(f"{sbin}/systemctl", f'c=$(cat "{rcnt}" 2>/dev/null || echo 0); c=$((c+1)); echo "$c" > "{rcnt}"; [ "$c" -ge 2 ] && [ "{1 if fail_rb_restart else 0}" -eq 1 ] && exit 1; exit 0')
        mkstub(f"{sim}/usr/local/bin/chk_side_router.sh", f'c=$(cat "{rcnt}" 2>/dev/null || echo 0); [ "$c" -eq 1 ] && exit 1; exit 0')

        body = rm_body
        for pfx in ("/etc/mihomo", "/root/router-backups", "/usr/local/bin"):
            body = body.replace(pfx, sim + pfx)
        harness = f'set -euo pipefail\nREL="r1"\nEXP_SHA="{exp_sha}"\nRTMP="{sim}/tmp"\nSTAGE_CFG="{sim}/etc/mihomo/.config.yaml.new.r1"\ntrap \'rm -f "$STAGE_CFG"\' EXIT\n' + body
        r = run(["bash", "-c", harness], env=dict(os.environ, PATH=sbin + ":" + os.environ["PATH"]))
        return r, open(cfg).read()

    r, cfg_after = sim_master_rb(fail_rb_restart=False)
    check(r.returncode == 1 and "MASTER_ROLLBACK_OK" in r.stderr and "NEW_VER" not in cfg_after and "orig-keep-secret" in cfg_after,
          f"Master rollback OK simulation failed: {r.stderr}")
    r, _ = sim_master_rb(fail_rb_restart=True)
    check(r.returncode == 1 and "MASTER_ROLLBACK_FAILED" in r.stderr,
          f"Master rollback FAILED simulation failed: {r.stderr}")
    print("[PASS] Offline Master rollback verification (MASTER_ROLLBACK_OK & MASTER_ROLLBACK_FAILED)")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
PYTEST

echo "=== ALL OFFLINE REGRESSION TESTS PASSED ==="
