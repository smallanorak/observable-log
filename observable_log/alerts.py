from __future__ import annotations

import json
import logging
import smtplib
import socket
import subprocess
import threading
import time
import urllib.parse
from collections import deque
from email.message import EmailMessage
from typing import Any

import httpx

from .config import AlertRule, AppConfig, ConfigStore, ServiceConfig, now_ms
from .db import Database
from .health import HealthChecker

logger = logging.getLogger("observable_log.alerts")

OPS = {
    "<": lambda a, b: a < b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    ">=": lambda a, b: a >= b,
    "==": lambda a, b: a == b,
}


class Notifier:
    """通知渠道适配器；既服务告警引擎，也供一次性通知 CLI 使用。"""

    def __init__(self, store: ConfigStore, platform_url: str = ""):
        self.store = store
        self.platform_url = platform_url
        self._failures: deque[tuple[int, str]] = deque(maxlen=200)

    def _channels(self) -> dict[str, dict[str, Any]]:
        return {str(c.get("name")): c for c in self.store.config.notifications}

    def failures_last_5m(self, now: int | None = None) -> int:
        at = now if now is not None else now_ms()
        return sum(1 for ts, _ in self._failures if ts >= at - 5 * 60 * 1000)

    def _send_one(self, channel: dict[str, Any], subject: str, text: str, event: dict[str, Any] | None = None) -> bool:
        ctype = str(channel.get("type") or "none")
        if ctype == "none":
            return True
        try:
            if ctype == "webhook":
                url = str(channel.get("url") or "")
                if not url:
                    raise ValueError("webhook url 为空")
                timeout = float(channel.get("timeout_sec") or 5)
                payload = {"subject": subject, "text": text, "event": event or {}, "platform_url": self.platform_url}
                with httpx.Client(timeout=timeout) as client:
                    resp = client.post(url, json=payload)
                    resp.raise_for_status()
                return True
            if ctype == "smtp":
                host = str(channel.get("host") or "")
                port = int(channel.get("port") or 465)
                username = str(channel.get("username") or "")
                password = str(channel.get("password") or "")
                sender = str(channel.get("from") or username)
                receivers = [str(x) for x in (channel.get("to") or [])]
                if not host or not receivers:
                    raise ValueError("smtp 配置缺少 host 或 to")
                msg = EmailMessage()
                msg["Subject"] = subject
                msg["From"] = sender
                msg["To"] = ", ".join(receivers)
                msg.set_content(text)
                if port == 465:
                    with smtplib.SMTP_SSL(host, port, timeout=5) as smtp:
                        if username:
                            smtp.login(username, password)
                        smtp.send_message(msg)
                else:
                    with smtplib.SMTP(host, port, timeout=5) as smtp:
                        if username:
                            smtp.login(username, password)
                        smtp.send_message(msg)
                return True
        except Exception as exc:  # noqa: BLE001
            self._failures.append((now_ms(), str(exc)[:300]))
            logger.warning("通知发送失败 channel=%s: %s", channel.get("name"), exc)
            return False
        return True

    def send(self, channel_names: list[str], subject: str, text: str, event: dict[str, Any] | None = None) -> bool:
        channels = self._channels()
        if not channel_names:
            return True
        ok = True
        for name in channel_names:
            channel = channels.get(name)
            if channel is None:
                self._failures.append((now_ms(), f"未知通知渠道 {name}"))
                ok = False
                continue
            ok = self._send_one(channel, subject, text, event) and ok
        return ok

    def send_cli(self, channel_name: str, subject: str, text: str) -> bool:
        channel = self._channels().get(channel_name)
        if channel is None:
            raise ValueError(f"通知渠道不存在：{channel_name}")
        return self._send_one(channel, subject, text)


class AlertEngine:
    def __init__(self, store: ConfigStore, db: Database, notifier: Notifier):
        self.store = store
        self.db = db
        self.notifier = notifier
        self.health_checker = HealthChecker(store, db)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_eval_ms = 0.0
        self.last_eval_at: int | None = None
        self._recoveries: dict[str, deque[int]] = {}

    def _recent_recoveries(self, dedup_key: str, now: int) -> deque[int]:
        dq = self._recoveries.setdefault(dedup_key, deque())
        cutoff = now - 10 * 60 * 1000
        while dq and dq[0] < cutoff:
            dq.popleft()
        return dq

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="alert-engine", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        interval = max(1.0, float(self.store.config.alerts_cfg.get("evaluate_interval_sec", 5)))
        while not self._stop.is_set():
            try:
                self.evaluate_once()
            except Exception as exc:  # noqa: BLE001
                logger.exception("告警评估失败: %s", exc)
            self._stop.wait(interval)

    # ---------- 评估 ----------
    def evaluate_once(self, at_ms: int | None = None) -> int:
        now = at_ms if at_ms is not None else now_ms()
        started = time.perf_counter()
        config = self.store.config
        service_ids = [s.id for s in config.services]
        for rule in config.rules:
            if not rule.enabled:
                continue
            if rule.type == "cert" and rule.service == "*":
                targets = ["_host"]
            else:
                targets = service_ids if rule.service == "*" else [rule.service]
            for target in targets:
                try:
                    matched, value, extra = self._evaluate_condition(rule, target, now, config)
                    self._apply_state(rule, target, bool(matched), value, extra, now)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("规则评估失败 rule=%s target=%s: %s", rule.id, target, exc)
        self.last_eval_ms = (time.perf_counter() - started) * 1000.0
        self.last_eval_at = now_ms()
        return 0

    def _service(self, service_id: str, config: AppConfig) -> ServiceConfig | None:
        for s in config.services:
            if s.id == service_id:
                return s
        return None

    def _evaluate_condition(self, rule: AlertRule, target: str, now: int, config: AppConfig) -> tuple[bool, float | None, dict[str, Any]]:
        c = rule.condition
        if rule.type == "health":
            return self._eval_health(rule, target, now, config)
        if rule.type == "metric":
            return self._eval_metric(rule, target, now, config)
        if rule.type == "log_count":
            level = str(c.get("level") or "ERROR")
            start = now - int(c["window_sec"]) * 1000
            if level == "*":
                row = self.db.query_one("SELECT COUNT(*) AS c FROM log_entries WHERE service_id = ? AND ts >= ? AND ts <= ?", (target, start, now))
            else:
                row = self.db.query_one(
                    "SELECT COUNT(*) AS c FROM log_entries WHERE service_id = ? AND level = ? AND ts >= ? AND ts <= ?",
                    (target, level, start, now),
                )
            count = int(row["c"] if row else 0)
            return count >= int(c["count"]), float(count), {"window_sec": int(c["window_sec"]), "count": count}
        if rule.type == "no_log":
            row = self.db.query_one("SELECT MAX(ts) AS last_ts FROM log_entries WHERE service_id = ?", (target,))
            last_ts = row["last_ts"] if row else None
            if last_ts is None:
                row2 = self.db.query_one("SELECT MAX(last_read_at) AS last_read FROM log_offsets WHERE service_id = ?", (target,))
                last_ts = row2["last_read"] if row2 else None
            if last_ts is None:
                return False, None, {"window_sec": int(c["window_sec"])}
            age_ms = max(0, now - int(last_ts))
            return age_ms > int(c["window_sec"]) * 1000, round(age_ms / 1000.0, 1), {"last_log_at": int(last_ts)}
        if rule.type == "deploy":
            row = self.db.query_one(
                "SELECT id, status, version, deploy_id, COALESCE(ended_at, started_at, received_at) AS event_ts "
                "FROM deploy_events WHERE service_id = ? ORDER BY event_ts DESC, id DESC LIMIT 1",
                (target,),
            )
            if not row:
                return False, None, {}
            status = str(row["status"])
            return status in {str(x) for x in c.get("statuses", [])}, None, {"status": status, "version": row.get("version"), "deploy_id": row.get("deploy_id")}
        if rule.type == "cert":
            try:
                days = self.health_checker.check_tls_days(str(c["host"]), int(c["port"]))
                return days < float(c["threshold_days"]), round(days, 1), {"host": c["host"], "port": c["port"], "days_left": round(days, 1)}
            except Exception as exc:  # noqa: BLE001
                return False, None, {"error": str(exc)[:200]}
        return False, None, {}

    def _eval_health(self, rule: AlertRule, target: str, now: int, config: AppConfig) -> tuple[bool, float | None, dict[str, Any]]:
        c = rule.condition
        svc = self._service(target, config)
        checks: list[bool] = []
        values: list[float] = []
        extra: dict[str, Any] = {}
        if "consecutive_failures" in c:
            threshold = int(c["consecutive_failures"])
            rows = self.db.query_all(
                "SELECT ok FROM health_checks WHERE service_id = ? ORDER BY ts DESC, id DESC LIMIT ?",
                (target, max(threshold * 3, 30)),
            )
            failures = 0
            for r in rows:
                if int(r["ok"]) == 0:
                    failures += 1
                else:
                    break
            checks.append(failures >= threshold)
            values.append(float(failures))
            extra["consecutive_failures"] = failures
        if c.get("systemd_inactive"):
            unit = svc.systemd_unit if svc else ""
            if unit:
                try:
                    out = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True, timeout=2, check=False)
                    state = (out.stdout or "").strip()
                    inactive = not (out.returncode == 0 and state == "active")
                    checks.append(inactive)
                    extra["systemd_state"] = state or "unknown"
                except Exception as exc:  # noqa: BLE001
                    extra["systemd_error"] = str(exc)[:120]
            # 未配置单元时忽略该项
        if c.get("port_closed"):
            port = None
            host = "127.0.0.1"
            if svc:
                h = svc.health or {}
                port = h.get("port")
                if port is not None:
                    host = str(h.get("host") or host)
                elif h.get("type") == "http" and h.get("url"):
                    parsed = urllib.parse.urlparse(str(h["url"]))
                    host = parsed.hostname or host
                    port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if port is not None:
                opened = False
                try:
                    with socket.create_connection((host, int(port)), timeout=1.0):
                        opened = True
                except OSError:
                    opened = False
                checks.append(not opened)
                extra["port_open"] = opened
        if not checks:
            return False, None, extra
        # 健康类组合条件按“任一异常即命中”评估（如 systemd inactive 或端口未监听）
        return any(checks), (values[0] if values else None), extra

    def _eval_metric(self, rule: AlertRule, target: str, now: int, config: AppConfig) -> tuple[bool, float | None, dict[str, Any]]:
        c = rule.condition
        metric = str(c["metric"])
        window_ms = int(c["window_sec"]) * 1000
        # 以窗口起点所在分钟桶为下界，避免分钟桶时间戳对齐导致漏判
        start_bucket = ((now - window_ms) // 60000) * 60000
        row = self.db.query_one(
            "SELECT SUM(sum) AS total, SUM(count) AS cnt, MAX(max) AS max_v, MIN(min) AS min_v "
            "FROM metric_rollup WHERE service_id = ? AND metric = ? AND ts >= ? AND ts <= ?",
            (target, metric, start_bucket, now),
        )
        if not row or not row["cnt"]:
            return False, None, {"metric": metric, "interval": "no_data"}
        aggregation = str(c.get("aggregation") or "avg")
        if aggregation == "max":
            value = float(row["max_v"])
        elif aggregation == "min":
            value = float(row["min_v"])
        elif aggregation == "sum":
            value = float(row["total"])
        else:
            value = float(row["total"]) / float(row["cnt"])
        threshold = rule.effective_value(config)
        op = str(c["operator"])
        matched = OPS[op](value, threshold)
        return matched, round(value, 4), {"metric": metric, "threshold": threshold, "operator": op, "aggregation": aggregation}

    # ---------- 状态机 ----------
    def _apply_state(self, rule: AlertRule, target: str, matched: bool, value: float | None, extra: dict[str, Any], now: int) -> None:
        state_row = self.db.query_one("SELECT * FROM alert_rule_state WHERE rule_id = ? AND service_id = ?", (rule.id, target))
        current = state_row["state"] if state_row else "resolved"
        active_since = state_row["active_since"] if state_row else None
        dedup_key = f"{rule.id}:{target}"
        active_event = self.db.query_one(
            "SELECT * FROM alert_events WHERE dedup_key = ? AND status IN ('firing', 'acknowledged', 'silenced') ORDER BY id DESC LIMIT 1",
            (dedup_key,),
        )
        if matched:
            if active_since is None or current == "resolved":
                active_since = now
            elapsed_ms = now - int(active_since)
            firing = elapsed_ms >= max(0, rule.for_sec) * 1000
            if firing:
                threshold = rule.effective_value(self.store.config) if rule.type == "metric" else None
                details = {
                    "rule_id": rule.id,
                    "rule_name": rule.name,
                    "service_id": target,
                    "value": value,
                    "threshold": threshold,
                    "condition": extra,
                    "runbook": rule.runbook,
                    "evaluated_at": now,
                }
                summary = self._summary(rule, value, extra)
                last_notified = state_row.get("last_notified_at") if state_row else None
                cooldown_ms = max(0, rule.cooldown_sec) * 1000
                cooldown_ok = last_notified is None or now - int(last_notified) >= cooldown_ms
                if active_event is None:
                    recent_recoveries = self._recent_recoveries(dedup_key, now)
                    jitter_suppressed = len(recent_recoveries) >= 3
                    if jitter_suppressed:
                        details["jitter_suppressed"] = True
                        details["recent_recoveries"] = len(recent_recoveries)
                    should_notify = bool(rule.notify) and cooldown_ok and not jitter_suppressed
                    notified_at = now if should_notify else last_notified
                    with self.db.transaction() as conn:
                        cur = conn.execute(
                            "INSERT INTO alert_events(rule_id, service_id, severity, status, dedup_key, started_at, last_evaluated_at, summary, details_json, notified_at) "
                            "VALUES (?, ?, ?, 'firing', ?, ?, ?, ?, ?, ?)",
                            (
                                rule.id,
                                target,
                                rule.severity,
                                dedup_key,
                                active_since,
                                now,
                                summary,
                                json.dumps(details, ensure_ascii=False),
                                notified_at,
                            ),
                        )
                        event_id = int(cur.lastrowid)
                    event = {"id": event_id, "rule_id": rule.id, "service_id": target, "severity": rule.severity, "status": "firing", "started_at": active_since, "summary": summary}
                    if should_notify:
                        self._notify(rule, target, event, summary, details, recovery=False)
                    last_notified_at = notified_at
                    last_fired_at = now
                else:
                    event_id = int(active_event["id"])
                    last_notified_at = active_event.get("notified_at")
                    last_fired_at = state_row.get("last_fired_at") if state_row else active_since
                    # 静默到期且条件仍满足：回到 firing 并按冷却间隔重新通知一次
                    silenced_until = active_event.get("silenced_until")
                    silence_expired = active_event.get("status") == "silenced" and silenced_until is not None and int(silenced_until) <= now
                    status_sql = "status = 'firing', " if silence_expired else ""
                    if silence_expired and bool(rule.notify) and cooldown_ok:
                        last_notified_at = now
                        self._notify(
                            rule,
                            target,
                            {"id": event_id, "rule_id": rule.id, "service_id": target, "severity": rule.severity, "status": "firing", "started_at": active_since, "summary": summary},
                            summary,
                            details,
                            recovery=False,
                        )
                    with self.db.transaction() as conn:
                        conn.execute(
                            f"UPDATE alert_events SET {status_sql} last_evaluated_at = ?, summary = ?, details_json = ?, notified_at = ? WHERE id = ?",
                            (now, summary, json.dumps(details, ensure_ascii=False), last_notified_at, event_id),
                        )
                self._save_state(
                    rule.id,
                    target,
                    state="firing",
                    active_since=active_since,
                    last_fired_at=last_fired_at,
                    last_notified_at=last_notified_at,
                    last_value=value,
                    last_evaluated_at=now,
                    alert_event_id=event_id,
                )
            else:
                self._save_state(
                    rule.id,
                    target,
                    state="pending",
                    active_since=active_since,
                    last_fired_at=state_row.get("last_fired_at") if state_row else None,
                    last_notified_at=state_row.get("last_notified_at") if state_row else None,
                    last_value=value,
                    last_evaluated_at=now,
                    alert_event_id=active_event["id"] if active_event else None,
                )
            return

        # 条件不满足：恢复
        if active_event is not None:
            event_id = int(active_event["id"])
            silenced = active_event.get("status") == "silenced" or (active_event.get("silenced_until") and int(active_event["silenced_until"]) > now)
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE alert_events SET status = 'resolved', ended_at = ?, last_evaluated_at = ? WHERE id = ?",
                    (now, now, event_id),
                )
            if not silenced:
                self._notify(
                    rule,
                    target,
                    {"id": event_id, "rule_id": rule.id, "service_id": target, "severity": rule.severity, "status": "resolved"},
                    f"{rule.name} 已恢复",
                    {"rule_id": rule.id, "service_id": target, "value": value, "recovered_at": now},
                    recovery=True,
                )
            self._recent_recoveries(dedup_key, now).append(now)
        if current != "resolved" or active_since is not None or active_event is not None:
            self._save_state(
                rule.id,
                target,
                state="resolved",
                active_since=None,
                last_fired_at=state_row.get("last_fired_at") if state_row else None,
                last_notified_at=state_row.get("last_notified_at") if state_row else None,
                last_value=value,
                last_evaluated_at=now,
                alert_event_id=None,
            )

    def _summary(self, rule: AlertRule, value: float | None, extra: dict[str, Any]) -> str:
        if rule.type == "metric" and value is not None:
            threshold = extra.get("threshold")
            if threshold is None:
                try:
                    threshold = rule.effective_value(self.store.config)
                except Exception:  # noqa: BLE001
                    threshold = None
            return f"{rule.name}：当前值 {value}，阈值 {threshold}"
        if rule.type == "log_count":
            return f"{rule.name}：{extra.get('count', value)} 条/{extra.get('window_sec', '?')}秒"
        if value is not None:
            return f"{rule.name}：当前值 {value}"
        return rule.name

    def _notify(self, rule: AlertRule, target: str, event: dict[str, Any], summary: str, details: dict[str, Any], recovery: bool) -> None:
        if not rule.notify:
            return
        subject = f"[{'恢复' if recovery else rule.severity}] {rule.name} - {target}"
        text_lines = [summary, f"服务：{target}", f"规则：{rule.name}"]
        if rule.runbook:
            text_lines.append(f"处理建议：{rule.runbook}")
        text = "\n".join(text_lines)
        self.notifier.send(rule.notify, subject, text, event)

    def _save_state(self, rule_id: str, target: str, **fields: Any) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO alert_rule_state(rule_id, service_id, state, active_since, last_fired_at, last_notified_at, last_value, last_evaluated_at, alert_event_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(rule_id, service_id) DO UPDATE SET state = excluded.state, active_since = excluded.active_since, "
                "last_fired_at = excluded.last_fired_at, last_notified_at = excluded.last_notified_at, last_value = excluded.last_value, "
                "last_evaluated_at = excluded.last_evaluated_at, alert_event_id = excluded.alert_event_id",
                (
                    rule_id,
                    target,
                    fields.get("state", "resolved"),
                    fields.get("active_since"),
                    fields.get("last_fired_at"),
                    fields.get("last_notified_at"),
                    fields.get("last_value"),
                    fields.get("last_evaluated_at"),
                    fields.get("alert_event_id"),
                ),
            )

    # ---------- 告警处置 ----------
    def ack_alert(self, event_id: int, username: str) -> dict[str, Any] | None:
        now = now_ms()
        self.db.execute(
            "UPDATE alert_events SET status = 'acknowledged', ack_by = ?, ack_at = ?, last_evaluated_at = ? "
            "WHERE id = ? AND status IN ('firing', 'acknowledged', 'silenced')",
            (username, now, now, event_id),
        )
        return self.db.query_one("SELECT * FROM alert_events WHERE id = ?", (event_id,))

    def silence_alert(self, event_id: int, until_ms: int) -> dict[str, Any] | None:
        now = now_ms()
        self.db.execute(
            "UPDATE alert_events SET status = 'silenced', silenced_until = ?, last_evaluated_at = ? "
            "WHERE id = ? AND status IN ('firing', 'acknowledged', 'silenced')",
            (until_ms, now, event_id),
        )
        return self.db.query_one("SELECT * FROM alert_events WHERE id = ?", (event_id,))

    def resolve_alert(self, event_id: int, username: str, reason: str) -> dict[str, Any] | None:
        now = now_ms()
        row = self.db.query_one("SELECT * FROM alert_events WHERE id = ?", (event_id,))
        if not row:
            return None
        try:
            details = json.loads(row.get("details_json") or "{}")
        except json.JSONDecodeError:
            details = {}
        details["manual_resolved_by"] = username
        details["manual_resolved_reason"] = reason
        details["manual_resolved_at"] = now
        self.db.execute(
            "UPDATE alert_events SET status = 'resolved', ended_at = ?, last_evaluated_at = ?, details_json = ? WHERE id = ?",
            (now, now, json.dumps(details, ensure_ascii=False), event_id),
        )
        return self.db.query_one("SELECT * FROM alert_events WHERE id = ?", (event_id,))
