from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _config_dir(arg: str | None) -> Path:
    return Path(arg or os.environ.get("LOG_CONFIG_DIR", "/etc/observable-log"))


def cmd_notify(args: argparse.Namespace) -> int:
    from .alerts import Notifier
    from .config import ConfigStore

    store = ConfigStore(_config_dir(args.config_dir))
    store.reload()
    notifier = Notifier(store, platform_url=str(store.config.server.get("public_url") or "") + store.config.base_path)
    try:
        ok = notifier.send_cli(args.channel, args.subject, args.text)
    except Exception as exc:  # noqa: BLE001
        print(f"notify failed: {exc}", file=sys.stderr)
        return 1
    return 0 if ok else 1


def cmd_check_config(args: argparse.Namespace) -> int:
    from .config import ConfigError, ConfigStore

    try:
        store = ConfigStore(_config_dir(args.config_dir))
        cfg = store.reload()
    except ConfigError as exc:
        print(f"配置无效：{exc}", file=sys.stderr)
        return 1
    print(f"配置有效：services={len(cfg.services)} rules={len(cfg.rules)} notifications={len(cfg.notifications)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="observable-log", description="可观测日志平台 命令行工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_notify = sub.add_parser("notify", help="通过指定通知渠道发送一条消息")
    p_notify.add_argument("--config-dir", default=None)
    p_notify.add_argument("--channel", default="default")
    p_notify.add_argument("--subject", required=True)
    p_notify.add_argument("--text", required=True)
    p_notify.set_defaults(func=cmd_notify)

    p_check = sub.add_parser("check-config", help="校验配置目录")
    p_check.add_argument("--config-dir", default=None)
    p_check.set_defaults(func=cmd_check_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())