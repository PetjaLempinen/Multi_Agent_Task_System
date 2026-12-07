"""Event types. Every state change, message and tool call is an Event in an append-only log."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class EventKind(StrEnum):
    # jobs and tasks
    JOB_CREATED = "job.created"
    JOB_UPDATED = "job.updated"
    TASK_CREATED = "task.created"
    TASK_STATUS = "task.status"
    TASK_UPDATED = "task.updated"
    # agents
    AGENT_STATE = "agent.state"  # idle / thinking / tool / waiting / error
    AGENT_TEXT = "agent.text"
    AGENT_TOOL_CALL = "agent.tool_call"
    AGENT_TOOL_RESULT = "agent.tool_result"
    AGENT_USAGE = "agent.usage"
    # conversation with the Planner
    CHAT_USER = "chat.user"
    CHAT_PLANNER = "chat.planner"
    # control
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    PERMISSION_DENIED = "permission.denied"
    BUDGET = "budget.update"
    QUOTA_LIMITED = "quota.limited"
    DAEMON = "daemon.status"
    NOTICE = "notice"
    # game layer (XP, levels, achievements)
    GAME = "game.reward"


class Event(BaseModel):
    id: int | None = None  # assigned by the store on append
    ts: datetime = Field(default_factory=lambda: datetime.now(UTC))
    kind: EventKind
    job_id: str | None = None
    task_id: str | None = None
    agent: str | None = None
    data: dict[str, Any] = Field(default_factory=dict)

    def summary(self) -> str:
        """One-line human description, used by the activity log and `crew logs`."""
        d = self.data
        match self.kind:
            case EventKind.TASK_STATUS:
                reason = d.get("reason") or ""
                return f"{self.task_id}: {d.get('old')} -> {d.get('new')} {reason}".strip()
            case EventKind.AGENT_TOOL_CALL:
                return f"{d.get('label') or d.get('tool')}"
            case EventKind.AGENT_TEXT | EventKind.CHAT_PLANNER | EventKind.CHAT_USER:
                text = str(d.get("text", "")).strip().replace("\n", " ")
                return text[:200]
            case EventKind.AGENT_STATE:
                return f"{d.get('state')} {d.get('detail') or ''}".strip()
            case EventKind.APPROVAL_REQUESTED:
                return f"approval needed: {d.get('label')} ({d.get('reason')})"
            case EventKind.APPROVAL_RESOLVED:
                return f"approval {d.get('decision')}: {d.get('label')}"
            case EventKind.PERMISSION_DENIED:
                return f"denied: {d.get('label')} ({d.get('reason')})"
            case EventKind.JOB_UPDATED if "status" in d:
                return f"job {self.job_id} -> {d['status']} {d.get('reason') or ''}".strip()
            case EventKind.JOB_CREATED:
                return f"job {self.job_id} created: {d.get('name')} ({d.get('path')})"
            case EventKind.GAME:
                parts = [f"+{r['xp']} XP {r['who']}: {r['why']}" for r in d.get("rewards", [])]
                parts += [f"LEVEL UP {u['who']} -> Lv {u['level']}" for u in d.get("level_ups", [])]
                parts += [f"ACHIEVEMENT {a['name']}" for a in d.get("achievements", [])]
                if d.get("mission"):
                    parts.insert(0, "MISSION COMPLETE")
                return " · ".join(parts) or "reward"
            case EventKind.TASK_CREATED if isinstance(d.get("task"), dict):
                t = d["task"]
                return f"{self.task_id}: new task '{t.get('title')}' for {t.get('assignee')}"
            case EventKind.AGENT_TOOL_RESULT:
                mark = "error" if d.get("is_error") else "ok"
                return f"{mark}: {d.get('label') or ''} {str(d.get('preview') or '')[:80]}".strip()
            case _:
                msg = d.get("message") or d.get("text")
                return str(msg) if msg else self.kind.value
