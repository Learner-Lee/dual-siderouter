"""Optional read-only Main Router adapter (`none` | `asuswrt-merlin`).

- Decoupled from cluster health: missing files report `unconfigured`, SSH errors
  report `unavailable`, and VIP ARP mismatch only warns after 2 consecutive fresh
  mismatches against the current VIP holder's MAC.
- Supports separate 60s `collect_wan_probe()` (display-only, never affects VRRP).
- Honors `MAIN_ROUTER_STRICT_FORCED_CMD=false` compat mode with fixed read-only command.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any

from ..config import WebSettings
from ..redact import redact_text
from .runner import CommandRunner


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _field(status: str, value: Any, sampled_at: str | None, last_ok_at: str | None) -> dict[str, Any]:
    return {
        "status": status,
        "value": value,
        "sampled_at": sampled_at,
        "last_ok_at": last_ok_at,
    }


class MainRouterCollector:
    def __init__(self, settings: WebSettings, runner: CommandRunner) -> None:
        self.settings = settings
        self.runner = runner
        self._inflight: asyncio.Task[dict[str, Any]] | None = None
        self._last_ok: dict[str, str | None] = {}
        self._wan_field: dict[str, Any] = _field("unconfigured", None, None, None)
        self._arp_mismatch_streak = 0
        self.snapshot: dict[str, Any] = self._empty_snapshot()

    def _empty_snapshot(self) -> dict[str, Any]:
        adapter = self.settings.main_router_adapter
        if adapter == "none" or not self.settings.main_router_ssh:
            return {
                "adapter": "none",
                "configured": False,
                "strict_forced_cmd": self.settings.main_router_strict_forced_cmd,
                "fields": {
                    "lan_dns_upstream": _field("unconfigured", None, None, None),
                    "vip_arp": _field("unconfigured", None, None, None),
                    "dhcp": _field("unconfigured", None, None, None),
                    "lan_clients": _field("unconfigured", None, None, None),
                    "wan_probe": _field("unconfigured", None, None, None),
                },
            }
        return {
            "adapter": adapter,
            "configured": True,
            "strict_forced_cmd": self.settings.main_router_strict_forced_cmd,
            "fields": {
                "lan_dns_upstream": _field("unavailable", None, None, None),
                "vip_arp": _field("unavailable", None, None, None),
                "dhcp": _field("unavailable", None, None, None),
                "lan_clients": _field("unavailable", None, None, None),
                "wan_probe": self._wan_field,
            },
        }

    def _ssh_argv(self, action: str) -> list[str]:
        if self.settings.main_router_strict_forced_cmd:
            remote_cmd = action
        elif action == "wan-probe":
            remote_cmd = (
                "ms=$(ping -c 1 -W 2 223.5.5.5 2>/dev/null | sed -n 's/.*time=\\([0-9.]*\\).*/\\1/p' | head -n1); "
                "printf 'WAN_PING_MS=%s\\n' \"$ms\""
            )
        else:
            vip = self.settings.vip
            remote_cmd = (
                "printf 'DNS_UPSTREAM=%s\\n' \"$(head -n1 /tmp/lan-dns-upstream/servers 2>/dev/null | tr -d '\\r\\n')\"; "
                f"printf 'VIP_ARP=%s\\n' \"$(arp -n 2>/dev/null | grep '({vip})' | head -n1 | awk '{{print $4}}')\"; "
                "printf 'DHCP_GW=%s\\n' \"$(nvram get dhcp_gateway_x 2>/dev/null)\"; "
                "printf 'DHCP_DNS=%s\\n' \"$(nvram get dhcp_dns1_x 2>/dev/null)\"; "
                "if [ -f /var/lib/misc/dnsmasq.leases ]; then printf 'LAN_CLIENTS=%s\\n' \"$(wc -l < /var/lib/misc/dnsmasq.leases | tr -d ' ')\"; else echo 'LAN_CLIENTS=UNAVAILABLE'; fi"
            )
        return [
            "ssh",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=3",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={self.settings.known_hosts_path}",
            "-i", self.settings.main_router_ssh_key,
            self.settings.main_router_ssh,
            remote_cmd,
        ]

    async def collect_wan_probe(self) -> dict[str, Any]:
        """Independent 60s WAN ping probe (UI display-only, never affects VRRP)."""
        if self.settings.main_router_adapter == "none" or not self.settings.main_router_ssh:
            return self._wan_field
        now = _now_iso()
        res = await self.runner.run(self._ssh_argv("wan-probe"), timeout=5.0)
        if res.returncode == 0:
            for line in res.stdout.splitlines():
                if line.startswith("WAN_PING_MS="):
                    val = line.split("=", 1)[1].strip()
                    if val:
                        self._last_ok["wan_probe"] = now
                        self._wan_field = _field("ok", f"{val} ms", now, now)
                        self.snapshot["fields"]["wan_probe"] = self._wan_field
                        return self._wan_field
        self._wan_field = _field("unavailable", None, now, self._last_ok.get("wan_probe"))
        if "fields" in self.snapshot:
            self.snapshot["fields"]["wan_probe"] = self._wan_field
        return self._wan_field

    async def collect(self, *, expected_vip_mac: str | None = None) -> dict[str, Any]:
        if self.settings.main_router_adapter == "none" or not self.settings.main_router_ssh:
            self.snapshot = self._empty_snapshot()
            return self.snapshot
        if self._inflight is not None and not self._inflight.done():
            return await self._inflight
        self._inflight = asyncio.create_task(self._do_collect(expected_vip_mac=expected_vip_mac))
        try:
            return await self._inflight
        finally:
            self._inflight = None

    async def _do_collect(self, *, expected_vip_mac: str | None = None) -> dict[str, Any]:
        now = _now_iso()
        res = await self.runner.run(self._ssh_argv("ro-status"), timeout=5.0)
        if res.returncode != 0:
            fields = {}
            for k in ("lan_dns_upstream", "vip_arp", "dhcp", "lan_clients"):
                fields[k] = _field("unavailable", None, now, self._last_ok.get(k))
            fields["wan_probe"] = self._wan_field
            self.snapshot = {
                "adapter": self.settings.main_router_adapter,
                "configured": True,
                "strict_forced_cmd": self.settings.main_router_strict_forced_cmd,
                "error": redact_text(res.stderr.strip() or f"ssh rc={res.returncode}"),
                "fields": fields,
            }
            return self.snapshot

        kv: dict[str, str] = {}
        for line in res.stdout.splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k.strip()] = v.strip()

        fields: dict[str, dict[str, Any]] = {}

        dns_up = kv.get("DNS_UPSTREAM", "")
        if dns_up:
            self._last_ok["lan_dns_upstream"] = now
            fields["lan_dns_upstream"] = _field("ok", dns_up, now, now)
        else:
            fields["lan_dns_upstream"] = _field("unconfigured", None, now, self._last_ok.get("lan_dns_upstream"))

        vip_arp = kv.get("VIP_ARP", "")
        if not vip_arp:
            self._arp_mismatch_streak = 0
            fields["vip_arp"] = _field("unavailable", None, now, self._last_ok.get("vip_arp"))
        else:
            if expected_vip_mac and vip_arp.lower() != expected_vip_mac.lower():
                self._arp_mismatch_streak += 1
                st = "warn" if self._arp_mismatch_streak >= 2 else "ok"
            else:
                self._arp_mismatch_streak = 0
                st = "ok"
                self._last_ok["vip_arp"] = now
            fields["vip_arp"] = _field(st, vip_arp, now, self._last_ok.get("vip_arp"))

        gw = kv.get("DHCP_GW", "")
        dns1 = kv.get("DHCP_DNS", "")
        if gw or dns1:
            self._last_ok["dhcp"] = now
            fields["dhcp"] = _field("ok", {"gateway": gw or None, "dns": dns1 or None}, now, now)
        else:
            fields["dhcp"] = _field("unavailable", None, now, self._last_ok.get("dhcp"))

        clients_raw = kv.get("LAN_CLIENTS", "")
        if clients_raw.isdigit():
            self._last_ok["lan_clients"] = now
            fields["lan_clients"] = _field("ok", int(clients_raw), now, now)
        else:
            fields["lan_clients"] = _field("unavailable", None, now, self._last_ok.get("lan_clients"))

        wan_ms = kv.get("WAN_PING_MS", "")
        if wan_ms:
            self._last_ok["wan_probe"] = now
            self._wan_field = _field("ok", wan_ms, now, now)
        fields["wan_probe"] = self._wan_field

        self.snapshot = {
            "adapter": self.settings.main_router_adapter,
            "configured": True,
            "strict_forced_cmd": self.settings.main_router_strict_forced_cmd,
            "error": None,
            "fields": fields,
        }
        return self.snapshot
