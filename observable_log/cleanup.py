from __future__ import annotations

import logging
import threading
from typing import Any

from .config import ConfigStore, now_ms
from .db import Database

logger = logging.getLogger("observable_log.cleanup")


class CleanupWorker:
    """按保留期清理日志、指标、健康记录、告警、发布和审计，记录释放空间。"""

    def __init__(self, store: ConfigStore, db: Database, interval_sec: int = 3600):
        self.store = store
        self.db = db
        self.interval_sec = interval_sec
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_run_at: int | None = None
        self.last_freed_mb = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="cleanup", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("清理任务失败: %s", exc)
            self._stop.wait(self.interval_sec)

    def _db_size_bytes(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            p = self.db.path.with_name(self.db.path.name + suffix)
            try:
                if p.exists():
                    total += p.stat().st_size
            except OSError:
                pass
        return total

    def _delete_expired(self, table: str, time_col: str, cutoff_ms: int, batch: int = 1000) -> int:
        if table == "metric_rollup":
            # WITHOUT ROWID 表没有 rowid，按时间戳直接删除
            with self.db.transaction() as conn:
                cur = conn.execute("DELETE FROM metric_rollup WHERE ts < ?", (cutoff_ms,))
                return cur.rowcount
        if table == "alert_events":
            # 未恢复事件不随保留期删除，避免活跃告警丢失上下文
            total = 0
            while True:
                with self.db.transaction() as conn:
                    cur = conn.execute(
                        "DELETE FROM alert_events WHERE rowid IN ("
                        "SELECT rowid FROM alert_events WHERE status = 'resolved' AND COALESCE(ended_at, started_at) < ? LIMIT ?)",
                        (cutoff_ms, batch),
                    )
                    deleted = cur.rowcount
                total += deleted
                if deleted < batch:
                    break
            return total
        total = 0
        while True:
            with self.db.transaction() as conn:
                cur = conn.execute(
                    f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {time_col} < ? LIMIT ?)",
                    (cutoff_ms, batch),
                )
                deleted = cur.rowcount
            total += deleted
            if deleted < batch:
                break
        return total

    def _enforce_service_log_quota(self) -> int:
        max_mb = float(self.store.config.storage.get("max_service_log_mb", 200) or 0)
        if max_mb <= 0:
            return 0
        limit_bytes = int(max_mb * 1024 * 1024)
        size_expr = (
            "LENGTH(CAST(raw AS BLOB)) + LENGTH(CAST(message AS BLOB)) + "
            "COALESCE(LENGTH(CAST(trace_id AS BLOB)), 0)"
        )
        totals = self.db.query_all(
            f"SELECT service_id, SUM({size_expr}) AS bytes FROM log_entries GROUP BY service_id"
        )
        deleted_total = 0
        for row in totals:
            excess = int(row["bytes"] or 0) - limit_bytes
            if excess <= 0:
                continue
            service_id = row["service_id"]
            while excess > 0:
                oldest = self.db.query_all(
                    f"SELECT id, {size_expr} AS bytes FROM log_entries WHERE service_id = ? ORDER BY ts ASC, id ASC LIMIT 500",
                    (service_id,),
                )
                if not oldest:
                    break
                ids: list[int] = []
                freed = 0
                for item in oldest:
                    ids.append(int(item["id"]))
                    freed += int(item["bytes"] or 0)
                    if freed >= excess:
                        break
                with self.db.transaction() as conn:
                    conn.execute(
                        f"DELETE FROM log_entries WHERE id IN ({','.join('?' for _ in ids)})",
                        ids,
                    )
                deleted_total += len(ids)
                excess -= freed
        return deleted_total

    def run_once(self, at_ms: int | None = None) -> dict[str, Any]:
        now = at_ms if at_ms is not None else now_ms()
        retention = self.store.config.storage.get("retention_days") or {}
        before = self._db_size_bytes()
        deleted = 0
        day = 24 * 3600 * 1000
        plan = [
            ("log_entries", "ts", int(retention.get("logs", 7))),
            ("metric_rollup", "ts", int(retention.get("metrics", 7))),
            ("health_checks", "ts", int(retention.get("health", 7))),
            ("alert_events", "started_at", int(retention.get("alerts", 30))),
            ("audit_logs", "ts", int(retention.get("audit", 30))),
        ]
        details: dict[str, int] = {}
        for table, col, days in plan:
            cutoff = now - max(1, days) * day
            try:
                count = self._delete_expired(table, col, cutoff)
                # delete_expired 的 rowid 子查询对表达式列不适用时回退为直接条件
                details[table] = count
            except Exception as exc:  # noqa: BLE001
                logger.warning("清理 %s 失败: %s", table, exc)
        # 单独清理 deploy_events 表达式条件（SQLite rowid 子查询不能直接使用表达式列）
        try:
            days = int(retention.get("deployments", 90))
            cutoff = now - max(1, days) * day
            with self.db.transaction() as conn:
                cur = conn.execute(
                    "DELETE FROM deploy_events WHERE COALESCE(ended_at, started_at, received_at) < ?",
                    (cutoff,),
                )
                details["deploy_events"] = cur.rowcount
        except Exception as exc:  # noqa: BLE001
            logger.warning("清理 deploy_events 失败: %s", exc)
        try:
            quota_deleted = self._enforce_service_log_quota()
            details["service_quota"] = quota_deleted
        except Exception as exc:  # noqa: BLE001
            logger.warning("服务日志配额清理失败: %s", exc)
            quota_deleted = 0
        deleted = sum(details.values())
        freed_mb = max(0.0, (before - self._db_size_bytes()) / (1024 * 1024))
        self.last_run_at = now
        self.last_freed_mb = round(freed_mb, 3)
        try:
            self.db.set_state("last_cleanup_at", now)
            self.db.set_state("last_cleanup_freed_mb", self.last_freed_mb)
        except Exception:  # noqa: BLE001
            logger.exception("保存清理状态失败")
        return {"deleted": deleted, "details": details, "freed_mb": self.last_freed_mb}
