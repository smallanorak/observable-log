from __future__ import annotations

import yaml

from tests.conftest import login


def test_health_probes_and_proxy_isolation(client):
    assert client.get("/api/health/live").status_code == 200
    assert client.get("/api/health/ready").status_code == 200
    assert client.get("/api/health/live", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 404
    assert client.get("/api/health/ready", headers={"X-Forwarded-Prefix": "/logs"}).status_code == 404
    # /metrics 本机直连可用，经受信代理头时不可用
    r = client.get("/metrics")
    assert r.status_code == 200 and "observable_log_" in r.text
    assert client.get("/metrics", headers={"X-Forwarded-For": "1.2.3.4"}).status_code == 401


def test_login_logout_and_csrf(client):
    assert client.get("/api/me").status_code == 401
    bad = client.post("/api/auth/login", json={"username": "admin", "password": "wrong-password"})
    assert bad.status_code == 401 and bad.json()["error"]["code"] == "LOGIN_FAILED"
    headers, data = login(client)
    me = client.get("/api/me")
    assert me.status_code == 200 and me.json()["username"] == "admin"
    assert me.json()["csrf_token"] == data["csrf_token"]
    # 写接口缺少 CSRF 时拒绝
    assert client.post("/api/config/reload").status_code == 403
    assert client.post("/api/config/reload", headers=headers).status_code == 200
    out = client.post("/api/auth/logout", headers=headers)
    assert out.status_code == 200
    assert client.get("/api/me").status_code == 401


def test_user_management_and_role_enforcement(client):
    admin_headers, _ = login(client)
    created = client.post("/api/users", headers=admin_headers, json={"username": "viewer1", "password": "ViewerPass!2345", "role": "viewer"})
    assert created.status_code == 200, created.text
    uid = created.json()["id"]
    users = client.get("/api/users")
    assert any(u["username"] == "viewer1" for u in users.json()["items"])
    # 弱密码被拒绝
    weak = client.post("/api/users", headers=admin_headers, json={"username": "u2", "password": "123", "role": "viewer"})
    assert weak.status_code == 400
    client.post("/api/auth/logout", headers=admin_headers)
    viewer_headers, _ = login(client, "viewer1", "ViewerPass!2345")
    assert client.get("/api/overview").status_code == 200
    assert client.post("/api/config/reload", headers=viewer_headers).status_code == 403
    assert client.get("/api/users").status_code == 403
    assert client.patch(f"/api/users/{uid}", headers=viewer_headers, json={"disabled": True}).status_code == 403
    client.post("/api/auth/logout", headers=viewer_headers)
    admin_headers, _ = login(client)
    disabled = client.patch(f"/api/users/{uid}", headers=admin_headers, json={"disabled": True})
    assert disabled.status_code == 200 and disabled.json()["disabled"] in (1, True)
    reset = client.post(f"/api/users/{uid}/reset-password", headers=admin_headers)
    assert reset.status_code == 200 and len(reset.json()["initial_password"]) >= 12


def test_logs_query_fts_context_and_export(client, db):
    headers, _ = login(client)
    base = 1766000000000
    rows = [
        ("demo-api", base, "INFO", "server started", "server started"),
        ("demo-api", base + 1000, "ERROR", "database connection timeout occurred", "database connection timeout occurred"),
        ("demo-api", base + 2000, "WARN", "slow query detected", "slow query detected"),
        ("demo-web", base + 3000, "ERROR", "web upstream timeout", "web upstream timeout"),
    ]
    for sid, ts, lv, msg, raw in rows:
        db.execute(
            "INSERT INTO log_entries(service_id, ts, level, message, raw, ingested_at) VALUES (?, ?, ?, ?, ?, ?)",
            (sid, ts, lv, msg, raw, ts),
        )
    r = client.get(f"/api/logs?service=demo-api&from={base - 1000}&to={base + 5000}&limit=10")
    assert r.status_code == 200
    assert len(r.json()["items"]) == 3
    r = client.get(f"/api/logs?service=demo-api&from={base - 1000}&to={base + 5000}&q=connection%20timeout")
    assert r.status_code == 200 and len(r.json()["items"]) == 1
    entry_id = r.json()["items"][0]["id"]
    ctx = client.get(f"/api/logs/{entry_id}/context?before=1&after=1")
    assert ctx.status_code == 200
    assert ctx.json()["entry"]["id"] == entry_id
    assert len(ctx.json()["before"]) == 1 and len(ctx.json()["after"]) == 1
    stats = client.get(f"/api/logs/stats?service=demo-api&from={base - 1000}&to={base + 5000}")
    assert stats.status_code == 200 and stats.json()["items"]
    exp = client.get(f"/api/logs/export?service=demo-api&from={base - 1000}&to={base + 5000}&format=jsonl")
    assert exp.status_code == 200 and "database connection timeout" in exp.text
    csv_exp = client.get(f"/api/logs/export?service=demo-api&from={base - 1000}&to={base + 5000}&format=csv")
    assert csv_exp.status_code == 200 and "level" in csv_exp.text


def test_metrics_and_overview_api(client, db):
    headers, _ = login(client)
    base = 1766000000000 // 60000 * 60000
    db.execute(
        "INSERT INTO metric_rollup(service_id, metric, ts, avg, min, max, sum, count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("_log", "log_db_size_mb", base, 100.0, 100.0, 100.0, 100.0, 1),
    )
    r = client.get(f"/api/metrics/query?service=_log&metric=log_db_size_mb&from={base}&to={base + 60000}&step=60")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["series"][0]["metric"] == "log_db_size_mb"
    assert body["thresholds"] and body["thresholds"][0]["value"] == 870.4
    names = client.get("/api/metrics/names?service=_log")
    assert names.status_code == 200 and any(x["metric"] == "log_db_size_mb" for x in names.json()["items"])
    ov = client.get("/api/overview")
    assert ov.status_code == 200
    data = ov.json()
    assert data["services"]["total"] == 2
    assert len(data["service_items"]) == 2


def test_deploy_ingest_and_alert_actions(client, db):
    headers, _ = login(client)
    ingest = client.post(
        "/api/ingest/deploy-events",
        headers={"Authorization": "Bearer ingest-secret"},
        json={"deploy_id": "d-001", "service_id": "demo-api", "version": "1.2.3", "status": "success", "operator": "ci"},
    )
    assert ingest.status_code == 200
    assert client.post("/api/ingest/deploy-events", json={"deploy_id": "x"}).status_code == 401
    deps = client.get("/api/deployments?service=demo-api")
    assert deps.status_code == 200 and len(deps.json()["items"]) == 1
    # 幂等更新
    ingest2 = client.post(
        "/api/ingest/deploy-events",
        headers={"Authorization": "Bearer ingest-secret"},
        json={"deploy_id": "d-001", "service_id": "demo-api", "version": "1.2.3", "status": "failed", "operator": "ci"},
    )
    assert ingest2.status_code == 200
    deps = client.get("/api/deployments?service=demo-api")
    assert len(deps.json()["items"]) == 1 and deps.json()["items"][0]["status"] == "failed"
    # 告警事件 API
    now = 1766000000000
    db.execute(
        "INSERT INTO alert_events(rule_id, service_id, severity, status, dedup_key, started_at, summary) VALUES ('r1', 'demo-api', 'high', 'firing', 'r1:demo-api', ?, '测试告警')",
        (now,),
    )
    aid = db.query_one("SELECT id FROM alert_events")["id"]
    active = client.get("/api/alerts?status=active")
    assert active.status_code == 200 and len(active.json()["items"]) == 1
    ack = client.post(f"/api/alerts/{aid}/ack", headers=headers)
    assert ack.status_code == 200 and ack.json()["status"] == "acknowledged"
    silence = client.post(f"/api/alerts/{aid}/silence", headers=headers, json={"hours": 2})
    assert silence.status_code == 200 and silence.json()["status"] == "silenced"
    no_reason = client.post(f"/api/alerts/{aid}/resolve", headers=headers, json={"reason": ""})
    assert no_reason.status_code == 400
    resolved = client.post(f"/api/alerts/{aid}/resolve", headers=headers, json={"reason": "人工确认"})
    assert resolved.status_code == 200 and resolved.json()["status"] == "resolved"
    rules = client.get("/api/alert-rules")
    assert rules.status_code == 200 and len(rules.json()["items"]) == 4


def test_self_health_config_reload_and_pages(client, env):
    admin_headers, _ = login(client)
    selfh = client.get("/api/self/health")
    assert selfh.status_code == 200 and selfh.json()["ready"] is True
    status = client.get("/api/config/status")
    assert status.status_code == 200 and status.json()["services"] == 2
    # 破坏配置后热重载失败，旧配置保留
    raw = yaml.safe_load((env.cfg / "alert-rules.yaml").read_text(encoding="utf-8"))
    raw["rules"][1]["condition"]["ratio"] = 2.0
    (env.cfg / "alert-rules.yaml").write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    bad = client.post("/api/config/reload", headers=admin_headers)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "CONFIG_INVALID"
    ov = client.get("/api/overview")
    assert ov.status_code == 200 and ov.json()["services"]["total"] == 2
    for path in ("/", "/resources", "/alerts", "/self", "/settings"):
        page = client.get(path)
        assert page.status_code == 200 and "可观测日志平台" in page.text
    # 静态资源
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200