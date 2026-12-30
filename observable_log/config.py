from __future__ import annotations

import copy
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


class ConfigError(ValueError):
    """配置校验失败。"""


def now_ms() -> int:
    return int(time.time() * 1000)


ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(value: Any) -> Any:
    if isinstance(value, str):
        return ENV_PATTERN.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [_expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand_env(v) for k, v in value.items()}
    return value


def load_yaml_file(path: Path) -> Any:
    if not path.exists():
        raise ConfigError(f"配置文件不存在：{path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"YAML 语法错误：{path}: {exc}") from exc
    if data is None:
        return {}
    return _expand_env(data)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ConfigError(message)


@dataclass
class ServiceConfig:
    id: str
    name: str
    group: str = "default"
    owner: str = ""
    description: str = ""
    systemd_unit: str = ""
    deploy_service: str = ""
    log_paths: list[str] = field(default_factory=list)
    health: dict[str, Any] = field(default_factory=dict)
    tags: list[str] = field(default_factory=list)
    log_format: str = "auto"

    @classmethod
    def from_dict(cls, item: dict[str, Any]) -> "ServiceConfig":
        _require(isinstance(item, dict), "服务配置必须是对象")
        sid = str(item.get("id", "")).strip()
        _require(bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", sid)), f"服务 id 非法：{sid!r}")
        health = item.get("health") or {}
        _require(isinstance(health, dict), f"服务 {sid} 的 health 必须是对象")
        htype = str(health.get("type", "none"))
        _require(htype in {"http", "tcp", "systemd", "none"}, f"服务 {sid} 的 health.type 不支持：{htype}")
        if htype == "http":
            _require(bool(health.get("url")), f"服务 {sid} 的 http 健康检查缺少 url")
        if htype == "tcp":
            _require(bool(health.get("host")) and bool(health.get("port")), f"服务 {sid} 的 tcp 健康检查缺少 host/port")
        unit = str(item.get("systemd_unit") or health.get("unit") or "")
        if htype == "systemd":
            _require(bool(unit), f"服务 {sid} 的 systemd 健康检查缺少 systemd_unit")
        return cls(
            id=sid,
            name=str(item.get("name") or sid),
            group=str(item.get("group") or "default"),
            owner=str(item.get("owner") or ""),
            description=str(item.get("description") or ""),
            systemd_unit=unit,
            deploy_service=str(item.get("deploy_service") or ""),
            log_paths=[str(p) for p in (item.get("log_paths") or [])],
            health=health,
            tags=[str(t) for t in (item.get("tags") or [])],
            log_format=str(item.get("log_format") or "auto"),
        )


@dataclass
class AlertRule:
    id: str
    name: str
    description: str
    severity: str
    type: str
    service: str
    condition: dict[str, Any]
    for_sec: int = 0
    cooldown_sec: int = 600
    notify: list[str] = field(default_factory=list)
    runbook: str = ""
    enabled: bool = True

    def effective_value(self, config: "AppConfig") -> float:
        """返回 metric 规则的实际阈值；动态阈值按当前配置计算。"""
        condition = self.condition
        if "percent_of" in condition:
            base = config.get_path(str(condition["percent_of"]))
            if not isinstance(base, (int, float)):
                raise ConfigError(f"规则 {self.id} 的 percent_of 指向非数值配置：{condition['percent_of']}")
            return round(float(base) * float(condition["ratio"]), 1)
        value = condition.get("value")
        if isinstance(value, (int, float)):
            return float(value)
        raise ConfigError(f"规则 {self.id} 缺少有效的 metric 阈值")


@dataclass
class AppConfig:
    raw: dict[str, Any]
    config_dir: Path
    services: list[ServiceConfig]
    rules: list[AlertRule]
    loaded_at: int
    files: list[str] = field(default_factory=list)

    def get_path(self, dotted: str, default: Any = None) -> Any:
        cur: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(cur, dict) or part not in cur:
                return default
            cur = cur[part]
        return cur

    @property
    def server(self) -> dict[str, Any]:
        return self.raw.get("server") or {}

    @property
    def storage(self) -> dict[str, Any]:
        return self.raw.get("storage") or {}

    @property
    def collector(self) -> dict[str, Any]:
        return self.raw.get("collector") or {}

    @property
    def health_cfg(self) -> dict[str, Any]:
        return self.raw.get("health") or {}

    @property
    def metrics_cfg(self) -> dict[str, Any]:
        return self.raw.get("metrics") or {}

    @property
    def alerts_cfg(self) -> dict[str, Any]:
        return self.raw.get("alerts") or {}

    @property
    def auth_cfg(self) -> dict[str, Any]:
        return self.raw.get("auth") or {}

    @property
    def ui_cfg(self) -> dict[str, Any]:
        return self.raw.get("ui") or {}

    @property
    def notifications(self) -> list[dict[str, Any]]:
        return list(self.raw.get("notifications") or [])

    @property
    def base_path(self) -> str:
        value = str(self.server.get("base_path") or "").rstrip("/")
        return "" if value == "/" else value

    @property
    def data_dir(self) -> Path:
        return Path(os.environ.get("LOG_DATA_DIR") or self.storage.get("data_dir") or "/var/lib/observable-log")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "log.db"

    @property
    def log_roots(self) -> list[str]:
        return [str(p) for p in (self.raw.get("log_roots") or [])]


def _validate_log_paths(service: ServiceConfig, roots: list[str]) -> None:
    if not roots:
        return
    norm_roots = [os.path.normcase(os.path.normpath(str(Path(r).resolve()))) for r in roots]
    for raw_path in service.log_paths:
        if ".." in Path(raw_path).parts:
            raise ConfigError(f"服务 {service.id} 的日志路径不允许包含 ..：{raw_path}")
        resolved = os.path.normcase(os.path.normpath(str(Path(raw_path).resolve())))
        ok = False
        for root in norm_roots:
            try:
                if os.path.commonpath([root, resolved]) == root:
                    ok = True
                    break
            except ValueError:
                continue
        if not ok:
            raise ConfigError(f"服务 {service.id} 的日志路径不在白名单根目录内：{raw_path}")


def _validate_rule(rule: AlertRule, raw: dict[str, Any]) -> None:
    _require(bool(re.fullmatch(r"[a-z0-9][a-z0-9_-]*", rule.id)), f"规则 id 非法：{rule.id!r}")
    _require(rule.severity in {"critical", "high", "medium", "low"}, f"规则 {rule.id} 的 severity 非法")
    _require(rule.type in {"health", "metric", "log_count", "no_log", "deploy", "cert"}, f"规则 {rule.id} 的 type 非法")
    _require(rule.for_sec >= 0 and rule.cooldown_sec >= 0, f"规则 {rule.id} 的 for_sec/cooldown_sec 不能为负")
    c = rule.condition
    _require(isinstance(c, dict), f"规则 {rule.id} 的 condition 必须是对象")
    if rule.type == "metric":
        _require(bool(c.get("metric")), f"规则 {rule.id} 缺少 condition.metric")
        _require(c.get("operator") in {"<", "<=", ">", ">=", "=="}, f"规则 {rule.id} 的 operator 非法")
        _require(c.get("aggregation", "avg") in {"avg", "max", "min", "sum"}, f"规则 {rule.id} 的 aggregation 非法")
        _require(int(c.get("window_sec", 0)) > 0, f"规则 {rule.id} 的 window_sec 必须大于 0")
        has_value = "value" in c
        has_pct = "percent_of" in c or "ratio" in c
        _require(has_value or has_pct, f"规则 {rule.id} 必须配置 value 或 percent_of+ratio")
        _require(not (has_value and has_pct), f"规则 {rule.id} 的 value 与 percent_of/ratio 互斥")
        if has_pct:
            _require("percent_of" in c and "ratio" in c, f"规则 {rule.id} 的 percent_of 与 ratio 必须同时配置")
            _require(c["percent_of"] == "storage.max_db_mb", f"规则 {rule.id} 的 percent_of 只支持 storage.max_db_mb")
            ratio = c.get("ratio")
            _require(isinstance(ratio, (int, float)) and 0 < float(ratio) < 1, f"规则 {rule.id} 的 ratio 必须在 (0,1) 内")
            base = ((raw.get("storage") or {}).get("max_db_mb"))
            _require(isinstance(base, (int, float)) and base > 0, f"storage.max_db_mb 未配置或非法，无法计算规则 {rule.id} 阈值")
        else:
            _require(isinstance(c.get("value"), (int, float)), f"规则 {rule.id} 的 value 必须是数值")
    elif rule.type == "health":
        allowed = {"consecutive_failures", "systemd_inactive", "port_closed"}
        _require(bool(set(c) & allowed), f"规则 {rule.id} 缺少有效的 health 条件")
        _require(not (set(c) - allowed), f"规则 {rule.id} 含未知 health 条件：{sorted(set(c) - allowed)}")
        if "consecutive_failures" in c:
            _require(int(c["consecutive_failures"]) >= 1, f"规则 {rule.id} 的 consecutive_failures 必须大于 0")
    elif rule.type == "log_count":
        _require(bool(c.get("level")) and int(c.get("count", 0)) > 0 and int(c.get("window_sec", 0)) > 0, f"规则 {rule.id} 的 log_count 条件不完整")
    elif rule.type == "no_log":
        _require(int(c.get("window_sec", 0)) > 0, f"规则 {rule.id} 的 no_log 缺少 window_sec")
    elif rule.type == "deploy":
        _require(isinstance(c.get("statuses"), list) and c["statuses"], f"规则 {rule.id} 的 deploy 缺少 statuses")
    elif rule.type == "cert":
        _require(bool(c.get("host")) and int(c.get("port", 0)) > 0 and int(c.get("threshold_days", 0)) > 0, f"规则 {rule.id} 的 cert 条件不完整")


class ConfigStore:
    """加载并热重载配置；重载失败时保留旧配置。"""

    def __init__(self, config_dir: Path | str):
        self.config_dir = Path(config_dir)
        self._lock = None
        import threading

        self._lock = threading.RLock()
        self._config: AppConfig | None = None
        self.last_error: str | None = None
        self.last_attempt_at: int | None = None
        self.last_success_at: int | None = None

    @property
    def config(self) -> AppConfig:
        with self._lock:
            if self._config is None:
                self.reload()
            assert self._config is not None
            return self._config

    def reload(self) -> AppConfig:
        with self._lock:
            self.last_attempt_at = now_ms()
            try:
                log_path = self.config_dir / "log.yaml"
                services_path = self.config_dir / "services.yaml"
                rules_path = self.config_dir / "alert-rules.yaml"
                log = load_yaml_file(log_path)
                services_raw = load_yaml_file(services_path)
                rules_raw = load_yaml_file(rules_path)
                _require(isinstance(log, dict), "log.yaml 必须是对象")
                storage = log.get("storage") or {}
                _require(isinstance(storage, dict), "storage 必须是对象")
                if "max_db_mb" in storage:
                    _require(float(storage["max_db_mb"]) > 0, "storage.max_db_mb 必须大于 0")
                if "retention_days" in storage:
                    _require(isinstance(storage["retention_days"], dict), "storage.retention_days 必须是对象")
                services: list[ServiceConfig] = []
                seen: set[str] = set()
                raw_services = services_raw.get("services") or []
                _require(isinstance(raw_services, list), "services.yaml 的 services 必须是列表")
                roots = [str(p) for p in (services_raw.get("log_roots") or [])]
                for item in raw_services:
                    svc = ServiceConfig.from_dict(item)
                    _require(svc.id not in seen, f"服务 id 重复：{svc.id}")
                    _validate_log_paths(svc, roots)
                    seen.add(svc.id)
                    services.append(svc)
                rules: list[AlertRule] = []
                seen_rules: set[str] = set()
                raw_rules = rules_raw.get("rules") or []
                _require(isinstance(raw_rules, list), "alert-rules.yaml 的 rules 必须是列表")
                for item in raw_rules:
                    _require(isinstance(item, dict), "规则必须是对象")
                    cond = item.get("condition") or {}
                    rule = AlertRule(
                        id=str(item.get("id", "")).strip(),
                        name=str(item.get("name") or item.get("id") or ""),
                        description=str(item.get("description") or ""),
                        severity=str(item.get("severity") or "medium"),
                        type=str(item.get("type") or ""),
                        service=str(item.get("service") or "*"),
                        condition=cond,
                        for_sec=int(item.get("for_sec") or 0),
                        cooldown_sec=int(item.get("cooldown_sec") or 600),
                        notify=[str(n) for n in (item.get("notify") or [])],
                        runbook=str(item.get("runbook") or ""),
                        enabled=bool(item.get("enabled", True)),
                    )
                    _require(rule.id not in seen_rules, f"规则 id 重复：{rule.id}")
                    _validate_rule(rule, log)
                    # 触发一次动态阈值计算，确保重载时就能发现引用错误
                    if rule.type == "metric":
                        rule.effective_value(AppConfig(log, self.config_dir, [], [], now_ms(), []))
                    seen_rules.add(rule.id)
                    rules.append(rule)
                cfg = AppConfig(
                    raw=log,
                    config_dir=self.config_dir,
                    services=services,
                    rules=rules,
                    loaded_at=now_ms(),
                    files=[str(log_path), str(services_path), str(rules_path)],
                )
                self._config = cfg
                self.last_error = None
                self.last_success_at = cfg.loaded_at
                return cfg
            except Exception as exc:
                self.last_error = str(exc)
                raise

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "loaded": self._config is not None,
                "config_dir": str(self.config_dir),
                "files": self._config.files if self._config else [],
                "loaded_at": self._config.loaded_at if self._config else None,
                "last_attempt_at": self.last_attempt_at,
                "last_success_at": self.last_success_at,
                "last_error": self.last_error,
            }
