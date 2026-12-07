"""Client-side view state, rebuilt from a daemon snapshot and kept current by events."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any

from crew.events.models import Event, EventKind

STATUS_ORDER = ["in_progress", "review", "ready", "backlog", "blocked", "failed", "done",
                "cancelled"]
CHAT_KINDS = (EventKind.CHAT_USER, EventKind.CHAT_PLANNER)


@dataclass
class ViewState:
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    agents: dict[str, dict[str, Any]] = field(default_factory=dict)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    budget: dict[str, float] = field(default_factory=dict)
    paused: bool = False
    quota_until: float | None = None
    game: dict[str, Any] = field(default_factory=dict)
    rate_info: dict[str, Any] | None = None
    snapshot_event_id: int = 0
    events: deque[Event] = field(default_factory=lambda: deque(maxlen=3000))
    task_log: dict[str, deque[Event]] = field(default_factory=dict)
    chat: dict[str, list[Event]] = field(default_factory=dict)
    current_job: str | None = None
    dirty: set[str] = field(default_factory=set)

    # ------------------------------------------------------------------ snapshot

    def load_snapshot(self, snap: dict[str, Any]) -> None:
        self.jobs = {j["id"]: j for j in snap.get("jobs", [])}
        self.tasks = {t["id"]: t for t in snap.get("tasks", [])}
        self.agents = {a["role"]: a for a in snap.get("agents", [])}
        self.approvals = {a["id"]: a for a in snap.get("approvals", [])}
        self.budget = dict(snap.get("budget", {}))
        self.paused = bool(snap.get("paused"))
        self.quota_until = snap.get("quota_until")
        self.rate_info = snap.get("rate_info")
        self.game = dict(snap.get("game") or {})
        self.snapshot_event_id = int(snap.get("last_event_id", 0))
        if self.current_job not in self.jobs:
            self.current_job = self._latest_job()
        self.dirty |= {"jobs", "tasks", "agents", "approvals", "status", "chat"}

    def _latest_job(self) -> str | None:
        if not self.jobs:
            return None
        return str(max(self.jobs.values(), key=lambda j: str(j.get("created_at", "")))["id"])

    # ------------------------------------------------------------------ events

    def apply(self, ev: Event) -> None:
        """Record an event; mutate state only if it is newer than the snapshot."""
        self.events.append(ev)
        self.dirty.add("log")
        if ev.task_id:
            self.task_log.setdefault(ev.task_id, deque(maxlen=300)).append(ev)
        if ev.kind in CHAT_KINDS and ev.job_id:
            msgs = self.chat.setdefault(ev.job_id, [])
            if not any(m.id == ev.id for m in msgs[-50:]):
                msgs.append(ev)
            self.dirty.add("chat")
        if (ev.id or 0) <= self.snapshot_event_id:
            return
        d = ev.data
        match ev.kind:
            case EventKind.GAME:
                if isinstance(d.get("profile"), dict):
                    self.game = d["profile"]
                self.dirty |= {"game", "agents"}
            case EventKind.JOB_CREATED:
                assert ev.job_id
                self.jobs[ev.job_id] = {
                    "id": ev.job_id, "name": d.get("name"), "path": d.get("path"),
                    "request": d.get("request"), "status": "planning",
                    "created_at": ev.ts.isoformat(),
                }
                self.current_job = ev.job_id
                self.dirty |= {"jobs", "chat", "tasks"}
            case EventKind.JOB_UPDATED if ev.job_id in self.jobs and d.get("archived"):
                self.jobs.pop(ev.job_id, None)
                for tid in [t for t, v in self.tasks.items() if v.get("job_id") == ev.job_id]:
                    self.tasks.pop(tid, None)
                if self.current_job == ev.job_id:
                    self.current_job = self._latest_job()
                self.dirty |= {"jobs", "tasks", "chat", "status"}
            case EventKind.JOB_UPDATED if ev.job_id in self.jobs:
                job = self.jobs[ev.job_id]
                for k, v in d.items():
                    if k != "reason":
                        job[k] = v
                self.dirty |= {"jobs", "status"}
            case EventKind.TASK_CREATED if ev.task_id:
                self.tasks[ev.task_id] = dict(d.get("task") or {"id": ev.task_id, **d})
                self.dirty.add("tasks")
            case EventKind.TASK_STATUS if ev.task_id in self.tasks:
                t = self.tasks[ev.task_id]
                t["status"] = d.get("new", t.get("status"))
                t["attempts"] = d.get("attempts", t.get("attempts"))
                t["error"] = d.get("error")
                self.dirty.add("tasks")
            case EventKind.TASK_UPDATED if ev.task_id in self.tasks:
                t = self.tasks[ev.task_id]
                for k, v in d.items():
                    if k != "replanned":
                        t[k] = v
                self.dirty.add("tasks")
            case EventKind.AGENT_STATE | EventKind.AGENT_USAGE if ev.agent in self.agents:
                card = self.agents[ev.agent]
                if ev.kind == EventKind.AGENT_STATE:
                    card["state"] = d.get("state", card.get("state"))
                    card["detail"] = d.get("detail", card.get("detail"))
                    card["task_id"] = ev.task_id
                    card["active_runs"] = d.get("active_runs", card.get("active_runs"))
                else:
                    for k in ("input_tokens", "output_tokens", "cost_usd"):
                        if k in d:
                            card[k] = d[k]
                self.dirty |= {"agents", "status"}
            case EventKind.AGENT_TOOL_CALL if ev.agent in self.agents:
                self.agents[ev.agent]["detail"] = d.get("label", "")
                self.dirty.add("agents")
            case EventKind.APPROVAL_REQUESTED:
                aid = str(d.get("id"))
                self.approvals[aid] = {
                    "id": aid, "kind": d.get("approval_kind"), "label": d.get("label"),
                    "reason": d.get("reason"), "agent": ev.agent, "job_id": ev.job_id,
                    "task_id": ev.task_id, "detail": d.get("detail", ""),
                }
                self.dirty |= {"approvals", "status"}
            case EventKind.APPROVAL_RESOLVED:
                self.approvals.pop(str(d.get("id")), None)
                self.dirty |= {"approvals", "status"}
            case EventKind.BUDGET:
                self.budget.update({k: v for k, v in d.items() if isinstance(v, int | float)})
                self.dirty.add("status")
            case EventKind.DAEMON if "paused" in d:
                self.paused = bool(d["paused"])
                self.dirty.add("status")
            case EventKind.QUOTA_LIMITED:
                self.quota_until = d.get("resets_at")
                self.dirty.add("status")
            case EventKind.NOTICE if "limit window reset" in str(d.get("message", "")):
                self.quota_until = None
                self.dirty.add("status")
            case _:
                pass

    # ------------------------------------------------------------------ views

    def job_tasks(self, job_id: str | None) -> list[dict[str, Any]]:
        rows = [t for t in self.tasks.values() if job_id is None or t.get("job_id") == job_id]
        order = {s: i for i, s in enumerate(STATUS_ORDER)}
        rows.sort(key=lambda t: (order.get(str(t.get("status")), 99),
                                 int(t.get("priority", 2)), str(t.get("id"))))
        return rows

    def counts(self, job_id: str | None) -> dict[str, int]:
        out = {s: 0 for s in STATUS_ORDER}
        for t in self.tasks.values():
            if job_id is None or t.get("job_id") == job_id:
                out[str(t.get("status"))] = out.get(str(t.get("status")), 0) + 1
        return out

    def total_cost(self) -> float:
        return float(sum(float(a.get("cost_usd", 0)) for a in self.agents.values()))
