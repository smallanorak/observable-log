from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    data = tmp_path / "data"
    logs = tmp_path / "logs"
    cfg.mkdir()
    data.mkdir()
    logs.mkdir()
    api_log = logs / "api.log"
    web_log = logs / "web.log"
    api_log.write_text("", encoding="utf-8")
    web_log.write_text("", encoding="utf-8")

    log = {
        "server": {"host": "127.0.0.1", "port": 8090, "base_path": "", "public_url": ""},
        "storage": {
            "data_dir": str(data),
            "max_db_mb": 1024,
            "retention_days": {"logs": 7, "metrics": 7, "health": 7, "alerts": 30, "deployments": 90, "audit": 30},
        },
        "collector": {"poll_interval_ms": 200, "replay_from_start": True, "max_read_bytes": 2097152},
        "metrics": {"sample_interval_sec": 1, "host_mount_point": "/"},
        "health": {"default_interval_sec": 1, "default_timeout_sec": 1, "fail_threshold": 2, "unhealthy_threshold": 3},
        "alerts": {"evaluate_interval_sec": 1},
        "auth": {"cookie_secure": False, "session_ttl_hours": 12, "login_rate_limit": "100/min", "max_failed_logins": 10, "lockout_minutes": 15},
        "ui": {"chart_max_points": 720, "max_export_rows": 10000, "max_export_hours": 24, "resource_default_range_minutes": 60},
        "notifications": [{"name": "default", "type": "none"}],
    }
    services = {
        "log_roots": [str(logs)],
        "services": [
            {
                "id": "demo-api",
                "name": "演示 API",
                "group": "demo",
                "owner": "tester",
                "systemd_unit": "",
                "log_paths": [str(api_log)],
                "health": {"type": "none"},
                "log_format": "auto",
            },
            {
                "id": "demo-web",
                "name": "演示 Web",
                "group": "demo",
                "log_paths": [str(web_log)],
                "health": {"type": "none"},
            },
        ],
    }
    rules = {
        "rules": [
            {
                "id": "err-burst",
                "name": "错误日志突增",
                "severity": "high",
                "type": "log_count",
                "service": "demo-api",
                "condition": {"level": "ERROR", "count": 2, "window_sec": 60},
                "for_sec": 0,
                "cooldown_sec": 300,
                "notify": ["default"],
            },
            {
                "id": "db-size-high",
                "name": "数据库体积过高",
                "severity": "high",
                "type": "metric",
                "service": "_log",
                "condition": {"metric": "log_db_size_mb", "operator": ">=", "percent_of": "storage.max_db_mb", "ratio": 0.85, "window_sec": 60},
                "for_sec": 0,
                "notify": ["default"],
            },
            {
                "id": "service-down",
                "name": "服务连续探测失败",
                "severity": "critical",
                "type": "health",
                "service": "demo-api",
                "condition": {"consecutive_failures": 2},
                "for_sec": 0,
                "notify": ["default"],
            },
            {
                "id": "log-truncated",
                "name": "日志文件截断",
                "severity": "medium",
                "type": "metric",
                "service": "_log",
                "condition": {"metric": "log_truncation_events", "operator": ">=", "value": 1, "aggregation": "max", "window_sec": 60},
                "for_sec": 0,
                "notify": ["default"],
            },
        ]
    }
    (cfg / "log.yaml").write_text(yaml.safe_dump(log, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (cfg / "services.yaml").write_text(yaml.safe_dump(services, allow_unicode=True, sort_keys=False), encoding="utf-8")
    (cfg / "alert-rules.yaml").write_text(yaml.safe_dump(rules, allow_unicode=True, sort_keys=False), encoding="utf-8")

    monkeypatch.setenv("LOG_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("LOG_BOOTSTRAP_ADMIN_USER", "admin")
    monkeypatch.setenv("LOG_BOOTSTRAP_ADMIN_PASSWORD", "AdminPass!23456")
    monkeypatch.setenv("INGEST_TOKEN", "ingest-secret")
    monkeypatch.setenv("METRICS_TOKEN", "metrics-secret")
    monkeypatch.delenv("LOG_DATA_DIR", raising=False)
    return SimpleNamespace(cfg=cfg, data=data, logs=logs, api_log=api_log, web_log=web_log, log=log, services=services, rules=rules)


@pytest.fixture
def store(env):
    from observable_log.config import ConfigStore

    s = ConfigStore(env.cfg)
    s.reload()
    return s


@pytest.fixture
def db(env):
    from observable_log.db import Database

    d = Database(env.data / "log.db", ROOT / "schema" / "001_init.sql")
    d.initialize()
    yield d
    d.close_all()


@pytest.fixture
def client(env):
    from fastapi.testclient import TestClient

    from observable_log.app import create_app

    app = create_app(env.cfg, env.data, start_background=False)
    with TestClient(app) as c:
        yield c


def login(client, username="admin", password="AdminPass!23456"):
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    return {"X-CSRF-Token": data["csrf_token"]}, data