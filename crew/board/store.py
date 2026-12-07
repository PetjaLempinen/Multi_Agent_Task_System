"""SQLite persistence: jobs, tasks, an append-only event log, and a small key-value table."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from crew.board.models import Job, Task, TaskStatus
from crew.events.models import Event

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    status TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tasks_job ON tasks(job_id);
CREATE INDEX IF NOT EXISTS tasks_status ON tasks(status);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT NOT NULL,
    job_id TEXT,
    task_id TEXT,
    agent TEXT,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS events_job ON events(job_id);
CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class Store:
    """Thread-safe wrapper over one SQLite connection. The daemon is the only writer."""

    def __init__(self, path: Path | str) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    # --- jobs ---------------------------------------------------------------

    def save_job(self, job: Job) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO jobs(id, status, data, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, data=excluded.data, "
                "updated_at=excluded.updated_at",
                (job.id, job.status.value, job.model_dump_json(), job.updated_at.isoformat()),
            )

    def get_job(self, job_id: str) -> Job | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
        return Job.model_validate_json(row["data"]) if row else None

    def list_jobs(self) -> list[Job]:
        with self._lock:
            rows = self._conn.execute("SELECT data FROM jobs ORDER BY rowid").fetchall()
        return [Job.model_validate_json(r["data"]) for r in rows]

    # --- tasks --------------------------------------------------------------

    def save_task(self, task: Task) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO tasks(id, job_id, status, data, updated_at) VALUES(?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, data=excluded.data, "
                "updated_at=excluded.updated_at",
                (
                    task.id,
                    task.job_id,
                    task.status.value,
                    task.model_dump_json(),
                    task.updated_at.isoformat(),
                ),
            )

    def get_task(self, task_id: str) -> Task | None:
        with self._lock:
            row = self._conn.execute("SELECT data FROM tasks WHERE id=?", (task_id,)).fetchone()
        return Task.model_validate_json(row["data"]) if row else None

    def list_tasks(self, job_id: str | None = None, status: TaskStatus | None = None) -> list[Task]:
        sql = "SELECT data FROM tasks"
        clauses: list[str] = []
        args: list[Any] = []
        if job_id is not None:
            clauses.append("job_id=?")
            args.append(job_id)
        if status is not None:
            clauses.append("status=?")
            args.append(status.value)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY rowid"
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [Task.model_validate_json(r["data"]) for r in rows]

    # --- events -------------------------------------------------------------

    def append_event(self, event: Event) -> Event:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO events(ts, kind, job_id, task_id, agent, data) VALUES(?,?,?,?,?,?)",
                (
                    event.ts.isoformat(),
                    event.kind.value,
                    event.job_id,
                    event.task_id,
                    event.agent,
                    json.dumps(event.data, default=str),
                ),
            )
        return event.model_copy(update={"id": cur.lastrowid})

    def events_since(
        self, after_id: int = 0, limit: int = 5000, job_id: str | None = None
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE id > ?"
        args: list[Any] = [after_id]
        if job_id is not None:
            sql += " AND job_id = ?"
            args.append(job_id)
        sql += " ORDER BY id LIMIT ?"
        args.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [
            Event(
                id=r["id"],
                ts=r["ts"],
                kind=r["kind"],
                job_id=r["job_id"],
                task_id=r["task_id"],
                agent=r["agent"],
                data=json.loads(r["data"]),
            )
            for r in rows
        ]

    def last_event_id(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT MAX(id) AS m FROM events").fetchone()
        return int(row["m"] or 0)

    def recent_events(self, limit: int = 500) -> list[Event]:
        """The newest `limit` events, oldest first (used for UI replay)."""
        start = max(0, self.last_event_id() - limit)
        return self.events_since(start, limit=limit)

    # --- key/value ----------------------------------------------------------

    def kv_get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def kv_set(self, key: str, value: Any) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO kv(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value, default=str)),
            )
