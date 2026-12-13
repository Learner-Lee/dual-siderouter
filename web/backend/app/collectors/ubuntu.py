"""Ubuntu Master local collector (strict boolean parsing, force_fresh, MAC capture)."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from ..config import WebSettings
from ..redact import redact_text, sanitize_logs
from .runner import CommandRunner


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def parse_strict_bool(val: Any) -> bool | None:
    """Parse boolean strictly: True/False or 'true'/'false' only; anything else -> None."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low == "true":
            return True
        if low == "false":
            return False
    return None


@dataclass
class NodeSnapshot:
    node: str
    reachable: bool = False
    vip_held: bool | None = None
    healthy: bool | None = None
    maintenance_sentinel: bool | None = None
    mac: str | None = None
    services: dict[str, str] = field(default_factory=dict)
    mihomo: dict[str, Any] | None = None
    conntrack: int | None = None
    sampled_at: str | None = None
    sampled_mono: float = 0.0
    last_ok_at: str | None = None
    error: str | None = None

    def to_dict(self, *, stale_after: float, now_mono: float) -> dict[str, Any]:
        age = round(max(0.0, now_mono - self.sampled_mono), 1) if self.sampled_mono > 0 else None
        stale = (age is None) or (age > stale_after) or (not self.reachable)
        return {
            "node": self.node,
            "reachable": self.reachable,
            "vip_held": self.vip_held,
            "healthy": self.healthy,
            "maintenance_sentinel": self.maintenance_sentinel,
            "mac": self.mac,
            "services": self.services,
            "mihomo": self.mihomo,
            "conntrack": self.conntrack,
            "sampled_at": self.sampled_at,
            "last_ok_at": self.last_ok_at,
            "age_seconds": age,
            "stale": stale,
            "error": self.error,
        }


class UbuntuCollector:
    """Single-flight collector for physical node `ubuntu` via dsr-web-helper."""

    def __init__(self, settings: WebSettings, runner: CommandRunner) -> None:
        self.settings = settings
        self.runner = runner
        self.snapshot = NodeSnapshot(node="ubuntu")
        self._inflight: asyncio.Task[NodeSnapshot] | None = None
        self._failures = 0

    def _helper_argv(self, subcmd: str) -> list[str]:
        if self.settings.use_sudo_for_helper:
            return ["sudo", "-n", self.settings.helper_path, subcmd]
        return [self.settings.helper_path, subcmd]

    async def collect(self, *, force_fresh: bool = False) -> NodeSnapshot:
        """Coalesced status collection; `force_fresh=True` ALWAYS runs a brand-new probe."""
        if force_fresh:
            return await self._do_collect()
        if self._inflight is not None and not self._inflight.done():
            return await self._inflight
        self._inflight = asyncio.create_task(self._do_collect())
        try:
            return await self._inflight
        finally:
            self._inflight = None

    async def _do_collect(self) -> NodeSnapshot:
        res = await self.runner.run(self._helper_argv("status-local"), timeout=5.0)
        now_mono = time.monotonic()
        now_iso = _now_iso()
        if res.returncode == 0 and res.stdout.strip():
            try:
                data = json.loads(res.stdout)
                vip_query_err = parse_strict_bool(data.get("vip_query_err")) is True
                vip_val = None if vip_query_err else parse_strict_bool(data.get("vip_held"))
                healthy_val = parse_strict_bool(data.get("healthy"))
                sentinel_val = parse_strict_bool(data.get("maintenance_sentinel"))
                mac_val = str(data.get("mac") or "").strip() or None
                err_msg = "VIP interface query failed (vip_held=null)" if vip_query_err or vip_val is None else None
                self._failures = 0
                self.snapshot = NodeSnapshot(
                    node="ubuntu",
                    reachable=True,
                    vip_held=vip_val,
                    healthy=healthy_val,
                    maintenance_sentinel=sentinel_val,
                    mac=mac_val,
                    services=data.get("services") or {},
                    mihomo=data.get("mihomo"),
                    conntrack=data.get("conntrack"),
                    sampled_at=data.get("sampled_at") or now_iso,
                    sampled_mono=now_mono,
                    last_ok_at=now_iso,
                    error=err_msg,
                )
                return self.snapshot
            except (json.JSONDecodeError, TypeError) as exc:
                err = redact_text(f"invalid helper JSON: {exc}")
        else:
            err = redact_text(res.stderr.strip() or f"helper exited with rc={res.returncode}")

        self._failures += 1
        self.snapshot = NodeSnapshot(
            node="ubuntu",
            reachable=False,
            vip_held=None,
            healthy=None,
            maintenance_sentinel=self.snapshot.maintenance_sentinel,
            mac=self.snapshot.mac,
            services={},
            mihomo=None,
            conntrack=None,
            sampled_at=now_iso,
            sampled_mono=now_mono,
            last_ok_at=self.snapshot.last_ok_at,
            error=err,
        )
        return self.snapshot

    async def run_health_verbose(self) -> dict[str, Any]:
        res = await self.runner.run(self._helper_argv("health-check-verbose"), timeout=5.0)
        checks: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if line.startswith("CHECK_") and "=" in line:
                k, v = line.split("=", 1)
                checks[k[6:].lower()] = v.strip()
        return {
            "node": "ubuntu",
            "ok": res.returncode == 0,
            "checks": checks,
            "error": None if res.returncode == 0 else redact_text(res.stderr.strip() or f"rc={res.returncode}"),
        }

    async def fetch_logs(self, service: str, lines: int = 50) -> list[str]:
        allowed = {
            "keepalived": "logs-keepalived",
            "mihomo": "logs-mihomo",
            "mosdns": "logs-mosdns",
            "nftables": "logs-nftables",
        }
        if service not in allowed:
            raise ValueError(f"Unsupported ubuntu log service: {service!r}")
        res = await self.runner.run(self._helper_argv(allowed[service]), timeout=5.0)
        return sanitize_logs(res.stdout, max_lines=lines)

    async def restart_service(self, service: str) -> tuple[bool, str]:
        allowed = {
            "mihomo": "restart-mihomo",
            "mosdns": "restart-mosdns",
            "nftables": "restart-nftables",
        }
        if service not in allowed:
            raise ValueError(f"Unsupported ubuntu restart service: {service!r}")
        res = await self.runner.run(self._helper_argv(allowed[service]), timeout=15.0)
        return res.returncode == 0, redact_text(res.stderr.strip() or res.stdout.strip())

    async def maintenance_enter(self) -> tuple[bool, str]:
        res = await self.runner.run(self._helper_argv("maintenance-enter"), timeout=5.0)
        return res.returncode == 0, redact_text(res.stderr.strip() or res.stdout.strip())

    async def maintenance_exit(self) -> tuple[bool, str]:
        res = await self.runner.run(self._helper_argv("maintenance-exit"), timeout=5.0)
        return res.returncode == 0, redact_text(res.stderr.strip() or res.stdout.strip())
