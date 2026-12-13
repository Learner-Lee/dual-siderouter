"""OpenWrt Backup SSH collector (Dropbear forced-command agent, single-flight + backoff)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any

from ..config import WebSettings
from ..redact import sanitize_logs
from .runner import CommandRunner
from .ubuntu import NodeSnapshot


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class OpenWrtCollector:
    """Single-flight SSH collector for physical node `openwrt` with failure backoff."""

    BACKOFF_STEPS = (15.0, 30.0, 60.0)

    def __init__(self, settings: WebSettings, runner: CommandRunner) -> None:
        self.settings = settings
        self.runner = runner
        self.snapshot = NodeSnapshot(node="openwrt")
        self._inflight: asyncio.Task[NodeSnapshot] | None = None
        self.consecutive_failures = 0

    def _ssh_argv(self, remote_cmd: str) -> list[str]:
        return [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=3",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.settings.known_hosts_path}",
            "-i", self.settings.backup_ssh_key,
            self.settings.backup_ssh,
            remote_cmd,
        ]

    @property
    def current_backoff_interval(self) -> float:
        if self.consecutive_failures <= 0:
            return self.settings.poll_openwrt_interval
        idx = min(self.consecutive_failures - 1, len(self.BACKOFF_STEPS) - 1)
        return self.BACKOFF_STEPS[idx]

    async def collect(self) -> NodeSnapshot:
        if self._inflight is not None and not self._inflight.done():
            return await self._inflight
        self._inflight = asyncio.create_task(self._do_collect())
        try:
            return await self._inflight
        finally:
            self._inflight = None

    async def _do_collect(self) -> NodeSnapshot:
        res = await self.runner.run(self._ssh_argv("status"), timeout=4.0)
        now_mono = time.monotonic()
        now_iso = _now_iso()
        if res.returncode == 0 and res.stdout.strip():
            try:
                data = json.loads(res.stdout)
                self.consecutive_failures = 0
                self.snapshot = NodeSnapshot(
                    node="openwrt",
                    reachable=True,
                    vip_held=bool(data.get("vip_held")) if data.get("vip_held") is not None else None,
                    healthy=bool(data.get("healthy")) if data.get("healthy") is not None else None,
                    maintenance_sentinel=None,
                    services=data.get("services") or {},
                    mihomo=data.get("mihomo"),
                    conntrack=data.get("conntrack"),
                    sampled_at=now_iso,
                    sampled_mono=now_mono,
                    last_ok_at=now_iso,
                    error=None,
                )
                return self.snapshot
            except (json.JSONDecodeError, TypeError) as exc:
                err = f"invalid openwrt agent JSON: {exc}"
        else:
            err = res.stderr.strip() or f"openwrt ssh exited rc={res.returncode}"

        self.consecutive_failures += 1
        self.snapshot = NodeSnapshot(
            node="openwrt",
            reachable=False,
            vip_held=None,
            healthy=None,
            maintenance_sentinel=None,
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
        res = await self.runner.run(self._ssh_argv("health"), timeout=6.0)
        checks: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if line.startswith("CHECK_") and "=" in line:
                k, v = line.split("=", 1)
                checks[k[6:].lower()] = v.strip()
        return {
            "node": "openwrt",
            "ok": res.returncode == 0,
            "checks": checks,
            "error": None if res.returncode == 0 else (res.stderr.strip() or f"rc={res.returncode}"),
        }

    async def fetch_logs(self, service: str, lines: int = 50) -> list[str]:
        allowed = {
            "keepalived": "logs-keepalived",
            "openclash": "logs-openclash",
            "mosdns": "logs-mosdns",
        }
        if service not in allowed:
            raise ValueError(f"Unsupported openwrt log service: {service!r}")
        res = await self.runner.run(self._ssh_argv(allowed[service]), timeout=6.0)
        return sanitize_logs(res.stdout, max_lines=lines)

    async def restart_service(self, service: str) -> tuple[bool, str]:
        allowed = {
            "openclash": "restart-openclash",
            "mosdns": "restart-mosdns",
        }
        if service not in allowed:
            raise ValueError(f"Unsupported openwrt restart service: {service!r}")
        res = await self.runner.run(self._ssh_argv(allowed[service]), timeout=20.0)
        return res.returncode == 0, (res.stderr.strip() or res.stdout.strip())
