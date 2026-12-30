from __future__ import annotations

from observable_log.parsing import normalize_level, parse_line, parse_lines, sanitize


def test_json_log_with_epoch_and_trace():
    line = '{"ts": 1766000000.5, "level": "error", "msg": "db failed trace_id=abc12345", "traceId": "trace-12345678"}'
    item = parse_line(line, "json", 1000)
    assert item["ts"] == 1766000000500
    assert item["level"] == "ERROR"
    assert item["trace_id"] == "trace-12345678"


def test_spring_log_and_trace():
    line = "2026-12-30 10:00:00.123 ERROR [trace-abcdef12] com.demo.OrderService - order failed"
    item = parse_line(line, "spring", 1000)
    assert item["level"] == "ERROR"
    assert item["message"] == "order failed"
    assert item["trace_id"] == "trace-abcdef12"


def test_nginx_access_error_status():
    line = '203.0.113.9 - - [30/Dec/2026:10:00:00 +0800] "GET /x HTTP/1.1" 502 12 "-" "curl"'
    item = parse_line(line, "nginx", 1000)
    assert item["level"] == "ERROR"
    assert item["ts"] > 1000


def test_sanitize_secrets_and_personal_info():
    text = "password=secret123 Authorization: Bearer abc.def.ghi user a.b@example.com phone 13812345678"
    out = sanitize(text)
    assert "secret123" not in out
    assert "abc.def.ghi" not in out
    assert "a.b@example.com" not in out
    assert "13812345678" not in out


def test_multiline_stacktrace_attached_to_error():
    lines = [
        "2026-12-30 10:00:00 ERROR [trace-abcdef12] app - request failed",
        "java.lang.IllegalStateException: boom",
        "    at com.demo.App.run(App.java:10)",
        "2026-12-30 10:00:01 INFO app - next line",
    ]
    items = parse_lines(lines, "spring", "/tmp/app.log", 1, 1000)
    assert len(items) == 2
    assert "IllegalStateException" in items[0]["raw"]
    assert "at com.demo.App.run" in items[0]["message"]
    assert items[0]["error_fingerprint"]
    assert items[1]["level"] == "INFO"


def test_normalize_level():
    assert normalize_level("warning") == "WARN"
    assert normalize_level("critical") == "FATAL"
    assert normalize_level(None) == "UNKNOWN"