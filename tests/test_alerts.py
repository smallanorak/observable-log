from __future__ import annotations

from observable_log.alerts import AlertEngine, Notifier


class RecordingNotifier(Notifier):
    def __init__(self, store):
        super().__init__(store)
        self.sent: list[tuple[list[str], str, str]] = []

    def send(self, channel_names, subject, text, event=None):
        self.sent.append((list(channel_names), subject, text))
        return True


def make_engine(store, db):
    notifier = RecordingNotifier(store)
    engine = AlertEngine(store, db, notifier)
    return engine, notifier


def test_metric_dynamic_threshold_fires_and_dedups(store, db):
    engine, notifier = make_engine(store, db)
    now = 1766000000000
    bucket = now // 60000 * 60000
    db.execute(
        "INSERT INTO metric_rollup(service_id, metric, ts, avg, min, max, sum, count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("_log", "log_db_size_mb", bucket, 900.0, 900.0, 900.0, 900.0, 1),
    )
    engine.evaluate_once(now)
    events = db.query_all("SELECT * FROM alert_events WHERE rule_id='db-size-high'")
    assert len(events) == 1
    assert events[0]["status"] == "firing"
    assert "870.4" in events[0]["summary"]
    assert len(notifier.sent) == 1
    # 再次评估不重复创建事件、不重复通知
    engine.evaluate_once(now + 5000)
    assert len(db.query_all("SELECT * FROM alert_events WHERE rule_id='db-size-high'")) == 1
    assert len(notifier.sent) == 1
    # 低于阈值后恢复
    db.execute(
        "UPDATE metric_rollup SET avg=?, min=?, max=?, sum=? WHERE service_id='_log' AND metric='log_db_size_mb'",
        (100.0, 100.0, 100.0, 100.0),
    )
    engine.evaluate_once(now + 120000)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='db-size-high'")
    assert ev["status"] == "resolved"
    assert ev["ended_at"] is not None
    assert len(notifier.sent) == 2
    assert "恢复" in notifier.sent[1][1]


def test_log_count_rule_and_resolution(store, db):
    engine, notifier = make_engine(store, db)
    now = 1766000000000
    for i in range(2):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, 'ERROR', ?, ?, ?)",
            ("demo-api", now - 1000 + i, f"boom {i}", f"boom {i}", now),
        )
    engine.evaluate_once(now)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='err-burst'")
    assert ev and ev["status"] == "firing"
    assert "2" in ev["summary"]
    # 时间推进两分钟，旧错误不落在窗口内 -> 自动恢复
    engine.evaluate_once(now + 120000)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='err-burst'")
    assert ev["status"] == "resolved"
    assert len(notifier.sent) == 2


def test_health_consecutive_failures_rule(store, db):
    engine, _ = make_engine(store, db)
    now = 1766000000000
    db.execute(
        "INSERT INTO health_checks(service_id, ts, ok, error) VALUES ('demo-api', ?, 0, 'refused')",
        (now - 2000,),
    )
    engine.evaluate_once(now)
    assert db.query_one("SELECT COUNT(*) AS c FROM alert_events WHERE rule_id='service-down'")["c"] == 0
    db.execute(
        "INSERT INTO health_checks(service_id, ts, ok, error) VALUES ('demo-api', ?, 0, 'refused')",
        (now - 1000,),
    )
    engine.evaluate_once(now)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='service-down'")
    assert ev and ev["status"] == "firing"
    db.execute("INSERT INTO health_checks(service_id, ts, ok) VALUES ('demo-api', ?, 1)", (now,))
    engine.evaluate_once(now + 1000)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='service-down'")
    assert ev["status"] == "resolved"


def test_truncation_metric_uses_max_aggregation(store, db):
    engine, _ = make_engine(store, db)
    now = 1766000000000
    bucket = now // 60000 * 60000
    db.execute(
        "INSERT INTO metric_rollup(service_id, metric, ts, avg, min, max, sum, count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("_log", "log_truncation_events", bucket, 0.25, 0.0, 1.0, 1.0, 4),
    )
    engine.evaluate_once(now)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='log-truncated'")
    assert ev and ev["status"] == "firing"
    assert "1.0" in ev["summary"]


def test_silence_expiry_renotifies_once_after_cooldown(store, db):
    engine, notifier = make_engine(store, db)
    now = 1766000000000
    for i in range(2):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, 'ERROR', ?, ?, ?)",
            ("demo-api", now - 1000 + i, f"boom {i}", f"boom {i}", now),
        )
    engine.evaluate_once(now)
    assert len(notifier.sent) == 1
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='err-burst'")
    engine.silence_alert(ev["id"], now + 5000)
    # 静默到期但未过冷却：恢复 firing，不重复通知
    engine.evaluate_once(now + 10000)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='err-burst'")
    assert ev["status"] == "firing" and len(notifier.sent) == 1
    # 再次静默，过冷却且条件持续：静默到期后重新通知一次
    engine.silence_alert(ev["id"], now + 305000)
    for i in range(2):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, 'ERROR', ?, ?, ?)",
            ("demo-api", now + 305000 + i, f"again {i}", f"again {i}", now + 305000),
        )
    engine.evaluate_once(now + 306000)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='err-burst'")
    assert ev["status"] == "firing"
    assert len(notifier.sent) == 2


def test_jitter_suppression_after_three_recoveries(store, db):
    engine, notifier = make_engine(store, db)
    t0 = 1766000000000
    for i in range(3):
        ts = t0 + i * 120000
        for j in range(2):
            db.execute(
                "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, 'ERROR', ?, ?, ?)",
                ("demo-api", ts - 1000 + j, f"jitter {i}-{j}", f"jitter {i}-{j}", ts),
            )
        engine.evaluate_once(ts)
        engine.evaluate_once(ts + 70000)  # 窗口滑过，自动恢复
    assert len(notifier.sent) == 4  # 首次触发 + 三次恢复；后续触发受冷却与抖动抑制
    ts = t0 + 360000
    for j in range(2):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, 'ERROR', ?, ?, ?)",
            ("demo-api", ts - 1000 + j, f"jitter 3-{j}", f"jitter 3-{j}", ts),
        )
    engine.evaluate_once(ts)
    events = db.query_all("SELECT * FROM alert_events WHERE rule_id='err-burst' ORDER BY id")
    assert len(events) == 4
    assert len(notifier.sent) == 4  # 第 4 次触发被抖动抑制，不重复推送
    assert '"jitter_suppressed": true' in events[-1]["details_json"]


def test_alert_ack_silence_and_manual_resolve(store, db):
    engine, _ = make_engine(store, db)
    now = 1766000000000
    for i in range(2):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, 'ERROR', ?, ?, ?)",
            ("demo-api", now - 1000 + i, f"boom {i}", f"boom {i}", now),
        )
    engine.evaluate_once(now)
    ev = db.query_one("SELECT * FROM alert_events WHERE rule_id='err-burst'")
    row = engine.ack_alert(ev["id"], "admin")
    assert row["status"] == "acknowledged" and row["ack_by"] == "admin"
    row = engine.silence_alert(ev["id"], now + 3600_000)
    assert row["status"] == "silenced" and row["silenced_until"] == now + 3600_000
    row = engine.resolve_alert(ev["id"], "admin", "业务确认恢复")
    assert row["status"] == "resolved" and row["ended_at"] is not None
    assert "业务确认恢复" in row["details_json"]