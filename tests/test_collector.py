from __future__ import annotations

from observable_log.collector import LogCollector
from observable_log.events import EventBus


def test_collector_reads_incremental_and_partial_lines(env, store, db):
    collector = LogCollector(store, db, EventBus())
    env.api_log.write_text("2026-12-30 10:00:00 INFO app - first line\n2026-12-30 10:00:01 INFO app - sec", encoding="utf-8")
    n1 = collector.collect_once(at_ms=100000)
    assert n1 == 1
    rows = db.query_all("SELECT level, message FROM log_entries ORDER BY id")
    assert rows[0]["message"] == "first line"
    with env.api_log.open("a", encoding="utf-8") as fh:
        fh.write("ond line\n")
    n2 = collector.collect_once(at_ms=101000)
    assert n2 == 1
    rows = db.query_all("SELECT level, message FROM log_entries ORDER BY id")
    assert [r["message"] for r in rows] == ["first line", "second line"]


def test_collector_rotation_reads_old_tail_then_new_file(env, store, db):
    collector = LogCollector(store, db, EventBus())
    env.api_log.write_text("2026-12-30 10:00:00 INFO app - old line\n", encoding="utf-8")
    assert collector.collect_once(at_ms=100000) == 1
    # 追加旧文件尾部，随后轮转
    env.api_log.write_text("2026-12-30 10:00:00 INFO app - old line\n2026-12-30 10:00:01 INFO app - old tail\n", encoding="utf-8")
    old_path = env.api_log
    rotated = env.logs / "api.log.1"
    old_path.rename(rotated)
    old_path.write_text("2026-12-30 10:00:02 INFO app - new file line\n", encoding="utf-8")
    n = collector.collect_once(at_ms=101000)
    rows = db.query_all("SELECT message FROM log_entries ORDER BY id")
    messages = [r["message"] for r in rows]
    assert "old tail" in messages
    assert "new file line" in messages
    assert n >= 2


def test_collector_detects_truncate_and_records_loss(env, store, db):
    collector = LogCollector(store, db, EventBus())
    env.api_log.write_text("2026-12-30 10:00:00 INFO app - 1111111111\n2026-12-30 10:00:01 INFO app - 2222222222\n", encoding="utf-8")
    assert collector.collect_once(at_ms=100000) == 2
    env.api_log.write_text("2026-12-30 10:00:02 INFO app - after truncate\n", encoding="utf-8")
    assert collector.collect_once(at_ms=101000) >= 1
    last = db.get_state("last_truncation")
    assert last and last["service_id"] == "demo-api"
    assert last["estimated_lost_bytes"] >= 0
    assert last["old_offset"] > last["new_size"]
    assert collector.truncation_count_since(0) == 1
    assert collector.recent_truncations(5)[0]["service_id"] == "demo-api"