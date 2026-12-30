from __future__ import annotations

import asyncio
import csv
import hmac
import io
import json
import logging
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .alerts import AlertEngine, Notifier
from .auth import SESSION_COOKIE, AuthService, RateLimited, validate_password, verify_password
from .cleanup import CleanupWorker
from .collector import LogCollector
from .config import AppConfig, ConfigError, ConfigStore, now_ms
from .db import Database
from .events import EventBus
from .health import HealthChecker
from .metrics import METRIC_UNITS, MetricAggregator, MetricsCollector, list_metric_names, query_log_stats, query_metrics
from .systemd import SystemdNotifier

logger = logging.getLogger("observable_log.app")
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


# ---------- 通用辅助 ----------
def _parse_ms(value: str | int | None, default: int) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        return int(value)
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return int(dt.timestamp() * 1000)
    except ValueError as exc:
        raise ValueError(f"时间格式非法：{value}") from exc


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else ""


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _is_direct_local(request: Request) -> bool:
    if request.headers.get("x-forwarded-for") or request.headers.get("x-forwarded-prefix") or request.headers.get("x-real-ip"):
        return False
    host = request.client.host if request.client else ""
    return host in {"127.0.0.1", "::1", "localhost", "testclient"}


def _need_role(user: dict[str, Any], *roles: str) -> None:
    if user["role"] not in roles:
        raise _error(403, "FORBIDDEN", "当前角色无权执行此操作")


class LoginBody(BaseModel):
    username: str
    password: str


class UserCreateBody(BaseModel):
    username: str
    password: str
    role: str = "viewer"


class UserPatchBody(BaseModel):
    role: str | None = None
    disabled: bool | None = None


class AlertActionBody(BaseModel):
    reason: str = ""
    hours: float | None = None
    until: str | int | None = None


# ---------- App 工厂 ----------
def create_app(
    config_dir: str | Path | None = None,
    data_dir: str | Path | None = None,
    start_background: bool = True,
    schema_path: str | Path | None = None,
) -> FastAPI:
    if config_dir is None:
        config_dir = os.environ.get("LOG_CONFIG_DIR", "/etc/observable-log")
    if data_dir is not None:
        os.environ["LOG_DATA_DIR"] = str(data_dir)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        cfg_dir = Path(config_dir)  # type: ignore[arg-type]
        store = ConfigStore(cfg_dir)
        store.reload()
        cfg = store.config
        db = Database(cfg.db_path, schema_path)
        db.initialize()
        auth = AuthService(store, db)
        auth.ensure_bootstrap_admin()
        bus = EventBus()
        notifier = Notifier(store, platform_url=str(cfg.server.get("public_url") or "") + cfg.base_path)
        collector = LogCollector(store, db, bus)
        alert_engine = AlertEngine(store, db, notifier)
        aggregator = MetricAggregator(db)
        metrics = MetricsCollector(store, db, aggregator, bus, collector, alert_engine, notifier)
        health_checker = HealthChecker(store, db)
        cleanup = CleanupWorker(store, db)
        app.state.store = store
        app.state.db = db
        app.state.auth = auth
        app.state.bus = bus
        app.state.notifier = notifier
        app.state.collector = collector
        app.state.alert_engine = alert_engine
        app.state.aggregator = aggregator
        app.state.metrics = metrics
        app.state.health_checker = health_checker
        app.state.cleanup = cleanup
        app.state.started_at = time.time()
        app.state.loop_tick = time.monotonic()
        app.state.background = start_background
        if not start_background:
            collector.last_scan_at = now_ms()
            alert_engine.last_eval_at = now_ms()
        else:
            collector.start()
            health_checker.start()
            alert_engine.start()
            metrics.start()
            cleanup.start()
        systemd = SystemdNotifier()
        app.state.systemd = systemd
        systemd.ready()

        async def heartbeat_loop() -> None:
            while True:
                app.state.loop_tick = time.monotonic()
                # 在 FastAPI 主事件循环线程发送，确保 NotifyAccess=main 接受
                systemd.watchdog()
                await asyncio.sleep(5)

        hb_task = asyncio.create_task(heartbeat_loop())
        app.state.hb_task = hb_task
        try:
            yield
        finally:
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass
            systemd.stopping()
            systemd.stop()
            if start_background:
                cleanup.stop()
                metrics.stop()
                alert_engine.stop()
                health_checker.stop()
                collector.stop()
            else:
                try:
                    aggregator.flush_all()
                except Exception:  # noqa: BLE001
                    pass
            db.close_all()

    app = FastAPI(title="可观测日志平台", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        detail = exc.detail
        if isinstance(detail, dict) and "code" in detail:
            return JSONResponse(status_code=exc.status_code, content={"error": detail})
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": f"HTTP_{exc.status_code}", "message": str(detail)}})

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content={"error": {"code": "BAD_REQUEST", "message": str(exc.errors())[:500]}})

    # ---------- 依赖 ----------
    def get_user(request: Request) -> dict[str, Any]:
        token = request.cookies.get(SESSION_COOKIE)
        user = request.app.state.auth.authenticate(token)
        if not user:
            raise _error(401, "UNAUTHORIZED", "请先登录")
        return user

    def require_csrf(request: Request, user: dict[str, Any] = Depends(get_user)) -> dict[str, Any]:
        provided = request.headers.get("x-csrf-token")
        if not request.app.state.auth.check_csrf(user["token"], provided):
            raise _error(403, "CSRF_INVALID", "CSRF 校验失败")
        return user

    def admin_csrf(user: dict[str, Any] = Depends(require_csrf)) -> dict[str, Any]:
        _need_role(user, "admin")
        return user

    def admin_user(user: dict[str, Any] = Depends(get_user)) -> dict[str, Any]:
        _need_role(user, "admin")
        return user

    def viewer_user(user: dict[str, Any] = Depends(get_user)) -> dict[str, Any]:
        return user

    # ---------- 探针与平台指标 ----------
    @app.get("/api/health/live")
    def health_live(request: Request):
        if not _is_direct_local(request):
            raise _error(404, "NOT_FOUND", "Not Found")
        return {"status": "ok", "uptime_sec": int(time.time() - request.app.state.started_at)}

    @app.get("/api/health/ready")
    def health_ready(request: Request):
        if not _is_direct_local(request):
            raise _error(404, "NOT_FOUND", "Not Found")
        checks: dict[str, str] = {}
        try:
            request.app.state.db.connect().execute("SELECT 1").fetchone()
            checks["db"] = "ok"
        except Exception:  # noqa: BLE001
            checks["db"] = "unavailable"
        now = now_ms()
        last_scan = request.app.state.collector.last_scan_at
        checks["collector"] = "ok" if last_scan and now - last_scan <= 60_000 else "stalled"
        last_eval = request.app.state.alert_engine.last_eval_at
        checks["alert_engine"] = "ok" if last_eval and now - last_eval <= 60_000 else "stalled"
        ready = all(v == "ok" for v in checks.values())
        body = {"status": "ready" if ready else "not_ready", "checks": checks}
        if not ready:
            return JSONResponse(status_code=503, content=body)
        return body

    @app.get("/metrics")
    def prometheus_metrics(request: Request):
        token = os.environ.get("METRICS_TOKEN") or ""
        auth_header = request.headers.get("authorization", "")
        bearer_ok = bool(token and hmac.compare_digest(auth_header, f"Bearer {token}"))
        if not _is_direct_local(request) and not bearer_ok:
            raise _error(401, "UNAUTHORIZED", "需要 METRICS_TOKEN")
        lines: list[str] = []
        for (service, metric), value in sorted(request.app.state.aggregator.last_values.items()):
            lines.append(f'observable_log_metric{{service="{service}",metric="{metric}"}} {value}')
        lines.append(f"observable_log_uptime_seconds {int(time.time() - request.app.state.started_at)}")
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4; charset=utf-8")

    # ---------- 认证与用户 ----------
    @app.post("/api/auth/login")
    def login(body: LoginBody, request: Request):
        state = request.app.state
        ip = _client_ip(request)
        try:
            state.auth.check_rate_limit(ip)
        except RateLimited as exc:
            raise _error(429, "RATE_LIMITED", str(exc))
        row = state.db.query_one("SELECT * FROM users WHERE username = ?", (body.username.strip(),))
        ok = bool(row and not int(row["disabled"]) and verify_password(body.password, row["password_hash"]))
        if not ok:
            state.auth.record_login_failure(ip)
            state.auth.audit("login", username=body.username, result="fail", ip=ip)
            raise _error(401, "LOGIN_FAILED", "用户名或密码错误")
        state.auth.record_login_success(ip)
        token, csrf, expires = state.auth.create_session(int(row["id"]), ip, request.headers.get("user-agent"))
        state.auth.audit("login", username=row["username"], user_id=int(row["id"]), result="ok", ip=ip)
        cfg = state.store.config
        response = JSONResponse(
            {
                "user": {"id": row["id"], "username": row["username"], "role": row["role"]},
                "csrf_token": csrf,
                "expires_at": expires,
            }
        )
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=int((expires - now_ms()) / 1000),
            httponly=True,
            secure=bool(cfg.auth_cfg.get("cookie_secure", True)),
            samesite=str(cfg.auth_cfg.get("cookie_same_site", "lax")).lower(),
            path=cfg.base_path or "/",
        )
        return response

    @app.post("/api/auth/logout")
    def logout(request: Request, user: dict[str, Any] = Depends(require_csrf)):
        state = request.app.state
        state.auth.delete_session(user["token"])
        state.auth.audit("logout", username=user["username"], user_id=user["id"], ip=_client_ip(request))
        cfg = state.store.config
        response = JSONResponse({"ok": True})
        response.delete_cookie(SESSION_COOKIE, path=cfg.base_path or "/")
        return response

    @app.get("/api/me")
    def me(user: dict[str, Any] = Depends(viewer_user)):
        return {"id": user["id"], "username": user["username"], "role": user["role"], "csrf_token": user["csrf_token"]}

    @app.get("/api/users")
    def users_list(request: Request, user: dict[str, Any] = Depends(admin_user)):
        return {"items": request.app.state.auth.list_users()}

    @app.post("/api/users")
    def users_create(body: UserCreateBody, request: Request, user: dict[str, Any] = Depends(admin_csrf)):
        try:
            created = request.app.state.auth.create_user(body.username, body.password, body.role)
        except ValueError as exc:
            raise _error(400, "USER_INVALID", str(exc))
        request.app.state.auth.audit("user.create", username=user["username"], user_id=user["id"], target=str(created["id"]), ip=_client_ip(request))
        return created

    @app.patch("/api/users/{user_id}")
    def users_patch(user_id: int, body: UserPatchBody, request: Request, user: dict[str, Any] = Depends(admin_csrf)):
        try:
            updated = request.app.state.auth.update_user(user_id, body.role, body.disabled)
        except ValueError as exc:
            raise _error(400, "USER_INVALID", str(exc))
        if not updated:
            raise _error(404, "NOT_FOUND", "用户不存在")
        request.app.state.auth.audit("user.update", username=user["username"], user_id=user["id"], target=str(user_id), ip=_client_ip(request))
        return updated

    @app.post("/api/users/{user_id}/reset-password")
    def users_reset(user_id: int, request: Request, user: dict[str, Any] = Depends(admin_csrf)):
        password, found = request.app.state.auth.reset_password(user_id)
        if not found:
            raise _error(404, "NOT_FOUND", "用户不存在")
        request.app.state.auth.audit("user.reset_password", username=user["username"], user_id=user["id"], target=str(user_id), ip=_client_ip(request))
        return {"id": found["id"], "username": found["username"], "initial_password": password}

    @app.get("/api/audit")
    def audit_list(
        request: Request,
        limit: int = Query(100, ge=1, le=500),
        username: str | None = None,
        user: dict[str, Any] = Depends(admin_user),
    ):
        params: list[Any] = []
        where = ""
        if username:
            where = "WHERE username = ?"
            params.append(username)
        rows = request.app.state.db.query_all(f"SELECT * FROM audit_logs {where} ORDER BY ts DESC, id DESC LIMIT ?", [*params, limit])
        return {"items": rows}

    # ---------- 总览与服务 ----------
    def _service_views(request: Request) -> list[dict[str, Any]]:
        state = request.app.state
        config = state.store.config
        rows = state.db.query_all("SELECT * FROM service_state")
        state_map = {r["service_id"]: r for r in rows}
        active_rows = state.db.query_all(
            "SELECT service_id, COUNT(*) AS c FROM alert_events WHERE status IN ('firing', 'acknowledged', 'silenced') GROUP BY service_id"
        )
        alert_map = {r["service_id"]: int(r["c"]) for r in active_rows}
        result = []
        for svc in config.services:
            st = state_map.get(svc.id)
            status = st["status"] if st else "unknown"
            result.append(
                {
                    "id": svc.id,
                    "name": svc.name,
                    "group": svc.group,
                    "owner": svc.owner,
                    "description": svc.description,
                    "tags": svc.tags,
                    "systemd_unit": svc.systemd_unit,
                    "log_paths": list(svc.log_paths),
                    "has_logs": bool(svc.log_paths),
                    "status": status,
                    "since": st["since"] if st else None,
                    "last_ok_at": st["last_ok_at"] if st else None,
                    "last_error": st["last_error"] if st else None,
                    "last_latency_ms": st["last_latency_ms"] if st else None,
                    "version": st["version"] if st else None,
                    "active_alerts": alert_map.get(svc.id, 0),
                }
            )
        return result

    @app.get("/api/overview")
    def overview(request: Request, user: dict[str, Any] = Depends(viewer_user)):
        state = request.app.state
        db = state.db
        views = _service_views(request)
        counts = {"total": len(views), "healthy": 0, "degraded": 0, "unhealthy": 0, "unknown": 0}
        for v in views:
            counts[v["status"]] = counts.get(v["status"], 0) + 1
        last_values = state.aggregator.last_values
        host = {
            "cpu_percent": last_values.get(("_host", "cpu_percent")),
            "mem_used_percent": last_values.get(("_host", "mem_used_percent")),
            "disk_used_percent": last_values.get(("_host", "disk_used_percent")),
            "load1": last_values.get(("_host", "load1")),
        }
        active = db.query_one(
            "SELECT COUNT(*) AS c FROM alert_events WHERE status IN ('firing', 'acknowledged', 'silenced')"
        )
        error_row = db.query_one(
            "SELECT COUNT(*) AS c FROM log_entries WHERE level IN ('ERROR', 'FATAL') AND ts >= ?", (now_ms() - 3600_000,)
        )
        last_deploys = db.query_all(
            "SELECT id, service_id, version, status, action, operator, COALESCE(ended_at, started_at, received_at) AS ts "
            "FROM deploy_events ORDER BY COALESCE(ended_at, started_at, received_at) DESC LIMIT 5"
        )
        active_alerts = db.query_all(
            "SELECT id, rule_id, service_id, severity, status, summary, started_at FROM alert_events "
            "WHERE status IN ('firing', 'acknowledged', 'silenced') ORDER BY started_at DESC LIMIT 10"
        )
        now = now_ms()
        try:
            trends = query_metrics(db, state.store.config, "_host", ["cpu_percent", "mem_used_percent", "disk_used_percent"], now - 24 * 3600_000, now, step=3600, max_points=120)
            host_trends = {s["metric"]: s["points"] for s in trends["series"]}
        except Exception:  # noqa: BLE001
            host_trends = {}
        return {
            "host": host,
            "host_trends": host_trends,
            "services": counts,
            "service_items": views,
            "active_alerts": int(active["c"] if active else 0),
            "active_alert_items": active_alerts,
            "recent_deploys": last_deploys,
            "error_count_1h": int(error_row["c"] if error_row else 0),
        }

    @app.get("/api/services")
    def services_list(request: Request, user: dict[str, Any] = Depends(viewer_user)):
        return {"items": _service_views(request)}

    @app.get("/api/services/{service_id}")
    def service_detail(service_id: str, request: Request, user: dict[str, Any] = Depends(viewer_user)):
        state = request.app.state
        svc = next((s for s in state.store.config.services if s.id == service_id), None)
        if not svc:
            raise _error(404, "NOT_FOUND", "服务不存在")
        views = {v["id"]: v for v in _service_views(request)}
        checks = state.db.query_all("SELECT * FROM health_checks WHERE service_id = ? ORDER BY ts DESC, id DESC LIMIT 30", (service_id,))
        deploys = state.db.query_all(
            "SELECT * FROM deploy_events WHERE service_id = ? ORDER BY COALESCE(ended_at, started_at, received_at) DESC LIMIT 10",
            (service_id,),
        )
        alerts = state.db.query_all(
            "SELECT id, rule_id, severity, status, summary, started_at, ended_at FROM alert_events "
            "WHERE service_id = ? ORDER BY started_at DESC LIMIT 20",
            (service_id,),
        )
        return {
            "service": {
                "id": svc.id,
                "name": svc.name,
                "group": svc.group,
                "owner": svc.owner,
                "description": svc.description,
                "systemd_unit": svc.systemd_unit,
                "deploy_service": svc.deploy_service,
                "log_paths": svc.log_paths,
                "tags": svc.tags,
                "health": svc.health,
                "log_format": svc.log_format,
            },
            "state": views.get(service_id),
            "health_checks": checks,
            "deployments": deploys,
            "alerts": alerts,
        }

    @app.get("/api/services/{service_id}/timeline")
    def service_timeline(service_id: str, request: Request, from_ms: str | None = None, to_ms: str | None = None, user: dict[str, Any] = Depends(viewer_user)):
        state = request.app.state
        svc = next((s for s in state.store.config.services if s.id == service_id), None)
        if not svc:
            raise _error(404, "NOT_FOUND", "服务不存在")
        now = now_ms()
        try:
            start = _parse_ms(from_ms, now - 24 * 3600_000)
            end = _parse_ms(to_ms, now)
        except ValueError as exc:
            raise _error(400, "BAD_TIME", str(exc))
        items: list[dict[str, Any]] = []
        for e in state.db.query_all(
            "SELECT id, rule_id, severity, status, summary, started_at AS ts FROM alert_events WHERE service_id = ? AND started_at >= ? AND started_at <= ? ORDER BY started_at LIMIT 500",
            (service_id, start, end),
        ):
            items.append({"kind": "alert", "ts": e["ts"], "title": e["summary"], "severity": e["severity"], "data": e})
        for d in state.db.query_all(
            "SELECT id, version, status, action, operator, COALESCE(ended_at, started_at, received_at) AS ts FROM deploy_events WHERE service_id = ? AND COALESCE(ended_at, started_at, received_at) >= ? AND COALESCE(ended_at, started_at, received_at) <= ? ORDER BY ts LIMIT 500",
            (service_id, start, end),
        ):
            items.append({"kind": "deploy", "ts": d["ts"], "title": f"发布 {d['version'] or ''} {d['status']}", "data": d})
        stats = query_log_stats(state.db, service_id, start, end, levels=["ERROR", "WARN"])
        items.sort(key=lambda x: x.get("ts") or 0)
        return {"items": items, "log_stats": stats}

    # ---------- 日志 ----------
    def _log_query(request: Request, service: str | None, from_ms: int, to_ms: int, levels: str | None, q: str | None, trace_id: str | None, limit: int, cursor: str | None) -> dict[str, Any]:
        db = request.app.state.db
        where = ["ts >= ?", "ts <= ?"]
        params: list[Any] = [from_ms, to_ms]
        if service:
            where.append("service_id = ?")
            params.append(service)
        if levels:
            lv = [x.strip().upper() for x in levels.split(",") if x.strip()]
            if lv:
                where.append(f"level IN ({','.join('?' for _ in lv)})")
                params.extend(lv)
        if trace_id:
            where.append("trace_id = ?")
            params.append(trace_id)
        if q:
            q = q.strip()
            if len(q) >= 3:
                try:
                    db.connect().execute("SELECT rowid FROM log_fts WHERE log_fts MATCH ? LIMIT 1", ('"' + q.replace('"', '""') + '"',)).fetchone()
                    where.append("id IN (SELECT rowid FROM log_fts WHERE log_fts MATCH ?)")
                    params.append('"' + q.replace('"', '""') + '"')
                except Exception:  # noqa: BLE001
                    where.append("(message LIKE ? OR raw LIKE ?)")
                    params.extend([f"%{q}%", f"%{q}%"])
            else:
                where.append("(message LIKE ? OR raw LIKE ?)")
                params.extend([f"%{q}%", f"%{q}%"])
        if cursor:
            try:
                cts, cid = cursor.split(":")
                where.append("(ts < ? OR (ts = ? AND id < ?))")
                params.extend([int(cts), int(cts), int(cid)])
            except Exception:  # noqa: BLE001
                pass
        sql = (
            "SELECT id, service_id, ts, level, message, raw, trace_id, source_file, line_no, error_fingerprint, ingested_at "
            f"FROM log_entries WHERE {' AND '.join(where)} ORDER BY ts DESC, id DESC LIMIT ?"
        )
        rows = db.query_all(sql, [*params, limit + 1])
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = f"{rows[-1]['ts']}:{rows[-1]['id']}" if has_more and rows else None
        return {"items": rows, "next_cursor": next_cursor}

    @app.get("/api/logs")
    def logs_query(
        request: Request,
        service: str | None = None,
        from_ms: str | None = Query(None, alias="from"),
        to_ms: str | None = Query(None, alias="to"),
        level: str | None = None,
        q: str | None = None,
        trace_id: str | None = None,
        limit: int = Query(200, ge=1, le=1000),
        cursor: str | None = None,
        user: dict[str, Any] = Depends(viewer_user),
    ):
        now = now_ms()
        try:
            start = _parse_ms(from_ms, now - 3600_000)
            end = _parse_ms(to_ms, now)
        except ValueError as exc:
            raise _error(400, "BAD_TIME", str(exc))
        if end <= start or end - start > 7 * 24 * 3600_000:
            raise _error(400, "BAD_RANGE", "时间范围非法或超过 7 天")
        if not service:
            raise _error(400, "BAD_REQUEST", "必须指定 service")
        return _log_query(request, service, start, end, level, q, trace_id, limit, cursor)

    @app.get("/api/logs/stats")
    def logs_stats(
        request: Request,
        service: str | None = None,
        from_ms: str | None = Query(None, alias="from"),
        to_ms: str | None = Query(None, alias="to"),
        bucket: int | None = None,
        level: str | None = None,
        user: dict[str, Any] = Depends(viewer_user),
    ):
        now = now_ms()
        try:
            start = _parse_ms(from_ms, now - 3600_000)
            end = _parse_ms(to_ms, now)
            result = query_log_stats(request.app.state.db, service, start, end, bucket, [x.strip().upper() for x in level.split(",") if x.strip()] if level else None)
        except ValueError as exc:
            raise _error(400, "BAD_REQUEST", str(exc))
        return result

    @app.get("/api/logs/export")
    def logs_export(
        request: Request,
        service: str | None = None,
        from_ms: str | None = Query(None, alias="from"),
        to_ms: str | None = Query(None, alias="to"),
        level: str | None = None,
        q: str | None = None,
        trace_id: str | None = None,
        format: str = "jsonl",
        user: dict[str, Any] = Depends(viewer_user),
    ):
        _need_role(user, "admin", "operator")
        if not service:
            raise _error(400, "BAD_REQUEST", "必须指定 service")
        now = now_ms()
        try:
            start = _parse_ms(from_ms, now - 3600_000)
            end = _parse_ms(to_ms, now)
        except ValueError as exc:
            raise _error(400, "BAD_TIME", str(exc))
        if end - start > 24 * 3600_000:
            raise _error(400, "BAD_RANGE", "导出最大 24 小时")
        result = _log_query(request, service, start, end, level, q, trace_id, 10000, None)
        request.app.state.auth.audit("logs.export", username=user["username"], user_id=user["id"], target=service, ip=_client_ip(request), detail={"format": format, "rows": len(result["items"])})
        if format == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(["id", "ts", "level", "service_id", "message", "trace_id", "source_file"])
            for row in result["items"]:
                writer.writerow([row["id"], row["ts"], row["level"], row["service_id"], row["message"], row["trace_id"], row["source_file"]])
            return Response(buf.getvalue(), media_type="text/csv; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{service}-logs.csv"'})
        lines = "\n".join(json.dumps(row, ensure_ascii=False) for row in result["items"]) + ("\n" if result["items"] else "")
        return Response(lines, media_type="application/x-ndjson; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="{service}-logs.jsonl"'})

    @app.get("/api/logs/{entry_id}/context")
    def logs_context(entry_id: int, request: Request, before: int = Query(20, ge=0, le=200), after: int = Query(20, ge=0, le=200), user: dict[str, Any] = Depends(viewer_user)):
        db = request.app.state.db
        target = db.query_one("SELECT * FROM log_entries WHERE id = ?", (entry_id,))
        if not target:
            raise _error(404, "NOT_FOUND", "日志不存在")
        if before:
            prev = db.query_all(
                "SELECT * FROM log_entries WHERE service_id = ? AND (ts < ? OR (ts = ? AND id < ?)) ORDER BY ts DESC, id DESC LIMIT ?",
                (target["service_id"], target["ts"], target["ts"], target["id"], before),
            )
            prev.reverse()
        else:
            prev = []
        if after:
            nxt = db.query_all(
                "SELECT * FROM log_entries WHERE service_id = ? AND (ts > ? OR (ts = ? AND id > ?)) ORDER BY ts ASC, id ASC LIMIT ?",
                (target["service_id"], target["ts"], target["ts"], target["id"], after),
            )
        else:
            nxt = []
        return {"before": prev, "entry": target, "after": nxt}

    @app.get("/api/logs/stream")
    async def logs_stream(
        request: Request,
        service: str | None = None,
        level: str | None = None,
        user: dict[str, Any] = Depends(viewer_user),
    ):
        bus = request.app.state.bus
        queue = bus.subscribe()
        levels = {x.strip().upper() for x in (level or "").split(",") if x.strip()}

        async def gen():
            try:
                yield ": connected\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        if event.get("type") == "log":
                            if service and event.get("service") != service:
                                continue
                            entry = event.get("entry") or {}
                            if levels and str(entry.get("level")) not in levels:
                                continue
                            yield "event: log\ndata: " + json.dumps(event, ensure_ascii=False) + "\n\n"
                    except asyncio.TimeoutError:
                        yield ": ping\n\n"
            except asyncio.CancelledError:
                raise
            finally:
                bus.unsubscribe(queue)

        return StreamingResponse(gen(), media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # ---------- 指标 ----------
    @app.get("/api/metrics/query")
    def metrics_query(
        request: Request,
        service: str,
        metric: str,
        from_ms: str | None = Query(None, alias="from"),
        to_ms: str | None = Query(None, alias="to"),
        step: str = "auto",
        max_points: int | None = None,
        user: dict[str, Any] = Depends(viewer_user),
    ):
        config = request.app.state.store.config
        now = now_ms()
        default_range = int(config.ui_cfg.get("resource_default_range_minutes", 60)) * 60_000
        try:
            start = _parse_ms(from_ms, now - default_range)
            end = _parse_ms(to_ms, now)
            names = [x.strip() for x in metric.split(",") if x.strip()]
            return query_metrics(request.app.state.db, config, service, names, start, end, step, max_points)
        except ValueError as exc:
            raise _error(400, "BAD_REQUEST", str(exc))

    @app.get("/api/metrics/names")
    def metrics_names(request: Request, service: str | None = None, user: dict[str, Any] = Depends(viewer_user)):
        return {"items": list_metric_names(request.app.state.db, service)}

    # ---------- 告警与发布 ----------
    @app.get("/api/alerts")
    def alerts_list(
        request: Request,
        status: str | None = None,
        severity: str | None = None,
        service: str | None = None,
        from_ms: str | None = Query(None, alias="from"),
        to_ms: str | None = Query(None, alias="to"),
        limit: int = Query(200, ge=1, le=500),
        user: dict[str, Any] = Depends(viewer_user),
    ):
        db = request.app.state.db
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if status:
            statuses = [s.strip() for s in status.split(",") if s.strip()]
            if statuses == ["active"]:
                where.append("status IN ('firing', 'acknowledged', 'silenced')")
            else:
                where.append(f"status IN ({','.join('?' for _ in statuses)})")
                params.extend(statuses)
        if severity:
            where.append("severity = ?")
            params.append(severity)
        if service:
            where.append("service_id = ?")
            params.append(service)
        now = now_ms()
        try:
            if from_ms:
                where.append("started_at >= ?")
                params.append(_parse_ms(from_ms, now - 86400_000))
            if to_ms:
                where.append("started_at <= ?")
                params.append(_parse_ms(to_ms, now))
        except ValueError as exc:
            raise _error(400, "BAD_TIME", str(exc))
        rows = db.query_all(f"SELECT * FROM alert_events WHERE {' AND '.join(where)} ORDER BY started_at DESC, id DESC LIMIT ?", [*params, limit])
        return {"items": rows}

    @app.get("/api/alerts/{alert_id}")
    def alert_detail(alert_id: int, request: Request, user: dict[str, Any] = Depends(viewer_user)):
        db = request.app.state.db
        row = db.query_one("SELECT * FROM alert_events WHERE id = ?", (alert_id,))
        if not row:
            raise _error(404, "NOT_FOUND", "告警不存在")
        return row

    @app.post("/api/alerts/{alert_id}/ack")
    def alert_ack(alert_id: int, request: Request, user: dict[str, Any] = Depends(require_csrf)):
        _need_role(user, "admin", "operator")
        row = request.app.state.alert_engine.ack_alert(alert_id, user["username"])
        if not row:
            raise _error(404, "NOT_FOUND", "告警不存在")
        request.app.state.auth.audit("alert.ack", username=user["username"], user_id=user["id"], target=str(alert_id), ip=_client_ip(request))
        return row

    @app.post("/api/alerts/{alert_id}/silence")
    def alert_silence(alert_id: int, body: AlertActionBody, request: Request, user: dict[str, Any] = Depends(require_csrf)):
        _need_role(user, "admin", "operator")
        if body.until is not None:
            try:
                until = _parse_ms(body.until, now_ms() + 3600_000)
            except ValueError as exc:
                raise _error(400, "BAD_TIME", str(exc))
        else:
            hours = body.hours if body.hours is not None else 1.0
            if hours <= 0 or hours > 24 * 30:
                raise _error(400, "BAD_REQUEST", "静默时长非法")
            until = now_ms() + int(hours * 3600_000)
        row = request.app.state.alert_engine.silence_alert(alert_id, until)
        if not row:
            raise _error(404, "NOT_FOUND", "告警不存在")
        request.app.state.auth.audit("alert.silence", username=user["username"], user_id=user["id"], target=str(alert_id), ip=_client_ip(request), detail={"until": until})
        return row

    @app.post("/api/alerts/{alert_id}/resolve")
    def alert_resolve(alert_id: int, body: AlertActionBody, request: Request, user: dict[str, Any] = Depends(require_csrf)):
        _need_role(user, "admin", "operator")
        if not body.reason.strip():
            raise _error(400, "REASON_REQUIRED", "手工关闭必须填写原因")
        row = request.app.state.alert_engine.resolve_alert(alert_id, user["username"], body.reason.strip())
        if not row:
            raise _error(404, "NOT_FOUND", "告警不存在")
        request.app.state.auth.audit("alert.resolve", username=user["username"], user_id=user["id"], target=str(alert_id), ip=_client_ip(request), detail={"reason": body.reason})
        return row

    @app.get("/api/alert-rules")
    def alert_rules(request: Request, user: dict[str, Any] = Depends(viewer_user)):
        config = request.app.state.store.config
        states = {f"{r['rule_id']}:{r['service_id']}": r for r in request.app.state.db.query_all("SELECT * FROM alert_rule_state")}
        items = []
        for rule in config.rules:
            item = {
                "id": rule.id,
                "name": rule.name,
                "description": rule.description,
                "severity": rule.severity,
                "type": rule.type,
                "service": rule.service,
                "condition": rule.condition,
                "for_sec": rule.for_sec,
                "cooldown_sec": rule.cooldown_sec,
                "notify": rule.notify,
                "runbook": rule.runbook,
                "enabled": rule.enabled,
                "states": [s for k, s in states.items() if k.startswith(rule.id + ":")],
            }
            if rule.type == "metric":
                try:
                    item["effective_value"] = rule.effective_value(config)
                except Exception:  # noqa: BLE001
                    item["effective_value"] = None
            items.append(item)
        return {"items": items}

    @app.post("/api/alert-rules/reload")
    def alert_rules_reload(request: Request, user: dict[str, Any] = Depends(admin_csrf)):
        return config_reload(request, user)

    @app.post("/api/config/reload")
    def config_reload(request: Request, user: dict[str, Any] = Depends(admin_csrf)):
        state = request.app.state
        try:
            cfg = state.store.reload()
        except ConfigError as exc:
            state.auth.audit("config.reload", username=user["username"], user_id=user["id"], result="fail", ip=_client_ip(request), detail={"error": str(exc)})
            raise _error(400, "CONFIG_INVALID", str(exc))
        state.auth.audit("config.reload", username=user["username"], user_id=user["id"], result="ok", ip=_client_ip(request))
        return {"ok": True, "services": len(cfg.services), "rules": len(cfg.rules), "status": state.store.status()}

    @app.get("/api/config/status")
    def config_status(request: Request, user: dict[str, Any] = Depends(admin_user)):
        state = request.app.state
        status = state.store.status()
        cfg = state.store.config
        status.update(
            {
                "services": len(cfg.services),
                "rules": len(cfg.rules),
                "notifications": len(cfg.notifications),
                "last_loaded_at": cfg.loaded_at,
            }
        )
        return status

    @app.get("/api/deployments")
    def deployments(
        request: Request,
        service: str | None = None,
        status: str | None = None,
        limit: int = Query(100, ge=1, le=500),
        user: dict[str, Any] = Depends(viewer_user),
    ):
        where: list[str] = ["1=1"]
        params: list[Any] = []
        if service:
            where.append("service_id = ?")
            params.append(service)
        if status:
            where.append("status = ?")
            params.append(status)
        rows = request.app.state.db.query_all(
            f"SELECT * FROM deploy_events WHERE {' AND '.join(where)} ORDER BY COALESCE(ended_at, started_at, received_at) DESC LIMIT ?",
            [*params, limit],
        )
        return {"items": rows}

    @app.post("/api/ingest/deploy-events")
    async def ingest_deploy(request: Request):
        expected = os.environ.get("INGEST_TOKEN") or ""
        auth_header = request.headers.get("authorization", "")
        provided = auth_header[7:] if auth_header.lower().startswith("bearer ") else request.headers.get("x-ingest-token", "")
        if not expected or not provided or not hmac.compare_digest(provided, expected):
            raise _error(401, "UNAUTHORIZED", "服务令牌无效")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            raise _error(400, "BAD_JSON", "请求体不是合法 JSON")
        if not isinstance(body, dict) or not body.get("deploy_id") or not body.get("service_id"):
            raise _error(400, "BAD_REQUEST", "缺少 deploy_id 或 service_id")
        now = now_ms()
        row = request.app.state.db.query_one("SELECT id FROM deploy_events WHERE deploy_id = ?", (str(body["deploy_id"]),))
        fields = (
            str(body["service_id"]),
            str(body.get("version") or ""),
            str(body.get("commit_sha") or ""),
            str(body.get("action") or "deploy"),
            str(body.get("status") or "success"),
            body.get("started_at"),
            body.get("ended_at"),
            str(body.get("operator") or ""),
            str(body.get("url") or ""),
            json.dumps(body, ensure_ascii=False),
            now,
        )
        with request.app.state.db.transaction() as conn:
            if row:
                conn.execute(
                    "UPDATE deploy_events SET service_id=?, version=?, commit_sha=?, action=?, status=?, started_at=COALESCE(?, started_at), "
                    "ended_at=COALESCE(?, ended_at), operator=?, url=?, payload_json=?, received_at=? WHERE deploy_id=?",
                    (*fields, str(body["deploy_id"])),
                )
            else:
                conn.execute(
                    "INSERT INTO deploy_events(deploy_id, service_id, version, commit_sha, action, status, started_at, ended_at, operator, url, payload_json, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (str(body["deploy_id"]), *fields),
                )
        return {"ok": True}

    # ---------- 自检 ----------
    @app.get("/api/self/health")
    def self_health(request: Request, user: dict[str, Any] = Depends(admin_user)):
        state = request.app.state
        db = state.db
        latest = {metric: val for (service, metric), val in state.aggregator.last_values.items() if service == "_log"}
        checks: dict[str, str] = {}
        try:
            db.connect().execute("SELECT 1").fetchone()
            checks["db"] = "ok"
        except Exception:  # noqa: BLE001
            checks["db"] = "unavailable"
        now = now_ms()
        checks["collector"] = "ok" if state.collector.last_scan_at and now - state.collector.last_scan_at <= 60_000 else "stalled"
        checks["alert_engine"] = "ok" if state.alert_engine.last_eval_at and now - state.alert_engine.last_eval_at <= 60_000 else "stalled"
        return {
            "version": __version__,
            "uptime_sec": int(time.time() - state.started_at),
            "ready": all(v == "ok" for v in checks.values()),
            "checks": checks,
            "metrics": latest,
            "db_size_mb": latest.get("log_db_size_mb"),
            "ingest_lag_ms": latest.get("log_ingest_lag_ms"),
            "last_truncation": db.get_state("last_truncation"),
            "recent_truncations": state.collector.recent_truncations(10),
            "cleanup": {"last_run_at": db.get_state("last_cleanup_at"), "last_freed_mb": db.get_state("last_cleanup_freed_mb", 0)},
            "last_scan_at": state.collector.last_scan_at,
            "last_scan_error": state.collector.last_scan_error,
            "last_eval_at": state.alert_engine.last_eval_at,
        }

    # ---------- 静态页面 ----------
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def _index_response(request: Request) -> HTMLResponse:
        index_file = STATIC_DIR / "index.html"
        if not index_file.exists():
            return HTMLResponse("<h1>可观测日志平台</h1><p>前端资源尚未安装</p>")
        html = index_file.read_text(encoding="utf-8")
        base_path = request.app.state.store.config.base_path if hasattr(request.app.state, "store") else ""
        return HTMLResponse(html.replace("{{BASE_PATH}}", base_path).replace("{{VERSION}}", __version__))

    @app.get("/")
    def index(request: Request):
        return _index_response(request)

    @app.get("/resources")
    @app.get("/alerts")
    @app.get("/self")
    @app.get("/settings")
    @app.get("/services/{service_id}")
    def spa_pages(request: Request, service_id: str | None = None):
        return _index_response(request)

    return app
