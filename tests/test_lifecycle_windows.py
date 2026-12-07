"""The daemon must own a hidden console, or every program it starts pops up a window.

(With DETACHED_PROCESS it has no console, so Windows gives each console child, such as
claude.exe, git or bash, a new visible window.)
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from crew.daemon.lifecycle import DAEMON_FLAGS

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows console behaviour")

PROBE = (
    "import ctypes;"
    "k=ctypes.windll.kernel32;"
    "u=ctypes.windll.user32;"
    "buf=(ctypes.c_uint*8)();"
    "print(k.GetConsoleProcessList(buf,8), bool(u.IsWindowVisible(k.GetConsoleWindow())))"
)


def test_daemon_has_hidden_console() -> None:
    out = subprocess.run(
        [sys.executable, "-c", PROBE], creationflags=DAEMON_FLAGS, capture_output=True,
        text=True, check=True, timeout=30,
    ).stdout.split()
    attached, visible = int(out[0]), out[1] == "True"
    assert attached >= 1  # children inherit this console instead of opening their own
    assert not visible
