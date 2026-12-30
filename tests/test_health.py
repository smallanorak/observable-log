from __future__ import annotations

import socket

from observable_log.config import ServiceConfig
from observable_log.health import HealthChecker


def test_tcp_health_probe_transitions(store, db):
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    svc = ServiceConfig(id="tcp-svc", name="tcp", health={"type": "tcp", "host": "127.0.0.1", "port": port})
    checker = HealthChecker(store, db)
    try:
        r1 = checker.check_service(svc, at_ms=100000)
        assert r1["ok"] is True and r1["status"] == "healthy"
        row = db.query_one("SELECT * FROM service_state WHERE service_id='tcp-svc'")
        assert row["status"] == "healthy"
        assert row["last_ok_at"] == 100000
    finally:
        srv.close()
    r2 = checker.check_service(svc, at_ms=101000)
    assert r2["ok"] is False and r2["status"] == "degraded"
    r3 = checker.check_service(svc, at_ms=102000)
    assert r3["ok"] is False and r3["status"] == "unhealthy"
    row = db.query_one("SELECT * FROM service_state WHERE service_id='tcp-svc'")
    assert row["status"] == "unhealthy"
    assert row["last_error"]
    checks = db.query_all("SELECT ok FROM health_checks WHERE service_id='tcp-svc' ORDER BY id")
    assert [c["ok"] for c in checks] == [1, 0, 0]