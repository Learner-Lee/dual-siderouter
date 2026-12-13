"""Pre-release blocker regression tests (P0-A through P0-F + real-code Scenarios 7 & 13)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app.auth import hash_password
from app.collectors.runner import CommandResult
from app.config import WebSettings, parse_origin_strict
from app.lock import ClusterFlock
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[3]
SETUP_WEB_SCRIPT = REPO_ROOT / "web/deploy/setup-web-ubuntu.sh"

VALID_ORIGIN = "https://router.tailnet.ts.net"
TEST_PASSWORD = "PreRelease-Blocker-Pass-99!"
TEST_HASH = hash_password(TEST_PASSWORD)


class BarrierRunner:
    def __init__(self) -> None:
        self.ubuntu_vip: bool | None = True
        self.ubuntu_healthy: bool = True
        self.sentinel: bool = False
        self.openwrt_vip: bool | None = False
        self.openwrt_healthy: bool = True
        self.openwrt_ka: str = "active"
        self.restart_count: int = 0
        self.pause_on_next_status: bool = False
        self.entered_status_event: asyncio.Event | None = None
        self.release_status_event: asyncio.Event | None = None

    async def run(self, argv, *, timeout: float = 5.0) -> CommandResult:
        cmd = " ".join(argv)
        if "status-local" in cmd:
            if self.pause_on_next_status and self.entered_status_event and self.release_status_event:
                self.pause_on_next_status = False
                self.entered_status_event.set()
                await self.release_status_event.wait()
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "ubuntu",
                        "vip_held": self.ubuntu_vip,
                        "vip_query_err": False,
                        "healthy": self.ubuntu_healthy,
                        "maintenance_sentinel": self.sentinel,
                        "mac": "aa:bb:cc:dd:ee:01",
                        "services": {"mihomo": "active", "mosdns": "active", "keepalived": "active"},
                    }
                ),
                "",
            )
        if "maintenance-enter" in cmd:
            self.sentinel = True
            return CommandResult(0, "", "")
        if "maintenance-exit" in cmd:
            self.sentinel = False
            return CommandResult(0, "", "")
        if "restart-" in cmd:
            self.restart_count += 1
            return CommandResult(0, "", "")
        if "status" in cmd and "ssh" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "openwrt",
                        "vip_held": self.openwrt_vip,
                        "vip_query_err": False,
                        "healthy": self.openwrt_healthy,
                        "mac": "aa:bb:cc:dd:ee:02",
                        "services": {"keepalived": self.openwrt_ka, "openclash": "active", "mosdns": "active"},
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
        cluster_lock_auto_create=False,
        op_state_path=str(tmp_path / "web-state/op_state.json"),
        audit_log_path=str(tmp_path / "audit.jsonl"),
        frontend_dist_dir=str(tmp_path / "dist"),
        use_sudo_for_helper=False,
        maintenance_enter_timeout=0.10,
        maintenance_exit_timeout=0.10,
        transition_fast_poll_interval=0.04,
        restart_health_timeout_ubuntu=0.10,
        restart_health_timeout_openwrt=0.10,
    )
    defaults.update(overrides)
    return WebSettings(**defaults)


async def _login(client: httpx.AsyncClient) -> str:
    r = await client.post(
        "/api/auth/login",
        json={"password": TEST_PASSWORD},
        headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.0.20"},
    )
    assert r.status_code == 200
    return r.json()["csrf_token"]


def test_p0a_same_process_concurrent_restart_and_maintenance_blocked(tmp_path: Path):
    runner = BarrierRunner()
    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            runner.entered_status_event = asyncio.Event()
            runner.release_status_event = asyncio.Event()
            runner.pause_on_next_status = True

            # Coroutine 1 acquires flock and pauses inside preflight fresh sampling
            t1 = asyncio.create_task(
                client.post(
                    "/api/actions/restart",
                    json={"node": "ubuntu", "service": "mihomo"},
                    headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
                )
            )
            await asyncio.wait_for(runner.entered_status_event.wait(), timeout=2.0)

            # While coroutine 1 holds flock, concurrent restart AND maintenance/enter MUST both get 409!
            r2 = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mosdns"},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            r3 = await client.post(
                "/api/actions/maintenance/enter",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r2.status_code == 409, f"Expected 409 on concurrent restart, got {r2.status_code}"
            assert r3.status_code == 409, f"Expected 409 on concurrent maintenance/enter, got {r3.status_code}"

            # Release coroutine 1 and confirm ONLY 1 restart executed
            runner.release_status_event.set()
            r1 = await t1
            assert r1.status_code == 202
            await asyncio.sleep(0.15)
            assert runner.restart_count == 1

            # After completion, lock is released and a new restart succeeds
            r4 = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo"},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r4.status_code == 202
            await asyncio.sleep(0.15)
            assert runner.restart_count == 2

    asyncio.run(_run())


def test_p0a_cancelled_preflight_releases_flock(tmp_path: Path):
    settings = _make_settings(tmp_path)
    runner = BarrierRunner()
    app = create_app(settings=settings, runner=runner, enable_background_polling=False)

    async def _run():
        c = app.state.coordinator
        await c.reconcile_on_startup()
        runner.entered_status_event = asyncio.Event()
        runner.release_status_event = asyncio.Event()
        runner.pause_on_next_status = True

        task = asyncio.create_task(
            c.start_restart(
                node="ubuntu",
                service="mihomo",
                force_when_peer_unhealthy=False,
                client_ip="100.64.0.20",
            )
        )
        await asyncio.wait_for(runner.entered_status_event.wait(), timeout=2.0)
        assert c.flock.is_held is True

        # Cancel while paused inside preflight fresh sampling -> CancelledError (BaseException)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert runner.restart_count == 0
        assert c.flock._fd is None
        assert c.flock.is_held is False

        # An independent ClusterFlock MUST be able to acquire the lock file immediately
        ext_lock = ClusterFlock(settings.cluster_lock_path, auto_create=False)
        assert ext_lock.try_acquire() is True
        ext_lock.release()

        # Subsequent normal restart succeeds cleanly
        rec = await c.start_restart(
            node="ubuntu",
            service="mihomo",
            force_when_peer_unhealthy=False,
            client_ip="100.64.0.20",
        )
        assert rec["status"] == "in_progress"
        await asyncio.sleep(0.15)
        assert runner.restart_count == 1
        assert c.flock._fd is None

    asyncio.run(_run())


def test_p0b_cli_in_progress_recovers_only_on_matching_completed_and_lock_release(tmp_path: Path):
    def _write_cli_state(op_file: Path, *, op_id: str, op_status: str) -> None:
        op_file.parent.mkdir(parents=True, exist_ok=True)
        op_file.write_text(
            json.dumps(
                {
                    "source": "cli",
                    "op_id": op_id,
                    "action": "cli_sync",
                    "target": "cluster",
                    "status": op_status,
                    "stage": op_status,
                    "updated_at": "2026-12-14T00:00:00Z",
                }
            ),
            encoding="utf-8",
        )

    # 1. Happy path: CLI holds flock during startup -> writes completed & releases -> refresh clears -> restart succeeds
    case_ok = tmp_path / "case_ok"
    settings = _make_settings(case_ok)
    op_file = Path(settings.op_state_path)
    _write_cli_state(op_file, op_id="cli-sync-001", op_status="in_progress")

    ext_lock = ClusterFlock(settings.cluster_lock_path, auto_create=False)
    assert ext_lock.try_acquire() is True
    runner = BarrierRunner()
    app = create_app(settings=settings, runner=runner, enable_background_polling=False)

    async def _run_ok():
        c = app.state.coordinator
        await c.reconcile_on_startup()
        assert c.reconciled_unknown is True

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)

            # While CLI still holds flock, refresh MUST stay blocked (409)
            await c.refresh_all(force=True)
            assert c.reconciled_unknown is True
            r_busy = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo"},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_busy.status_code == 409

            # CLI finishes cleanly: writes completed (same op_id) and releases flock
            _write_cli_state(op_file, op_id="cli-sync-001", op_status="completed")
            ext_lock.release()

            # Fresh refresh clears reconciled_unknown WITHOUT overwriting CLI's completed record
            await c.refresh_all(force=True)
            assert c.reconciled_unknown is False
            persisted = json.loads(op_file.read_text(encoding="utf-8"))
            assert persisted["source"] == "cli"
            assert persisted["op_id"] == "cli-sync-001"
            assert persisted["status"] == "completed"

            # Next normal restart succeeds
            r_ok = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo"},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_ok.status_code == 202
            await asyncio.sleep(0.15)
            assert runner.restart_count == 1

    try:
        asyncio.run(_run_ok())
    finally:
        ext_lock.release()

    # 2. Negative cases: uncertain, missing, corrupt, changed op_id MUST all stay blocked (409)!
    for neg_case in ("uncertain", "missing", "corrupt", "changed_op_id"):
        case_dir = tmp_path / f"neg_{neg_case}"
        s_neg = _make_settings(case_dir)
        of_neg = Path(s_neg.op_state_path)
        _write_cli_state(of_neg, op_id="cli-sync-orig", op_status="in_progress")
        el = ClusterFlock(s_neg.cluster_lock_path, auto_create=False)
        assert el.try_acquire() is True
        r_neg = BarrierRunner()
        a_neg = create_app(settings=s_neg, runner=r_neg, enable_background_polling=False)

        async def _run_neg():
            c = a_neg.state.coordinator
            await c.reconcile_on_startup()
            assert c.reconciled_unknown is True

            if neg_case == "uncertain":
                _write_cli_state(of_neg, op_id="cli-sync-orig", op_status="uncertain")
            elif neg_case == "missing":
                of_neg.unlink()
            elif neg_case == "corrupt":
                of_neg.write_text("{broken-json", encoding="utf-8")
            elif neg_case == "changed_op_id":
                _write_cli_state(of_neg, op_id="cli-sync-different", op_status="completed")
            el.release()

            transport = httpx.ASGITransport(app=a_neg, client=("127.0.0.1", 50000))
            async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
                csrf = await _login(client)
                refresh_rounds = 3 if neg_case == "corrupt" else 1
                for round_idx in range(1, refresh_rounds + 1):
                    await c.refresh_all(force=True)
                    assert c.reconciled_unknown is True, (
                        f"{neg_case} refresh #{round_idx} must NOT auto-clear reconciled_unknown"
                    )
                    if neg_case == "corrupt":
                        assert of_neg.read_bytes() == b"{broken-json", (
                            f"corrupt refresh #{round_idx} must NOT overwrite raw bytes on disk"
                        )
                    resp = await client.post(
                        "/api/actions/restart",
                        json={"node": "ubuntu", "service": "mihomo"},
                        headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
                    )
                    assert resp.status_code == 409, (
                        f"{neg_case} refresh #{round_idx} must keep writes blocked with 409"
                    )

                if neg_case == "corrupt":
                    r_conf = await client.post(
                        "/api/actions/reconcile/confirm",
                        json={"confirm_verified": True},
                        headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
                    )
                    assert r_conf.status_code == 200
                    assert c.reconciled_unknown is False
                    r_after = await client.post(
                        "/api/actions/restart",
                        json={"node": "ubuntu", "service": "mihomo"},
                        headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
                    )
                    assert r_after.status_code == 202

        try:
            asyncio.run(_run_neg())
        finally:
            el.release()


def test_p0b_cli_uncertain_never_auto_cleared_and_requires_explicit_confirm(tmp_path: Path):
    settings = _make_settings(tmp_path)
    op_file = Path(settings.op_state_path)
    op_file.parent.mkdir(parents=True, exist_ok=True)
    op_file.write_text(
        json.dumps(
            {
                "source": "cli",
                "op_id": "cli-20261213-0001",
                "action": "cli_sync",
                "target": "cluster",
                "status": "uncertain",
                "stage": "lock_channel_closed",
            }
        ),
        encoding="utf-8",
    )

    runner = BarrierRunner()
    app = create_app(settings=settings, runner=runner, enable_background_polling=False)

    async def _run():
        # Even though both nodes look healthy/normal, CLI uncertain MUST NOT be auto-cleared!
        await app.state.coordinator.reconcile_on_startup()
        assert app.state.coordinator.reconciled_unknown is True
        persisted = json.loads(op_file.read_text(encoding="utf-8"))
        assert persisted["source"] == "cli"
        assert persisted["status"] == "uncertain"

        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            # Refresh must NOT auto-clear CLI uncertain either!
            r_ref = await client.post(
                "/api/cluster/refresh",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_ref.status_code == 200
            assert r_ref.json()["reconciled_unknown"] is True

            # Regular write stays blocked (409)
            r_blk = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_blk.status_code == 409

            # Explicit admin confirmation clears it after fresh dual-node probe!
            r_conf = await client.post(
                "/api/actions/reconcile/confirm",
                json={"confirm_verified": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_conf.status_code == 200
            assert r_conf.json()["reconciled_unknown"] is False

            # Now writes succeed cleanly
            r_ok = await client.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo"},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_ok.status_code == 202

    asyncio.run(_run())


def test_p0c_maintenance_unverified_recovers_after_delayed_handover(tmp_path: Path):
    runner = BarrierRunner()
    app = create_app(settings=_make_settings(tmp_path), runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            # Enter maintenance, Ubuntu keeps VIP past timeout -> maintenance_unverified
            r = await client.post(
                "/api/actions/maintenance/enter",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 202
            await asyncio.sleep(0.20)
            st1 = (await client.get("/api/cluster/status")).json()
            assert st1["cluster_state"] == "maintenance_unverified"

            # Delayed handover finishes, BUT OpenWrt is unhealthy -> MUST remain maintenance_unverified!
            runner.ubuntu_vip = False
            runner.openwrt_vip = True
            runner.openwrt_healthy = False
            await client.post("/api/cluster/refresh", headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf})
            st2 = (await client.get("/api/cluster/status")).json()
            assert st2["cluster_state"] == "maintenance_unverified"

            # OpenWrt becomes healthy + keepalived active -> refresh transitions to maintenance_active!
            runner.openwrt_healthy = True
            runner.openwrt_ka = "active"
            await asyncio.sleep(0.05)
            await app.state.coordinator.refresh_all(force=True)
            st3 = (await client.get("/api/cluster/status")).json()
            assert st3["cluster_state"] == "maintenance_active"
            assert st3["maintenance"]["safe_to_maintain_ubuntu"] is True

            # And maintenance/exit is now allowed (no longer permanently stuck in 409!)
            r_exit = await client.post(
                "/api/actions/maintenance/exit",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_exit.status_code == 202

    asyncio.run(_run())


def test_p0e_old_chk_keepalived_wrapper_aborts_before_moving_legacy_sentinel(tmp_path: Path):
    src = SETUP_WEB_SCRIPT.read_text(encoding="utf-8")
    assert "sentinel/maintenance" in src
    # Simulate running the exact HA pre-flight + sentinel migration check from setup-web-ubuntu.sh
    m = re.search(r"# --- BEGIN_HA_WRAPPER_CHECK ---\n(.*?)# --- END_HA_WRAPPER_CHECK ---", src, re.S)
    assert m is not None, "setup-web-ubuntu.sh missing BEGIN_HA_WRAPPER_CHECK block"
    block = m.group(1)

    sim = tmp_path / "sim"
    for d in ("usr/local/bin", "etc/keepalived", "var/lib/dual-siderouter"):
        (sim / d).mkdir(parents=True)
    (sim / "usr/local/bin/chk_side_router.sh").write_text("#!/bin/sh\nexit 0\n")
    (sim / "usr/local/bin/chk_side_router.sh").chmod(0o755)
    # Old fb3a780 wrapper: checks ONLY legacy /var/lib/dual-siderouter/maintenance!
    (sim / "usr/local/bin/chk_keepalived_master.sh").write_text(
        "#!/bin/sh\n[ ! -f /var/lib/dual-siderouter/maintenance ] || exit 1\nexec /usr/local/bin/chk_side_router.sh\n"
    )
    (sim / "usr/local/bin/chk_keepalived_master.sh").chmod(0o755)
    (sim / "etc/keepalived/keepalived.conf").write_text("script /usr/local/bin/chk_keepalived_master.sh\ninit_fail\n")
    legacy_sentinel = sim / "var/lib/dual-siderouter/maintenance"
    legacy_sentinel.write_text("entered_at=2026-12-13\n")

    patched = block
    for pfx in ("/usr/local/bin", "/etc/keepalived", "/var/lib/dual-siderouter"):
        patched = patched.replace(pfx, str(sim) + pfx)
    # Note: keep literal grep pattern '/var/lib/dual-siderouter/sentinel/maintenance' intact!
    patched = patched.replace(
        f"grep -Fq '{sim}/var/lib/dual-siderouter/sentinel/maintenance'",
        "grep -Fq '/var/lib/dual-siderouter/sentinel/maintenance'",
    )
    r = subprocess.run(["bash", "-c", f"set -euo pipefail\n{patched}"], text=True, capture_output=True)
    assert r.returncode != 0, "Expected old fb3a780 wrapper to be rejected!"
    assert legacy_sentinel.is_file(), "Legacy sentinel MUST NOT be moved when wrapper check fails!"


def test_p0f_real_upgrade_commit_and_rollback_routine(tmp_path: Path):
    src = SETUP_WEB_SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"# --- BEGIN_UPGRADE_COMMIT ---\n(.*?)# --- END_UPGRADE_COMMIT ---", src, re.S)
    assert m is not None, "setup-web-ubuntu.sh missing BEGIN_UPGRADE_COMMIT block"
    commit_block = m.group(1)

    sys.path.insert(0, str(REPO_ROOT / "web/deploy"))
    import bundle_verify

    def run_sim(fail_mode: str, *, with_v0: bool = False) -> tuple[subprocess.CompletedProcess, Path]:
        suffix = f"{fail_mode}_{'v0' if with_v0 else 'nov0'}"
        sim = tmp_path / f"upg_{suffix}"
        sbin = sim / "bin"
        sbin.mkdir(parents=True)
        dirs = [
            "opt/dual-siderouter-web/backend",
            "opt/dual-siderouter-web/backend.new.r2",
            "opt/dual-siderouter-web/releases/v1",
            "opt/dual-siderouter-web/releases/v2",
            "opt/dual-siderouter-web/deploy",
            "usr/local/bin",
            "etc/sudoers.d",
            "etc/systemd/system",
            "etc/dual-siderouter",
            "rtmp/deploy",
        ]
        if with_v0:
            dirs.append("opt/dual-siderouter-web/releases/v0")
        for d in dirs:
            (sim / d).mkdir(parents=True)

        # Previous live state
        (sim / "opt/dual-siderouter-web/backend/version.txt").write_text("BACKEND_V1")
        (sim / "opt/dual-siderouter-web/backend.new.r2/version.txt").write_text("BACKEND_V2")
        versions = ("v0", "v1", "v2") if with_v0 else ("v1", "v2")
        for v in versions:
            (sim / f"opt/dual-siderouter-web/releases/{v}/index.html").write_text(f"UI_{v}")
            (sim / f"opt/dual-siderouter-web/releases/{v}/.verified").write_text("{}\n")
        os.symlink(str(sim / "opt/dual-siderouter-web/releases/v1"), str(sim / "opt/dual-siderouter-web/current"))
        if with_v0:
            (sim / "opt/dual-siderouter-web/releases/.previous_verified").write_text(
                str((sim / "opt/dual-siderouter-web/releases/v0").resolve()) + "\n",
                encoding="utf-8",
            )
        (sim / "opt/dual-siderouter-web/deploy/bundle_verify.py").write_text(
            (REPO_ROOT / "web/deploy/bundle_verify.py").read_text(encoding="utf-8")
        )
        (sim / "usr/local/bin/dsr-web-helper").write_text("HELPER_V1")
        (sim / "etc/sudoers.d/dsr-web").write_text("SUDOERS_V1")
        (sim / "etc/systemd/system/dsr-web.service").write_text("SERVICE_V1")
        (sim / "rtmp/deploy/dsr-web-helper").write_text("HELPER_V2")
        (sim / "rtmp/deploy/dsr-web.sudoers").write_text("SUDOERS_V2")
        (sim / "rtmp/deploy/dsr-web.service").write_text("SERVICE_V2")
        (sim / "etc/dual-siderouter/web.env").write_text(
            'WEB_BIND_HOST="127.0.0.1"\nWEB_PORT="8088"\nWEB_PASSWORD_HASH="scrypt$16384$8$1$abc$def"\n'
        )

        def mkstub(name: str, body: str) -> None:
            p = sbin / name
            p.write_text("#!/usr/bin/env bash\n" + body + "\n")
            p.chmod(0o755)

        mkstub("sleep", "exit 0")
        mkstub("chown", "exit 0")
        mkstub("install", 'cp "${@: -2}"')
        rcnt = sim / "restart.cnt"
        ccnt = sim / "curl.cnt"
        mkstub(
            "systemctl",
            f'''
if [ "$1" = "restart" ]; then
  c=$(cat "{rcnt}" 2>/dev/null || echo 0); c=$((c+1)); echo "$c" > "{rcnt}"
  if [ "$c" -eq 1 ] && [ "{fail_mode}" = "restart_fail" ]; then exit 1; fi
  if [ "$c" -ge 2 ] && [ "{fail_mode}" = "rollback_fail" ]; then exit 1; fi
fi
exit 0
''',
        )
        mkstub(
            "curl",
            f'''
cc=$(cat "{ccnt}" 2>/dev/null || echo 0); cc=$((cc+1)); echo "$cc" > "{ccnt}"
c=$(cat "{rcnt}" 2>/dev/null || echo 0)
if [ "$c" -eq 1 ] && [ "{fail_mode}" = "health_bad_json" ]; then
  echo '{{"ok": false}}'
  exit 0
fi
if [ "$c" -eq 1 ] && [ "{fail_mode}" = "rollback_fail" ]; then
  exit 1
fi
echo '{{"ok": true, "api_version": "v1"}}'
exit 0
''',
        )

        patched = commit_block
        for pfx in ("/opt/dual-siderouter-web", "/usr/local/bin", "/etc/sudoers.d", "/etc/systemd/system", "/etc/dual-siderouter"):
            patched = patched.replace(pfx, str(sim) + pfx)

        extra_fail = f'rm -f "{sim}/opt/dual-siderouter-web/releases/v2/.verified"\n' if fail_mode == "swap_fail" else ""
        harness = (
            f'set -euo pipefail\nREL="r2"\nRTMP="{sim}/rtmp"\n'
            f'STAGE_BE="{sim}/opt/dual-siderouter-web/backend.new.r2"\n'
            f'TARGET_REL="{sim}/opt/dual-siderouter-web/releases/v2"\n'
            + extra_fail
            + patched
        )
        r = subprocess.run(["bash", "-c", harness], env=dict(os.environ, PATH=f"{sbin}:{os.environ['PATH']}"), text=True, capture_output=True)
        return r, sim

    # 1. Fault-injection with ONLY v1 + failed v2: verify each fault point reached & rollback_current NEVER picks v2!
    for mode in ("swap_fail", "restart_fail", "health_bad_json"):
        r, sim = run_sim(mode, with_v0=False)
        assert r.returncode != 0, f"{mode} should exit non-zero"
        assert "UPGRADE_ROLLBACK_OK" in r.stderr, f"{mode} missing UPGRADE_ROLLBACK_OK: {r.stderr}"
        assert (sim / "opt/dual-siderouter-web/backend/version.txt").read_text() == "BACKEND_V1"
        rel_dir = sim / "opt/dual-siderouter-web/releases"
        cur_link = sim / "opt/dual-siderouter-web/current"
        assert cur_link.resolve() == (rel_dir / "v1").resolve()
        assert (sim / "usr/local/bin/dsr-web-helper").read_text() == "HELPER_V1"

        # Assert exact fault point was reached
        if mode == "swap_fail":
            assert int((sim / "restart.cnt").read_text().strip()) == 1  # only rollback restart
            assert not (sim / "curl.cnt").exists()
        elif mode == "restart_fail":
            assert int((sim / "restart.cnt").read_text().strip()) == 2  # failed upgrade + rollback
            assert not (sim / "curl.cnt").exists()
        elif mode == "health_bad_json":
            assert int((sim / "restart.cnt").read_text().strip()) == 2
            assert int((sim / "curl.cnt").read_text().strip()) >= 1

        # Failed candidate v2 MUST be marked .failed, NOT .verified, and NOT recorded in .previous_verified!
        assert (rel_dir / "v2/.failed").is_file(), f"{mode}: v2/.failed missing"
        assert not (rel_dir / "v2/.verified").exists(), f"{mode}: v2/.verified must be removed"
        prev_rec = rel_dir / ".previous_verified"
        if prev_rec.is_file():
            assert "v2" not in prev_rec.read_text(encoding="utf-8")

        # Manual rollback_current() MUST fail cleanly and leave current == v1 (never roll forward to failed v2!)
        with pytest.raises(ValueError):
            bundle_verify.rollback_current(rel_dir, cur_link)
        assert cur_link.resolve() == (rel_dir / "v1").resolve()

    # 2. Fault-injection with v0 + v1 + failed v2: manual rollback_current() MUST roll back to v0 (NOT v2!)
    for mode in ("restart_fail", "health_bad_json"):
        r, sim = run_sim(mode, with_v0=True)
        assert r.returncode != 0 and "UPGRADE_ROLLBACK_OK" in r.stderr
        rel_dir = sim / "opt/dual-siderouter-web/releases"
        cur_link = sim / "opt/dual-siderouter-web/current"
        assert cur_link.resolve() == (rel_dir / "v1").resolve()
        assert (rel_dir / "v2/.failed").is_file()
        assert (rel_dir / ".previous_verified").read_text(encoding="utf-8").strip() == str((rel_dir / "v0").resolve())

        rolled = bundle_verify.rollback_current(rel_dir, cur_link)
        assert rolled.resolve() == (rel_dir / "v0").resolve()
        assert cur_link.resolve() == (rel_dir / "v0").resolve()

    # 3. Positive test: clean v1 -> v2 upgrade succeeds, records .previous_verified == v1, and manual rollback restores v1
    r_ok, sim_ok = run_sim("clean_upgrade", with_v0=False)
    assert r_ok.returncode == 0, f"clean_upgrade failed: {r_ok.stderr}"
    assert "WEB_SETUP_STARTED_HEALTHY" in r_ok.stdout
    rel_ok = sim_ok / "opt/dual-siderouter-web/releases"
    cur_ok = sim_ok / "opt/dual-siderouter-web/current"
    assert cur_ok.resolve() == (rel_ok / "v2").resolve()
    assert (sim_ok / "opt/dual-siderouter-web/backend/version.txt").read_text() == "BACKEND_V2"
    assert (rel_ok / ".previous_verified").read_text(encoding="utf-8").strip() == str((rel_ok / "v1").resolve())
    rolled_ok = bundle_verify.rollback_current(rel_ok, cur_ok)
    assert rolled_ok.resolve() == (rel_ok / "v1").resolve()
    assert cur_ok.resolve() == (rel_ok / "v1").resolve()

    # 4. Rollback itself fails -> UPGRADE_ROLLBACK_FAILED
    r_fail, _ = run_sim("rollback_fail", with_v0=False)
    assert r_fail.returncode != 0 and "UPGRADE_ROLLBACK_FAILED" in r_fail.stderr
