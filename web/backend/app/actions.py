"""Cluster coordinator: background polling, cross-process flock, startup
reconciliation, maintenance transitions, and symmetric restart guardrails."""

from __future__ import annotations

import asyncio
import secrets
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status

from .audit import AuditLogger
from .collectors import MainRouterCollector, OpenWrtCollector, UbuntuCollector
from .config import WebSettings
from .lock import ClusterFlock, ClusterLockBusyError, OpStateStore
from .state import ClusterEvaluation, evaluate_cluster_state


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ClusterCoordinator:
    def __init__(
        self,
        settings: WebSettings,
        ubuntu: UbuntuCollector,
        openwrt: OpenWrtCollector,
        main_router: MainRouterCollector,
        audit: AuditLogger,
    ) -> None:
        self.settings = settings
        self.ubuntu = ubuntu
        self.openwrt = openwrt
        self.main_router = main_router
        self.audit = audit
        self.flock = ClusterFlock(settings.cluster_lock_path)
        self.op_store = OpStateStore(settings.op_state_path)

        self._operations: dict[str, dict[str, Any]] = {}
        self._active_op_id: str | None = None
        self._last_op: dict[str, Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.reconciled_unknown: bool = False
        self._last_refresh_mono: float = 0.0

    def _stale_windows(self) -> tuple[float, float]:
        # Freshness thresholds: 3x nominal polling interval
        return (
            max(15.0, self.settings.poll_ubuntu_interval * 3.0),
            max(45.0, self.settings.poll_openwrt_interval * 3.0),
        )

    def get_active_op(self) -> dict[str, Any] | None:
        if self._active_op_id and self._active_op_id in self._operations:
            op = self._operations[self._active_op_id]
            if op.get("status") == "running":
                return op
        return None

    def get_operation(self, op_id: str) -> dict[str, Any] | None:
        if op_id in self._operations:
            return self._operations[op_id]
        if self._last_op and self._last_op.get("op_id") == op_id:
            return self._last_op
        return None

    async def refresh_all(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and (now - self._last_refresh_mono) < 2.0:
            return self.get_status_payload()
        self._last_refresh_mono = now
        await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
        await self.main_router.collect()
        # If previously in reconciled_unknown, clear automatically once fresh dual-node probe is clean
        if self.reconciled_unknown:
            ev = self.evaluate()
            if ev.cluster_state in ("normal", "maintenance_active", "failover"):
                self.reconciled_unknown = False
                if self._last_op and self._last_op.get("status") == "reconciled_unknown":
                    self._last_op["status"] = "reconciled_ok"
                    self._last_op["updated_at"] = _now_iso()
                    self.op_store.save(self._last_op)
        return self.get_status_payload()

    async def reconcile_on_startup(self) -> None:
        """Inspect persisted op_state.json on startup & probe both nodes freshly."""
        persisted = self.op_store.load()
        if persisted:
            self._last_op = persisted
            if persisted.get("op_id"):
                self._operations[persisted["op_id"]] = persisted

        await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
        await self.main_router.collect()

        if persisted and persisted.get("status") in (
            "running",
            "in_progress",
            "entering_maintenance",
            "recovering",
            "reconciled_unknown",
        ):
            ev = self.evaluate(ignore_reconciled=True)
            if ev.cluster_state in ("normal", "maintenance_active", "failover"):
                persisted["status"] = "completed"
                persisted["detail"] = f"Reconciled clean on startup ({ev.cluster_state})"
                persisted["updated_at"] = _now_iso()
                self.reconciled_unknown = False
            else:
                persisted["status"] = "reconciled_unknown"
                persisted["detail"] = f"Interrupted op could not be confirmed clean on startup ({ev.cluster_state})"
                persisted["updated_at"] = _now_iso()
                self.reconciled_unknown = True
            self.op_store.save(persisted)
            self.audit.log(
                "startup_reconcile",
                result="unknown" if self.reconciled_unknown else "ok",
                op_id=persisted.get("op_id"),
                detail=persisted["detail"],
            )

    def evaluate(self, *, ignore_reconciled: bool = False) -> ClusterEvaluation:
        u_stale, o_stale = self._stale_windows()
        now_mono = time.monotonic()
        u_dict = self.ubuntu.snapshot.to_dict(stale_after=u_stale, now_mono=now_mono)
        o_dict = self.openwrt.snapshot.to_dict(stale_after=o_stale, now_mono=now_mono)
        return evaluate_cluster_state(
            u_dict,
            o_dict,
            active_op=self.get_active_op(),
            last_op=self._last_op,
            reconciled_unknown=False if ignore_reconciled else self.reconciled_unknown,
        )

    def get_status_payload(self) -> dict[str, Any]:
        u_stale, o_stale = self._stale_windows()
        now_mono = time.monotonic()
        u_dict = self.ubuntu.snapshot.to_dict(stale_after=u_stale, now_mono=now_mono)
        o_dict = self.openwrt.snapshot.to_dict(stale_after=o_stale, now_mono=now_mono)
        ev = evaluate_cluster_state(
            u_dict,
            o_dict,
            active_op=self.get_active_op(),
            last_op=self._last_op,
            reconciled_unknown=self.reconciled_unknown,
        )
        return {
            "cluster_state": ev.cluster_state,
            "vip": self.settings.vip,
            "vip_holder": ev.vip_holder,
            "maintenance": {
                "intent": ev.maintenance_intent,
                "safe_to_maintain_ubuntu": ev.safe_to_maintain_ubuntu,
                "manual_recovery_cmd": "sudo /usr/local/bin/dsr-web-helper maintenance-exit",
            },
            "reconciled_unknown": self.reconciled_unknown,
            "write_blocked_reason": ev.write_blocked_reason,
            "active_operation": self.get_active_op(),
            "last_operation": self._last_op,
            "nodes": {
                "ubuntu": u_dict,
                "openwrt": o_dict,
            },
            "main_router": self.main_router.snapshot,
        }

    def _begin_op_or_409(self, action: str, client_ip: str) -> dict[str, Any]:
        active = self.get_active_op()
        if active is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "operation_in_progress",
                    "message": f"Operation {active['action']} is already running",
                    "op_id": active["op_id"],
                },
            )
        if self.reconciled_unknown:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "reconciled_unknown",
                    "message": "Previous operation state is unverified; refresh dual-node status before writing",
                    "op_id": (self._last_op or {}).get("op_id"),
                },
            )
        try:
            self.flock.acquire_or_raise()
        except ClusterLockBusyError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "lock_busy", "message": str(exc)},
            ) from exc

        op_id = f"op-{secrets.token_hex(6)}"
        rec: dict[str, Any] = {
            "op_id": op_id,
            "action": action,
            "status": "running",
            "started_at": _now_iso(),
            "updated_at": _now_iso(),
            "client_ip": client_ip,
            "detail": "",
        }
        self._operations[op_id] = rec
        self._active_op_id = op_id
        self._last_op = rec
        self.op_store.save(rec)
        return rec

    def _finish_op(self, rec: dict[str, Any], final_status: str, detail: str) -> None:
        rec["status"] = final_status
        rec["detail"] = detail
        rec["updated_at"] = _now_iso()
        if self._active_op_id == rec["op_id"]:
            self._active_op_id = None
        self._last_op = rec
        self.op_store.save(rec)
        self.flock.release()

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def start_maintenance_enter(self, client_ip: str) -> dict[str, Any]:
        # Pre-flight fresh dual-node check BEFORE acquiring lock
        await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
        ev = self.evaluate()
        if ev.cluster_state in ("split_brain", "unknown"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": ev.cluster_state, "message": f"Cannot enter maintenance in state {ev.cluster_state}"},
            )
        if not self.openwrt.snapshot.reachable or self.openwrt.snapshot.healthy is not True:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "backup_unhealthy", "message": "OpenWrt backup must be reachable and healthy before entering maintenance"},
            )

        rec = self._begin_op_or_409("maintenance_enter", client_ip)
        self.audit.log("maintenance_enter", result="started", client_ip=client_ip, op_id=rec["op_id"])

        async def _run() -> None:
            try:
                ok, err = await self.ubuntu.maintenance_enter()
                if not ok:
                    self._finish_op(rec, "failed", f"helper maintenance-enter failed: {err}")
                    self.audit.log("maintenance_enter", result="failed", client_ip=client_ip, op_id=rec["op_id"], detail=err)
                    return

                deadline = time.monotonic() + self.settings.maintenance_enter_timeout
                while True:
                    await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
                    u_s = self.ubuntu.snapshot
                    o_s = self.openwrt.snapshot
                    if u_s.reachable and o_s.reachable and (o_s.vip_held is True) and (u_s.vip_held is False) and (o_s.healthy is True):
                        self._finish_op(rec, "completed", "VIP handed over to OpenWrt backup; safe to maintain Ubuntu")
                        self.audit.log("maintenance_enter", result="completed", client_ip=client_ip, op_id=rec["op_id"])
                        return
                    if time.monotonic() >= deadline:
                        # Keep sentinel in place, mark maintenance_unverified!
                        self._finish_op(
                            rec,
                            "maintenance_unverified",
                            "Timed out waiting for OpenWrt VIP takeover; sentinel retained — DO NOT power off Ubuntu",
                        )
                        self.audit.log("maintenance_enter", result="maintenance_unverified", client_ip=client_ip, op_id=rec["op_id"])
                        return
                    await asyncio.sleep(self.settings.transition_fast_poll_interval)
            except Exception as exc:
                self._finish_op(rec, "maintenance_unverified", f"unexpected error: {exc}")

        self._spawn_bg(_run())
        return rec

    async def start_maintenance_exit(self, client_ip: str) -> dict[str, Any]:
        await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
        ev = self.evaluate()
        if ev.cluster_state == "split_brain":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "split_brain", "message": "Refusing maintenance exit during split-brain"},
            )
        rec = self._begin_op_or_409("maintenance_exit", client_ip)
        self.audit.log("maintenance_exit", result="started", client_ip=client_ip, op_id=rec["op_id"])

        async def _run() -> None:
            try:
                ok, err = await self.ubuntu.maintenance_exit()
                if not ok:
                    self._finish_op(rec, "failed", f"helper maintenance-exit failed: {err}")
                    self.audit.log("maintenance_exit", result="failed", client_ip=client_ip, op_id=rec["op_id"], detail=err)
                    return

                deadline = time.monotonic() + self.settings.maintenance_exit_timeout
                while True:
                    await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
                    u_s = self.ubuntu.snapshot
                    o_s = self.openwrt.snapshot
                    if u_s.reachable and o_s.reachable and (u_s.vip_held is True) and (o_s.vip_held is False) and (u_s.healthy is True):
                        self._finish_op(rec, "completed", "Ubuntu reclaimed VIP cleanly")
                        self.audit.log("maintenance_exit", result="completed", client_ip=client_ip, op_id=rec["op_id"])
                        return
                    if time.monotonic() >= deadline:
                        self._finish_op(
                            rec,
                            "recovery_unverified",
                            "Sentinel removed, but Ubuntu did not reclaim VIP within timeout",
                        )
                        self.audit.log("maintenance_exit", result="recovery_unverified", client_ip=client_ip, op_id=rec["op_id"])
                        return
                    await asyncio.sleep(self.settings.transition_fast_poll_interval)
            except Exception as exc:
                self._finish_op(rec, "recovery_unverified", f"unexpected error: {exc}")

        self._spawn_bg(_run())
        return rec

    async def start_restart(
        self,
        *,
        node: str,
        service: str,
        force_when_peer_unhealthy: bool,
        client_ip: str,
    ) -> dict[str, Any]:
        if node not in ("ubuntu", "openwrt"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="node must be 'ubuntu' or 'openwrt'")
        allowed_svcs = {
            "ubuntu": ("mihomo", "mosdns", "nftables"),
            "openwrt": ("openclash", "mosdns"),
        }
        if service not in allowed_svcs[node]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported service {service!r} for node {node!r}",
            )

        await asyncio.gather(self.ubuntu.collect(), self.openwrt.collect())
        ev = self.evaluate()

        # Hard guardrails NEVER bypassed by force_when_peer_unhealthy!
        if ev.cluster_state in ("split_brain", "unknown"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": ev.cluster_state,
                    "message": f"Cannot restart service while cluster_state={ev.cluster_state}",
                },
            )
        if self.reconciled_unknown:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "reconciled_unknown", "message": "Cannot restart while reconciled_unknown"},
            )

        # Symmetric active-VIP guardrail: applies equally whether ubuntu or openwrt holds VIP
        target_snap = self.ubuntu.snapshot if node == "ubuntu" else self.openwrt.snapshot
        peer_snap = self.openwrt.snapshot if node == "ubuntu" else self.ubuntu.snapshot
        if target_snap.vip_held is True:
            peer_ok = peer_snap.reachable and (peer_snap.healthy is True)
            if not peer_ok and not force_when_peer_unhealthy:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "peer_unhealthy",
                        "message": (
                            f"Node '{node}' currently holds VIP and peer '{peer_snap.node}' is not confirmed healthy. "
                            "Pass force_when_peer_unhealthy=true to override."
                        ),
                    },
                )

        rec = self._begin_op_or_409(f"restart:{node}:{service}", client_ip)
        self.audit.log(
            f"restart_{node}_{service}",
            result="started",
            client_ip=client_ip,
            op_id=rec["op_id"],
            extra={"force_when_peer_unhealthy": force_when_peer_unhealthy},
        )

        async def _run() -> None:
            try:
                if node == "ubuntu":
                    ok, msg = await self.ubuntu.restart_service(service)
                    await self.ubuntu.collect()
                    healthy_after = self.ubuntu.snapshot.healthy is True
                else:
                    ok, msg = await self.openwrt.restart_service(service)
                    await self.openwrt.collect()
                    healthy_after = self.openwrt.snapshot.healthy is True

                if ok and healthy_after:
                    self._finish_op(rec, "completed", f"Restarted {node}/{service} and health verified")
                    self.audit.log(f"restart_{node}_{service}", result="completed", client_ip=client_ip, op_id=rec["op_id"])
                else:
                    self._finish_op(rec, "failed", f"Restart {node}/{service} ok={ok} healthy_after={healthy_after}: {msg}")
                    self.audit.log(f"restart_{node}_{service}", result="failed", client_ip=client_ip, op_id=rec["op_id"], detail=msg)
            except Exception as exc:
                self._finish_op(rec, "failed", f"unexpected error: {exc}")

        self._spawn_bg(_run())
        return rec

    async def shutdown(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self.flock.release()
