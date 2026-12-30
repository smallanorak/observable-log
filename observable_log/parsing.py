from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from typing import Any

LEVEL_MAP = {
    "TRACE": "DEBUG",
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "NOTICE": "INFO",
    "WARN": "WARN",
    "WARNING": "WARN",
    "ERROR": "ERROR",
    "SEVERE": "ERROR",
    "FATAL": "FATAL",
    "CRITICAL": "FATAL",
    "ALERT": "FATAL",
    "EMERG": "FATAL",
}

SPRING_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?)"
    r"\s+(?:\[[^\]]+\]\s+)?"
    r"(?P<level>TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|SEVERE|FATAL|CRITICAL)"
    r"\s+(?:\[(?P<trace>[^\]]{1,64})\]\s+)?"
    r"(?:[\w.$-]+\s+-\s+)?"
    r"(?P<msg>.*)$"
)
ISO_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[.,]\d{1,6})?(?:Z|[+-]\d{2}:?\d{2})?)"
    r"\s+(?P<level>TRACE|DEBUG|INFO|NOTICE|WARN|WARNING|ERROR|SEVERE|FATAL|CRITICAL)?\s*(?P<msg>.*)$"
)
NGINX_ACCESS_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<ts>[^\]]+)\] "(?P<request>[^"]*)" (?P<status>\d{3}) (?P<body>\S+)(?: "(?P<referer>[^"]*)" "(?P<agent>[^"]*)")?.*$'
)
NGINX_ERROR_RE = re.compile(
    r"^(?P<ts>\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) \[(?P<level>\w+)\] (?P<msg>.*)$"
)
TRACE_RE = re.compile(r"(?i)trace[_-]?id\s*[=:]\s*([A-Za-z0-9._-]{8,64})")
BRACKET_HEX_RE = re.compile(r"\[([0-9a-fA-F]{16,32})\]")

CONTINUATION_PREFIXES = ("at ", "Caused by:", "Suppressed:", "... ")
MULTILINE_LEVELS = {"ERROR", "WARN", "FATAL"}

SECRET_KEY_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|secret|token|access[_-]?token|refresh[_-]?token|api[_-]?key|authorization|cookie)\b"
    r"(\s*[:=]\s*)([^\s,;&]+)"
)
BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d)(\d{4})(\d{4})(?!\d)")
ID_CARD_RE = re.compile(r"(?<!\d)(\d{6})\d{8}(\d{3}[\dXx])(?!\d)")


def normalize_level(value: str | None) -> str:
    if not value:
        return "UNKNOWN"
    return LEVEL_MAP.get(str(value).strip().upper(), "UNKNOWN")


def _parse_datetime_ms(text: str, default_ms: int) -> int:
    value = text.strip().replace(",", ".")
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return int(dt.timestamp() * 1000)
    except ValueError:
        pass
    for fmt in (
        "%d/%b/%Y:%H:%M:%S %z",
        "%Y/%m/%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M:%S.%f",
    ):
        try:
            dt = datetime.strptime(text.strip(), fmt)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    return default_ms


def sanitize(text: str) -> str:
    if not text:
        return text
    result = BEARER_RE.sub("Bearer [REDACTED]", text)
    result = SECRET_KEY_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", result)
    result = EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", result)
    result = PHONE_RE.sub(lambda m: f"{m.group(1)}****{m.group(3)}", result)
    result = ID_CARD_RE.sub(lambda m: f"{m.group(1)}********{m.group(2)}", result)
    return result


def extract_trace_id(text: str, trace_field: str | None = None) -> str | None:
    if trace_field and 1 <= len(trace_field) <= 64:
        return trace_field[:64]
    m = TRACE_RE.search(text)
    if m:
        return m.group(1)[:64]
    m = BRACKET_HEX_RE.search(text)
    if m:
        return m.group(1)[:64]
    return None


def fingerprint(level: str, message: str) -> str | None:
    if level not in {"ERROR", "FATAL"}:
        return None
    normalized = re.sub(r"\b\d+\b", "N", message)
    normalized = re.sub(r"\s+", " ", normalized).strip()[:400]
    return hashlib.sha1(normalized.encode("utf-8", "replace")).hexdigest()[:16]


def parse_line(line: str, log_format: str = "auto", default_ts: int | None = None) -> dict[str, Any]:
    from .db import now_ms

    fallback_ts = default_ts if default_ts is not None else now_ms()
    stripped = line.strip()
    parsed: dict[str, Any] = {"ts": fallback_ts, "level": "UNKNOWN", "message": stripped, "trace_id": None}
    if not stripped:
        return parsed

    if log_format in {"auto", "json"} and stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                ts_value = obj.get("ts") or obj.get("time") or obj.get("@timestamp") or obj.get("timestamp")
                if isinstance(ts_value, (int, float)):
                    ts = int(ts_value if ts_value > 10_000_000_000 else ts_value * 1000)
                elif isinstance(ts_value, str):
                    ts = _parse_datetime_ms(ts_value, fallback_ts)
                else:
                    ts = fallback_ts
                level = normalize_level(obj.get("level") or obj.get("severity"))
                message = str(obj.get("msg") or obj.get("message") or stripped)
                trace = obj.get("traceId") or obj.get("trace_id") or obj.get("trace")
                return {
                    "ts": ts,
                    "level": level,
                    "message": message,
                    "trace_id": extract_trace_id(stripped, str(trace) if trace else None),
                }
        except (json.JSONDecodeError, ValueError):
            pass

    if log_format in {"auto", "nginx", "nginx_access"}:
        m = NGINX_ACCESS_RE.match(stripped)
        if m:
            ts = _parse_datetime_ms(m.group("ts"), fallback_ts)
            status = int(m.group("status"))
            level = "ERROR" if status >= 500 else ("WARN" if status >= 400 else "INFO")
            return {"ts": ts, "level": level, "message": stripped, "trace_id": None}

    if log_format in {"auto", "nginx", "nginx_error"}:
        m = NGINX_ERROR_RE.match(stripped)
        if m:
            return {
                "ts": _parse_datetime_ms(m.group("ts"), fallback_ts),
                "level": normalize_level(m.group("level")),
                "message": m.group("msg"),
                "trace_id": None,
            }

    if log_format in {"auto", "spring", "iso"}:
        m = SPRING_RE.match(stripped) or ISO_RE.match(stripped)
        if m:
            data = m.groupdict()
            return {
                "ts": _parse_datetime_ms(data.get("ts", ""), fallback_ts),
                "level": normalize_level(data.get("level")),
                "message": (data.get("msg") or stripped).strip(),
                "trace_id": extract_trace_id(stripped, data.get("trace")),
            }

    return parsed


def is_continuation(line: str) -> bool:
    if not line:
        return False
    stripped = line.strip()
    if line[:1].isspace():
        return True
    return stripped.startswith(CONTINUATION_PREFIXES)


def parse_lines(
    lines: list[str],
    log_format: str = "auto",
    source_file: str | None = None,
    line_no_start: int = 1,
    default_ts: int | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for offset, line in enumerate(lines):
        clean = line.rstrip("\r\n")
        if not clean.strip():
            continue
        if entries and entries[-1]["level"] in MULTILINE_LEVELS:
            candidate = parse_line(clean, log_format, default_ts)
            unparsed_continuation = candidate["level"] == "UNKNOWN" and not clean.startswith("{")
            if is_continuation(clean) or unparsed_continuation:
                entries[-1]["raw"] += "\n" + clean
                entries[-1]["message"] += "\n" + clean.strip()
                continue
        item = parse_line(clean, log_format, default_ts)
        item["raw"] = clean
        item["source_file"] = source_file
        item["line_no"] = line_no_start + offset
        entries.append(item)

    for item in entries:
        item["raw"] = sanitize(item["raw"])
        item["message"] = sanitize(item["message"])
        item["trace_id"] = extract_trace_id(item["raw"], item.get("trace_id"))
        item["error_fingerprint"] = fingerprint(item["level"], item["message"])
    return entries
