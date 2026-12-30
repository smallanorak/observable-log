from __future__ import annotations

import logging
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from collections import defaultdict
from typing import Any

import psutil

from .config import AppConfig, ConfigStore, now_ms
from .db import Database
from .events import EventBus

logger = logging.getLogger("observable_log.metrics")

METRIC_UNITS: dict[str, str] = {
    "cpu_percent": "%",
    "load1": "个",
    "load5": "个",
    "load15": "个",
    "mem_used_percent": "%",
    "swap_used_percent": "%",
    "disk_used_percent": "%",
    "disk_free_gb": "GB",
    "inode_used_percent": "%",
    "uptime_seconds": "秒",
    "service_up": "1/0",
    "health_latency_ms": "ms",
    "process_rss_mb": "MB",
    "process_fd_count": "个",
    "port_open": "1/0",
    "log_process_cpu_percent": "%",
    "log_process_rss_mb": "MB",
    "log_thread_count": "个",
    "log_sse_connections": "个",
    "log_db_size_mb": "MB",
    "log_ingest_lag_ms": "ms",
    "log_db_write_latency_ms": "ms",
    "log_rows": "行",
    "log_dropped_lines": "行",
    "log_truncation_events": "次",
    "log_alert_eval_ms": "ms",
    "log_notify_failures": "次",
    "log_cleanup_freed_mb": "MB",
}


class MetricAggregator:
    """按分钟桶聚合内存指标并批量写入 metric_rollup。"""

    def __init__(self, db: Database):
        self.db = db
        self._lock = threading.Lock()
        self._buckets: dict[tuple[int, str, str], list[float]] = {}
        self.last_values: dict[tuple[str, str], float] = {}

    @staticmethod
    def _minute(ts_ms: int) -> int:
        return (int(ts_ms) // 60_000) * 60_000

    def record(self, service_id: str, metric: str, value: float, ts_ms: int | None = None) -> None:
        ts = ts_ms if ts_ms is not None else now_ms()
        minute = self._minute(ts)
        val = float(value)
        key = (minute, service_id, metric)
        with self._lock:
            self.last_values[(service_id, metric)] = val
            bucket = self._buckets.get(key)
            if bucket is None:
                self._buckets[key] = [val, 1.0, val, val]  # sum, count, min, max
            else:
                bucket[0] += val
                bucket[1] += 1.0
                bucket[2] = min(bucket[2], val)
                bucket[3] = max(bucket[3], val)

    def flush_ready(self, at_ms: int | None = None) -> int:
        current_minute = self._minute(at_ms if at_ms is not None else now_ms())
        with self._lock:
            keys = [k for k in self._buckets if k[0] < current_minute]
            rows = [(k[0], k[1], k[2], self._buckets[k]) for k in keys]
            for k in keys:
                self._buckets.pop(k, None)
        return self._write(rows)

    def flush_all(self) -> int:
        with self._lock:
            rows = [(k[0], k[1], k[2], v) for k, v in list(self._buckets.items())]
            self._buckets.clear()
        return self._write(rows)

    def _write(self, rows: list[tuple[int, str, str, list[float]]]) -> int:
        if not rows:
            return 0
        payload = []
        for ts, service_id, metric, (total, count, min_v, max_v) in rows:
            payload.append((service_id, metric, ts, total / count, min_v, max_v, total, int(count)))
        with self.db.transaction() as conn:
            conn.executemany(
                "INSERT INTO metric_rollup(service_id, metric, ts, avg, min, max, sum, count) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(service_id, metric, ts) DO UPDATE SET "
                "avg = (metric_rollup.sum + excluded.sum) / (metric_rollup.count + excluded.count), "
                "min = MIN(metric_rollup.min, excluded.min), max = MAX(metric_rollup.max, excluded.max), "
                "sum = metric_rollup.sum + excluded.sum, count = metric_rollup.count + excluded.count",
                payload,
            )
        return len(payload)


class MetricsCollector:
    def __init__(
        self,
        store: ConfigStore,
        db: Database,
        aggregator: MetricAggregator,
        bus: EventBus | None = None,
        collector: Any = None,
        alert_engine: Any = None,
        notifier: Any = None,
    ):
        self.store = store
        self.db = db
        self.aggregator = aggregator
        self.bus = bus
        self.collector = collector
        self.alert_engine = alert_engine
        self.notifier = notifier
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cpu: float | None = None
        self.last_sample_at: int | None = None
        self._service_pids: dict[str, tuple[int, float]] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="metrics-collector", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)
        try:
            self.aggregator.flush_all()
        except Exception:  # noqa: BLE001
            logger.exception("关闭时落库指标失败")

    def _run(self) -> None:
        interval = max(1.0, float(self.store.config.metrics_cfg.get("sample_interval_sec", 15)))
        while not self._stop.is_set():
            try:
                self.sample_once()
                self.aggregator.flush_ready()
            except Exception as exc:  # noqa: BLE001
                logger.exception("指标采集失败: %s", exc)
            self._stop.wait(interval)

    # ---------- 单次采样 ----------
    def sample_once(self, at_ms: int | None = None) -> None:
        now = at_ms if at_ms is not None else now_ms()
        config = self.store.config
        host = config.metrics_cfg.get("host_mount_point", "/")
        try:
            self._last_cpu = psutil.cpu_percent(interval=None)
            cpu = self._last_cpu
        except Exception:  # noqa: BLE001
            cpu = 0.0
        self.aggregator.record("_host", "cpu_percent", cpu, now)
        try:
            load1, load5, load15 = os.getloadavg()
        except (OSError, AttributeError):
            try:
                load1, load5, load15 = psutil.getloadavg()
            except Exception:  # noqa: BLE001
                load1 = load5 = load15 = 0.0
        self.aggregator.record("_host", "load1", load1, now)
        self.aggregator.record("_host", "load5", load5, now)
        self.aggregator.record("_host", "load15", load15, now)
        try:
            vm = psutil.virtual_memory()
            sm = psutil.swap_memory()
            self.aggregator.record("_host", "mem_used_percent", vm.percent, now)
            self.aggregator.record("_host", "swap_used_percent", sm.percent, now)
        except Exception:  # noqa: BLE001
            pass
        try:
            du = shutil.disk_usage(host)
            self.aggregator.record("_host", "disk_used_percent", du.used / du.total * 100.0 if du.total else 0.0, now)
            self.aggregator.record("_host", "disk_free_gb", du.free / (1024**3), now)
        except Exception:  # noqa: BLE001
            pass
        try:
            if hasattr(os, "statvfs"):
                sv = os.statvfs(host)
                total = sv.f_files
                used = total - sv.f_ffree
                self.aggregator.record("_host", "inode_used_percent", used / total * 100.0 if total else 0.0, now)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.aggregator.record("_host", "uptime_seconds", time.time() - psutil.boot_time(), now)
        except Exception:  # noqa: BLE001
            pass

        # 服务指标
        for svc in config.services:
            state = self.db.query_one("SELECT status, last_latency_ms FROM service_state WHERE service_id = ?", (svc.id,))
            healthy = bool(state and state.get("status") == "healthy")
            self.aggregator.record(svc.id, "service_up", 1.0 if healthy else 0.0, now)
            if state and state.get("last_latency_ms") is not None:
                self.aggregator.record(svc.id, "health_latency_ms", float(state["last_latency_ms"]), now)
            self.aggregator.record(svc.id, "port_open", 1.0 if healthy else 0.0, now)
            proc = self._find_service_process(svc, now)
            if proc is not None:
                try:
                    self.aggregator.record(svc.id, "process_rss_mb", proc.memory_info().rss / (1024 * 1024), now)
                    self.aggregator.record(svc.id, "process_fd_count", float(proc.num_fds() if hasattr(proc, "num_fds") else proc.num_handles()), now)
                except Exception:  # noqa: BLE001
                    pass

        # 平台自身指标
        try:
            me = psutil.Process()
            cpu_p = me.cpu_percent(interval=None)
            self.aggregator.record("_log", "log_process_cpu_percent", cpu_p, now)
            self.aggregator.record("_log", "log_process_rss_mb", me.memory_info().rss / (1024 * 1024), now)
            self.aggregator.record("_log", "log_thread_count", float(me.num_threads()), now)
        except Exception:  # noqa: BLE001
            pass
        self.aggregator.record("_log", "log_sse_connections", float(self.bus.subscriber_count if self.bus else 0), now)
        db_size = 0
        for suffix in ("", "-wal", "-shm"):
            p = self.db.path.with_name(self.db.path.name + suffix)
            try:
                if p.exists():
                    db_size += p.stat().st_size
            except OSError:
                pass
        self.aggregator.record("_log", "log_db_size_mb", db_size / (1024 * 1024), now)
        last_ingest = self.db.get_state("last_ingest_at")
        lag_ms = max(0.0, now - float(last_ingest)) if isinstance(last_ingest, (int, float)) else 0.0
        self.aggregator.record("_log", "log_ingest_lag_ms", lag_ms, now)
        self.aggregator.record("_log", "log_db_write_latency_ms", self.db.last_write_latency_ms, now)
        try:
            rows = self.db.query_one("SELECT COUNT(*) AS c FROM log_entries")
            self.aggregator.record("_log", "log_rows", float(rows["c"] if rows else 0), now)
        except Exception:  # noqa: BLE001
            pass
        self.aggregator.record("_log", "log_dropped_lines", float(self.collector.dropped_lines if self.collector else 0), now)
        trunc = self.collector.truncation_count_since(now - 60_000) if self.collector else 0
        self.aggregator.record("_log", "log_truncation_events", float(trunc), now)
        self.aggregator.record("_log", "log_alert_eval_ms", float(self.alert_engine.last_eval_ms if self.alert_engine else 0), now)
        failures = self.notifier.failures_last_5m(now) if self.notifier else 0
        self.aggregator.record("_log", "log_notify_failures", float(failures), now)
        self.aggregator.record("_log", "log_cleanup_freed_mb", float(self.db.get_state("last_cleanup_freed_mb", 0) or 0), now)
        self.last_sample_at = now

    def _find_service_process(self, svc: Any, now: int) -> psutil.Process | None:
        if not svc.systemd_unit or not sys.platform.startswith("linux"):
            return None
        cached = self._service_pids.get(svc.id)
        if cached and now - cached[1] < 60_000 and psutil.pid_exists(cached[0]):
            try:
                return psutil.Process(cached[0])
            except psutil.Error:
                pass
        try:
            out = subprocess.run(
                ["systemctl", "show", "-p", "MainPID", "--value", svc.systemd_unit],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            pid = int((out.stdout or "0").strip() or 0)
            if pid > 0:
                self._service_pids[svc.id] = (pid, now)
                return psutil.Process(pid)
        except Exception:  # noqa: BLE001
            return None
        return None


# ---------- 查询 ----------
def auto_step_sec(range_ms: int) -> int:
    if range_ms <= 6 * 3600 * 1000:
        return 60
    if range_ms <= 24 * 3600 * 1000:
        return 300
    return 3600


def query_metrics(
    db: Database,
    config: AppConfig,
    service: str,
    metric_names: list[str],
    from_ms: int,
    to_ms: int,
    step: str | int | None = "auto",
    max_points: int | None = None,
) -> dict[str, Any]:
    if not service:
        raise ValueError("service 不能为空")
    if not metric_names:
        raise ValueError("metric 不能为空")
    if len(metric_names) > 8:
        raise ValueError("单次最多查询 8 个指标")
    if from_ms <= 0 or to_ms <= from_ms:
        raise ValueError("时间范围非法")
    if to_ms - from_ms > 7 * 24 * 3600 * 1000:
        raise ValueError("指标查询最大范围为 7 天")
    if max_points is None:
        max_points = int(config.ui_cfg.get("chart_max_points", 720))
    max_points = max(1, min(int(max_points), 1440))
    range_ms = to_ms - from_ms
    if step in (None, "auto", ""):
        step_sec = auto_step_sec(range_ms)
    else:
        step_sec = int(step)
        if step_sec not in (60, 300, 3600):
            raise ValueError("step 只支持 auto、60、300、3600")
    while range_ms // (step_sec * 1000) + 1 > max_points:
        step_sec *= 2
    placeholders = ",".join("?" for _ in metric_names)
    rows = db.query_all(
        f"SELECT metric, ts, sum, count, min, max FROM metric_rollup "
        f"WHERE service_id = ? AND metric IN ({placeholders}) AND ts >= ? AND ts <= ? ORDER BY ts ASC",
        [service, *metric_names, from_ms, to_ms],
    )
    step_ms = step_sec * 1000
    buckets: dict[tuple[str, int], list[float]] = {}
    for r in rows:
        bucket_ts = (int(r["ts"]) // step_ms) * step_ms
        key = (r["metric"], bucket_ts)
        agg = buckets.setdefault(key, [0.0, 0.0, float("inf"), float("-inf")])
        agg[0] += float(r["sum"] or 0)
        agg[1] += float(r["count"] or 0)
        agg[2] = min(agg[2], float(r["min"]))
        agg[3] = max(agg[3], float(r["max"]))
    by_metric: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (metric, ts), (total, count, min_v, max_v) in sorted(buckets.items(), key=lambda x: (x[0][0], x[0][1])):
        by_metric[metric].append(
            {
                "ts": ts,
                "avg": round(total / count, 4) if count else 0.0,
                "min": min_v,
                "max": max_v,
                "count": int(count),
            }
        )
    series = []
    for metric in metric_names:
        series.append(
            {
                "service": service,
                "metric": metric,
                "unit": METRIC_UNITS.get(metric, ""),
                "points": by_metric.get(metric, []),
            }
        )
    thresholds = []
    for rule in config.rules:
        if not rule.enabled or rule.type != "metric":
            continue
        if rule.service != service:
            continue
        if rule.condition.get("metric") not in metric_names:
            continue
        try:
            threshold = rule.effective_value(config)
        except Exception:  # noqa: BLE001
            continue
        thresholds.append(
            {
                "rule_id": rule.id,
                "name": rule.name,
                "severity": rule.severity,
                "operator": rule.condition.get("operator"),
                "value": threshold,
                "metric": rule.condition.get("metric"),
            }
        )
    return {"from": from_ms, "to": to_ms, "step": step_sec, "series": series, "thresholds": thresholds}


def list_metric_names(db: Database, service: str | None = None) -> list[dict[str, Any]]:
    if service:
        rows = db.query_all(
            "SELECT metric, MAX(ts) AS last_ts, COUNT(*) AS points FROM metric_rollup WHERE service_id = ? GROUP BY metric ORDER BY metric",
            (service,),
        )
        latest = {
            r["metric"]: int(r["last_ts"])
            for r in rows
        }
    else:
        rows = db.query_all("SELECT DISTINCT service_id, metric FROM metric_rollup ORDER BY service_id, metric")
        latest = {}
    result = []
    for r in rows:
        metric = r["metric"]
        result.append(
            {
                "metric": metric,
                "unit": METRIC_UNITS.get(metric, ""),
                "services": [r["service_id"]] if "service_id" in r else [service],
                "last_ts": latest.get(metric),
            }
        )
    return result


def query_log_stats(
    db: Database,
    service: str | None,
    from_ms: int,
    to_ms: int,
    bucket_sec: int | None = None,
    levels: list[str] | None = None,
) -> dict[str, Any]:
    if to_ms <= from_ms or to_ms - from_ms > 7 * 24 * 3600 * 1000:
        raise ValueError("时间范围非法或超过 7 天")
    if bucket_sec is None:
        bucket_sec = auto_step_sec(to_ms - from_ms)
    if bucket_sec not in (60, 300, 3600):
        raise ValueError("bucket 只支持 60、300、3600")
    while (to_ms - from_ms) // (bucket_sec * 1000) + 1 > 720:
        bucket_sec *= 2
    params: list[Any] = [from_ms, to_ms]
    where = ["ts >= ?", "ts <= ?"]
    if service:
        where.append("service_id = ?")
        params.append(service)
    if levels:
        placeholders = ",".join("?" for _ in levels)
        where.append(f"level IN ({placeholders})")
        params.extend(levels)
    bucket_ms = bucket_sec * 1000
    rows = db.query_all(
        f"SELECT (ts / ?) * ? AS bucket_ts, level, COUNT(*) AS c FROM log_entries "
        f"WHERE {' AND '.join(where)} GROUP BY bucket_ts, level ORDER BY bucket_ts ASC",
        [bucket_ms, bucket_ms, *params],
    )
    items = [{"ts": int(r["bucket_ts"]), "level": r["level"], "count": int(r["c"])} for r in rows]
    return {"bucket": bucket_sec, "items": items}
