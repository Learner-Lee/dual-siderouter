"""Strict typed configuration loader for dual-siderouter/web."""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import FrozenSet, Tuple
from urllib.parse import urlparse

OriginTuple = Tuple[str, str, int]

PLACEHOLDER_TOKENS = (
    "CHANGE_ME",
    "REPLACE_WITH",
    "PLACEHOLDER",
    "YOUR_HASH",
    "dsrHA52x",
)


def parse_origin_strict(raw: str) -> OriginTuple:
    """Parse an Origin/URL into canonical (scheme, host_lower, effective_port).

    Rejects missing scheme/host, userinfo, path/query/fragment, non-http(s),
    or invalid ports. Never accepts 'null' or wildcard '*'.
    """
    val = (raw or "").strip()
    if not val or val.lower() == "null" or "*" in val:
        raise ValueError(f"Invalid origin: {raw!r}")
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Origin scheme must be http or https: {raw!r}")
    if not parsed.hostname:
        raise ValueError(f"Origin missing hostname: {raw!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"Origin must not contain credentials: {raw!r}")
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(f"Origin must not contain path/query/fragment: {raw!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Origin has invalid port: {raw!r}") from exc
    effective_port = port if port is not None else (443 if parsed.scheme == "https" else 80)
    if not (1 <= effective_port <= 65535):
        raise ValueError(f"Origin port out of range: {raw!r}")
    return (parsed.scheme.lower(), parsed.hostname.lower(), effective_port)


def parse_referer_origin_strict(raw: str) -> OriginTuple:
    """Extract canonical (scheme, host, effective_port) from a Referer URL."""
    val = (raw or "").strip()
    if not val:
        raise ValueError("Empty Referer")
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid Referer URL: {raw!r}")
    if parsed.username or parsed.password:
        raise ValueError(f"Referer must not contain credentials: {raw!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"Referer has invalid port: {raw!r}") from exc
    effective_port = port if port is not None else (443 if parsed.scheme == "https" else 80)
    return (parsed.scheme.lower(), parsed.hostname.lower(), effective_port)


def _parse_bool(val: str | None, default: bool) -> bool:
    if val is None or val == "":
        return default
    low = val.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value: {val!r}")


def _load_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            v = v[1:-1]
        out[k] = v
    return out


def validate_password_hash(password_hash: str) -> None:
    """Ensure WEB_PASSWORD_HASH is a non-placeholder scrypt$... hash."""
    h = (password_hash or "").strip()
    if not h:
        raise ValueError("WEB_PASSWORD_HASH is required and cannot be empty")
    upper = h.upper()
    for tok in PLACEHOLDER_TOKENS:
        if tok in upper:
            raise ValueError(f"WEB_PASSWORD_HASH contains placeholder token {tok!r}")
    parts = h.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        raise ValueError("WEB_PASSWORD_HASH must have format 'scrypt$<n>$<r>$<p>$<salt_b64>$<dk_b64>'")
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
    except ValueError as exc:
        raise ValueError("WEB_PASSWORD_HASH scrypt parameters must be integers") from exc
    if n < 2**14 or r < 8 or p < 1:
        raise ValueError("WEB_PASSWORD_HASH scrypt cost too weak (require n>=16384, r>=8, p>=1)")
    if len(parts[4]) < 16 or len(parts[5]) < 32:
        raise ValueError("WEB_PASSWORD_HASH salt or derived key too short")


@dataclass(frozen=True)
class WebSettings:
    web_bind_host: str = "127.0.0.1"
    web_port: int = 8088
    web_cookie_secure: bool = True
    web_allow_insecure_lan_http: bool = False
    web_password_hash: str = ""
    web_allowed_origins: FrozenSet[OriginTuple] = field(default_factory=frozenset)
    web_trusted_proxies: FrozenSet[str] = field(default_factory=lambda: frozenset({"127.0.0.1", "::1"}))

    # Cluster topology
    vip: str = "192.168.50.2"
    master_ip: str = "192.168.50.210"
    master_iface: str = "enp2s0"
    backup_ip: str = "192.168.50.3"
    backup_iface: str = "eth0"
    backup_ssh: str = "root@192.168.50.3"
    backup_ssh_key: str = "/etc/dual-siderouter/keys/backup_ed25519"
    known_hosts_path: str = "/etc/dual-siderouter/keys/known_hosts"

    # Optional Main Router adapter ("none" | "asuswrt-merlin")
    main_router_adapter: str = "none"
    main_router_ip: str = "192.168.50.1"
    main_router_ssh: str = ""
    main_router_ssh_key: str = "/etc/dual-siderouter/keys/router_ed25519"
    main_router_strict_forced_cmd: bool = True

    # Host paths
    helper_path: str = "/usr/local/bin/dsr-web-helper"
    use_sudo_for_helper: bool = True
    maintenance_sentinel_path: str = "/var/lib/dual-siderouter/sentinel/maintenance"
    cluster_lock_path: str = "/var/lib/dual-siderouter/locks/cluster-op.lock"
    cluster_lock_auto_create: bool = False
    op_state_path: str = "/var/lib/dual-siderouter/web-state/op_state.json"
    audit_log_path: str = "/var/log/dual-siderouter-web/audit.jsonl"
    frontend_dist_dir: str = "/opt/dual-siderouter-web/current"

    # Polling intervals & operation deadlines (seconds)
    poll_ubuntu_interval: float = 5.0
    poll_openwrt_interval: float = 15.0
    poll_merlin_interval: float = 30.0
    poll_wan_interval: float = 60.0
    transition_fast_poll_interval: float = 2.0
    maintenance_enter_timeout: float = 15.0
    maintenance_exit_timeout: float = 60.0
    restart_health_timeout_ubuntu: float = 15.0
    restart_health_timeout_openwrt: float = 25.0

    # Session & rate limit
    session_abs_ttl_seconds: int = 12 * 3600
    session_idle_ttl_seconds: int = 4 * 3600
    login_ip_limit: int = 5
    login_global_limit: int = 20
    login_window_seconds: int = 60
    scrypt_max_concurrency: int = 2

    def __post_init__(self) -> None:
        validate_password_hash(self.web_password_hash)
        if not self.web_allowed_origins:
            raise ValueError("WEB_ALLOWED_ORIGINS must contain at least one explicit origin")
        if self.web_bind_host not in ("127.0.0.1", "::1", "localhost") and not self.web_allow_insecure_lan_http:
            raise ValueError(
                f"Refusing non-loopback WEB_BIND_HOST={self.web_bind_host!r} without WEB_ALLOW_INSECURE_LAN_HTTP=true"
            )
        if not self.web_cookie_secure and not self.web_allow_insecure_lan_http:
            raise ValueError("WEB_COOKIE_SECURE=false requires explicit WEB_ALLOW_INSECURE_LAN_HTTP=true")
        if self.main_router_adapter not in ("none", "asuswrt-merlin"):
            raise ValueError(f"Unsupported MAIN_ROUTER_ADAPTER: {self.main_router_adapter!r}")
        for proxy_ip in self.web_trusted_proxies:
            ipaddress.ip_address(proxy_ip)

    @classmethod
    def from_env(cls, env_file: str | Path | None = None) -> "WebSettings":
        path = Path(env_file or os.environ.get("DSR_WEB_ENV", "/etc/dual-siderouter/web.env"))
        file_vals = _load_env_file(path)

        def get(key: str, default: str | None = None) -> str | None:
            if key in os.environ:
                return os.environ[key]
            if key in file_vals:
                return file_vals[key]
            return default

        raw_origins = get("WEB_ALLOWED_ORIGINS", "") or ""
        origins = frozenset(
            parse_origin_strict(item) for item in raw_origins.split(",") if item.strip()
        )
        raw_proxies = get("WEB_TRUSTED_PROXIES", "127.0.0.1,::1") or "127.0.0.1,::1"
        proxies = frozenset(p.strip() for p in raw_proxies.split(",") if p.strip())

        allow_http = _parse_bool(get("WEB_ALLOW_INSECURE_LAN_HTTP"), False)
        cookie_secure = _parse_bool(get("WEB_COOKIE_SECURE"), not allow_http)

        return cls(
            web_bind_host=get("WEB_BIND_HOST", "127.0.0.1") or "127.0.0.1",
            web_port=int(get("WEB_PORT", "8088") or "8088"),
            web_cookie_secure=cookie_secure,
            web_allow_insecure_lan_http=allow_http,
            web_password_hash=get("WEB_PASSWORD_HASH", "") or "",
            web_allowed_origins=origins,
            web_trusted_proxies=proxies,
            vip=get("VIP", "192.168.50.2") or "192.168.50.2",
            master_ip=get("MASTER_IP", "192.168.50.210") or "192.168.50.210",
            master_iface=get("MASTER_IFACE", "enp2s0") or "enp2s0",
            backup_ip=get("BACKUP_IP", "192.168.50.3") or "192.168.50.3",
            backup_iface=get("BACKUP_IFACE", "eth0") or "eth0",
            backup_ssh=get("BACKUP_SSH", "root@192.168.50.3") or "root@192.168.50.3",
            backup_ssh_key=get("BACKUP_SSH_KEY", "/etc/dual-siderouter/keys/backup_ed25519")
            or "/etc/dual-siderouter/keys/backup_ed25519",
            known_hosts_path=get("KNOWN_HOSTS_PATH", "/etc/dual-siderouter/keys/known_hosts")
            or "/etc/dual-siderouter/keys/known_hosts",
            main_router_adapter=(get("MAIN_ROUTER_ADAPTER", "none") or "none").lower(),
            main_router_ip=get("MAIN_ROUTER_IP", "192.168.50.1") or "192.168.50.1",
            main_router_ssh=get("MAIN_ROUTER_SSH", "") or "",
            main_router_ssh_key=get("MAIN_ROUTER_SSH_KEY", "/etc/dual-siderouter/keys/router_ed25519")
            or "/etc/dual-siderouter/keys/router_ed25519",
            main_router_strict_forced_cmd=_parse_bool(get("MAIN_ROUTER_STRICT_FORCED_CMD"), True),
            helper_path=get("DSR_WEB_HELPER_PATH", "/usr/local/bin/dsr-web-helper")
            or "/usr/local/bin/dsr-web-helper",
            use_sudo_for_helper=_parse_bool(get("DSR_WEB_USE_SUDO"), True),
            maintenance_sentinel_path=get(
                "MAINTENANCE_SENTINEL_PATH", "/var/lib/dual-siderouter/sentinel/maintenance"
            )
            or "/var/lib/dual-siderouter/sentinel/maintenance",
            cluster_lock_path=get("CLUSTER_LOCK_PATH", "/var/lib/dual-siderouter/locks/cluster-op.lock")
            or "/var/lib/dual-siderouter/locks/cluster-op.lock",
            cluster_lock_auto_create=_parse_bool(get("CLUSTER_LOCK_AUTO_CREATE"), False),
            op_state_path=get("OP_STATE_PATH", "/var/lib/dual-siderouter/web-state/op_state.json")
            or "/var/lib/dual-siderouter/web-state/op_state.json",
            audit_log_path=get("AUDIT_LOG_PATH", "/var/log/dual-siderouter-web/audit.jsonl")
            or "/var/log/dual-siderouter-web/audit.jsonl",
            frontend_dist_dir=get("FRONTEND_DIST_DIR", "/opt/dual-siderouter-web/current")
            or "/opt/dual-siderouter-web/current",
        )
