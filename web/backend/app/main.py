"""FastAPI application factory for dual-siderouter/web V1."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field

from . import API_VERSION
from .actions import ClusterCoordinator
from .audit import AuditLogger
from .auth import SESSION_COOKIE_NAME, AuthManager
from .collectors import (
    CommandRunner,
    MainRouterCollector,
    OpenWrtCollector,
    SubprocessRunner,
    UbuntuCollector,
)
from .config import WebSettings


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class RestartRequest(BaseModel):
    node: str
    service: str
    force_when_peer_unhealthy: bool = False


class ConfirmReconcileRequest(BaseModel):
    confirm_verified: bool = False


def create_app(
    *,
    settings: WebSettings | None = None,
    runner: CommandRunner | None = None,
    enable_background_polling: bool = True,
) -> FastAPI:
    cfg = settings or WebSettings.from_env()
    cmd_runner = runner or SubprocessRunner()
    audit = AuditLogger(cfg.audit_log_path)
    auth = AuthManager(cfg, audit)

    ubuntu = UbuntuCollector(cfg, cmd_runner)
    openwrt = OpenWrtCollector(cfg, cmd_runner)
    main_router = MainRouterCollector(cfg, cmd_runner)
    coord = ClusterCoordinator(cfg, ubuntu, openwrt, main_router, audit)

    events_cache: dict[str, Any] = {"ts": 0.0, "payload": None}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await coord.reconcile_on_startup()
        poll_tasks: list[asyncio.Task[Any]] = []
        if enable_background_polling:
            async def _safe_loop(interval_fn, coro_fn) -> None:
                while True:
                    await asyncio.sleep(interval_fn())
                    try:
                        await coro_fn()
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        # Isolate transient collector errors so polling loop never dies
                        pass

            poll_tasks = [
                asyncio.create_task(_safe_loop(lambda: cfg.poll_ubuntu_interval, ubuntu.collect)),
                asyncio.create_task(_safe_loop(lambda: openwrt.current_backoff_interval, openwrt.collect)),
                asyncio.create_task(
                    _safe_loop(
                        lambda: cfg.poll_merlin_interval,
                        lambda: main_router.collect(expected_vip_mac=coord._expected_vip_mac()),
                    )
                ),
                asyncio.create_task(_safe_loop(lambda: cfg.poll_wan_interval, main_router.collect_wan_probe)),
            ]
        try:
            yield
        finally:
            for t in poll_tasks:
                t.cancel()
            if poll_tasks:
                await asyncio.gather(*poll_tasks, return_exceptions=True)
            await coord.shutdown()

    app = FastAPI(title="dual-siderouter Web Control Plane", version=API_VERSION, lifespan=lifespan)
    app.state.settings = cfg
    app.state.auth = auth
    app.state.audit = audit
    app.state.coordinator = coord

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next):
        response: Response = await call_next(request)
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        return {"ok": True, "api_version": API_VERSION}

    @app.post("/api/auth/login")
    async def api_login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        auth.verify_origin(request, allow_referer_fallback=True)
        client_ip, degraded, reason = auth.extract_client_ip(request)
        if degraded:
            audit.log("login_client_ip_degraded", result="warn", client_ip=client_ip, detail=reason)

        # Synchronously reserve rate-limit slot BEFORE awaiting scrypt semaphore (prevents burst bypass!)
        allowed, limit_reason = auth.rate_limiter.try_reserve(client_ip)
        if not allowed:
            audit.log("login", result="rate_limited", client_ip=client_ip, detail=limit_reason)
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts; try again later",
            )

        ok = False
        try:
            ok = await auth.verify_password(body.password)
        finally:
            auth.rate_limiter.release_reservation(client_ip, failed=not ok)

        if not ok:
            audit.log("login", result="failed", client_ip=client_ip)
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

        old_sid = request.cookies.get(SESSION_COOKIE_NAME)
        if old_sid:
            auth.sessions.revoke(old_sid)

        rec = auth.sessions.create(client_ip)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=rec.session_id,
            httponly=True,
            secure=cfg.web_cookie_secure,
            samesite="strict",
            path="/",
            max_age=cfg.session_abs_ttl_seconds,
        )
        audit.log("login", result="ok", client_ip=client_ip)
        return {
            "authenticated": True,
            "csrf_token": rec.csrf_token,
            "insecure_lan_http": cfg.web_allow_insecure_lan_http and not cfg.web_cookie_secure,
        }

    @app.post("/api/auth/logout")
    async def api_logout(request: Request, response: Response) -> dict[str, Any]:
        rec = auth.require_authenticated_post(request)
        auth.sessions.revoke(rec.session_id)
        response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        client_ip, _, _ = auth.extract_client_ip(request)
        audit.log("logout", result="ok", client_ip=client_ip)
        return {"authenticated": False}

    @app.get("/api/auth/me")
    async def api_me(request: Request) -> dict[str, Any]:
        rec = auth.require_session(request)
        return {
            "authenticated": True,
            "csrf_token": rec.csrf_token,
            "insecure_lan_http": cfg.web_allow_insecure_lan_http and not cfg.web_cookie_secure,
        }

    @app.get("/api/cluster/status")
    async def api_cluster_status(request: Request) -> dict[str, Any]:
        auth.require_session(request)
        return coord.get_status_payload()

    @app.post("/api/cluster/refresh")
    async def api_cluster_refresh(request: Request) -> dict[str, Any]:
        auth.require_authenticated_post(request)
        events_cache["ts"] = 0.0
        return await coord.refresh_all(force=False)

    @app.get("/api/operations/{op_id}")
    async def api_get_operation(op_id: str, request: Request) -> dict[str, Any]:
        auth.require_session(request)
        op = coord.get_operation(op_id)
        if op is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Operation not found")
        return op

    @app.get("/api/logs/{node}/{service}")
    async def api_logs(
        node: str,
        service: str,
        request: Request,
        lines: int = Query(default=50, ge=1, le=200),
    ) -> dict[str, Any]:
        auth.require_session(request)
        try:
            if node == "ubuntu":
                log_lines = await ubuntu.fetch_logs(service, lines=lines)
            elif node == "openwrt":
                log_lines = await openwrt.fetch_logs(service, lines=lines)
            else:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid node")
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
        return {"node": node, "service": service, "lines": log_lines}

    @app.get("/api/events")
    async def api_events(request: Request) -> dict[str, Any]:
        auth.require_session(request)
        now = time.monotonic()
        if events_cache["payload"] is not None and (now - events_cache["ts"]) < 10.0:
            return events_cache["payload"]
        ka_lines = await ubuntu.fetch_logs("keepalived", lines=20)
        payload = {
            "keepalived_events": ka_lines,
            "audit_events": audit.recent(limit=30),
        }
        events_cache["ts"] = now
        events_cache["payload"] = payload
        return payload

    @app.post("/api/actions/health-check")
    async def api_health_check(request: Request) -> dict[str, Any]:
        auth.require_authenticated_post(request)
        u_res, o_res = await asyncio.gather(ubuntu.run_health_verbose(), openwrt.run_health_verbose())
        client_ip, _, _ = auth.extract_client_ip(request)
        audit.log("health_check", result="ok" if (u_res["ok"] and o_res["ok"]) else "warn", client_ip=client_ip)
        return {"ubuntu": u_res, "openwrt": o_res}

    @app.post("/api/actions/maintenance/enter", status_code=status.HTTP_202_ACCEPTED)
    async def api_maintenance_enter(request: Request) -> dict[str, Any]:
        auth.require_authenticated_post(request)
        client_ip, _, _ = auth.extract_client_ip(request)
        events_cache["ts"] = 0.0
        return await coord.start_maintenance_enter(client_ip)

    @app.post("/api/actions/maintenance/exit", status_code=status.HTTP_202_ACCEPTED)
    async def api_maintenance_exit(request: Request) -> dict[str, Any]:
        auth.require_authenticated_post(request)
        client_ip, _, _ = auth.extract_client_ip(request)
        events_cache["ts"] = 0.0
        return await coord.start_maintenance_exit(client_ip)

    @app.post("/api/actions/reconcile/confirm")
    async def api_reconcile_confirm(body: ConfirmReconcileRequest, request: Request) -> dict[str, Any]:
        auth.require_authenticated_post(request)
        if not body.confirm_verified:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="confirm_verified must be true to clear reconciled_unknown / CLI uncertain state",
            )
        client_ip, _, _ = auth.extract_client_ip(request)
        events_cache["ts"] = 0.0
        return await coord.confirm_reconcile(client_ip)

    @app.post("/api/actions/restart", status_code=status.HTTP_202_ACCEPTED)
    async def api_restart(body: RestartRequest, request: Request) -> dict[str, Any]:
        auth.require_authenticated_post(request)
        client_ip, _, _ = auth.extract_client_ip(request)
        events_cache["ts"] = 0.0
        return await coord.start_restart(
            node=body.node,
            service=body.service,
            force_when_peer_unhealthy=body.force_when_peer_unhealthy,
            client_ip=client_ip,
        )

    dist_dir = Path(cfg.frontend_dist_dir)

    @app.get("/assets/{asset_path:path}")
    async def serve_asset(asset_path: str):
        base = (dist_dir / "assets").resolve()
        target = (base / asset_path).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Asset not found")
        return FileResponse(
            target,
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path.startswith("api/"):
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        index_file = dist_dir / "index.html"
        if not index_file.is_file():
            return JSONResponse(status_code=404, content={"detail": "Frontend bundle not installed yet"})
        return FileResponse(index_file, headers={"Cache-Control": "no-cache"})

    return app
