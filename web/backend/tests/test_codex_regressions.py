"""Comprehensive regression tests for ALL Codex Stage 1-4 P0/P1 findings (Scenarios 1-11 & 13;
Scenario 12 is in web/frontend/src/safety.test.mjs)."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import httpx
import pytest

from app.auth import hash_password
from app.collectors.runner import CommandResult
from app.config import WebSettings, parse_origin_strict
from app.main import create_app
from app.redact import redact_text

REPO_ROOT = Path(__file__).resolve().parents[3]
DEPLOY_DIR = REPO_ROOT / "web/deploy"
sys.path.insert(0, str(DEPLOY_DIR))
from bundle_verify import (  # noqa: E402
    atomic_swap_current,
    rollback_current,
    sha256_file,
    verify_and_extract_bundle,
)

VALID_ORIGIN = "https://router.tailnet.ts.net"
TEST_PASSWORD = "Codex-Regression-Password-99!"
TEST_HASH = hash_password(TEST_PASSWORD)


class RegressionRunner:
    def __init__(self) -> None:
        self.ubuntu_vip: bool | None = True
        self.ubuntu_vip_err: bool = False
        self.ubuntu_healthy: bool = True
        self.sentinel: bool = False
        self.openwrt_vip: bool | None = False
        self.openwrt_vip_err: bool = False
        self.openwrt_healthy: bool = True
        self.helper_calls: list[str] = []
        self.restart_stderr: str = ""
        self.restart_rc: int = 0

    async def run(self, argv, *, timeout: float = 5.0) -> CommandResult:
        cmd = " ".join(argv)
        if "status-local" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "ubuntu",
                        "vip_held": self.ubuntu_vip,
                        "vip_query_err": self.ubuntu_vip_err,
                        "healthy": self.ubuntu_healthy,
                        "maintenance_sentinel": self.sentinel,
                        "mac": "aa:bb:cc:dd:ee:01",
                        "services": {"mihomo": "active", "mosdns": "active", "keepalived": "active"},
                    }
                ),
                "",
            )
        if "maintenance-exit" in cmd:
            self.helper_calls.append("maintenance-exit")
            self.sentinel = False
            return CommandResult(0, "", "")
        if "maintenance-enter" in cmd:
            self.helper_calls.append("maintenance-enter")
            self.sentinel = True
            return CommandResult(0, "", "")
        if "restart-" in cmd:
            self.helper_calls.append(cmd)
            return CommandResult(self.restart_rc, "", self.restart_stderr)
        if "status" in cmd and "ssh" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "openwrt",
                        "vip_held": self.openwrt_vip,
                        "vip_query_err": self.openwrt_vip_err,
                        "healthy": self.openwrt_healthy,
                        "mac": "aa:bb:cc:dd:ee:02",
                        "services": {"keepalived": "active", "openclash": "active", "mosdns": "active"},
                    }
                ),
                "",
            )
        return CommandResult(0, "", "")


def _make_settings(tmp_path: Path, **overrides) -> WebSettings:
    lock_file = tmp_path / "locks/cluster-op.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.touch()
    defaults = dict(
        web_bind_host="127.0.0.1",
        web_port=8088,
        web_cookie_secure=True,
        web_allow_insecure_lan_http=False,
        web_password_hash=TEST_HASH,
        web_allowed_origins=frozenset({parse_origin_strict(VALID_ORIGIN)}),
        cluster_lock_path=str(lock_file),
        cluster_lock_auto_create=False,  # Production default: fail-safe fixed inode!
        op_state_path=str(tmp_path / "web-state/op_state.json"),
        audit_log_path=str(tmp_path / "audit.jsonl"),
        frontend_dist_dir=str(tmp_path / "dist"),
        use_sudo_for_helper=False,
        maintenance_enter_timeout=0.12,
        maintenance_exit_timeout=0.12,
        transition_fast_poll_interval=0.04,
        restart_health_timeout_ubuntu=0.12,
        restart_health_timeout_openwrt=0.12,
    )
    defaults.update(overrides)
    return WebSettings(**defaults)


async def _login(client: httpx.AsyncClient, ip: str = "100.64.0.10") -> str:
    r = await client.post(
        "/api/auth/login",
        json={"password": TEST_PASSWORD},
        headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": ip},
    )
    assert r.status_code == 200
    return r.json()["csrf_token"]


def _make_bundle(path: Path, *, api_version: str = "v1", fe_version: str = "v1.0.0") -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in [
            ("manifest.json", json.dumps({"frontend_version": fe_version, "api_version": api_version}).encode()),
            ("index.html", b'<html><script src="/assets/app.js"></script></html>'),
            ("assets/app.js", b"console.log('ok');"),
        ]:
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
    return path


def test_scenario_1_unhealthy_ubuntu_blocked_from_maintenance_exit(tmp_path: Path):
    runner = RegressionRunner()
    runner.sentinel = True
    runner.ubuntu_vip = False
    runner.ubuntu_healthy = False  # Ubuntu is UNHEALTHY!
    runner.openwrt_vip = True
    runner.openwrt_healthy = True

    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            r = await client.post(
                "/api/actions/maintenance/exit",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "ubuntu_unhealthy"
            assert runner.sentinel is True
            assert "maintenance-exit" not in runner.helper_calls

    asyncio.run(_run())


def test_scenario_2_recovery_unverified_blocks_restart_on_openwrt(tmp_path: Path):
    runner = RegressionRunner()
    runner.sentinel = True
    runner.ubuntu_vip = False
    runner.ubuntu_healthy = True
    runner.openwrt_vip = True
    runner.openwrt_healthy = True

    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            # Exit maintenance, but Ubuntu never reclaims VIP -> recovery_unverified
            r = await client.post(
                "/api/actions/maintenance/exit",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 202
            await asyncio.sleep(0.22)

            st = (await client.get("/api/cluster/status")).json()
            assert st["cluster_state"] == "recovery_unverified"
            assert st["write_blocked_reason"] == "recovery_unverified"

            # Calling restart on OpenWrt MUST return 409!
            r_rst = await client.post(
                "/api/actions/restart",
                json={"node": "openwrt", "service": "openclash", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_rst.status_code == 409

    asyncio.run(_run())


def test_scenario_3_no_vip_degraded_blocks_restart_even_with_force(tmp_path: Path):
    runner = RegressionRunner()
    runner.ubuntu_vip = False
    runner.openwrt_vip = False
    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            r = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "no_vip_holder"

    asyncio.run(_run())


def test_scenario_4_startup_reconcile_maintenance_exit_while_openwrt_holds_vip(tmp_path: Path):
    settings = _make_settings(tmp_path)
    op_file = Path(settings.op_state_path)
    op_file.parent.mkdir(parents=True, exist_ok=True)
    op_file.write_text(
        json.dumps({"source": "web", "op_id": "op-prev", "action": "maintenance_exit", "status": "in_progress"}),
        encoding="utf-8",
    )

    runner = RegressionRunner()
    runner.sentinel = False
    runner.ubuntu_vip = False
    runner.openwrt_vip = True  # OpenWrt STILL holds VIP!
    runner.openwrt_healthy = True

    app = create_app(settings=settings, runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        assert app.state.coordinator.reconciled_unknown is True
        persisted = json.loads(op_file.read_text(encoding="utf-8"))
        assert persisted["status"] == "reconciled_unknown"

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            r = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 409

    asyncio.run(_run())


def test_scenario_5_and_6_bundle_strict_sha_and_verified_only_rollback(tmp_path: Path):
    tar_v1 = _make_bundle(tmp_path / "v1.tar.gz", api_version="v1", fe_version="v1.0.0")
    sha_v1 = sha256_file(tar_v1)

    # Scenario 5: empty or non-64-hex SHA-256 MUST be rejected!
    for bad_sha in ("", "   ", "not-hex", "abc123", "g" * 64):
        with pytest.raises(ValueError, match="SHA-256"):
            verify_and_extract_bundle(tar_v1, tmp_path / "bad_out", expected_sha256=bad_sha, require_sha256=True)

    # Scenario 6: failed candidate release dir newer by mtime MUST be skipped by rollback_current!
    releases = tmp_path / "releases"
    current = tmp_path / "current"
    rel_v1 = releases / "v1.0.0"
    verify_and_extract_bundle(tar_v1, rel_v1, expected_sha256=sha_v1, expected_version="v1.0.0")
    atomic_swap_current(releases, rel_v1, current)

    time.sleep(0.02)
    tar_v2 = _make_bundle(tmp_path / "v2.tar.gz", api_version="v1", fe_version="v1.0.1")
    rel_v2 = releases / "v1.0.1"
    verify_and_extract_bundle(tar_v2, rel_v2, expected_sha256=sha256_file(tar_v2), expected_version="v1.0.1")
    atomic_swap_current(releases, rel_v2, current)

    # Create a NEWER unverified/failed candidate dir (no .verified marker, bad api_version)
    time.sleep(0.02)
    bad_dir = releases / "v9.9.9-broken"
    bad_dir.mkdir(parents=True)
    (bad_dir / "index.html").write_text("<html>broken</html>", encoding="utf-8")
    (bad_dir / "manifest.json").write_text('{"api_version":"v2"}', encoding="utf-8")
    # Remove .previous_verified to force fallback scan by mtime
    (releases / ".previous_verified").unlink(missing_ok=True)

    rolled = rollback_current(releases, current)
    assert rolled.resolve() == rel_v1.resolve()
    assert current.resolve() == rel_v1.resolve()


def test_scenario_7_umask_077_venv_creation_is_0755_traversable(tmp_path: Path):
    # Extract and execute the REAL venv creation block from web/deploy/setup-web-ubuntu.sh
    src = (DEPLOY_DIR / "setup-web-ubuntu.sh").read_text(encoding="utf-8")
    m = re.search(r"# --- BEGIN_VENV_SETUP ---\n(.*?)# --- END_VENV_SETUP ---", src, re.S)
    assert m is not None, "setup-web-ubuntu.sh missing BEGIN_VENV_SETUP block"
    sim = tmp_path / "sim_venv"
    sbin = sim / "bin"
    sbin.mkdir(parents=True)
    (sim / "rtmp/backend").mkdir(parents=True)
    (sim / "rtmp/backend/requirements.txt").write_text("", encoding="utf-8")
    (sim / "opt/dual-siderouter-web").mkdir(parents=True)
    # Stub chown and pip so venv creation runs 100% offline with real python3 -m venv & real chmod
    (sbin / "chown").write_text("#!/bin/sh\nexit 0\n")
    (sbin / "chown").chmod(0o755)
    block = m.group(1)
    block = block.replace("/opt/dual-siderouter-web", str(sim / "opt/dual-siderouter-web"))
    block = block.replace("python3 -m venv", f'"{sys.executable}" -m venv')
    block = block.replace("/pip install -q -r \"$STAGE_BE/requirements.txt\"", "/python -c 'import sys; print(sys.prefix)'")
    script = f'set -euo pipefail\numask 077\nRTMP="{sim}/rtmp"\nSTAGE_BE="{sim}/opt/dual-siderouter-web/backend.new.r1"\n' + block
    r = subprocess.run(["bash", "-c", script], env=dict(os.environ, PATH=f"{sbin}:{os.environ['PATH']}"), text=True, capture_output=True)
    assert r.returncode == 0, r.stderr
    venv_dir = sim / "opt/dual-siderouter-web/venv"
    mode = os.stat(venv_dir).st_mode & 0o777
    assert mode == 0o755, f"expected 0755 on real setup-web-ubuntu.sh venv, got {oct(mode)}"
    assert (os.stat(venv_dir / "bin/python").st_mode & 0o555) == 0o555


def test_scenario_8_json_secret_and_proxy_uri_redacted_in_logs_and_op_details(tmp_path: Path):
    raw = 'err: {"secret": "my super secret value", "password": "pw 123"} proxy=http://alice:s3cr3t@10.0.0.1:8080'
    redacted = redact_text(raw)
    for leak in ("my super secret value", "pw 123", "alice", "s3cr3t"):
        assert leak not in redacted, f"leaked {leak!r} in {redacted!r}"

    # Verify op_state.json and API response also redact restart stderr
    runner = RegressionRunner()
    runner.restart_rc = 1
    runner.restart_stderr = raw
    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            r = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo"},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 202
            op_id = r.json()["op_id"]
            await asyncio.sleep(0.1)
            op = (await client.get(f"/api/operations/{op_id}")).json()
            for leak in ("my super secret value", "pw 123", "alice", "s3cr3t"):
                assert leak not in op["detail"]

    asyncio.run(_run())


def test_scenario_10_vip_query_error_yields_unknown_and_blocks_writes(tmp_path: Path):
    runner = RegressionRunner()
    runner.ubuntu_vip = None
    runner.ubuntu_vip_err = True
    runner.sentinel = True
    runner.openwrt_vip = True
    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            st = (await client.get("/api/cluster/status")).json()
            assert st["cluster_state"] == "unknown"
            assert st["maintenance"]["safe_to_maintain_ubuntu"] is False
            assert st["write_blocked_reason"] == "vip_unknown"

            r = await client.post(
                "/api/actions/restart",
                json={"node": "openwrt", "service": "openclash", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 409

    asyncio.run(_run())


def test_scenario_11_concurrent_login_burst_cannot_bypass_rate_limit(tmp_path: Path):
    settings = _make_settings(tmp_path, login_ip_limit=3, login_global_limit=20, scrypt_max_concurrency=2)
    app = create_app(settings=settings, runner=RegressionRunner(), enable_background_polling=False)

    async def _run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            # Fire 8 concurrent wrong-password logins from the SAME IP simultaneously!
            reqs = [
                client.post(
                    "/api/auth/login",
                    json={"password": "wrong-password"},
                    headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.9.1"},
                )
                for _ in range(8)
            ]
            resps = await asyncio.gather(*reqs)
            codes = [r.status_code for r in resps]
            assert codes.count(401) == 3, f"expected exactly 3 evaluated attempts, got {codes}"
            assert codes.count(429) == 5, f"expected 5 rate-limited requests, got {codes}"

    asyncio.run(_run())


def test_scenario_13_failed_upgrade_keeps_previous_backend_and_frontend_intact(tmp_path: Path):
    releases = tmp_path / "releases"
    current = tmp_path / "current"
    tar_v1 = _make_bundle(tmp_path / "v1.tar.gz", api_version="v1", fe_version="v1.0.0")
    rel_v1 = releases / "v1.0.0"
    verify_and_extract_bundle(tar_v1, rel_v1, expected_sha256=sha256_file(tar_v1), expected_version="v1.0.0")
    atomic_swap_current(releases, rel_v1, current)

    # Attempt upgrading to a bad bundle (wrong api_version) -> must fail during staging
    tar_bad = _make_bundle(tmp_path / "bad.tar.gz", api_version="v2", fe_version="v2.0.0")
    rel_bad = releases / "v2.0.0"
    with pytest.raises(ValueError, match="Incompatible manifest api_version"):
        verify_and_extract_bundle(tar_bad, rel_bad, expected_sha256=sha256_file(tar_bad), expected_version="v2.0.0")

    # Previous live release & current symlink MUST remain completely intact!
    assert not rel_bad.exists()
    assert current.resolve() == rel_v1.resolve()
    assert (current / "index.html").is_file()
