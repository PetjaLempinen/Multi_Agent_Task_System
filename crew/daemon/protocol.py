"""Wire protocol between the daemon and its clients (TUI, CLI). JSON over a local WebSocket.

client -> server  {"type": "hello", "token": str, "since": int | null}
server -> client  {"type": "snapshot", "data": {...}}            once, after hello
server -> client  {"type": "event", "event": {...}}               replay, then live
client -> server  {"type": "cmd", "id": int, "cmd": str, "args": {...}}
server -> client  {"type": "reply", "id": int, "ok": bool, "data": ..., "error": str | null}
server -> client  {"type": "bye", "reason": str}
"""

from __future__ import annotations

from typing import Literal

COMMANDS = Literal[
    "chat",  # {text, job_id?, path?}
    "status",  # {} -> snapshot
    "pause",  # {}
    "resume",  # {}
    "cancel",  # {task_id}
    "retry",  # {task_id}
    "approve",  # {id, approve: bool}
    "diff",  # {task_id}
    "events",  # {since?, limit?, job_id?}
    "stop",  # {} -> daemon shuts down
]

REPLAY_LIMIT = 800
