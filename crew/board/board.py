"""The task board: the single place where jobs and tasks change state.

Every mutation is persisted and published as an event, so the UI can replay history and
agents never coordinate through hidden side channels.
"""

from __future__ import annotations

import secrets
from collections import Counter
from datetime import datetime, timedelta
from typing import Any

from crew.board.models import (
    TERMINAL,
    TRANSITIONS,
    Job,
    JobStatus,
    Task,
    TaskGraph,
    TaskStatus,
    utcnow,
)
from crew.board.store import Store
from crew.config.models import AgentRole
from crew.events.bus import EventBus
from crew.events.models import EventKind

DEPENDENCY_BLOCK = "dependency did not finish"
_NOT_STARTED = frozenset(
    {
        TaskStatus.BACKLOG,
        TaskStatus.READY,
        TaskStatus.BLOCKED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }
)


class InvalidTransition(ValueError):
    pass


def backoff_seconds(attempts: int, base: float, cap: float) -> float:
    """Exponential backoff: base, 2*base, 4*base, ... capped."""
    if attempts <= 0:
        return 0.0
    return float(min(cap, base * (2 ** (attempts - 1))))


def new_job_id() -> str:
    return f"J{utcnow():%m%d}-{secrets.token_hex(2)}"


class Board:
    def __init__(self, store: Store, bus: EventBus) -> None:
        self.store = store
        self.bus = bus

    # --- jobs ---------------------------------------------------------------

    def create_job(self, name: str, path: str, request: str) -> Job:
        job = Job(id=new_job_id(), name=name, path=path, request=request)
        self.store.save_job(job)
        self.bus.emit(EventKind.JOB_CREATED, job_id=job.id, name=name, path=path, request=request)
        return job

    def job(self, job_id: str) -> Job:
        job = self.store.get_job(job_id)
        if job is None:
            raise KeyError(f"unknown job {job_id}")
        return job

    def update_job(self, job_id: str, **changes: Any) -> Job:
        job = Job.model_validate(
            {**self.job(job_id).model_dump(), **changes, "updated_at": utcnow()}
        )
        self.store.save_job(job)
        public = {
            k: (v.model_dump() if hasattr(v, "model_dump") else v) for k, v in changes.items()
        }
        self.bus.emit(EventKind.JOB_UPDATED, job_id=job_id, **public)
        return job

    def set_job_status(self, job_id: str, status: JobStatus, reason: str = "") -> Job:
        return self._set_job_status(job_id, status, reason)

    def _set_job_status(self, job_id: str, status: JobStatus, reason: str) -> Job:
        job = self.job(job_id)
        if job.status == status:
            return job
        job = job.model_copy(update={"status": status, "updated_at": utcnow()})
        self.store.save_job(job)
        self.bus.emit(EventKind.JOB_UPDATED, job_id=job_id, status=status.value, reason=reason)
        return job

    def active_jobs(self) -> list[Job]:
        return [
            j
            for j in self.store.list_jobs()
            if j.status
            in (JobStatus.PLANNING, JobStatus.ACTIVE, JobStatus.PAUSED, JobStatus.AWAITING_MERGE)
        ]

    # --- plans --------------------------------------------------------------

    def apply_plan(self, job_id: str, graph: TaskGraph, max_attempts: int = 3) -> list[Task]:
        """Create tasks from a plan, or merge a re-plan into existing tasks by key.

        Tasks already running, in review or done are left alone. Not-started tasks whose key
        is missing from the new plan are cancelled.
        """
        job = self.job(job_id)
        existing = {t.key: t for t in self.store.list_tasks(job_id)}
        id_for: dict[str, str] = {k: t.id for k, t in existing.items()}
        n = len(existing)
        for draft in graph.tasks:
            if draft.key not in id_for:
                n += 1
                id_for[draft.key] = f"{job.id}-{n:02d}"

        changed: list[Task] = []
        for draft in graph.tasks:
            deps = [id_for[d] for d in draft.depends_on]
            fields: dict[str, Any] = {
                "title": draft.title,
                "description": draft.description,
                "assignee": AgentRole(draft.assignee),
                "priority": draft.priority,
                "depends_on": deps,
                "definition_of_done": draft.definition_of_done,
            }
            old = existing.get(draft.key)
            if old is None:
                task = Task(
                    id=id_for[draft.key],
                    job_id=job_id,
                    key=draft.key,
                    max_attempts=max_attempts,
                    **fields,
                )
                self.store.save_task(task)
                self.bus.emit(
                    EventKind.TASK_CREATED,
                    job_id=job_id,
                    task_id=task.id,
                    key=task.key,
                    title=task.title,
                    assignee=task.assignee.value,
                    priority=task.priority,
                    depends_on=deps,
                    task=task.model_dump(mode="json"),
                )
                changed.append(task)
            elif old.status in _NOT_STARTED:
                task = old.model_copy(update={**fields, "updated_at": utcnow()})
                self.store.save_task(task)
                self.bus.emit(
                    EventKind.TASK_UPDATED,
                    job_id=job_id,
                    task_id=task.id,
                    replanned=True,
                    title=task.title,
                )
                if old.status in (TaskStatus.CANCELLED, TaskStatus.FAILED):
                    task = self.transition(
                        task.id,
                        TaskStatus.BACKLOG,
                        "re-planned",
                        attempts=0,
                        error=None,
                        not_before=None,
                    )
                changed.append(task)

        planned = {d.key for d in graph.tasks}
        for key, old in existing.items():
            if key not in planned and old.status in _NOT_STARTED and old.status not in TERMINAL:
                self.transition(old.id, TaskStatus.CANCELLED, "dropped by re-plan")

        self.update_job(job_id, spec=graph.spec)
        if job.status == JobStatus.PLANNING:
            self._set_job_status(job_id, JobStatus.ACTIVE, "plan accepted")
        self.refresh(job_id)
        return changed

    # --- tasks --------------------------------------------------------------

    def task(self, task_id: str) -> Task:
        task = self.store.get_task(task_id)
        if task is None:
            raise KeyError(f"unknown task {task_id}")
        return task

    def tasks(self, job_id: str | None = None, status: TaskStatus | None = None) -> list[Task]:
        return self.store.list_tasks(job_id, status)

    def update_task(self, task_id: str, **fields: Any) -> Task:
        task = self.task(task_id)
        task = Task.model_validate({**task.model_dump(), **fields, "updated_at": utcnow()})
        self.store.save_task(task)
        public = {
            k: (v.model_dump(mode="json") if hasattr(v, "model_dump") else v)
            for k, v in fields.items()
        }
        self.bus.emit(EventKind.TASK_UPDATED, job_id=task.job_id, task_id=task_id, **public)
        return task

    def transition(self, task_id: str, new: TaskStatus, reason: str = "", **fields: Any) -> Task:
        task = self.task(task_id)
        if new != task.status and new not in TRANSITIONS[task.status]:
            raise InvalidTransition(f"{task_id}: {task.status} -> {new} is not allowed")
        old = task.status
        task = Task.model_validate(
            {**task.model_dump(), **fields, "status": new, "updated_at": utcnow()}
        )
        self.store.save_task(task)
        self.bus.emit(
            EventKind.TASK_STATUS,
            job_id=task.job_id,
            task_id=task_id,
            old=old.value,
            new=new.value,
            reason=reason,
            attempts=task.attempts,
            title=task.title,
            error=task.error,
        )
        if new in TERMINAL or new == TaskStatus.BLOCKED or old in TERMINAL:
            self.refresh(task.job_id)
        return task

    def refresh(self, job_id: str) -> None:
        """Promote backlog tasks whose dependencies are done; block ones whose deps died."""
        progressed = True
        while progressed:
            progressed = False
            tasks = {t.id: t for t in self.store.list_tasks(job_id)}
            for t in tasks.values():
                deps = [tasks[d] for d in t.depends_on if d in tasks]
                dead = [d for d in deps if d.status in (TaskStatus.FAILED, TaskStatus.CANCELLED)]
                dead_or_blocked = dead or [d for d in deps if d.status == TaskStatus.BLOCKED]
                all_done = all(d.status == TaskStatus.DONE for d in deps)
                if t.status == TaskStatus.BACKLOG:
                    if all_done:
                        self.transition(t.id, TaskStatus.READY, "dependencies done")
                        progressed = True
                    elif dead_or_blocked:
                        self.transition(
                            t.id, TaskStatus.BLOCKED, DEPENDENCY_BLOCK, error=DEPENDENCY_BLOCK
                        )
                        progressed = True
                elif (
                    t.status == TaskStatus.BLOCKED
                    and t.error == DEPENDENCY_BLOCK
                    and not dead_or_blocked
                ):
                    self.transition(t.id, TaskStatus.BACKLOG, "dependency recovered", error=None)
                    progressed = True

    def ready_tasks(
        self, now: datetime | None = None, assignee: AgentRole | None = None
    ) -> list[Task]:
        now = now or utcnow()
        paused_jobs = {j.id for j in self.store.list_jobs() if j.status != JobStatus.ACTIVE}
        out = [
            t
            for t in self.store.list_tasks(status=TaskStatus.READY)
            if (t.not_before is None or t.not_before <= now)
            and (assignee is None or t.assignee == assignee)
            and t.job_id not in paused_jobs
        ]
        out.sort(key=lambda t: (t.priority, t.created_at, t.id))
        return out

    def start(self, task_id: str, **fields: Any) -> Task:
        task = self.task(task_id)
        return self.transition(
            task_id,
            TaskStatus.IN_PROGRESS,
            f"attempt {task.attempts + 1}",
            attempts=task.attempts + 1,
            not_before=None,
            **fields,
        )

    def fail_attempt(
        self,
        task_id: str,
        error: str,
        *,
        base_backoff: float,
        max_backoff: float,
        now: datetime | None = None,
    ) -> Task:
        """Record a failed attempt: retry later with backoff, or fail for good."""
        task = self.task(task_id)
        now = now or utcnow()
        if task.attempts < task.max_attempts:
            delay = backoff_seconds(task.attempts, base_backoff, max_backoff)
            return self.transition(
                task_id,
                TaskStatus.READY,
                f"retry in {delay:.0f}s: {error[:120]}",
                error=error,
                not_before=now + timedelta(seconds=delay),
            )
        return self.transition(
            task_id, TaskStatus.FAILED, f"gave up after {task.attempts} attempts", error=error
        )

    def requeue(self, task_id: str, reason: str) -> Task:
        """Put an interrupted task back to ready without consuming an attempt."""
        task = self.task(task_id)
        return self.transition(
            task_id,
            TaskStatus.READY,
            reason,
            attempts=max(0, task.attempts - 1),
            not_before=None,
        )

    def retry(self, task_id: str) -> Task:
        """Manual retry from the UI: fresh attempt budget."""
        return self.transition(
            task_id, TaskStatus.READY, "manual retry", attempts=0, error=None, not_before=None
        )

    def cancel(self, task_id: str, reason: str = "cancelled by user") -> Task:
        return self.transition(task_id, TaskStatus.CANCELLED, reason)

    def progress(self, job_id: str) -> dict[str, int]:
        counts = Counter(t.status.value for t in self.store.list_tasks(job_id))
        return {s.value: counts.get(s.value, 0) for s in TaskStatus}

    def job_settled(self, job_id: str) -> bool:
        """True when no task can make further progress without the user."""
        tasks = self.store.list_tasks(job_id)
        return bool(tasks) and all(
            t.status in TERMINAL or t.status == TaskStatus.BLOCKED for t in tasks
        )
