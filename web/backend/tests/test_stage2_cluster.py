"""Stage 2 offline tests: 7+1 state machine, real cross-process flock contention,
maintenance transitions & timeouts, startup reconciled_unknown guard, symmetric
restart guardrails, Merlin degradation, and static asset cache headers."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from pathlib import Path

import httpx

from app.auth import hash_password
from app.collectors.runner import CommandResult
from app.config import WebSettings, parse_origin_strict
from app.main import create_app
from app.state import evaluate_cluster_state

VALID_ORIGIN = "https://router.tailnet.ts.net"
TEST_PASSWORD = "Stage2-Test-Password-99!"
TEST_HASH = hash_password(TEST_PASSWORD)


class ControllableRunner:
    def __init__(self) -> None:
        self.ubuntu_reachable = True
        self.ubuntu_vip = True
        self.ubuntu_healthy = True
        self.sentinel = False
        self.openwrt_reachable = True
        self.openwrt_vip = False
        self.openwrt_healthy = True
        self.auto_handover_on_enter = True
        self.auto_reclaim_on_exit = True
        self.merlin_stdout = "DNS_UPSTREAM=\nVIP_ARP=aa:bb:cc:dd:ee:01\nDHCP_GW=192.168.50.2\nDHCP_DNS=192.168.50.2\nLAN_CLIENTS=12\n"
        self.merlin_rc = 0
        self.restart_calls: list[str] = []

    async def run(self, argv, *, timeout: float = 5.0) -> CommandResult:
        cmd = " ".join(argv)
        if "status-local" in cmd:
            if not self.ubuntu_reachable:
                return CommandResult(1, "", "helper failed")
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "ubuntu",
                        "vip_held": self.ubuntu_vip,
                        "healthy": self.ubuntu_healthy,
                        "maintenance_sentinel": self.sentinel,
                        "services": {"mihomo": "active", "mosdns": "active", "keepalived": "active"},
                        "mihomo": {
                            "groups": [{"name": "VPN-Primary", "type": "Fallback", "now": "Node-1", "alive": True}],
                            "nodes": [{"name": "Node-1", "type": "Vless", "alive": True, "delay_ms": 145}],
                        },
                    }
                ),
                "",
            )
        if "maintenance-enter" in cmd:
            self.sentinel = True
            if self.auto_handover_on_enter:
                self.ubuntu_vip = False
                self.openwrt_vip = True
            return CommandResult(0, "", "")
        if "maintenance-exit" in cmd:
            self.sentinel = False
            if self.auto_reclaim_on_exit:
                self.ubuntu_vip = True
                self.openwrt_vip = False
            return CommandResult(0, "", "")
        if "restart-" in cmd:
            self.restart_calls.append(cmd)
            return CommandResult(0, "", "")
        if "ro-status" in cmd:
            return CommandResult(self.merlin_rc, self.merlin_stdout, "" if self.merlin_rc == 0 else "ssh failed")
        if "status" in cmd and "ssh" in cmd:
            if not self.openwrt_reachable:
                return CommandResult(255, "", "ssh unreachable")
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "openwrt",
                        "vip_held": self.openwrt_vip,
                        "healthy": self.openwrt_healthy,
                        "services": {"keepalived": "active", "openclash": "active", "mosdns": "active"},
                    }
                ),
                "",
            )
        return CommandResult(0, "", "")


def make_settings(tmp_path: Path, **overrides) -> WebSettings:
    defaults = dict(
        web_bind_host="127.0.0.1",
        web_port=8088,
        web_cookie_secure=True,
        web_allow_insecure_lan_http=False,
        web_password_hash=TEST_HASH,
        web_allowed_origins=frozenset({parse_origin_strict(VALID_ORIGIN)}),
        cluster_lock_path=str(tmp_path / "locks/cluster-op.lock"),
        cluster_lock_auto_create=True,
        op_state_path=str(tmp_path / "web-state/op_state.json"),
        audit_log_path=str(tmp_path / "audit.jsonl"),
        frontend_dist_dir=str(tmp_path / "dist"),
        use_sudo_for_helper=False,
        maintenance_enter_timeout=0.15,
        maintenance_exit_timeout=0.15,
        transition_fast_poll_interval=0.05,
    )
    defaults.update(overrides)
    return WebSettings(**defaults)


async def _login(client: httpx.AsyncClient) -> str:
    r = await client.post(
        "/api/auth/login",
        json={"password": TEST_PASSWORD},
        headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.0.10"},
    )
    assert r.status_code == 200
    return r.json()["csrf_token"]


def test_state_machine_all_7_plus_1_states():
    def node(reach=True, stale=False, vip=False, healthy=True, sentinel=False):
        return {
            "reachable": reach,
            "stale": stale,
            "vip_held": vip,
            "healthy": healthy,
            "maintenance_sentinel": sentinel,
        }

    # 1. normal
    ev = evaluate_cluster_state(node(vip=True), node(vip=False))
    assert ev.cluster_state == "normal" and ev.vip_holder == "ubuntu"

    # 2. failover (Codex Addendum #4: no sentinel, OpenWrt uniquely holds VIP & healthy)
    ev = evaluate_cluster_state(node(vip=False), node(vip=True))
    assert ev.cluster_state == "failover" and ev.vip_holder == "openwrt" and not ev.safe_to_maintain_ubuntu

    # 3. entering_maintenance
    ev = evaluate_cluster_state(
        node(vip=True, sentinel=True),
        node(vip=False),
        active_op={"action": "maintenance_enter", "status": "running"},
    )
    assert ev.cluster_state == "entering_maintenance"

    # 4. maintenance_active
    ev = evaluate_cluster_state(node(vip=False, sentinel=True), node(vip=True, healthy=True))
    assert ev.cluster_state == "maintenance_active" and ev.safe_to_maintain_ubuntu is True

    # 5. maintenance_unverified (sentinel present, OpenWrt unreachable -> NEVER safe_to_maintain_ubuntu!)
    ev = evaluate_cluster_state(node(vip=False, sentinel=True), node(reach=False, vip=None))
    assert ev.cluster_state == "maintenance_unverified" and ev.safe_to_maintain_ubuntu is False

    # 6. maintenance_emergency_takeover (sentinel present, Ubuntu retook VIP)
    ev = evaluate_cluster_state(node(vip=True, sentinel=True), node(vip=False))
    assert ev.cluster_state == "maintenance_emergency_takeover" and ev.safe_to_maintain_ubuntu is False

    # 7. recovering & recovery_unverified
    ev = evaluate_cluster_state(
        node(vip=False, sentinel=False),
        node(vip=True),
        active_op={"action": "maintenance_exit", "status": "running"},
    )
    assert ev.cluster_state == "recovering"
    ev = evaluate_cluster_state(
        node(vip=False, sentinel=False),
        node(vip=True),
        last_op={"action": "maintenance_exit", "status": "recovery_unverified"},
    )
    assert ev.cluster_state == "recovery_unverified"

    # 8. split_brain, degraded, unknown
    assert evaluate_cluster_state(node(vip=True), node(vip=True)).cluster_state == "split_brain"
    assert evaluate_cluster_state(node(vip=False), node(vip=False)).cluster_state == "degraded"
    assert evaluate_cluster_state(node(reach=False, vip=None), node(vip=True)).cluster_state == "unknown"


def test_real_independent_process_flock_contention(tmp_path: Path):
    settings = make_settings(tmp_path)
    lock_file = Path(settings.cluster_lock_path)
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    lock_file.touch()

    # Spawn a real independent Python process holding fcntl.flock on the SAME lock file
    holder_code = (
        "import fcntl, sys; "
        "f = open(sys.argv[1], 'r+'); "
        "fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB); "
        "print('HELD', flush=True); "
        "sys.stdin.readline()"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock_file)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "HELD"
        runner = ControllableRunner()
        app = create_app(settings=settings, runner=runner, enable_background_polling=False)

        async def _run():
            await app.state.coordinator.reconcile_on_startup()
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
                csrf = await _login(client)
                # While external process holds flock -> 409 lock_busy
                r = await client.post(
                    "/api/actions/restart",
                    json={"node": "ubuntu", "service": "mihomo", "force_when_peer_unhealthy": True},
                    headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
                )
                assert r.status_code == 409
                assert r.json()["detail"]["code"] == "lock_busy"

                # Release external lock -> Web action succeeds!
                proc.stdin.write("\n")
                proc.stdin.flush()
                proc.wait(timeout=5)

                r2 = await client.post(
                    "/api/actions/restart",
                    json={"node": "ubuntu", "service": "mihomo"},
                    headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
                )
                assert r2.status_code == 202
                op_id = r2.json()["op_id"]
                await asyncio.sleep(0.1)
                r3 = await client.get(f"/api/operations/{op_id}")
                assert r3.status_code == 200 and r3.json()["status"] == "completed"

        asyncio.run(_run())
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def test_maintenance_timeouts_and_startup_reconciled_unknown(tmp_path: Path):
    settings = make_settings(tmp_path)
    runner = ControllableRunner()
    runner.auto_handover_on_enter = False  # Simulate handover timeout!
    runner.auto_reclaim_on_exit = False
    app = create_app(settings=settings, runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            csrf = await _login(client)
            r = await client.post(
                "/api/actions/maintenance/enter",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 202
            op_id = r.json()["op_id"]

            # Immediate duplicate returns 409 + existing op_id
            r_dup = await client.post(
                "/api/actions/maintenance/enter",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r_dup.status_code == 409
            assert r_dup.json()["detail"]["op_id"] == op_id

            await asyncio.sleep(0.25)
            r_op = await client.get(f"/api/operations/{op_id}")
            assert r_op.json()["status"] == "maintenance_unverified"
            assert runner.sentinel is True  # Sentinel retained!
            st = (await client.get("/api/cluster/status")).json()
            assert st["cluster_state"] == "maintenance_unverified"
            assert st["maintenance"]["safe_to_maintain_ubuntu"] is False

        # Now simulate host/Web restart with interrupted op persisted while OpenWrt is unreachable
        op_state_file = Path(settings.op_state_path)
        op_state_file.parent.mkdir(parents=True, exist_ok=True)
        op_state_file.write_text(json.dumps({"op_id": "op-interrupted", "action": "maintenance_exit", "status": "running"}))

        runner2 = ControllableRunner()
        runner2.openwrt_reachable = False
        app2 = create_app(settings=settings, runner=runner2, enable_background_polling=False)
        await app2.state.coordinator.reconcile_on_startup()
        assert app2.state.coordinator.reconciled_unknown is True

        transport2 = httpx.ASGITransport(app=app2, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport2, base_url=VALID_ORIGIN) as client2:
            csrf2 = await _login(client2)
            # Even with force_when_peer_unhealthy=True, reconciled_unknown blocks restart!
            r_blk = await client2.post(
                "/api/actions/restart",
                json={"node": "ubuntu", "service": "mihomo", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf2},
            )
            assert r_blk.status_code == 409

            # Once OpenWrt comes back and refresh confirms clean normal state -> guard clears!
            runner2.openwrt_reachable = True
            r_ref = await client2.post(
                "/api/cluster/refresh",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf2},
            )
            assert r_ref.status_code == 200
            assert r_ref.json()["reconciled_unknown"] is False

    asyncio.run(_run())


def test_symmetric_restart_guardrails_and_merlin_degradation(tmp_path: Path):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>ok</body></html>", encoding="utf-8")
    (dist / "assets/app.js").write_text("console.log('ok');", encoding="utf-8")

    settings = make_settings(
        tmp_path,
        main_router_adapter="asuswrt-merlin",
        main_router_ssh="admin@192.168.50.1",
        frontend_dist_dir=str(dist),
    )
    runner = ControllableRunner()
    # OpenWrt holds VIP, Ubuntu is unhealthy -> symmetric guardrail blocks restarting OpenWrt without force!
    runner.ubuntu_vip = False
    runner.ubuntu_healthy = False
    runner.openwrt_vip = True
    runner.openwrt_healthy = True

    app = create_app(settings=settings, runner=runner, enable_background_polling=False)

    async def _run():
        await app.state.coordinator.reconcile_on_startup()
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            # Static cache headers
            r_idx = await client.get("/")
            assert r_idx.status_code == 200 and r_idx.headers.get("cache-control") == "no-cache"
            r_js = await client.get("/assets/app.js")
            assert r_js.status_code == 200 and "immutable" in r_js.headers.get("cache-control", "")

            csrf = await _login(client)
            # Merlin missing DNS_UPSTREAM -> unconfigured (NOT unavailable!)
            st = (await client.get("/api/cluster/status")).json()
            assert st["main_router"]["fields"]["lan_dns_upstream"]["status"] == "unconfigured"
            assert st["main_router"]["fields"]["lan_clients"]["value"] == 12

            # Restarting active VIP holder OpenWrt while Ubuntu unhealthy -> 409 peer_unhealthy
            r1 = await client.post(
                "/api/actions/restart",
                json={"node": "openwrt", "service": "openclash", "force_when_peer_unhealthy": False},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r1.status_code == 409 and r1.json()["detail"]["code"] == "peer_unhealthy"

            # Force overrides peer_unhealthy ONLY
            r2 = await client.post(
                "/api/actions/restart",
                json={"node": "openwrt", "service": "openclash", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r2.status_code == 202
            await asyncio.sleep(0.1)

            # Split-brain -> force_when_peer_unhealthy MUST NOT override!
            runner.ubuntu_vip = True
            runner.openwrt_vip = True
            r3 = await client.post(
                "/api/actions/restart",
                json={"node": "openwrt", "service": "openclash", "force_when_peer_unhealthy": True},
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r3.status_code == 409 and r3.json()["detail"]["code"] == "split_brain"

    asyncio.run(_run())
