"""Audit log: every event is also appended to a daily JSONL file in ~/.crew/logs/."""

from __future__ import annotations

import threading
from pathlib import Path

from crew.events.models import Event


class AuditLog:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def path_for(self, event: Event) -> Path:
        return self.directory / f"{event.ts:%Y-%m-%d}.jsonl"

    def write(self, event: Event) -> None:
        line = event.model_dump_json() + "\n"
        with self._lock, self.path_for(event).open("a", encoding="utf-8") as fh:
            fh.write(line)
