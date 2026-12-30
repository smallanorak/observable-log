from __future__ import annotations

import sqlite3

import pytest
import yaml

from observable_log.config import ConfigError, ConfigStore


def test_config_load_and_dynamic_threshold(store):
    cfg = store.config
    assert cfg.base_path == ""
    assert [s.id for s in cfg.services] == ["demo-api", "demo-web"]
    rule = next(r for r in cfg.rules if r.id == "db-size-high")
    assert rule.effective_value(cfg) == 870.4


def test_config_dynamic_threshold_follows_max_db_mb(env):
    data = yaml.safe_load((env.cfg / "log.yaml").read_text(encoding="utf-8"))
    data["storage"]["max_db_mb"] = 2048
    (env.cfg / "log.yaml").write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    s = ConfigStore(env.cfg)
    cfg = s.reload()
    rule = next(r for r in cfg.rules if r.id == "db-size-high")
    assert rule.effective_value(cfg) == 2048 * 0.85


def test_invalid_dynamic_rule_rejected_and_old_config_kept(env):
    s = ConfigStore(env.cfg)
    cfg = s.reload()
    raw = yaml.safe_load((env.cfg / "alert-rules.yaml").read_text(encoding="utf-8"))
    raw["rules"][1]["condition"]["ratio"] = 1.5
    (env.cfg / "alert-rules.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ConfigError):
        s.reload()
    assert s.last_error
    assert s.config is cfg
    status = s.status()
    assert status["last_error"]
    assert status["loaded"] is True


def test_log_path_whitelist_rejects_outside_path(env):
    raw = yaml.safe_load((env.cfg / "services.yaml").read_text(encoding="utf-8"))
    raw["services"][0]["log_paths"] = [str(env.logs.parent / "outside.log")]
    (env.cfg / "services.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    with pytest.raises(ConfigError, match="白名单"):
        ConfigStore(env.cfg).reload()


def test_base_path_normalization(env):
    raw = yaml.safe_load((env.cfg / "log.yaml").read_text(encoding="utf-8"))
    raw["server"]["base_path"] = "/logs/"
    (env.cfg / "log.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    assert ConfigStore(env.cfg).reload().base_path == "/logs"


def test_schema_initializes_and_fts5_trigram_works(env):
    from observable_log.db import Database

    d = Database(env.data / "schema.db")
    d.initialize()
    tables = {r["name"] for r in d.query_all("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
    for name in {
        "log_entries", "log_fts", "metric_rollup", "health_checks", "service_state",
        "alert_rule_state", "alert_events", "deploy_events", "users", "sessions", "audit_logs", "platform_state",
    }:
        assert name in tables
    d.execute(
        "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, ?, ?, ?, ?)",
        ("demo-api", 1000, "ERROR", "database connection timeout occurred", "database connection timeout occurred", 1000),
    )
    rows = d.query_all("SELECT rowid FROM log_fts WHERE log_fts MATCH ?", ('"connection timeout"',))
    assert len(rows) == 1
    d.close_all()