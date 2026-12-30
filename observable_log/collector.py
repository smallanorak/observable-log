from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

from .config import ConfigStore, ServiceConfig, now_ms
from .db import Database
from .events import EventBus
from .parsing import parse_lines

logger = logging.getLogger("observable_log.collector")


def _safe_stat_int(value: Any) -> int:
    """把可能超过 SQLite 有符号 64 位范围的文件系统编号收敛为安全整数。"""
    try:
        num = int(value or 0)
    except (TypeError, ValueError):
        return 0
    if num < 0:
        num &= 0x7FFFFFFFFFFFFFFF
    return num & 0x7FFFFFFFFFFFFFFF


class LogCollector:
    """按 dev + inode + offset 增量读取服务日志。"""

    def __init__(self, store: ConfigStore, db: Database, bus: EventBus | None = None, max_truncation_history: int = 1000):
        self.store = store
        self.db = db
        self.bus = bus
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._partials: dict[tuple[str, str], bytes] = {}
        self._truncation_lock = threading.Lock()
        self._truncations: deque[tuple[int, dict[str, Any]]] = deque(maxlen=max_truncation_history)
        self.last_scan_at: int | None = None
        self.last_scan_error: str | None = None
        self._dropped_lines = 0

    # ---------- 生命周期 ----------
    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="log-collector", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        interval = max(0.2, float(self.store.config.collector.get("poll_interval_ms", 1000)) / 1000.0)
        while not self._stop.is_set():
            try:
                self.collect_once()
                self.last_scan_error = None
            except Exception as exc:  # noqa: BLE001
                self.last_scan_error = str(exc)
                logger.exception("日志采集轮询失败: %s", exc)
            self.last_scan_at = now_ms()
            self._stop.wait(interval)

    # ---------- 指标辅助 ----------
    @property
    def dropped_lines(self) -> int:
        return self._dropped_lines

    @property
    def truncation_count(self) -> int:
        with self._truncation_lock:
            return len(self._truncations)

    def truncation_count_since(self, since_ms: int) -> int:
        with self._truncation_lock:
            return sum(1 for ts, _ in self._truncations if ts >= since_ms)

    def recent_truncations(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._truncation_lock:
            return [detail for _, detail in list(self._truncations)[-limit:][::-1]]

    def _record_truncation(self, service_id: str, path: str, old_offset: int, last_size: int, new_size: int, at_ms: int) -> None:
        lost = max(0, int(last_size or 0) - int(old_offset))
        detail = {
            "ts": at_ms,
            "service_id": service_id,
            "file_path": path,
            "old_offset": old_offset,
            "old_size": last_size,
            "new_size": new_size,
            "estimated_lost_bytes": lost,
        }
        with self._truncation_lock:
            self._truncations.append((at_ms, detail))
        try:
            self.db.set_state("last_truncation", detail)
            self.db.set_state("last_truncation_at", at_ms)
        except Exception:  # noqa: BLE001
            logger.exception("记录截断状态失败")
        logger.warning("检测到日志截断: %s", detail)

    # ---------- 采集 ----------
    def collect_once(self, at_ms: int | None = None) -> int:
        """扫描一轮所有服务日志，返回新增入库条数。"""
        now = at_ms if at_ms is not None else now_ms()
        config = self.store.config
        total = 0
        for service in config.services:
            for raw_path in service.log_paths:
                try:
                    total += self._collect_file(service, raw_path, now, config)
                except FileNotFoundError:
                    continue
                except Exception as exc:  # noqa: BLE001
                    logger.warning("采集文件失败 %s %s: %s", service.id, raw_path, exc)
        try:
            self.db.set_state("last_ingest_at", now)
            if self.last_scan_at is None or now - self.last_scan_at >= 0:
                self.last_scan_at = now
        except Exception:  # noqa: BLE001
            logger.exception("更新采集时间失败")
        return total

    def _collect_file(self, service: ServiceConfig, raw_path: str, now: int, config: Any) -> int:
        path = Path(raw_path)
        try:
            st = path.stat()
        except FileNotFoundError:
            return 0
        if not path.is_file():
            return 0
        size = st.st_size
        inode = _safe_stat_int(getattr(st, "st_ino", 0))
        dev = _safe_stat_int(getattr(st, "st_dev", 0))
        replay = bool(config.collector.get("replay_from_start", False))
        max_bytes = int(config.collector.get("max_read_bytes", 2097152))
        row = self.db.query_one(
            "SELECT dev, inode, offset, last_size, line_no FROM log_offsets WHERE service_id = ? AND file_path = ?",
            (service.id, raw_path),
        )
        if row is None:
            offset = 0 if replay else size
            line_no = 0
            with self.db.transaction() as conn:
                conn.execute(
                    "INSERT INTO log_offsets(service_id, file_path, dev, inode, offset, last_size, line_no, last_read_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (service.id, raw_path, dev, inode, offset, size, 0, now, now),
                )
            if offset >= size:
                return 0
        else:
            offset = int(row["offset"] or 0)
            last_size = int(row["last_size"] if row["last_size"] is not None else (row["offset"] or 0))
            line_no = int(row["line_no"] or 0)
            old_inode = row["inode"]

        entries: list[dict[str, Any]] = []
        next_line_no = line_no if row is not None else 0
        new_offset = offset
        new_inode = inode

        def read_from(target: Path, start: int, start_line: int) -> tuple[list[dict[str, Any]], int, int, bytes]:
            target_size = target.stat().st_size
            key = (service.id, raw_path)
            previous = self._partials.get(key, b"")
            if start >= target_size:
                return [], start, start_line, previous
            with target.open("rb") as fh:
                fh.seek(start)
                data = fh.read(min(target_size - start, max_bytes))
            if not data:
                return [], start, start_line, previous
            buffer = previous + data
            last_nl = buffer.rfind(b"\n")
            if last_nl == -1:
                # 没有完整行：保留缓冲，但推进本次已读字节，避免下轮重复拼接
                return [], start + len(data), start_line, buffer
            complete = buffer[: last_nl + 1]
            next_partial = buffer[last_nl + 1 :]
            text = complete.decode("utf-8", "replace")
            lines = [ln.rstrip("\r") for ln in text.splitlines()]
            parsed = parse_lines(
                lines,
                log_format=service.log_format,
                source_file=raw_path,
                line_no_start=start_line + 1,
                default_ts=now,
            )
            # 偏移始终推进本次已读取的字节数；未完成行保留在 partial 缓冲，下轮直接拼接新数据
            return parsed, start + len(data), start_line + len(lines), next_partial

        rotated_used = False
        if row is not None and old_inode is not None and int(old_inode) != int(inode):
            rotated = Path(str(path) + ".1")
            if rotated.exists() and rotated.is_file():
                try:
                    parsed, _, next_line_no, _ = read_from(rotated, offset, line_no)
                    entries.extend(parsed)
                    rotated_used = True
                except OSError:
                    rotated_used = False
            # 旧文件尾部处理完后切换到新文件，从偏移 0 开始
            self._partials[(service.id, raw_path)] = b""
            offset = 0
            line_no = 0
            new_offset = 0
            st = path.stat()
            size = st.st_size
            inode = _safe_stat_int(getattr(st, "st_ino", 0))
            dev = _safe_stat_int(getattr(st, "st_dev", 0))
            new_inode = inode

        if (
            row is not None
            and not rotated_used
            and int(row["inode"] or 0) == int(new_inode)
            and (size < offset or size < int(row["last_size"] or 0))
        ):
            self._record_truncation(service.id, raw_path, offset, int(row["last_size"] or 0), size, now)
            self._partials[(service.id, raw_path)] = b""
            offset = 0
            line_no = 0
            new_offset = 0

        parsed, new_offset, next_line_no, next_partial = read_from(path, offset, line_no)
        entries.extend(parsed)
        self._partials[(service.id, raw_path)] = next_partial

        with self.db.transaction() as conn:
            if entries:
                conn.executemany(
                    "INSERT INTO log_entries(service_id, ts, level, message, raw, trace_id, source_file, line_no, error_fingerprint, ingested_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            service.id,
                            int(e["ts"]),
                            e["level"],
                            e["message"],
                            e["raw"],
                            e.get("trace_id"),
                            e.get("source_file"),
                            e.get("line_no"),
                            e.get("error_fingerprint"),
                            now,
                        )
                        for e in entries
                    ],
                )
            conn.execute(
                "INSERT INTO log_offsets(service_id, file_path, dev, inode, offset, last_size, line_no, last_read_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(service_id, file_path) DO UPDATE SET dev = excluded.dev, inode = excluded.inode, offset = excluded.offset, "
                "last_size = excluded.last_size, line_no = excluded.line_no, last_read_at = excluded.last_read_at, updated_at = excluded.updated_at",
                (service.id, raw_path, dev, new_inode, new_offset, size, next_line_no, now, now),
            )
        if self.bus and entries:
            for e in entries:
                self.bus.publish(
                    {
                        "type": "log",
                        "service": service.id,
                        "entry": {
                            "ts": e["ts"],
                            "level": e["level"],
                            "message": e["message"],
                            "trace_id": e.get("trace_id"),
                            "source_file": e.get("source_file"),
                            "line_no": e.get("line_no"),
                        },
                    }
                )
        return len(entries)
