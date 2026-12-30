from __future__ import annotations

import logging
import os
import socket

logger = logging.getLogger("observable_log.systemd")


class SystemdNotifier:
    """通过标准库向 systemd 发送 READY/WATCHDOG；非 systemd 环境自动禁用。

    NOTIFY_SOCKET 在初始化后从进程环境移除，避免 systemctl 等子进程继承后
    产生不属于主进程的无效通知（NotifyAccess=main 会拒绝）。
    """

    def __init__(self) -> None:
        self.notify_socket = os.environ.pop("NOTIFY_SOCKET", None)

    @property
    def enabled(self) -> bool:
        return bool(self.notify_socket)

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

    def watchdog(self) -> None:
        if self.enabled:
            self._send("WATCHDOG=1")

    def stopping(self) -> None:
        if self.enabled:
            self._send("STOPPING=1")

    def stop(self) -> None:
        """保留兼容接口；心跳由主事件循环发送，不再维护后台线程。"""
        return None
