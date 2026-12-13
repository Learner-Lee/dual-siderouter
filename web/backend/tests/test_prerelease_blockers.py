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

from app.auth import hash_password
from app.collectors.runner import CommandResult
from app.config import WebSettings, parse_origin_strict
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

    def run_sim(fail_mode: str) -> tuple[subprocess.CompletedProcess, Path]:
        sim = tmp_path / f"upg_{fail_mode}"
        sbin = sim / "bin"
        sbin.mkdir(parents=True)
        for d in (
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
        ):
            (sim / d).mkdir(parents=True)

        # Previous live state
        (sim / "opt/dual-siderouter-web/backend/version.txt").write_text("BACKEND_V1")
        (sim / "opt/dual-siderouter-web/backend.new.r2/version.txt").write_text("BACKEND_V2")
        for v in ("v1", "v2"):
            (sim / f"opt/dual-siderouter-web/releases/{v}/index.html").write_text(f"UI_{v}")
            (sim / f"opt/dual-siderouter-web/releases/{v}/.verified").write_text("{}\n")
        os.symlink(str(sim / "opt/dual-siderouter-web/releases/v1"), str(sim / "opt/dual-siderouter-web/current"))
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
            p.write_text("#!/bin/sh\n" + body + "\n")
            p.chmod(0o755)

        mkstub("sleep", "exit 0")
        mkstub("chown", "exit 0")
        mkstub("install", 'cp "${@: -2}"')
        rcnt = sim / "restart.cnt"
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

    for mode in ("swap_fail", "restart_fail", "health_bad_json"):
        r, sim = run_sim(mode)
        assert r.returncode != 0, f"{mode} should exit non-zero"
        assert "UPGRADE_ROLLBACK_OK" in r.stderr, f"{mode} missing UPGRADE_ROLLBACK_OK: {r.stderr}"
        assert (sim / "opt/dual-siderouter-web/backend/version.txt").read_text() == "BACKEND_V1"
        assert (sim / "opt/dual-siderouter-web/current").resolve() == (sim / "opt/dual-siderouter-web/releases/v1").resolve()
        assert (sim / "usr/local/bin/dsr-web-helper").read_text() == "HELPER_V1"

    r_fail, _ = run_sim("rollback_fail")
    assert r_fail.returncode != 0 and "UPGRADE_ROLLBACK_FAILED" in r_fail.stderr
