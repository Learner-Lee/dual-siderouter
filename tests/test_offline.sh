#!/usr/bin/env bash
# ==============================================================================
# 100% Offline Test Suite for dual-siderouter (zero SSH / zero network required)
# ==============================================================================
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
echo "=== dual-siderouter Offline Test Suite ==="

# 1. Shell syntax checks
for shfile in \
  "${REPO_ROOT}/scripts/lib/common.sh" \
  "${REPO_ROOT}/scripts/setup-master-ubuntu.sh" \
  "${REPO_ROOT}/scripts/setup-backup-openwrt.sh" \
  "${REPO_ROOT}/scripts/sync_mihomo_config.sh" \
  "${REPO_ROOT}/tests/test_offline.sh"; do
  bash -n "$shfile"
done
echo "[PASS] bash -n syntax check on all scripts"

# 2. Dry-run template rendering against .env.example
"${REPO_ROOT}/scripts/setup-master-ubuntu.sh" --example --dry-run >/dev/null
"${REPO_ROOT}/scripts/setup-backup-openwrt.sh" --example --dry-run >/dev/null
echo "[PASS] setup-master-ubuntu.sh & setup-backup-openwrt.sh --example --dry-run"

# 3. Validate configs/custom.example.yaml with sync_mihomo_config.sh (normal & PYTHONOPTIMIZE=1)
"${REPO_ROOT}/scripts/sync_mihomo_config.sh" --example --dry-run >/dev/null
PYTHONOPTIMIZE=1 "${REPO_ROOT}/scripts/sync_mihomo_config.sh" --example --dry-run >/dev/null
echo "[PASS] sync_mihomo_config.sh --example --dry-run (normal & PYTHONOPTIMIZE=1)"

# 4. Python embedded secret YAML round-trip + mock-SSH VIP detection & rolling orchestration
python3 - "${REPO_ROOT}" <<'PYTEST'
import json, os, re, shutil, subprocess, sys, tempfile, textwrap
import yaml

repo = sys.argv[1]
sync_script = os.path.join(repo, "scripts/sync_mihomo_config.sh")
with open(sync_script, "r", encoding="utf-8") as f:
    src = f.read()

m_pyinj = re.search(r"python3 - /etc/mihomo/config\.yaml \"\$RTMP/candidate\.yaml\" <<'PYINJ'\n(.*?)\nPYINJ", src, re.S)
assert m_pyinj, "PYINJ block not found"
pyinj = m_pyinj.group(1)

tmp = tempfile.mkdtemp(prefix="dsr-offline-")
try:
    # 4a. Secret YAML round-trip & rejection tests
    for label, ytxt, exp in [
        ("quoted+comment", 'port: 7890\nsecret: "demo-1" # note\n', "demo-1"),
        ("single-quoted", "port: 7890\nsecret: 'x''y/z&1' # note\n", "x'y/z&1"),
        ("special-chars", 'port: 7890\nsecret: "a/b&c\\\\d\'e\\"f"\n', "a/b&c\\d'e\"f"),
    ]:
        cur = os.path.join(tmp, f"cur_{label}.yaml")
        cand = os.path.join(tmp, f"cand_{label}.yaml")
        with open(cur, "w") as f: f.write(ytxt)
        with open(cand, "w") as f: f.write('port: 7890\nsecret: "__KEEP_SECRET__"\n')
        r = subprocess.run(["python3", "-O", "-", cur, cand], input=pyinj, text=True, capture_output=True)
        assert r.returncode == 0, f"{label} failed: {r.stderr}"
        got = yaml.safe_load(open(cand)).get("secret")
        assert got == exp, f"{label}: got {got!r} != {exp!r}"

    for label, ytxt in [
        ("missing", "port: 7890\n"),
        ("empty", 'port: 7890\nsecret: ""\n'),
        ("int", "port: 7890\nsecret: 12345\n"),
        ("duplicate", 'port: 7890\nsecret: "a"\nsecret: "b"\n'),
    ]:
        cur = os.path.join(tmp, f"bad_{label}.yaml")
        cand = os.path.join(tmp, f"badcand_{label}.yaml")
        with open(cur, "w") as f: f.write(ytxt)
        with open(cand, "w") as f: f.write('port: 7890\nsecret: "__KEEP_SECRET__"\n')
        r = subprocess.run(["python3", "-O", "-", cur, cand], input=pyinj, text=True, capture_output=True)
        assert r.returncode != 0, f"bad {label} should have failed"
    print("[PASS] Strict PyYAML secret extraction, round-trip & invalid-input rejection")

    # 4b. Mock-SSH VIP detection & rolling orchestration
    mock_bin = os.path.join(tmp, "bin")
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
            node = "MASTER" if "192.168.50.210" in host else "BACKUP"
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

    def run_mock(p_m, p_b):
        st_path = os.path.join(tmp, "st.json")
        json.dump({"probes": {"MASTER": p_m, "BACKUP": p_b}, "idx": {"MASTER": 0, "BACKUP": 0}, "log": []}, open(st_path, "w"))
        env = dict(os.environ, PATH=mock_bin + ":" + os.environ["PATH"], MOCK_SSH_STATE=st_path)
        r = subprocess.run([sync_script, "--example", "--apply"], env=env, text=True, capture_output=True)
        deploys = [x.split(":")[1] for x in json.load(open(st_path))["log"] if x.startswith("DEPLOY:")]
        return r, deploys

    r, d = run_mock(["HAS_VIP", "HAS_VIP", "HAS_VIP"], ["NO_VIP", "NO_VIP", "NO_VIP"])
    assert r.returncode == 0 and d == ["BACKUP", "MASTER"], f"normal rolling failed: {r.stderr} {d}"

    r, d = run_mock(["HAS_VIP"], ["HAS_VIP"])
    assert r.returncode != 0 and d == [] and "SPLIT-BRAIN" in r.stderr

    r, d = run_mock([{"rc": 255, "out": ""}], ["HAS_VIP"])
    assert r.returncode != 0 and d == [] and "UNKNOWN / unreachable" in r.stderr

    r, d = run_mock(["HAS_VIP", "NO_VIP"], ["NO_VIP", "HAS_VIP"])
    assert r.returncode != 0 and d == ["BACKUP"]

    r, d = run_mock(["HAS_VIP", "HAS_VIP", "NO_VIP"], ["NO_VIP", "NO_VIP", "HAS_VIP"])
    assert r.returncode != 0 and d == ["BACKUP", "MASTER"] and "STATE_UNCERTAIN" in r.stderr

    print("[PASS] Mock-SSH VIP detection, split-brain/unreachable abort, rolling order & STATE_UNCERTAIN")
finally:
    shutil.rmtree(tmp, ignore_errors=True)
PYTEST

echo "=== ALL OFFLINE TESTS PASSED ==="
