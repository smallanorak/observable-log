from __future__ import annotations

from observable_log.cleanup import CleanupWorker


def test_cleanup_removes_expired_rows_and_keeps_new(store, db):
    day = 86400 * 1000
    now = 1766000000000
    old = now - 40 * day
    old_deploy = now - 100 * day
    new = now - 1000
    db.execute("INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES ('demo-api', ?, 'INFO', 'old', 'old', ?)", (old, old))
    db.execute("INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES ('demo-api', ?, 'INFO', 'new', 'new', ?)", (new, new))
    db.execute("INSERT INTO metric_rollup(service_id, metric, ts, avg, min, max, sum, count) VALUES ('_host', 'cpu_percent', ?, 1, 1, 1, 1, 1)", (old,))
    db.execute("INSERT INTO alert_events(rule_id, service_id, severity, status, dedup_key, started_at, summary) VALUES ('r', 's', 'low', 'resolved', 'k', ?, 'old')", (old,))
    db.execute("INSERT INTO alert_events(rule_id, service_id, severity, status, dedup_key, started_at, summary) VALUES ('r2', 's', 'high', 'firing', 'k2', ?, 'old active')", (old,))
    db.execute("INSERT INTO audit_logs(ts, action) VALUES (?, 'old')", (old,))
    db.execute("INSERT INTO deploy_events(deploy_id, service_id, status, started_at, received_at) VALUES ('old-d', 'demo-api', 'success', ?, ?)", (old_deploy, old_deploy))
    db.execute("INSERT INTO deploy_events(deploy_id, service_id, status, started_at, received_at) VALUES ('new-d', 'demo-api', 'success', ?, ?)", (new, new))
    db.execute("INSERT INTO health_checks(service_id, ts, ok) VALUES ('demo-api', ?, 1)", (old,))
    worker = CleanupWorker(store, db)
    result = worker.run_once(now)
    assert result["deleted"] >= 5
    assert db.query_one("SELECT COUNT(*) AS c FROM log_entries WHERE message='old'")["c"] == 0
    assert db.query_one("SELECT COUNT(*) AS c FROM log_entries WHERE message='new'")["c"] == 1
    assert db.query_one("SELECT COUNT(*) AS c FROM metric_rollup WHERE ts=?", (old,))["c"] == 0
    assert db.query_one("SELECT COUNT(*) AS c FROM alert_events WHERE started_at=?", (old,))["c"] == 1
    assert db.query_one("SELECT status FROM alert_events WHERE started_at=?", (old,))["status"] == "firing"
    assert db.query_one("SELECT COUNT(*) AS c FROM audit_logs WHERE ts=?", (old,))["c"] == 0
    assert db.query_one("SELECT COUNT(*) AS c FROM deploy_events WHERE deploy_id='old-d'")["c"] == 0
    assert db.query_one("SELECT COUNT(*) AS c FROM deploy_events WHERE deploy_id='new-d'")["c"] == 1
    assert db.query_one("SELECT COUNT(*) AS c FROM health_checks WHERE ts=?", (old,))["c"] == 0
    assert db.get_state("last_cleanup_at") == now


def test_cleanup_enforces_per_service_log_quota(store, db):
    store.config.raw["storage"]["max_service_log_mb"] = 0.001  # 约 1KB
    now = 1766000000000
    payload = "x" * 120
    for i in range(20):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES ('demo-api', ?, 'INFO', ?, ?, ?)",
            (now - (20 - i) * 1000, payload, payload, now),
        )
    db.execute(
        "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES ('demo-web', ?, 'INFO', 'keep', 'keep', ?)",
        (now, now),
    )
    worker = CleanupWorker(store, db)
    result = worker.run_once(now + 1000)
    assert result["details"]["service_quota"] > 0
    assert db.query_one("SELECT COUNT(*) AS c FROM log_entries WHERE service_id='demo-api'")["c"] < 20
    assert db.query_one("SELECT COUNT(*) AS c FROM log_entries WHERE service_id='demo-web'")["c"] == 1