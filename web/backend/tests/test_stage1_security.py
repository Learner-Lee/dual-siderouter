"""Stage 1 offline security tests: config validation, auth, sessions, Origin/CSRF,
trusted-proxy rate limiting, scrypt semaphore, redaction, and dsr-web-helper."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from app.auth import SESSION_COOKIE_NAME, hash_password
from app.collectors.runner import CommandResult
from app.config import WebSettings, parse_origin_strict
from app.main import create_app
from app.redact import sanitize_line, sanitize_logs

VALID_ORIGIN = "https://router.tailnet.ts.net"
TEST_PASSWORD = "Correct-Horse-Battery-99!"
TEST_HASH = hash_password(TEST_PASSWORD)


class FakeRunner:
    def __init__(self, logs_stdout: str = "") -> None:
        self.logs_stdout = logs_stdout

    async def run(self, argv, *, timeout: float = 5.0) -> CommandResult:
        cmd = " ".join(argv)
        if "status-local" in cmd:
            return CommandResult(
                0,
                json.dumps(
                    {
                        "node": "ubuntu",
                        "vip_held": True,
                        "healthy": True,
                        "maintenance_sentinel": False,
                        "services": {"mihomo": "active", "mosdns": "active", "keepalived": "active"},
                        "mihomo": {"groups": [], "nodes": []},
                    }
                ),
                "",
            )
        if "logs-" in cmd:
            return CommandResult(0, self.logs_stdout, "")
        if "status" in cmd and "ssh" in cmd:
            return CommandResult(
                0,
                json.dumps({"node": "openwrt", "vip_held": False, "healthy": True, "services": {"keepalived": "active"}}),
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
        web_trusted_proxies=frozenset({"127.0.0.1", "::1"}),
        cluster_lock_path=str(tmp_path / "locks/cluster-op.lock"),
        cluster_lock_auto_create=True,
        op_state_path=str(tmp_path / "web-state/op_state.json"),
        audit_log_path=str(tmp_path / "audit.jsonl"),
        frontend_dist_dir=str(tmp_path / "dist"),
        use_sudo_for_helper=False,
    )
    defaults.update(overrides)
    return WebSettings(**defaults)


def test_config_rejects_weak_and_placeholder_hashes(tmp_path: Path):
    for bad in ("", "CHANGE_ME", "plain-text", "scrypt$1024$8$1$short$short"):
        with pytest.raises(ValueError):
            make_settings(tmp_path, web_password_hash=bad)
    with pytest.raises(ValueError):
        make_settings(tmp_path, web_bind_host="192.168.50.210", web_allow_insecure_lan_http=False)
    with pytest.raises(ValueError):
        make_settings(tmp_path, web_cookie_secure=False, web_allow_insecure_lan_http=False)


def test_auth_login_logout_revoke_and_restart_invalidation(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings=settings, runner=FakeRunner(), enable_background_polling=False)

    async def _run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            # Public health has security headers
            r = await client.get("/api/health")
            assert r.status_code == 200
            assert r.headers.get("cache-control") == "no-store"
            assert r.headers.get("x-content-type-options") == "nosniff"

            # Unauthenticated status -> 401
            r = await client.get("/api/cluster/status")
            assert r.status_code == 401

            # Login with valid Origin
            r = await client.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.0.10"},
            )
            assert r.status_code == 200
            csrf = r.json()["csrf_token"]
            set_cookie = r.headers.get("set-cookie", "").lower()
            assert "httponly" in set_cookie and "secure" in set_cookie and "samesite=strict" in set_cookie
            old_cookie = client.cookies.get(SESSION_COOKIE_NAME)
            assert old_cookie

            # Authenticated GET works
            r = await client.get("/api/auth/me")
            assert r.status_code == 200 and r.json()["authenticated"] is True

            # Logout revokes session immediately
            r = await client.post(
                "/api/auth/logout",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 200

            # Replaying old cookie -> 401
            r = await client.get("/api/auth/me", cookies={SESSION_COOKIE_NAME: old_cookie})
            assert r.status_code == 401

            # Login again, then simulate process restart (new app instance) -> old cookie 401
            r = await client.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.0.10"},
            )
            assert r.status_code == 200
            live_cookie = client.cookies.get(SESSION_COOKIE_NAME)

        app_restarted = create_app(settings=settings, runner=FakeRunner(), enable_background_polling=False)
        transport2 = httpx.ASGITransport(app=app_restarted, client=("127.0.0.1", 50001))
        async with httpx.AsyncClient(transport=transport2, base_url=VALID_ORIGIN) as client2:
            r = await client2.get("/api/auth/me", cookies={SESSION_COOKIE_NAME: live_cookie})
            assert r.status_code == 401

    asyncio.run(_run())


def test_origin_referer_null_and_csrf_strictness(tmp_path: Path):
    settings = make_settings(tmp_path)
    app = create_app(settings=settings, runner=FakeRunner(), enable_background_polling=False)

    async def _run():
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url=VALID_ORIGIN) as client:
            # Wrong scheme / wrong port / lookalike domain / Origin: null / both missing -> 403
            for bad_headers in [
                {"Origin": "http://router.tailnet.ts.net"},
                {"Origin": "https://router.tailnet.ts.net:8443"},
                {"Origin": "https://router.tailnet.ts.net.evil.com"},
                {"Origin": "null", "Referer": f"{VALID_ORIGIN}/login"},
                {},
                {"Host": "evil.example", "X-Forwarded-Host": "evil.example"},
            ]:
                r = await client.post("/api/auth/login", json={"password": TEST_PASSWORD}, headers=bad_headers)
                assert r.status_code == 403, f"expected 403 for {bad_headers}, got {r.status_code}"

            # Missing Origin + valid Referer -> allowed on login ONLY
            r = await client.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Referer": f"{VALID_ORIGIN}/login", "X-Forwarded-For": "100.64.0.11"},
            )
            assert r.status_code == 200
            csrf = r.json()["csrf_token"]

            # Authenticated POST without CSRF -> 403
            r = await client.post("/api/cluster/refresh", headers={"Origin": VALID_ORIGIN})
            assert r.status_code == 403

            # Authenticated POST with wrong CSRF -> 403
            r = await client.post("/api/cluster/refresh", headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": "wrong"})
            assert r.status_code == 403

            # Authenticated POST with Referer only (no Origin) -> 403
            r = await client.post(
                "/api/cluster/refresh",
                headers={"Referer": f"{VALID_ORIGIN}/", "X-CSRF-Token": csrf},
            )
            assert r.status_code == 403

            # Authenticated POST with valid Origin + CSRF -> 200
            r = await client.post(
                "/api/cluster/refresh",
                headers={"Origin": VALID_ORIGIN, "X-CSRF-Token": csrf},
            )
            assert r.status_code == 200

    asyncio.run(_run())


def test_rate_limit_per_ip_trusted_proxy_spoof_and_global_fallback(tmp_path: Path):
    settings = make_settings(tmp_path, login_ip_limit=5, login_global_limit=8)
    app = create_app(settings=settings, runner=FakeRunner(), enable_background_polling=False)

    async def _run():
        # 1. From trusted proxy 127.0.0.1: client A hits 5 fails -> 6th is 429; client B still allowed!
        t_trusted = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=t_trusted, base_url=VALID_ORIGIN) as client:
            for _ in range(5):
                r = await client.post(
                    "/api/auth/login",
                    json={"password": "wrong"},
                    headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.1.1"},
                )
                assert r.status_code == 401
            r = await client.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.1.1"},
            )
            assert r.status_code == 429

            # Client B is independent and still succeeds
            r = await client.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.1.2"},
            )
            assert r.status_code == 200

            # 3 more failures from distinct IPs hit global_limit=8 -> 429 for a brand-new IP!
            for idx in range(3):
                r = await client.post(
                    "/api/auth/login",
                    json={"password": "wrong"},
                    headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": f"100.64.2.{idx}"},
                )
                assert r.status_code == 401
            r = await client.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "100.64.9.9"},
            )
            assert r.status_code == 429

        # 2. Untrusted direct peer spoofing X-Forwarded-For: header is ignored!
        app2 = create_app(settings=make_settings(tmp_path, login_ip_limit=2, login_global_limit=20), runner=FakeRunner(), enable_background_polling=False)
        t_untrusted = httpx.ASGITransport(app=app2, client=("192.168.50.99", 50000))
        async with httpx.AsyncClient(transport=t_untrusted, base_url=VALID_ORIGIN) as client2:
            for fake_ip in ("10.0.0.1", "10.0.0.2"):
                r = await client2.post(
                    "/api/auth/login",
                    json={"password": "wrong"},
                    headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": fake_ip},
                )
                assert r.status_code == 401
            # 3rd attempt with yet another spoofed XFF still blocked under real peer 192.168.50.99!
            r = await client2.post(
                "/api/auth/login",
                json={"password": TEST_PASSWORD},
                headers={"Origin": VALID_ORIGIN, "X-Forwarded-For": "10.0.0.3"},
            )
            assert r.status_code == 429

    asyncio.run(_run())


def test_log_redaction_and_control_char_stripping():
    dirty = (
        "\x1b[31mWARN\x1b[0m \x07Authorization: Bearer superSecretToken123 "
        "secret: myApiSecret password=myPass99 public-key: abcDEF12345 "
        "short-id: 0123abcd uuid: 12345678-1234-4321-8765-123456789abc "
        "https://sub.example.invalid/get?token=abc999&key=xyz "
        "<script>alert(1)</script>"
    )
    clean = sanitize_line(dirty)
    assert "\x1b" not in clean and "\x07" not in clean
    for leaked in ("superSecretToken123", "myApiSecret", "myPass99", "abcDEF12345", "0123abcd", "12345678-1234", "abc999", "xyz"):
        assert leaked not in clean, f"Secret leaked in redacted line: {leaked}"
    assert "[REDACTED]" in clean
    assert "<script>alert(1)</script>" in clean  # preserved as plain text, rendered safely by React

    # Cap at 200 lines & 64KB
    big = "\n".join(f"line-{i}-" + ("A" * 500) for i in range(300))
    capped = sanitize_logs(big, max_lines=500)
    assert len(capped) <= 200
    assert sum(len(x.encode("utf-8")) + 1 for x in capped) <= 64 * 1024


def test_dsr_web_helper_rejects_bad_args_and_unknown_subcommands(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[3]
    tmpl = (repo_root / "web/deploy/dsr-web-helper.sh.tmpl").read_text(encoding="utf-8")
    rendered = tmpl.replace("{{MASTER_IFACE}}", "enp2s0").replace("{{VIP}}", "192.168.50.2")
    helper = tmp_path / "dsr-web-helper.sh"
    helper.write_text(rendered, encoding="utf-8")
    helper.chmod(0o755)

    for args in ([], ["status-local", "extra"], ["unknown-cmd"], ["restart-mihomo;id"]):
        r = subprocess.run([str(helper), *args], text=True, capture_output=True)
        assert r.returncode == 64, f"helper should exit 64 for {args}, got {r.returncode}"
