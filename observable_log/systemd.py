from __future__ import annotations

import logging
import os
import socket
import threading
import time

logger = logging.getLogger("observable_log.systemd")


class SystemdNotifier:
    """通过标准库向 systemd 发送 READY/WATCHDOG；非 systemd 环境自动禁用。"""

    def __init__(self, heartbeat_interval: float = 20.0, heartbeat_timeout: float = 45.0):
        self.notify_socket = os.environ.get("NOTIFY_SOCKET")
        self.heartbeat_interval = heartbeat_interval
        self.heartbeat_timeout = heartbeat_timeout
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_loop_tick = time.monotonic()

    @property
    def enabled(self) -> bool:
        return bool(self.notify_socket)

    def touch_loop(self) -> None:
        self._last_loop_tick = time.monotonic()

    def _send(self, message: str) -> None:
        if not self.notify_socket:
            return
        sock_path = self.notify_socket
        if sock_path.startswith("@"):
            addr = "\0" + sock_path[1:]
        else:
            addr = sock_path
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
                sock.connect(addr)
                sock.sendall(message.encode("utf-8"))
        except OSError as exc:
            logger.debug("systemd notify 发送失败: %s", exc)

    def ready(self) -> None:
        if self.enabled:
            self._send("READY=1")

    def stopping(self) -> None:
        if self.enabled:
            self._send("STOPPING=1")

    def start(self, get_loop_tick=None) -> None:
        if not self.enabled:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, args=(get_loop_tick,), name="systemd-watchdog", daemon=True)
        self._thread.start()

    def _run(self, get_loop_tick=None) -> None:
        while not self._stop.wait(self.heartbeat_interval):
            now = time.monotonic()
            last = get_loop_tick() if get_loop_tick else self._last_loop_tick
            if now - last <= self.heartbeat_timeout:
                self._send("WATCHDOG=1")

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(2.0)
