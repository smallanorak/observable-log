from __future__ import annotations

import logging
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

from .config import ConfigStore, ServiceConfig, now_ms
from .db import Database

logger = logging.getLogger("observable_log.health")


class HealthChecker:
    def __init__(self, store: ConfigStore, db: Database):
        self.store = store
        self.db = db
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_run: dict[str, int] = {}
        self._failures: dict[str, int] = {}
        self.last_check_at: int | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="health-checker", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            now = now_ms()
            try:
                for svc in self.store.config.services:
                    cfg = svc.health or {}
                    if str(cfg.get("type", "none")) == "none":
                        continue
                    interval = float(cfg.get("interval_sec") or self.store.config.health_cfg.get("default_interval_sec", 30))
                    last = self._last_run.get(svc.id, 0)
                    if now - last >= interval * 1000:
                        self._last_run[svc.id] = now
                        self.check_service(svc, now)
                self.last_check_at = now_ms()
            except Exception as exc:  # noqa: BLE001
                logger.exception("健康检查轮询失败: %s", exc)
            self._stop.wait(1.0)

    def _probe(self, svc: ServiceConfig) -> tuple[bool, int | None, float, str | None]:
        cfg = svc.health or {}
        htype = str(cfg.get("type") or "none")
        timeout = float(cfg.get("timeout_sec") or self.store.config.health_cfg.get("default_timeout_sec", 3))
        started = time.perf_counter()
        if htype == "none":
            return True, None, 0.0, None
        try:
            if htype == "http":
                url = str(cfg["url"])
                expected = int(cfg.get("expected_status") or 200)
                req = urllib.request.Request(url, method="GET", headers={"User-Agent": "observable-log/1.0"})
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        status = resp.getcode()
                        ok = status == expected
                        return ok, status, (time.perf_counter() - started) * 1000, None if ok else f"status={status} expected={expected}"
                except urllib.error.HTTPError as exc:
                    return False, exc.code, (time.perf_counter() - started) * 1000, f"HTTP {exc.code}"
            elif htype == "tcp":
                host = str(cfg["host"])
                port = int(cfg["port"])
                with socket.create_connection((host, port), timeout=timeout):
                    return True, None, (time.perf_counter() - started) * 1000, None
            elif htype == "systemd":
                unit = svc.systemd_unit or str(cfg.get("unit") or "")
                out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=timeout, check=False)
                state = (out.stdout or "").strip()
                ok = out.returncode == 0 and state == "active"
                return ok, None, (time.perf_counter() - started) * 1000, None if ok else f"systemd state={state or 'unknown'}"
        except Exception as exc:  # noqa: BLE001
            return False, None, (time.perf_counter() - started) * 1000, str(exc)[:500]
        return False, None, (time.perf_counter() - started) * 1000, f"unsupported health type: {htype}"

    def check_service(self, svc: ServiceConfig, at_ms: int | None = None) -> dict[str, Any]:
        now = at_ms if at_ms is not None else now_ms()
        ok, status_code, latency_ms, error = self._probe(svc)
        cfg = svc.health or {}
        threshold = int(cfg.get("failure_threshold") or self.store.config.health_cfg.get("default_failure_threshold", 2))
        existing = self.db.query_one("SELECT * FROM service_state WHERE service_id = ?", (svc.id,))
        old_status = existing["status"] if existing else "unknown"
        old_failures = int(self._failures.get(svc.id, 0))
        if ok:
            failures = 0
            status = "healthy"
        else:
            failures = old_failures + 1
            status = "unhealthy" if failures >= threshold else "degraded"
        self._failures[svc.id] = failures
        since = existing["since"] if existing and old_status == status else now
        last_ok_at = now if ok else (existing["last_ok_at"] if existing else None)
        version = existing["version"] if existing else None
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO health_checks(service_id, ts, ok, status_code, latency_ms, error) VALUES (?, ?, ?, ?, ?, ?)",
                (svc.id, now, 1 if ok else 0, status_code, latency_ms, error),
            )
            conn.execute(
                "INSERT INTO service_state(service_id, status, since, last_ok_at, last_error, last_latency_ms, version, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(service_id) DO UPDATE SET status = excluded.status, since = excluded.since, "
                "last_ok_at = excluded.last_ok_at, last_error = excluded.last_error, last_latency_ms = excluded.last_latency_ms, "
                "version = excluded.version, updated_at = excluded.updated_at",
                (svc.id, status, since, last_ok_at, error, latency_ms, version, now),
            )
        return {
            "service_id": svc.id,
            "status": status,
            "ok": ok,
            "status_code": status_code,
            "latency_ms": latency_ms,
            "error": error,
            "failures": failures,
        }

    def check_tls_days(self, host: str, port: int, timeout: float = 3.0) -> float:
        context = ssl.create_default_context()
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with context.wrap_socket(sock, server_hostname=host) as tls:
                cert = tls.getpeercert()
                not_after = cert.get("notAfter") if cert else None
        if not not_after:
            raise ValueError("证书缺少 notAfter")
        from datetime import datetime, timezone

        expire = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        return (expire - datetime.now(timezone.utc)).total_seconds() / 86400.0
