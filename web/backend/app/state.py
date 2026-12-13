"""Deterministic 7+1 cluster & maintenance state machine with strict write guards."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ClusterEvaluation:
    cluster_state: str
    vip_holder: str | None  # "ubuntu" | "openwrt" | "both" | None
    maintenance_intent: bool
    safe_to_maintain_ubuntu: bool
    write_blocked_reason: str | None


def evaluate_cluster_state(
    ubuntu: dict[str, Any],
    openwrt: dict[str, Any],
    *,
    active_op: dict[str, Any] | None = None,
    last_op: dict[str, Any] | None = None,
    reconciled_unknown: bool = False,
) -> ClusterEvaluation:
    """Compute canonical cluster state from 4 independent dimensions:
    1. maintenance_sentinel (on ubuntu)
    2. live VIP ownership on both nodes (strict True/False; None => vip_unknown!)
    3. true health on both nodes
    4. active / last operation state
    """
    u_ok = bool(ubuntu.get("reachable")) and not bool(ubuntu.get("stale"))
    o_ok = bool(openwrt.get("reachable")) and not bool(openwrt.get("stale"))
    u_vip = ubuntu.get("vip_held")
    o_vip = openwrt.get("vip_held")
    u_healthy = ubuntu.get("healthy")
    o_healthy = openwrt.get("healthy")
    sentinel = bool(ubuntu.get("maintenance_sentinel"))

    if u_ok and o_ok and u_vip is not None and o_vip is not None:
        if u_vip is True and o_vip is True:
            vip_holder: str | None = "both"
        elif u_vip is True:
            vip_holder = "ubuntu"
        elif o_vip is True:
            vip_holder = "openwrt"
        else:
            vip_holder = None
    elif u_ok and u_vip is True:
        vip_holder = "ubuntu"
    elif o_ok and o_vip is True:
        vip_holder = "openwrt"
    else:
        vip_holder = None

    # 1. Split-brain always takes highest priority (blocks all writes)
    if u_ok and o_ok and u_vip is True and o_vip is True:
        return ClusterEvaluation(
            cluster_state="split_brain",
            vip_holder="both",
            maintenance_intent=sentinel,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason="split_brain",
        )

    # 2. Active transition ops
    if active_op and active_op.get("status") in ("running", "in_progress"):
        act = active_op.get("action")
        if act == "maintenance_enter":
            return ClusterEvaluation(
                cluster_state="entering_maintenance",
                vip_holder=vip_holder,
                maintenance_intent=True,
                safe_to_maintain_ubuntu=False,
                write_blocked_reason="operation_in_progress",
            )
        if act == "maintenance_exit":
            return ClusterEvaluation(
                cluster_state="recovering",
                vip_holder=vip_holder,
                maintenance_intent=False,
                safe_to_maintain_ubuntu=False,
                write_blocked_reason="operation_in_progress",
            )

    # 3. Any unreachable/stale node OR vip_held is None (IP query failed) -> unknown / unverified!
    if not u_ok or not o_ok or u_vip is None or o_vip is None:
        reason = "reconciled_unknown" if reconciled_unknown else (
            "vip_unknown" if (u_ok and o_ok and (u_vip is None or o_vip is None)) else "node_unreachable_or_stale"
        )
        if sentinel and u_ok and not o_ok:
            return ClusterEvaluation(
                cluster_state="maintenance_unverified",
                vip_holder=vip_holder,
                maintenance_intent=True,
                safe_to_maintain_ubuntu=False,
                write_blocked_reason="reconciled_unknown" if reconciled_unknown else "maintenance_unverified",
            )
        return ClusterEvaluation(
            cluster_state="unknown",
            vip_holder=vip_holder,
            maintenance_intent=sentinel,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason=reason,
        )

    write_guard = "reconciled_unknown" if reconciled_unknown else None
    last_status = (last_op or {}).get("status")

    # 4. Neither node holds VIP -> degraded (no_vip_holder blocks writes!)
    if u_vip is False and o_vip is False:
        return ClusterEvaluation(
            cluster_state="degraded",
            vip_holder=None,
            maintenance_intent=sentinel,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason=write_guard or "no_vip_holder",
        )

    # 5. Maintenance sentinel IS present
    if sentinel:
        if o_vip is True and u_vip is False:
            if o_healthy is True and last_status != "maintenance_unverified":
                return ClusterEvaluation(
                    cluster_state="maintenance_active",
                    vip_holder="openwrt",
                    maintenance_intent=True,
                    safe_to_maintain_ubuntu=(write_guard is None),
                    write_blocked_reason=write_guard,
                )
            return ClusterEvaluation(
                cluster_state="maintenance_unverified",
                vip_holder="openwrt",
                maintenance_intent=True,
                safe_to_maintain_ubuntu=False,
                write_blocked_reason=write_guard or "maintenance_unverified",
            )
        if last_status == "maintenance_unverified":
            return ClusterEvaluation(
                cluster_state="maintenance_unverified",
                vip_holder="ubuntu",
                maintenance_intent=True,
                safe_to_maintain_ubuntu=False,
                write_blocked_reason=write_guard or "maintenance_unverified",
            )
        return ClusterEvaluation(
            cluster_state="maintenance_emergency_takeover",
            vip_holder="ubuntu",
            maintenance_intent=True,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason=write_guard or "maintenance_emergency_takeover",
        )

    # 6. Maintenance sentinel is ABSENT
    if u_vip is True and o_vip is False:
        if u_healthy is True:
            return ClusterEvaluation(
                cluster_state="normal",
                vip_holder="ubuntu",
                maintenance_intent=False,
                safe_to_maintain_ubuntu=False,
                write_blocked_reason=write_guard,
            )
        return ClusterEvaluation(
            cluster_state="degraded",
            vip_holder="ubuntu",
            maintenance_intent=False,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason=write_guard or "ubuntu_unhealthy",
        )

    # Sentinel absent & OpenWrt uniquely holds VIP:
    if last_status == "recovery_unverified":
        return ClusterEvaluation(
            cluster_state="recovery_unverified",
            vip_holder="openwrt",
            maintenance_intent=False,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason=write_guard or "recovery_unverified",
        )
    if o_healthy is True:
        return ClusterEvaluation(
            cluster_state="failover",
            vip_holder="openwrt",
            maintenance_intent=False,
            safe_to_maintain_ubuntu=False,
            write_blocked_reason=write_guard,
        )
    return ClusterEvaluation(
        cluster_state="degraded",
        vip_holder="openwrt",
        maintenance_intent=False,
        safe_to_maintain_ubuntu=False,
        write_blocked_reason=write_guard or "openwrt_unhealthy",
    )
