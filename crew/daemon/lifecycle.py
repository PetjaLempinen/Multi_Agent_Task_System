"""Daemon process lifecycle: start detached, discover, health-check, and run."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from crew import __version__
from crew.config.loader import crew_home, load_config

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class DaemonInfo:
    pid: int
    host: str
    port: int
    token: str
    started_at: float

    @property
    def url(self) -> str:
        return f"ws://{self.host}:{self.port}"


def info_path() -> Path:
    return crew_home() / "daemon.json"


def read_info() -> DaemonInfo | None:
    try:
        d = json.loads(info_path().read_text(encoding="utf-8"))
        return DaemonInfo(
            int(d["pid"]), d["host"], int(d["port"]), d["token"], float(d["started_at"])
        )
    except (OSError, ValueError, KeyError):
        return None


def _port_open(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def running_daemon() -> DaemonInfo | None:
    info = read_info()
    if info and pid_alive(info.pid) and _port_open(info.host, info.port):
        return info
    return None


_BREAKAWAY = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0) if sys.platform == "win32" else 0
DAEMON_FLAGS = (
    subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    if sys.platform == "win32"
    else 0
)


def spawn_daemon(timeout: float = 20.0) -> DaemonInfo:
    """Start `crew daemon` as a detached background process and wait until it listens."""
    existing = running_daemon()
    if existing:
        return existing
    out = (crew_home() / "logs" / "daemon.out").open("ab")
    kwargs: dict[str, Any] = {"stdout": out, "stderr": out, "stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        # A *hidden* console (CREATE_NO_WINDOW), not DETACHED_PROCESS: with no console at
        # all, every console program the daemon starts (claude.exe, git, bash) would pop up
        # its own window. With a hidden one they all share it and nothing appears.
        kwargs["creationflags"] = DAEMON_FLAGS
    else:
        kwargs["start_new_session"] = True
    started = time.time()
    cmd = [sys.executable, "-m", "crew", "daemon"]
    try:
        # Break away from the terminal's job object so closing the terminal (or VS Code)
        # does not take the daemon down with it.
        subprocess.Popen(cmd, close_fds=True, **{
            **kwargs, "creationflags": kwargs.get("creationflags", 0) | _BREAKAWAY})
    except OSError:  # the job forbids breakaway: start normally
        subprocess.Popen(cmd, close_fds=True, **kwargs)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        info = read_info()
        if info and info.started_at >= started - 1 and _port_open(info.host, info.port):
            return info
        time.sleep(0.2)
    raise RuntimeError(
        f"daemon did not start within {timeout:.0f}s; see {crew_home() / 'logs' / 'daemon.out'}"
    )


# --------------------------------------------------------------------------- auth preflight


def claude_binary() -> str | None:
    try:
        import claude_agent_sdk

        bundled = Path(claude_agent_sdk.__file__).parent / "_bundled"
        for name in ("claude.exe", "claude"):
            if (bundled / name).is_file():
                return str(bundled / name)
    except ImportError:
        pass
    return shutil.which("claude")


def auth_status() -> dict[str, Any]:
    """`claude auth status` as a dict ({} when it can't be determined)."""
    exe = claude_binary()
    if exe is None:
        return {"error": "Claude Code binary not found"}
    try:
        res = subprocess.run(
            [exe, "auth", "status"],
            capture_output=True,
            text=True,
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data: dict[str, Any] = json.loads(res.stdout or "{}")
        return data
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        return {"error": str(exc)}


def subscription_problem(status: dict[str, Any]) -> str | None:
    """Why agents must not run, or None if a claude.ai subscription login is active."""
    if status.get("error"):
        return f"could not check Claude login: {status['error']}"
    if not status.get("loggedIn"):
        return "Claude Code is not logged in. Run `claude` and use /login with your Pro account."
    if status.get("authMethod") != "claude.ai":
        return (
            f"Claude Code is using {status.get('authMethod')!r} auth, which bills an API account."
            " crew only runs on your claude.ai subscription: run `claude auth logout`, then"
            " /login with your Pro account."
        )
    return None


# --------------------------------------------------------------------------- daemon main


def _setup_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format='{"ts":"%(asctime)s","level":"%(levelname)s","logger":"%(name)s","msg":%(message)r}',
        handlers=[logging.FileHandler(crew_home() / "logs" / "daemon.log", encoding="utf-8")],
    )


async def serve_forever(backend_name: str | None = None) -> None:
    from crew.agents.claude_backend import ClaudeBackend, scrub_billing_env
    from crew.agents.mock_backend import MockBackend
    from crew.board.store import Store
    from crew.daemon.notify import make_notifier
    from crew.daemon.orchestrator import Orchestrator
    from crew.daemon.server import DaemonServer
    from crew.events.audit import AuditLog
    from crew.events.bus import EventBus
    from crew.events.models import EventKind

    home = crew_home()
    config = load_config()
    removed = scrub_billing_env()
    store = Store(home / "state.db")
    bus = EventBus(store, AuditLog(home / "logs"))
    backend_name = backend_name or os.environ.get("CREW_BACKEND", "claude")
    backend = MockBackend(step_delay=0.6) if backend_name == "mock" else ClaudeBackend()
    orch = Orchestrator(config, store, bus, backend, make_notifier(config.notifications.toast))

    if removed:
        bus.emit(EventKind.NOTICE, message=f"removed billing variables from agent env: {removed}")
    if backend_name != "mock":
        problem = subscription_problem(await asyncio.to_thread(auth_status))
        if problem:
            bus.emit(EventKind.DAEMON, message=f"agents paused: {problem}", auth_problem=problem)
            await orch.pause_all(problem)

    stop = asyncio.Event()

    async def request_stop() -> None:
        stop.set()

    token = secrets.token_urlsafe(24)
    server = DaemonServer(orch, token, config.daemon.host, config.daemon.port, request_stop)
    port = await server.start()
    info = {
        "pid": os.getpid(),
        "host": config.daemon.host,
        "port": port,
        "token": token,
        "started_at": time.time(),
        "version": __version__,
        "backend": backend.name,
    }
    tmp = info_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(info), encoding="utf-8")
    os.replace(tmp, info_path())
    bus.emit(
        EventKind.DAEMON,
        message=f"daemon listening on {config.daemon.host}:{port}",
        backend=backend.name,
        pid=os.getpid(),
    )

    loop_task = asyncio.create_task(orch.run_forever())
    try:
        await stop.wait()
    finally:
        await orch.shutdown()
        loop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await loop_task
        await server.close()
        current = read_info()
        if current and current.pid == os.getpid():
            with contextlib.suppress(OSError):
                info_path().unlink()
        store.close()


def run_daemon(backend_name: str | None = None) -> int:
    if running_daemon():
        print("crew daemon is already running", file=sys.stderr)
        return 1
    _setup_logging()
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve_forever(backend_name))
    return 0
