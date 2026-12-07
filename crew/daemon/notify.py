"""Windows toast notifications (no-op elsewhere or when disabled)."""

from __future__ import annotations

import logging
import sys
import threading
from typing import Protocol

log = logging.getLogger(__name__)


class Notifier(Protocol):
    def notify(self, title: str, body: str) -> None: ...


class NullNotifier:
    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    def notify(self, title: str, body: str) -> None:
        self.sent.append((title, body))


class ToastNotifier:
    """Shows a Windows 11 toast. Runs in a thread so it never blocks the event loop."""

    def __init__(self, app_name: str = "crew") -> None:
        self.app_name = app_name
        self._ok = sys.platform == "win32"

    def notify(self, title: str, body: str) -> None:
        if not self._ok:
            return
        threading.Thread(target=self._show, args=(title, body), daemon=True).start()

    def _show(self, title: str, body: str) -> None:
        try:
            from windows_toasts import Toast, WindowsToaster

            toast = Toast()
            toast.text_fields = [title, body[:240]]
            WindowsToaster(self.app_name).show_toast(toast)
        except Exception:  # toast failures must never affect the daemon
            log.warning("toast notification failed", exc_info=True)


def make_notifier(enabled: bool) -> Notifier:
    return ToastNotifier() if enabled else NullNotifier()
