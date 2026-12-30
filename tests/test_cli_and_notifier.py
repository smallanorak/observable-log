from __future__ import annotations

from observable_log import cli
from observable_log.alerts import Notifier


def test_cli_check_config_and_notify_none(env, capsys):
    assert cli.main(["check-config", "--config-dir", str(env.cfg)]) == 0
    assert "services=2" in capsys.readouterr().out
    assert cli.main(["notify", "--config-dir", str(env.cfg), "--channel", "default", "--subject", "s", "--text", "t"]) == 0


def test_webhook_notifier_success_and_failure(store, monkeypatch):
    calls = []

    class FakeResp:
        def raise_for_status(self):
            return None

    class FakeClient:
        def __init__(self, timeout=None):
            self.timeout = timeout

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json=None):
            calls.append((url, json))
            return FakeResp()

    import observable_log.alerts as alerts_mod

    monkeypatch.setattr(alerts_mod.httpx, "Client", FakeClient)
    raw = store.config.raw
    raw["notifications"] = [{"name": "hook", "type": "webhook", "url": "http://example.invalid/hook", "timeout_sec": 2}]
    n = Notifier(store, platform_url="http://log/logs")
    assert n.send(["hook"], "主题", "内容", {"id": 1}) is True
    assert calls and calls[0][0] == "http://example.invalid/hook"
    assert calls[0][1]["subject"] == "主题" and calls[0][1]["event"] == {"id": 1}
    assert n.failures_last_5m() == 0

    def boom(self, *args, **kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(FakeClient, "post", boom)
    assert n.send(["hook"], "主题2", "内容2") is False
    assert n.failures_last_5m() == 1
    assert n.send(["unknown"], "x", "y") is False