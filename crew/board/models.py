"""Domain models: jobs, specs, tasks, and the agents' structured output contracts."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from crew.config.models import AgentRole


def utcnow() -> datetime:
    return datetime.now(UTC)


class TaskStatus(StrEnum):
    BACKLOG = "backlog"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    REVIEW = "review"
    DONE = "done"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = frozenset({TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED})

# Allowed transitions of the task state machine.
TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.BACKLOG: frozenset({TaskStatus.READY, TaskStatus.BLOCKED, TaskStatus.CANCELLED}),
    TaskStatus.READY: frozenset(
        {TaskStatus.IN_PROGRESS, TaskStatus.BACKLOG, TaskStatus.BLOCKED, TaskStatus.CANCELLED}
    ),
    TaskStatus.IN_PROGRESS: frozenset(
        {
            TaskStatus.REVIEW,
            TaskStatus.DONE,
            TaskStatus.READY,
            TaskStatus.BLOCKED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.REVIEW: frozenset(
        {
            TaskStatus.DONE,
            TaskStatus.READY,
            TaskStatus.BLOCKED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
    ),
    TaskStatus.BLOCKED: frozenset(
        {TaskStatus.READY, TaskStatus.BACKLOG, TaskStatus.FAILED, TaskStatus.CANCELLED}
    ),
    TaskStatus.FAILED: frozenset({TaskStatus.READY, TaskStatus.BACKLOG, TaskStatus.CANCELLED}),
    TaskStatus.CANCELLED: frozenset({TaskStatus.READY, TaskStatus.BACKLOG}),
    TaskStatus.DONE: frozenset(),
}


class JobStatus(StrEnum):
    PLANNING = "planning"
    ACTIVE = "active"
    PAUSED = "paused"
    AWAITING_MERGE = "awaiting_merge"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class _Contract(BaseModel):
    """Base for models agents produce: unknown fields are rejected."""

    model_config = ConfigDict(extra="forbid")


# --- Planner output contract -------------------------------------------------


class Spec(_Contract):
    goal: str = Field(min_length=1)
    scope: list[str] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(min_length=1)
    constraints: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


class TaskDraft(_Contract):
    key: str = Field(
        pattern=r"^[a-z0-9][a-z0-9\-]{0,39}$", description="short slug, unique in plan"
    )
    title: str = Field(min_length=3, max_length=120)
    description: str = Field(min_length=1)
    assignee: Literal["operator", "engineer"]
    priority: int = Field(default=2, ge=0, le=3, description="0 = highest")
    depends_on: list[str] = Field(default_factory=list)
    definition_of_done: list[str] = Field(min_length=1)


class TaskGraph(_Contract):
    spec: Spec
    tasks: list[TaskDraft] = Field(min_length=1, max_length=40)

    @model_validator(mode="after")
    def _check_graph(self) -> TaskGraph:
        keys = [t.key for t in self.tasks]
        if len(keys) != len(set(keys)):
            raise ValueError("task keys must be unique")
        known = set(keys)
        for t in self.tasks:
            unknown = set(t.depends_on) - known
            if unknown:
                raise ValueError(f"task {t.key!r} depends on unknown tasks {sorted(unknown)}")
            if t.key in t.depends_on:
                raise ValueError(f"task {t.key!r} depends on itself")
        # cycle check (Kahn)
        indeg = {k: 0 for k in keys}
        for t in self.tasks:
            indeg[t.key] = len(t.depends_on)
        children: dict[str, list[str]] = {k: [] for k in keys}
        for t in self.tasks:
            for d in t.depends_on:
                children[d].append(t.key)
        queue = [k for k, n in indeg.items() if n == 0]
        seen = 0
        while queue:
            k = queue.pop()
            seen += 1
            for c in children[k]:
                indeg[c] -= 1
                if indeg[c] == 0:
                    queue.append(c)
        if seen != len(keys):
            raise ValueError("task dependencies contain a cycle")
        return self


# --- Worker output contracts --------------------------------------------------


class TaskResult(_Contract):
    """What the Engineer or Operator returns when it finishes a task."""

    outcome: Literal["completed", "failed", "needs_input"]
    summary: str = Field(min_length=1)
    files_changed: list[str] = Field(default_factory=list)
    tests_run: int = 0
    tests_passed: int = 0
    commit: str | None = Field(default=None, description="commit hash, if a commit was made")
    question: str | None = Field(default=None, description="set when outcome is needs_input")
    notes: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _question_needed(self) -> TaskResult:
        if self.outcome == "needs_input" and not self.question:
            raise ValueError("needs_input requires a question")
        return self


class CriterionCheck(_Contract):
    criterion: str
    met: bool
    evidence: str


class ReviewVerdict(_Contract):
    """The Operator's QA gate decision on an Engineer task."""

    approved: bool
    checks: list[CriterionCheck] = Field(default_factory=list)
    feedback: str = Field(default="", description="what must change, when not approved")


# --- Persisted entities -------------------------------------------------------


class Job(BaseModel):
    id: str
    name: str
    path: str
    request: str
    status: JobStatus = JobStatus.PLANNING
    spec: Spec | None = None
    integration_branch: str | None = None
    base_branch: str | None = None
    cost_usd: float = 0.0
    archived: bool = False  # cleared from the board by the user (/clear); kept in history
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)


class Task(BaseModel):
    id: str
    job_id: str
    key: str
    title: str
    description: str
    assignee: AgentRole
    priority: int = 2
    depends_on: list[str] = Field(default_factory=list)  # task ids
    definition_of_done: list[str] = Field(default_factory=list)
    status: TaskStatus = TaskStatus.BACKLOG
    attempts: int = 0
    max_attempts: int = 3
    not_before: datetime | None = None  # retry backoff
    result: TaskResult | None = None
    review: ReviewVerdict | None = None
    feedback: list[str] = Field(default_factory=list)  # QA / user feedback for next attempt
    error: str | None = None
    branch: str | None = None
    worktree: str | None = None
    session_id: str | None = None
    resumable: bool = False  # interrupted mid-run: resume `session_id` on next attempt
    cost_usd: float = 0.0
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @field_validator("assignee", mode="before")
    @classmethod
    def _role(cls, v: object) -> object:
        return AgentRole(v) if isinstance(v, str) else v
