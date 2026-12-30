from __future__ import annotations

from observable_log.metrics import MetricAggregator, auto_step_sec, query_log_stats, query_metrics


def test_aggregator_minute_buckets_and_flush(store, db):
    agg = MetricAggregator(db)
    t0 = 1766000000000 // 60000 * 60000
    agg.record("_host", "cpu_percent", 10.0, t0 + 1000)
    agg.record("_host", "cpu_percent", 30.0, t0 + 2000)
    assert agg.flush_ready(t0 + 5000) == 0
    agg.record("_host", "cpu_percent", 20.0, t0 + 61000)
    assert agg.flush_ready(t0 + 65000) == 1
    row = db.query_one("SELECT * FROM metric_rollup WHERE service_id='_host' AND metric='cpu_percent' AND ts=?", (t0,))
    assert row["avg"] == 20.0
    assert row["min"] == 10.0
    assert row["max"] == 30.0
    assert row["count"] == 2


def test_query_metrics_downsample_and_dynamic_threshold(store, db):
    agg = MetricAggregator(db)
    t0 = 1766000000000 // 60000 * 60000
    for i in range(6):
        agg.record("_log", "log_db_size_mb", 800.0 + i, t0 + i * 60000)
    agg.flush_all()
    res = query_metrics(db, store.config, "_log", ["log_db_size_mb"], t0, t0 + 6 * 60000, step=300, max_points=720)
    assert res["step"] == 300
    series = res["series"][0]
    assert len(series["points"]) == 2
    assert series["unit"] == "MB"
    th = res["thresholds"][0]
    assert th["rule_id"] == "db-size-high"
    assert th["value"] == 870.4


def test_query_metrics_validation(store, db):
    import pytest

    with pytest.raises(ValueError):
        query_metrics(db, store.config, "_host", [], 1, 2)
    with pytest.raises(ValueError):
        query_metrics(db, store.config, "_host", ["a", "b", "c", "d", "e", "f", "g", "h", "i"], 1, 2)
    with pytest.raises(ValueError):
        query_metrics(db, store.config, "_host", ["cpu_percent"], 1, 2, step=120)
    with pytest.raises(ValueError):
        query_metrics(db, store.config, "_host", ["cpu_percent"], 1, 8 * 24 * 3600 * 1000)


def test_query_log_stats_bucket(env, store, db):
    base = 1766000000000
    for i, level in enumerate(["ERROR", "INFO", "ERROR", "WARN"]):
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("demo-api", base + i * 1000, level, f"msg {i}", f"msg {i}", base),
        )
    res = query_log_stats(db, "demo-api", base - 1000, base + 3600_000)
    assert res["bucket"] == 60
    counts = {}
    for item in res["items"]:
        counts[item["level"]] = counts.get(item["level"], 0) + item["count"]
    assert counts == {"ERROR": 2, "INFO": 1, "WARN": 1}
    assert auto_step_sec(24 * 3600 * 1000) == 300
    assert auto_step_sec(7 * 24 * 3600 * 1000) == 3600