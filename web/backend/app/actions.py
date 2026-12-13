"""Cluster coordinator: unified lock-first guardrails, real-health maintenance gates,
strict startup reconciliation, deadline-based restart verification, and MAC cross-check."""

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
from .lock import (
    BLOCKING_OP_STATUSES,
    ClusterFlock,
    ClusterLockBusyError,
    ClusterLockUnavailableError,
    OpStateStore,
)
from .redact import redact_text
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
        self.flock = ClusterFlock(settings.cluster_lock_path, auto_create=settings.cluster_lock_auto_create)
        self.op_store = OpStateStore(settings.op_state_path)

        self._operations: dict[str, dict[str, Any]] = {}
        self._active_op_id: str | None = None
        self._last_op: dict[str, Any] | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self.reconciled_unknown: bool = False
        self._pending_cli_op_id: str | None = None
        self._last_refresh_mono: float = 0.0

    def _stale_windows(self) -> tuple[float, float]:
        return (
            max(15.0, self.settings.poll_ubuntu_interval * 3.0),
            max(45.0, self.settings.poll_openwrt_interval * 3.0),
        )

    def _expected_vip_mac(self) -> str | None:
        if self.ubuntu.snapshot.vip_held is True and self.openwrt.snapshot.vip_held is False:
            return self.ubuntu.snapshot.mac
        if self.openwrt.snapshot.vip_held is True and self.ubuntu.snapshot.vip_held is False:
            return self.openwrt.snapshot.mac
        return None

    def get_active_op(self) -> dict[str, Any] | None:
        if self._active_op_id and self._active_op_id in self._operations:
            op = self._operations[self._active_op_id]
            if op.get("status") in ("running", "in_progress"):
                return op
        return None

    def get_operation(self, op_id: str) -> dict[str, Any] | None:
        if op_id in self._operations:
            return self._operations[op_id]
        if self._last_op and self._last_op.get("op_id") == op_id:
            return self._last_op
        return None

    def _maybe_clear_unverified_states(self) -> None:
        """Clear Web-originated unverified states ONLY inside a non-blocking flock
        after re-verifying op_state.json identity and exact dual-node steady state.
        NEVER auto-clears `source == "cli"` records (requires explicit admin confirm)."""
        u = self.ubuntu.snapshot
        o = self.openwrt.snapshot
        both_fresh = u.reachable and o.reachable and (u.vip_held is not None) and (o.vip_held is not None)
        if not both_fresh:
            return

        if not self._last_op and not self.reconciled_unknown:
            return

        # Never auto-clear CLI-originated uncertain / non-pending blocking states
        if (
            self._pending_cli_op_id is None
            and (self._last_op or {}).get("source") == "cli"
            and (self._last_op or {}).get("status") in BLOCKING_OP_STATUSES
        ):
            self.reconciled_unknown = True
            return

        # Acquire non-blocking flock before inspecting/mutating op_state.json (skip if busy)
        try:
            acquired = self.flock.try_acquire()
        except ClusterLockUnavailableError:
            return
        if not acquired:
            return

        try:
            persisted = self.op_store.load()
            if self.reconciled_unknown and self._pending_cli_op_id is not None:
                if not persisted or persisted.get("op_id") == "corrupted":
                    if persisted:
                        self._last_op = persisted
                    self._pending_cli_op_id = None
                    return
                self._last_op = persisted
                ev = self.evaluate(ignore_reconciled=True)
                unique_healthy_holder = (
                    (u.vip_held is True and o.vip_held is False and u.healthy is True)
                    or (o.vip_held is True and u.vip_held is False and o.healthy is True)
                )
                if (
                    persisted.get("source") == "cli"
                    and persisted.get("action") == "cli_sync"
                    and persisted.get("op_id") == self._pending_cli_op_id
                    and persisted.get("status") == "completed"
                    and ev.cluster_state in ("normal", "maintenance_active", "failover")
                    and unique_healthy_holder
                ):
                    # Preserve CLI's completed record untouched; clear in-memory block only
                    self.reconciled_unknown = False
                    self._pending_cli_op_id = None
                    return
                if persisted.get("status") == "uncertain" or persisted.get("op_id") != self._pending_cli_op_id:
                    self._pending_cli_op_id = None
                return

            if not persisted:
                return
            self._last_op = persisted
            src = persisted.get("source", "")
            st = persisted.get("status", "")
            act = persisted.get("action", "")
            if src == "cli" and st in BLOCKING_OP_STATUSES:
                self.reconciled_unknown = True
                return

            # P0-C: Delayed enter-maintenance handover reconciliation
            if act == "maintenance_enter" and st in ("maintenance_unverified", "in_progress", "reconciled_unknown"):
                if (
                    (u.maintenance_sentinel is True)
                    and (u.vip_held is False)
                    and (o.vip_held is True)
                    and (o.healthy is True)
                    and (o.services.get("keepalived") == "active")
                ):
                    persisted["status"] = "completed"
                    persisted["stage"] = "completed"
                    persisted["detail"] = "Confirmed delayed OpenWrt VIP handover; maintenance active"
                    persisted["updated_at"] = _now_iso()
                    self.op_store.save(persisted)
                    self.reconciled_unknown = False
                    return

            # Clear recovery_unverified ONLY when sentinel==False, ubuntu holds VIP, openwrt does not, ubuntu healthy
            if act == "maintenance_exit" and st in ("recovery_unverified", "reconciled_unknown"):
                if (
                    (u.maintenance_sentinel is False)
                    and (u.vip_held is True)
                    and (o.vip_held is False)
                    and (u.healthy is True)
                ):
                    persisted["status"] = "completed"
                    persisted["stage"] = "completed"
                    persisted["detail"] = "Confirmed Ubuntu reclaimed VIP cleanly"
                    persisted["updated_at"] = _now_iso()
                    self.op_store.save(persisted)
                    self.reconciled_unknown = False
                    return

            # Generic Web-originated reconciled_unknown (non-CLI, non-maintenance)
            if self.reconciled_unknown and st == "reconciled_unknown" and src == "web" and persisted.get("op_id") != "corrupted" and act not in ("maintenance_enter", "maintenance_exit"):
                ev = self.evaluate(ignore_reconciled=True)
                if ev.cluster_state in ("normal", "maintenance_active", "failover"):
                    persisted["status"] = "reconciled_ok"
                    persisted["stage"] = "reconciled_ok"
                    persisted["detail"] = "Confirmed clean dual-node state after reconciliation"
                    persisted["updated_at"] = _now_iso()
                    self.op_store.save(persisted)
                    self.reconciled_unknown = False
        finally:
            self.flock.release()

    async def refresh_all(self, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        if not force and (now - self._last_refresh_mono) < 2.0:
            return self.get_status_payload()
        self._last_refresh_mono = now
        await asyncio.gather(
            self.ubuntu.collect(force_fresh=True),
            self.openwrt.collect(force_fresh=True),
        )
        await self.main_router.collect(expected_vip_mac=self._expected_vip_mac())
        self._maybe_clear_unverified_states()
        return self.get_status_payload()

    async def reconcile_on_startup(self) -> None:
        """Inspect persisted op_state.json on startup & perform fresh dual-node probe."""
        persisted = self.op_store.load()
        if persisted:
            self._last_op = persisted
            if persisted.get("op_id"):
                self._operations[persisted["op_id"]] = persisted

        await asyncio.gather(
            self.ubuntu.collect(force_fresh=True),
            self.openwrt.collect(force_fresh=True),
        )
        await self.main_router.collect(expected_vip_mac=self._expected_vip_mac())

        if not persisted:
            return

        st = persisted.get("status", "")
        if st in BLOCKING_OP_STATUSES:
            # P0-B: NEVER auto-clear CLI uncertain; track cli_sync in_progress by op_id for lock-verified completion
            if persisted.get("source") == "cli":
                self.reconciled_unknown = True
                if persisted.get("action") == "cli_sync" and st == "in_progress" and persisted.get("op_id"):
                    self._pending_cli_op_id = str(persisted["op_id"])
                else:
                    self._pending_cli_op_id = None
                self.audit.log(
                    "startup_reconcile",
                    result="unknown",
                    op_id=persisted.get("op_id"),
                    detail=f"CLI op status={st!r} retained pending completion/confirmation",
                )
                return

            if st in ("recovery_unverified", "maintenance_unverified"):
                self._maybe_clear_unverified_states()
                return

            # Acquire non-blocking flock before touching op_state.json
            try:
                got_lock = self.flock.try_acquire()
            except ClusterLockUnavailableError:
                got_lock = False
            if not got_lock:
                self.reconciled_unknown = True
                return

            try:
                # Re-read under lock to verify same (op_id, source, status)
                cur = self.op_store.load()
                if not cur or cur.get("op_id") != persisted.get("op_id") or cur.get("status") != st:
                    self._last_op = cur
                    return
                if cur.get("source") == "cli":
                    self.reconciled_unknown = True
                    return

                u = self.ubuntu.snapshot
                o = self.openwrt.snapshot
                action = cur.get("action", "")
                both_fresh = u.reachable and o.reachable and (u.vip_held is not None) and (o.vip_held is not None)

                confirmed = False
                if both_fresh and cur.get("op_id") != "corrupted":
                    if action == "maintenance_exit":
                        confirmed = (
                            (u.maintenance_sentinel is False)
                            and (u.vip_held is True)
                            and (o.vip_held is False)
                            and (u.healthy is True)
                        )
                    elif action == "maintenance_enter":
                        confirmed = (
                            (u.maintenance_sentinel is True)
                            and (o.vip_held is True)
                            and (u.vip_held is False)
                            and (o.healthy is True)
                            and (o.services.get("keepalived") == "active")
                        )

                if confirmed:
                    cur["status"] = "completed"
                    cur["stage"] = "completed"
                    cur["detail"] = f"Reconciled clean on startup for {action}"
                    cur["updated_at"] = _now_iso()
                    self.reconciled_unknown = False
                else:
                    cur["status"] = "reconciled_unknown"
                    cur["stage"] = "reconciled_unknown"
                    cur["detail"] = f"Interrupted op '{action}' unconfirmed on startup; writes blocked"
                    cur["updated_at"] = _now_iso()
                    self.reconciled_unknown = True
                self._last_op = cur
                self.op_store.save(cur)
                self.audit.log(
                    "startup_reconcile",
                    result="unknown" if self.reconciled_unknown else "ok",
                    op_id=cur.get("op_id"),
                    detail=cur["detail"],
                )
            finally:
                self.flock.release()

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

    async def _lock_and_preflight(self) -> ClusterEvaluation:
        """Unified lock-first guardrail for ALL mutating actions:
        1. Reject if an in-process active op is running (return 409 + op_id).
        2. Acquire OS cross-process flock FIRST.
        3. Re-read persistent op_state.json under lock; reject any blocking/corrupt state.
        4. Trigger a BRAND-NEW force_fresh=True dual-node probe under lock.
        Caller MUST release self.flock on any subsequent rejection before spawning bg task.
        """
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

        try:
            self.flock.acquire_or_raise()
        except ClusterLockBusyError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "lock_busy", "message": str(exc)},
            ) from exc
        except ClusterLockUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "lock_unavailable", "message": str(exc)},
            ) from exc

        try:
            persisted = self.op_store.load()
            if persisted:
                self._last_op = persisted
                pst = persisted.get("status", "")
                if pst in BLOCKING_OP_STATUSES:
                    if pst == "reconciled_unknown":
                        self.reconciled_unknown = True
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail={
                            "code": pst,
                            "message": f"Cluster operation blocked by persisted op_state status={pst!r}",
                            "op_id": persisted.get("op_id"),
                        },
                    )
            if self.reconciled_unknown:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "reconciled_unknown",
                        "message": "Previous operation state is unverified; refresh dual-node status first",
                        "op_id": (self._last_op or {}).get("op_id"),
                    },
                )

            # Brand-new fresh dual-node sample (never reuse stale or in-flight pre-action snapshot!)
            await asyncio.gather(
                self.ubuntu.collect(force_fresh=True),
                self.openwrt.collect(force_fresh=True),
            )
            return self.evaluate()
        except BaseException:
            self.flock.release()
            raise

    def _create_locked_op(self, action: str, target: str, client_ip: str) -> dict[str, Any]:
        op_id = f"op-{secrets.token_hex(6)}"
        rec: dict[str, Any] = {
            "source": "web",
            "op_id": op_id,
            "action": action,
            "target": target,
            "status": "in_progress",
            "stage": "started",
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
        rec["stage"] = final_status
        rec["detail"] = redact_text(detail, max_chars=512)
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
        ev = await self._lock_and_preflight()
        try:
            u = self.ubuntu.snapshot
            o = self.openwrt.snapshot
            if ev.cluster_state in ("split_brain", "unknown", "degraded", "recovery_unverified", "maintenance_unverified"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": ev.cluster_state, "message": f"Cannot enter maintenance in state {ev.cluster_state}"},
                )
            if u.maintenance_sentinel is True:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "already_in_maintenance", "message": "Maintenance sentinel is already active"},
                )
            if not (u.vip_held is True and o.vip_held is False):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "vip_not_on_ubuntu", "message": "Ubuntu must uniquely hold VIP before entering maintenance"},
                )
            if not (o.reachable and o.healthy is True and o.services.get("keepalived") == "active"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "backup_unhealthy",
                        "message": "OpenWrt backup must be reachable, healthy, and running keepalived before entering maintenance",
                    },
                )
            rec = self._create_locked_op("maintenance_enter", "cluster", client_ip)
        except BaseException:
            self.flock.release()
            raise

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
                    await asyncio.gather(
                        self.ubuntu.collect(force_fresh=True),
                        self.openwrt.collect(force_fresh=True),
                    )
                    u_s = self.ubuntu.snapshot
                    o_s = self.openwrt.snapshot
                    if u_s.reachable and o_s.reachable and (o_s.vip_held is True) and (u_s.vip_held is False) and (o_s.healthy is True):
                        self._finish_op(rec, "completed", "VIP handed over to OpenWrt backup; safe to maintain Ubuntu")
                        self.audit.log("maintenance_enter", result="completed", client_ip=client_ip, op_id=rec["op_id"])
                        return
                    if time.monotonic() >= deadline:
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
        ev = await self._lock_and_preflight()
        try:
            u = self.ubuntu.snapshot
            if ev.cluster_state in ("split_brain", "unknown"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": ev.cluster_state, "message": f"Refusing maintenance exit in state {ev.cluster_state}"},
                )
            if u.maintenance_sentinel is not True:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={"code": "not_in_maintenance", "message": "Maintenance sentinel is not active"},
                )
            if u.healthy is not True:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ubuntu_unhealthy",
                        "message": "Ubuntu failed real health check; refusing to exit maintenance mode",
                    },
                )
            rec = self._create_locked_op("maintenance_exit", "cluster", client_ip)
        except BaseException:
            self.flock.release()
            raise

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
                    await asyncio.gather(
                        self.ubuntu.collect(force_fresh=True),
                        self.openwrt.collect(force_fresh=True),
                    )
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

        ev = await self._lock_and_preflight()
        try:
            u = self.ubuntu.snapshot
            o = self.openwrt.snapshot
            # Hard guardrails NEVER bypassed by force_when_peer_unhealthy!
            if ev.cluster_state in ("split_brain", "unknown", "recovery_unverified", "maintenance_unverified"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": ev.cluster_state,
                        "message": f"Cannot restart service while cluster_state={ev.cluster_state}",
                    },
                )
            if u.vip_held is False and o.vip_held is False:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "no_vip_holder",
                        "message": "Neither node holds VIP (degraded/no_vip_holder); refusing restart",
                    },
                )

            target_snap = u if node == "ubuntu" else o
            peer_snap = o if node == "ubuntu" else u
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

            rec = self._create_locked_op(f"restart:{node}:{service}", f"{node}:{service}", client_ip)
        except BaseException:
            self.flock.release()
            raise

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
                    deadline = time.monotonic() + self.settings.restart_health_timeout_ubuntu
                    collector = self.ubuntu
                else:
                    ok, msg = await self.openwrt.restart_service(service)
                    deadline = time.monotonic() + self.settings.restart_health_timeout_openwrt
                    collector = self.openwrt

                if not ok:
                    self._finish_op(rec, "failed", f"Restart {node}/{service} command failed: {msg}")
                    self.audit.log(f"restart_{node}_{service}", result="failed", client_ip=client_ip, op_id=rec["op_id"], detail=msg)
                    return

                # Post-restart real deadline polling with force_fresh=True
                healthy_after = False
                while True:
                    snap = await collector.collect(force_fresh=True)
                    if snap.reachable and snap.healthy is True:
                        healthy_after = True
                        break
                    if time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(min(1.0, self.settings.transition_fast_poll_interval))

                if healthy_after:
                    self._finish_op(rec, "completed", f"Restarted {node}/{service} and health verified")
                    self.audit.log(f"restart_{node}_{service}", result="completed", client_ip=client_ip, op_id=rec["op_id"])
                else:
                    self._finish_op(rec, "failed", f"Restart {node}/{service} completed but health did not pass within deadline")
                    self.audit.log(f"restart_{node}_{service}", result="failed", client_ip=client_ip, op_id=rec["op_id"], detail="post-restart health timeout")
            except Exception as exc:
                self._finish_op(rec, "failed", f"unexpected error: {exc}")

        self._spawn_bg(_run())
        return rec

    async def confirm_reconcile(self, client_ip: str) -> dict[str, Any]:
        """Explicit admin confirmation endpoint to clear CLI `uncertain` or `reconciled_unknown`
        ONLY after acquiring flock and verifying a fresh clean dual-node steady state."""
        active = self.get_active_op()
        if active is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"code": "operation_in_progress", "message": "Cannot confirm reconcile while an operation is active"},
            )
        try:
            self.flock.acquire_or_raise()
        except ClusterLockBusyError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "lock_busy", "message": str(exc)}) from exc
        except ClusterLockUnavailableError as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail={"code": "lock_unavailable", "message": str(exc)}) from exc

        try:
            await asyncio.gather(
                self.ubuntu.collect(force_fresh=True),
                self.openwrt.collect(force_fresh=True),
            )
            await self.main_router.collect(expected_vip_mac=self._expected_vip_mac())
            ev = self.evaluate(ignore_reconciled=True)
            if ev.cluster_state not in ("normal", "maintenance_active", "failover"):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": ev.cluster_state,
                        "message": f"Cannot confirm reconcile while cluster_state={ev.cluster_state}",
                    },
                )
            persisted = self.op_store.load() or {
                "source": "web",
                "op_id": f"reconcile-{secrets.token_hex(4)}",
                "action": "reconcile_confirm",
                "target": "cluster",
            }
            persisted["status"] = "reconciled_confirmed"
            persisted["stage"] = "confirmed"
            persisted["detail"] = f"Admin confirmed clean dual-node state ({ev.cluster_state})"
            persisted["updated_at"] = _now_iso()
            self._last_op = persisted
            self.reconciled_unknown = False
            self._pending_cli_op_id = None
            self.op_store.save(persisted)
            self.audit.log(
                "reconcile_confirm",
                result="ok",
                client_ip=client_ip,
                op_id=persisted.get("op_id"),
                detail=persisted["detail"],
            )
            return self.get_status_payload()
        finally:
            self.flock.release()

    async def shutdown(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self.flock.release()
