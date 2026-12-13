"""Authentication, scrypt hashing with bounded concurrency, in-memory sessions,
strict Origin/Referer + CSRF protection, and trusted-proxy rate limiting."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import secrets
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable

from fastapi import HTTPException, Request, status

from .audit import AuditLogger
from .config import WebSettings, parse_origin_strict, parse_referer_origin_strict

SESSION_COOKIE_NAME = "dsr_session"


def hash_password(password: str, *, n: int = 2**14, r: int = 8, p: int = 1) -> str:
    """Create a scrypt password hash in canonical format scrypt$n$r$p$salt_b64$dk_b64."""
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)
    salt_b64 = base64.b64encode(salt).decode("ascii")
    dk_b64 = base64.b64encode(dk).decode("ascii")
    return f"scrypt${n}${r}${p}${salt_b64}${dk_b64}"


def verify_password_sync(password: str, stored_hash: str) -> bool:
    try:
        parts = stored_hash.split("$")
        if len(parts) != 6 or parts[0] != "scrypt":
            return False
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"))
        expected = base64.b64decode(parts[5].encode("ascii"))
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected))
        return hmac.compare_digest(dk, expected)
    except Exception:
        return False


@dataclass
class SessionRecord:
    session_id: str
    csrf_token: str
    created_at: float
    last_seen_at: float
    client_ip: str


class SessionStore:
    """Single-worker in-memory session table with absolute & idle TTL and instant revocation."""

    def __init__(
        self,
        *,
        abs_ttl_seconds: int = 12 * 3600,
        idle_ttl_seconds: int = 4 * 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sessions: dict[str, SessionRecord] = {}
        self.abs_ttl = abs_ttl_seconds
        self.idle_ttl = idle_ttl_seconds
        self._clock = clock

    def create(self, client_ip: str) -> SessionRecord:
        now = self._clock()
        self._prune(now)
        rec = SessionRecord(
            session_id=secrets.token_urlsafe(32),
            csrf_token=secrets.token_urlsafe(32),
            created_at=now,
            last_seen_at=now,
            client_ip=client_ip,
        )
        self._sessions[rec.session_id] = rec
        return rec

    def get(self, session_id: str | None) -> SessionRecord | None:
        if not session_id:
            return None
        rec = self._sessions.get(session_id)
        if rec is None:
            return None
        now = self._clock()
        if (now - rec.created_at) > self.abs_ttl or (now - rec.last_seen_at) > self.idle_ttl:
            self._sessions.pop(session_id, None)
            return None
        rec.last_seen_at = now
        return rec

    def revoke(self, session_id: str | None) -> bool:
        if not session_id:
            return False
        return self._sessions.pop(session_id, None) is not None

    def clear_all(self) -> None:
        self._sessions.clear()

    def _prune(self, now: float) -> None:
        expired = [
            sid
            for sid, rec in self._sessions.items()
            if (now - rec.created_at) > self.abs_ttl or (now - rec.last_seen_at) > self.idle_ttl
        ]
        for sid in expired:
            self._sessions.pop(sid, None)


class LoginRateLimiter:
    """Per-IP failure limiter (5/60s) + global fallback limiter (20/60s) with
    in-flight slot reservation so concurrent bursts behind the scrypt semaphore
    cannot bypass rate limits."""

    def __init__(
        self,
        *,
        ip_limit: int = 5,
        global_limit: int = 20,
        window_seconds: int = 60,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.ip_limit = ip_limit
        self.global_limit = global_limit
        self.window = window_seconds
        self._clock = clock
        self._by_ip: dict[str, deque[float]] = {}
        self._global: deque[float] = deque()
        self._inflight_by_ip: dict[str, int] = {}
        self._inflight_global: int = 0

    def _prune_deque(self, dq: deque[float], now: float) -> None:
        cutoff = now - self.window
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def try_reserve(self, client_ip: str) -> tuple[bool, str]:
        """Synchronously check + reserve an in-flight quota slot BEFORE awaiting scrypt."""
        now = self._clock()
        self._prune_deque(self._global, now)
        if (len(self._global) + self._inflight_global) >= self.global_limit:
            return False, "global_rate_limit"
        dq = self._by_ip.get(client_ip)
        ip_fails = 0
        if dq is not None:
            self._prune_deque(dq, now)
            ip_fails = len(dq)
        if (ip_fails + self._inflight_by_ip.get(client_ip, 0)) >= self.ip_limit:
            return False, "ip_rate_limit"
        self._inflight_global += 1
        self._inflight_by_ip[client_ip] = self._inflight_by_ip.get(client_ip, 0) + 1
        return True, ""

    def release_reservation(self, client_ip: str, *, failed: bool) -> None:
        self._inflight_global = max(0, self._inflight_global - 1)
        cur = self._inflight_by_ip.get(client_ip, 0)
        if cur <= 1:
            self._inflight_by_ip.pop(client_ip, None)
        else:
            self._inflight_by_ip[client_ip] = cur - 1
        if failed:
            self.record_failure(client_ip)
        else:
            self.reset_ip(client_ip)

    def check_allowed(self, client_ip: str) -> tuple[bool, str]:
        now = self._clock()
        self._prune_deque(self._global, now)
        if (len(self._global) + self._inflight_global) >= self.global_limit:
            return False, "global_rate_limit"
        dq = self._by_ip.get(client_ip)
        if dq is not None:
            self._prune_deque(dq, now)
            if (len(dq) + self._inflight_by_ip.get(client_ip, 0)) >= self.ip_limit:
                return False, "ip_rate_limit"
        return True, ""

    def record_failure(self, client_ip: str) -> None:
        now = self._clock()
        self._prune_deque(self._global, now)
        self._global.append(now)
        dq = self._by_ip.setdefault(client_ip, deque())
        self._prune_deque(dq, now)
        dq.append(now)

    def reset_ip(self, client_ip: str) -> None:
        self._by_ip.pop(client_ip, None)


class AuthManager:
    def __init__(
        self,
        settings: WebSettings,
        audit: AuditLogger,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.audit = audit
        self.sessions = SessionStore(
            abs_ttl_seconds=settings.session_abs_ttl_seconds,
            idle_ttl_seconds=settings.session_idle_ttl_seconds,
            clock=clock,
        )
        self.rate_limiter = LoginRateLimiter(
            ip_limit=settings.login_ip_limit,
            global_limit=settings.login_global_limit,
            window_seconds=settings.login_window_seconds,
            clock=clock,
        )
        self._scrypt_sem = asyncio.Semaphore(settings.scrypt_max_concurrency)

    def extract_client_ip(self, request: Request) -> tuple[str, bool, str]:
        """Extract client IP ONLY from verified trusted-proxy chain.

        Returns (client_ip, degraded_flag, reason).
        - If direct peer is NOT in WEB_TRUSTED_PROXIES, ignore X-Forwarded-For / X-Real-IP
          (spoofed headers are completely ignored!).
        - If direct peer IS in WEB_TRUSTED_PROXIES, walk X-Forwarded-For right-to-left
          skipping trusted proxies and taking the first untrusted valid IP.
        - If trusted proxy sent no valid forwarded IP, fall back to direct peer and mark degraded.
        """
        peer = request.client.host if request.client else ""
        if not peer:
            return "unverified", True, "missing_peer_ip"

        if peer not in self.settings.web_trusted_proxies:
            return peer, False, ""

        xff = request.headers.get("x-forwarded-for", "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            for hop in reversed(hops):
                try:
                    normalized = str(ipaddress.ip_address(hop))
                except ValueError:
                    return "unverified-proxy-chain", True, "malformed_xff"
                if normalized not in self.settings.web_trusted_proxies:
                    return normalized, False, ""
            return peer, True, "all_xff_hops_trusted"

        xri = request.headers.get("x-real-ip", "").strip()
        if xri:
            try:
                normalized = str(ipaddress.ip_address(xri))
                if normalized not in self.settings.web_trusted_proxies:
                    return normalized, False, ""
            except ValueError:
                return "unverified-proxy-chain", True, "malformed_x_real_ip"

        return peer, True, "trusted_proxy_missing_forwarded_ip"

    def verify_origin(self, request: Request, *, allow_referer_fallback: bool) -> None:
        """Strictly validate Origin against fixed WEB_ALLOWED_ORIGINS.

        - Never consults Host or X-Forwarded-Host.
        - Rejects Origin: null or malformed Origin immediately (no Referer fallback).
        - Falls back to strictly parsed Referer ONLY when Origin header is completely absent
          and allow_referer_fallback=True (login endpoint only).
        """
        origin_hdr = request.headers.get("origin")
        if origin_hdr is not None:
            try:
                parsed = parse_origin_strict(origin_hdr)
            except ValueError:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Origin header")
            if parsed not in self.settings.web_allowed_origins:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Origin not allowed")
            return

        if allow_referer_fallback:
            referer_hdr = request.headers.get("referer")
            if referer_hdr:
                try:
                    parsed = parse_referer_origin_strict(referer_hdr)
                except ValueError:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid Referer header")
                if parsed in self.settings.web_allowed_origins:
                    return
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Referer origin not allowed")

        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Missing Origin header")

    async def verify_password(self, password: str) -> bool:
        async with self._scrypt_sem:
            return await asyncio.to_thread(verify_password_sync, password, self.settings.web_password_hash)

    def require_session(self, request: Request) -> SessionRecord:
        sid = request.cookies.get(SESSION_COOKIE_NAME)
        rec = self.sessions.get(sid)
        if rec is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
        return rec

    def require_authenticated_post(self, request: Request) -> SessionRecord:
        """Enforce valid session + strict Origin (no Referer fallback) + X-CSRF-Token."""
        rec = self.require_session(request)
        self.verify_origin(request, allow_referer_fallback=False)
        csrf_hdr = request.headers.get("x-csrf-token", "")
        if not csrf_hdr or not hmac.compare_digest(csrf_hdr, rec.csrf_token):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid or missing CSRF token")
        return rec
