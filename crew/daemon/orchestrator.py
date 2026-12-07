"""The orchestrator: schedules tasks, runs agents, enforces budgets/quota, and recovers.

Scheduling is deterministic code (dependencies, priority, concurrency, retries with backoff,
timeouts, stuck detection). The LLM agents do the judgment work: planning (Planner), small tasks
and QA review (Operator), and technical work (Engineer).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from crew.agents import git_ops, prompts
from crew.agents.backend import (
    AgentBackend,
    AgentRequest,
    BackendError,
    CustomTool,
    Purpose,
    RateLimit,
    RunResult,
    SessionStarted,
    TextOut,
    ToolCall,
    ToolError,
    ToolResult,
    UsageUpdate,
)
from crew.agents.cards import AgentCards, AgentState
from crew.agents.policy import Policy, describe
from crew.board.board import Board
from crew.board.models import (
    TERMINAL,
    Job,
    JobStatus,
    ReviewVerdict,
    Task,
    TaskGraph,
    TaskResult,
    TaskStatus,
)
from crew.board.store import Store
from crew.config.loader import crew_home
from crew.config.models import AgentRole, CrewConfig
from crew.config.pricing import estimate_usd
from crew.daemon.approvals import ApprovalManager, CrewGate
from crew.daemon.budget import Budget
from crew.daemon.notify import Notifier
from crew.events.bus import EventBus
from crew.events.models import EventKind
from crew.game import GameEngine

log = logging.getLogger(__name__)

PLANNER_TOOLS = ["Read", "Glob", "Grep", "WebSearch", "WebFetch"]
# A smaller tool list means fewer tool definitions in every request (less quota per run).
OPERATOR_TOOLS = [
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "Bash",
    "WebSearch",
    "WebFetch",
    "TodoWrite",
]
MAX_AUTO_REPLANS = 2


class StopReason:
    USER_CANCEL = "cancelled by user"
    PAUSE = "paused"
    QUOTA = "subscription usage limit reached"
    SHUTDOWN = "daemon stopping"
    TIMEOUT = "timed out"
    STUCK = "stuck (no activity)"

    REQUEUE = frozenset({PAUSE, QUOTA, SHUTDOWN})


@dataclass
class RunningEntry:
    key: str
    role: AgentRole
    job_id: str
    task_id: str | None
    handle: asyncio.Task[None]
    started: float = field(default_factory=time.monotonic)
    last_activity: float = field(default_factory=time.monotonic)
    stop_reason: str | None = None


def _slug(text: str, n: int = 32) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:n].rstrip("-") or "job"


class Orchestrator:
    def __init__(
        self,
        config: CrewConfig,
        store: Store,
        bus: EventBus,
        backend: AgentBackend,
        notifier: Notifier,
        *,
        worktrees_root: Path | None = None,
        tick_seconds: float = 0.5,
    ) -> None:
        self.config = config
        self.store = store
        self.bus = bus
        self.backend = backend
        self.notifier = notifier
        self.board = Board(store, bus)
        self.budget = Budget(store, bus, config.budget)
        self.cards = AgentCards(bus, config)
        self.approvals = ApprovalManager(bus, notifier)
        self.game = GameEngine(store, publish=self._publish_game)
        self.game.catch_up()  # history counts too: first run awards past missions quietly
        bus.add_listener(self.game.on_event)
        home = crew_home()
        self.worktrees_root = worktrees_root or home / "worktrees"
        self.policy = Policy(
            network_allowlist=config.permissions.network_allowlist,
            extra_secret_globs=config.permissions.extra_secret_globs,
            protected_dirs=[home],
            exempt_dirs=[self.worktrees_root],
        )
        self.gate = CrewGate(self.policy, self.approvals, self.cards, bus, self._read_roots)
        self.tick_seconds = tick_seconds
        self.runs: dict[str, RunningEntry] = {}
        self.paused: bool = bool(store.kv_get("paused", False))
        self.quota_until: float | None = store.kv_get("quota_until")
        self._wake = asyncio.Event()
        self._stopping = False
        self._planner_locks: dict[str, asyncio.Lock] = {}
        self._background: set[asyncio.Task[Any]] = set()
        self._merge_requested: set[str] = set()

    # ------------------------------------------------------------------ lifecycle

    def wake(self) -> None:
        self._wake.set()

    async def run_forever(self) -> None:
        self.bus.emit(EventKind.DAEMON, message="orchestrator started", paused=self.paused)
        self.recover()
        while not self._stopping:
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), self.tick_seconds)

    async def shutdown(self) -> None:
        self._stopping = True
        self.wake()
        await self._stop_runs(StopReason.SHUTDOWN)
        for t in list(self._background):
            t.cancel()
        self.bus.emit(EventKind.DAEMON, message="orchestrator stopped")

    def _spawn(self, coro: Awaitable[Any]) -> asyncio.Task[Any]:
        task: asyncio.Task[Any] = asyncio.ensure_future(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        return task

    # ------------------------------------------------------------------ recovery

    def recover(self) -> None:
        """After a crash/restart: resume or requeue interrupted work."""
        for task in self.board.tasks(status=TaskStatus.IN_PROGRESS):
            wt_ok = bool(task.worktree and Path(task.worktree).exists())
            resumable = bool(task.session_id) and wt_ok
            self.board.requeue(
                task.id,
                "daemon restarted: will resume" if resumable else "daemon restarted: will retry",
            )
            self.board.update_task(task.id, resumable=resumable)
        for job in self.board.active_jobs():
            if job.status == JobStatus.AWAITING_MERGE:
                self._spawn(self._request_merge(job.id))
            if job.status == JobStatus.PLANNING and self.store.kv_get(f"planner_pending:{job.id}"):
                msg = self.store.kv_get(f"planner_pending:{job.id}")
                self._spawn(self._planner_turn(job.id, str(msg)))

    # ------------------------------------------------------------------ scheduling

    def _running(self, role: AgentRole) -> int:
        return sum(1 for r in self.runs.values() if r.role == role)

    def _capacity(self, role: AgentRole) -> int:
        s = self.config.scheduler
        limit = {
            AgentRole.ENGINEER: s.max_parallel_engineers,
            AgentRole.OPERATOR: s.max_parallel_operators,
            AgentRole.PLANNER: 1,
        }[role]
        return limit - self._running(role)

    async def tick(self) -> None:
        if self._stopping:
            return
        self._watchdog()
        if self.quota_until is not None:
            if time.time() < self.quota_until:
                return
            self.quota_until = None
            self.store.kv_set("quota_until", None)
            self.bus.emit(EventKind.NOTICE, message="usage limit window reset; resuming work")
        if self.paused:
            return
        if self.budget.day_left() <= 0.02:
            await self.pause_all("crew used its daily allowance of your plan (budget.per_day_usd)")
            self.notifier.notify(
                "crew paused", "crew used its daily allowance of your Pro plan. Resume with `p`."
            )
            return

        # QA reviews first: they unblock the pipeline.
        for task in self.board.tasks(status=TaskStatus.REVIEW):
            key = f"review:{task.id}"
            if key in self.runs or self._capacity(AgentRole.OPERATOR) <= 0:
                continue
            if self._job_runnable(task.job_id):
                self._launch(key, AgentRole.OPERATOR, task, self._run_review(task.id))

        for task in self.board.ready_tasks():
            key = f"task:{task.id}"
            if key in self.runs or self._capacity(task.assignee) <= 0:
                continue
            if self._job_runnable(task.job_id):
                self._launch(key, task.assignee, task, self._run_work(task.id))

        for job in self.board.active_jobs():
            if job.status == JobStatus.ACTIVE:
                self._check_job_complete(job)

    def _job_runnable(self, job_id: str) -> bool:
        job = self.board.job(job_id)
        if job.status != JobStatus.ACTIVE:
            return False
        if self.budget.job_left(job_id) <= 0.02:
            self.board.set_job_status(job_id, JobStatus.PAUSED, "job reached its usage allowance")
            self.notifier.notify(
                "crew: job paused", f"{job.name}: job reached its usage allowance."
            )
            return False
        return True

    def _launch(self, key: str, role: AgentRole, task: Task, coro: Awaitable[None]) -> None:
        handle: asyncio.Task[None] = asyncio.ensure_future(coro)
        entry = RunningEntry(key, role, task.job_id, task.id, handle)
        self.runs[key] = entry
        self.cards.run_started(role)

        def done(_: asyncio.Task[None]) -> None:
            self.runs.pop(key, None)
            self.cards.run_finished(role)
            self.wake()

        handle.add_done_callback(done)

    def _watchdog(self) -> None:
        now = time.monotonic()
        s = self.config.scheduler
        for entry in list(self.runs.values()):
            if entry.stop_reason:
                continue
            if now - entry.started > s.task_timeout_s:
                entry.stop_reason = StopReason.TIMEOUT
                entry.handle.cancel()
            elif now - entry.last_activity > s.stuck_after_s:
                entry.stop_reason = StopReason.STUCK
                entry.handle.cancel()

    async def _stop_runs(
        self, reason: str, pred: Callable[[RunningEntry], bool] | None = None
    ) -> None:
        targets = [e for e in self.runs.values() if pred is None or pred(e)]
        for e in targets:
            e.stop_reason = e.stop_reason or reason
            e.handle.cancel()
        if targets:
            await asyncio.gather(*(e.handle for e in targets), return_exceptions=True)

    # ------------------------------------------------------------------ user controls

    async def pause_all(self, reason: str = "paused by user") -> None:
        self.paused = True
        self.store.kv_set("paused", True)
        self.bus.emit(EventKind.DAEMON, message=f"paused: {reason}", paused=True)
        await self._stop_runs(StopReason.PAUSE)
        for role in AgentRole:
            self.cards.set(role, AgentState.PAUSED, detail=reason)

    def resume_all(self) -> None:
        self.paused = False
        self.store.kv_set("paused", False)
        for job in self.board.active_jobs():
            if job.status == JobStatus.PAUSED and self.budget.job_left(job.id) > 0.02:
                self.board.set_job_status(job.id, JobStatus.ACTIVE, "resumed")
        for role in AgentRole:
            self.cards.set(role, AgentState.IDLE, detail="")
        self.bus.emit(EventKind.DAEMON, message="resumed", paused=False)
        self.wake()

    async def cancel_task(self, task_id: str) -> Task:
        await self._stop_runs(StopReason.USER_CANCEL, lambda e: e.task_id == task_id)
        task = self.board.task(task_id)
        if task.status not in (TaskStatus.CANCELLED, TaskStatus.DONE):
            task = self.board.cancel(task_id)
        return task

    def retry_task(self, task_id: str) -> Task:
        task = self.board.retry(task_id)
        job = self.board.job(task.job_id)
        if job.status in (JobStatus.FAILED, JobStatus.PAUSED):
            self.board.set_job_status(job.id, JobStatus.ACTIVE, "task retried")
        self.store.kv_set(f"attention:{task.job_id}", False)
        self.wake()
        return task

    async def task_diff(self, task_id: str) -> str:
        task = self.board.task(task_id)
        job = self.board.job(task.job_id)
        return await git_ops.diff_vs_integration(Path(job.path), job.id, task.id)

    # ------------------------------------------------------------------ chat / planner

    async def new_job(self, request: str, path: str | None = None, name: str | None = None) -> Job:
        name = name or _slug(request)
        workspace = Path(path).expanduser() if path else self.config.workspaces.root / name
        base = await git_ops.ensure_repo(workspace)
        job = self.board.create_job(name, str(workspace.resolve()), request)
        await git_ops.ensure_integration(workspace, self.worktrees_root, job.id, base)
        return self.board.update_job(
            job.id, base_branch=base, integration_branch=git_ops.job_branch(job.id)
        )

    async def chat(self, text: str, job_id: str | None = None, path: str | None = None) -> str:
        """A user message to the Planner. Creates a job when none is given."""
        if job_id is None:
            job = await self.new_job(text, path)
            job_id = job.id
        else:
            existing = self.board.job(job_id)
            if existing.archived or not Path(existing.path).is_dir():
                self.bus.emit(EventKind.CHAT_USER, job_id=job_id, agent="user", text=text)
                self.bus.emit(
                    EventKind.CHAT_PLANNER, job_id=job_id, agent="planner", error=True,
                    text=(f"This project's folder no longer exists ({existing.path}), so I "
                          "can't work on it. Type /clear to remove old projects, then just "
                          "describe a new one to start fresh."),
                )
                return job_id
        self.bus.emit(EventKind.CHAT_USER, job_id=job_id, agent="user", text=text)
        self.store.kv_set(f"planner_pending:{job_id}", text)
        self._spawn(self._planner_turn(job_id, text))
        return job_id

    async def _planner_turn(self, job_id: str, message: str) -> None:
        lock = self._planner_locks.setdefault(job_id, asyncio.Lock())
        async with lock:
            job = self.board.job(job_id)
            cfg = self.config.agent(AgentRole.PLANNER)
            session = self.store.kv_get(f"planner_session:{job_id}")
            req = AgentRequest(
                role=AgentRole.PLANNER,
                purpose="plan",
                prompt=message,
                system_prompt=prompts.system_prompt(AgentRole.PLANNER),
                cwd=Path(job.path),
                model=cfg.model,
                fallback_model=cfg.fallback_model,
                effort=cfg.effort,
                max_turns=cfg.max_turns,
                prompt_mode=cfg.prompt_mode,
                resume=session,
                max_budget_usd=self.budget.run_cap(job_id) or None,
                builtin_tools=PLANNER_TOOLS,
                custom_tools=self._planner_tools(job_id),
                gate=self.gate,
                job_id=job_id,
            )
            self.cards.run_started(AgentRole.PLANNER)
            try:
                result = await self._execute(
                    req,
                    on_session=lambda sid: self.store.kv_set(f"planner_session:{job_id}", sid),
                )
                reply = (result.text or "").strip() or (
                    "(the planner finished without a reply: "
                    + (", ".join(result.errors) or result.subtype)
                    + ")"
                )
                self.bus.emit(EventKind.CHAT_PLANNER, job_id=job_id, agent="planner", text=reply)
            except BackendError as exc:
                self.bus.emit(
                    EventKind.CHAT_PLANNER,
                    job_id=job_id,
                    agent="planner",
                    text=f"I could not run: {exc}",
                    error=True,
                )
                self.cards.set(AgentRole.PLANNER, AgentState.ERROR, detail=str(exc)[:120])
            finally:
                self.store.kv_set(f"planner_pending:{job_id}", None)
                self.cards.run_finished(AgentRole.PLANNER)
                self.wake()

    def _planner_tools(self, job_id: str) -> list[CustomTool]:
        async def propose_plan(args: dict[str, Any]) -> str:
            try:
                graph = TaskGraph.model_validate(args)
            except ValidationError as exc:
                raise ToolError(f"plan rejected, fix and resubmit: {exc}") from exc
            tasks = self.board.apply_plan(
                job_id, graph, max_attempts=self.config.scheduler.max_attempts
            )
            self.wake()
            return f"Plan accepted. {len(tasks)} task(s) created/updated: " + ", ".join(
                f"{t.key}={t.id}" for t in tasks
            )

        async def board_status(args: dict[str, Any]) -> str:
            job = self.board.job(job_id)
            return prompts.board_summary(job, self.board.tasks(job_id))

        return [
            CustomTool(
                "propose_plan",
                "Submit (or re-submit) the spec and task graph for this job.",
                prompts.schema_for(TaskGraph),
                propose_plan,
            ),
            CustomTool(
                "board_status",
                "Current job status, tasks, results and failures as JSON.",
                {"type": "object", "properties": {}},
                board_status,
            ),
        ]

    # ------------------------------------------------------------------ work tasks

    async def _prepare_worktree(self, job: Job, task: Task) -> Path:
        repo = Path(job.path)
        await git_ops.ensure_integration(
            repo, self.worktrees_root, job.id, job.base_branch or "main"
        )
        wt = await git_ops.ensure_task_worktree(repo, self.worktrees_root, job.id, task.id)
        if task.attempts > 0 and not task.resumable:
            await git_ops.sync_task_with_integration(wt, job.id)
        return wt

    async def _run_work(self, task_id: str) -> None:
        task = self.board.task(task_id)
        job = self.board.job(task.job_id)
        role = task.assignee
        cfg = self.config.agent(role)
        entry_key = f"task:{task_id}"
        try:
            wt = await self._prepare_worktree(job, task)
            resume = task.session_id if task.resumable else None
            task = self.board.start(
                task_id, worktree=str(wt), branch=git_ops.task_branch(task_id), resumable=False
            )
            deps = [self.board.task(d) for d in task.depends_on]
            req = AgentRequest(
                role=role,
                purpose="work",
                prompt=prompts.work_prompt(job, task, deps, resume=resume is not None),
                system_prompt=prompts.system_prompt(role),
                cwd=wt,
                model=cfg.model,
                fallback_model=cfg.fallback_model,
                effort=cfg.effort,
                max_turns=cfg.max_turns,
                prompt_mode=cfg.prompt_mode,
                output_schema=prompts.schema_for(TaskResult),
                resume=resume,
                max_budget_usd=self.budget.run_cap(job.id),
                builtin_tools=OPERATOR_TOOLS if role == AgentRole.OPERATOR else None,
                gate=self.gate,
                job_id=job.id,
                task_id=task_id,
            )
            self.cards.set(
                role, AgentState.THINKING, task_id=task_id, detail=task.title, job_id=job.id
            )
            result = await self._execute(
                req,
                entry_key=entry_key,
                on_session=lambda sid: self.board.update_task(task_id, session_id=sid),
            )
            await self._finish_work(job, task_id, result, wt)
        except asyncio.CancelledError:
            self._handle_stop(entry_key, task_id)
        except (BackendError, git_ops.GitError) as exc:
            self._fail(task_id, str(exc))

    async def _finish_work(self, job: Job, task_id: str, result: RunResult, wt: Path) -> None:
        task = self.board.task(task_id)
        role = task.assignee
        if not result.ok or result.structured is None:
            detail = ", ".join(result.errors) or result.subtype
            if result.subtype == "error_max_budget_usd":
                detail = "task reached its usage allowance"
            self._fail(task_id, f"agent run ended without a result ({detail})")
            return
        try:
            res = TaskResult.model_validate(result.structured)
        except ValidationError as exc:
            self._fail(task_id, f"invalid TaskResult: {exc}")
            return
        await git_ops.commit_all(wt, f"crew: {task.title} (uncommitted changes) [{task_id}]")
        self.board.update_task(task_id, result=res)
        if res.outcome == "needs_input":
            self.board.transition(
                task_id, TaskStatus.BLOCKED, "needs user input", error=res.question
            )
            self.bus.emit(
                EventKind.CHAT_PLANNER,
                job_id=job.id,
                agent="planner",
                text=f"**{role.value.title()} needs your input** on {task.title} ({task_id}):\n"
                f"{res.question}\n\nReply here; I will update the task.",
            )
            self.notifier.notify("crew needs your input", f"{task.title}: {res.question}")
            return
        if res.outcome == "failed":
            self._fail(task_id, res.summary)
            return
        if role == AgentRole.ENGINEER:
            self.board.transition(task_id, TaskStatus.REVIEW, "submitted for QA")
            return
        await self._merge_and_finish(job, task_id)

    async def _merge_and_finish(self, job: Job, task_id: str) -> None:
        task = self.board.task(task_id)
        repo = Path(job.path)
        integ = await git_ops.ensure_integration(
            repo, self.worktrees_root, job.id, job.base_branch or "main"
        )
        try:
            await git_ops.merge_task(integ, task_id, task.title)
        except git_ops.MergeConflict as exc:
            self.board.update_task(
                task_id,
                feedback=[
                    *task.feedback,
                    f"Your branch conflicts with {git_ops.job_branch(job.id)} in "
                    f"{', '.join(exc.files)}. Run `git merge {git_ops.job_branch(job.id)}`,"
                    " resolve the conflicts, re-run the tests and commit.",
                ],
            )
            self._fail(task_id, str(exc))
            return
        self.board.transition(task_id, TaskStatus.DONE, "merged into integration branch")
        if task.worktree:
            await git_ops.remove_worktree(repo, Path(task.worktree))

    # ------------------------------------------------------------------ QA review

    async def _run_review(self, task_id: str) -> None:
        task = self.board.task(task_id)
        job = self.board.job(task.job_id)
        cfg = self.config.agent(AgentRole.OPERATOR)
        entry_key = f"review:{task_id}"
        try:
            wt = await self._prepare_worktree(job, task.model_copy(update={"attempts": 0}))
            diffstat = await git_ops.diff_vs_integration(Path(job.path), job.id, task_id, stat=True)
            req = AgentRequest(
                role=AgentRole.OPERATOR,
                purpose="review",
                prompt=prompts.review_prompt(job, task, diffstat),
                system_prompt=prompts.system_prompt(AgentRole.OPERATOR),
                cwd=wt,
                model=cfg.model,
                fallback_model=cfg.fallback_model,
                effort=cfg.review_effort or cfg.effort,
                max_turns=cfg.max_turns,
                prompt_mode=cfg.prompt_mode,
                output_schema=prompts.schema_for(ReviewVerdict),
                max_budget_usd=self.budget.run_cap(job.id),
                builtin_tools=OPERATOR_TOOLS,
                gate=self.gate,
                job_id=job.id,
                task_id=task_id,
            )
            self.cards.set(
                AgentRole.OPERATOR,
                AgentState.THINKING,
                task_id=task_id,
                detail=f"QA: {task.title}",
                job_id=job.id,
            )
            result = await self._execute(req, entry_key=entry_key)
            if not result.ok or result.structured is None:
                # Review infrastructure failure: keep the work, retry the review later.
                self.bus.emit(
                    EventKind.NOTICE,
                    job_id=job.id,
                    task_id=task_id,
                    message=f"QA review did not finish ({result.subtype}); will retry",
                )
                return
            verdict = ReviewVerdict.model_validate(result.structured)
            self.board.update_task(task_id, review=verdict)
            if verdict.approved:
                await self._merge_and_finish(job, task_id)
            else:
                task = self.board.task(task_id)
                self.board.update_task(task_id, feedback=[*task.feedback, verdict.feedback])
                self._fail(task_id, f"QA rejected: {verdict.feedback}")
        except asyncio.CancelledError:
            entry = self.runs.get(entry_key)
            if entry and entry.stop_reason == StopReason.USER_CANCEL:
                return
            # review is simply re-run later; the task stays in REVIEW
        except (BackendError, git_ops.GitError, ValidationError) as exc:
            self.bus.emit(
                EventKind.NOTICE, job_id=job.id, task_id=task_id, message=f"QA review error: {exc}"
            )

    # ------------------------------------------------------------------ failure handling

    def _fail(self, task_id: str, error: str) -> None:
        s = self.config.scheduler
        task = self.board.fail_attempt(
            task_id, error, base_backoff=s.backoff_base_s, max_backoff=s.backoff_max_s
        )
        if task.status == TaskStatus.FAILED:
            self._on_task_failed(task)

    def _handle_stop(self, entry_key: str, task_id: str) -> None:
        entry = self.runs.get(entry_key)
        reason = entry.stop_reason if entry else StopReason.SHUTDOWN
        task = self.board.task(task_id)
        if task.status != TaskStatus.IN_PROGRESS:
            return
        if reason == StopReason.USER_CANCEL:
            self.board.cancel(task_id)
        elif reason in StopReason.REQUEUE:
            self.board.requeue(task_id, reason or "interrupted")
            self.board.update_task(task_id, resumable=bool(task.session_id))
        else:
            self._fail(task_id, reason or "interrupted")

    def _on_task_failed(self, task: Task) -> None:
        job = self.board.job(task.job_id)
        self.notifier.notify("crew: task failed", f"{task.title}: {(task.error or '')[:150]}")
        n = int(self.store.kv_get(f"replans:{job.id}", 0))
        if n < MAX_AUTO_REPLANS:
            self.store.kv_set(f"replans:{job.id}", n + 1)
            msg = (
                f"[daemon] Task {task.key} ({task.id}) '{task.title}' failed after "
                f"{task.attempts} attempts. Last error: {task.error}\n"
                "Check board_status. Re-plan with propose_plan if a changed or extra task can "
                "fix it; otherwise explain to the user what is needed."
            )
            self._spawn(self._planner_turn(job.id, msg))

    def _check_job_complete(self, job: Job) -> None:
        tasks = self.board.tasks(job.id)
        live = [t for t in tasks if t.status != TaskStatus.CANCELLED]
        if live and all(t.status == TaskStatus.DONE for t in live):
            if job.id not in self._merge_requested:
                self._spawn(self._request_merge(job.id))
            return
        if self.board.job_settled(job.id) and not self.store.kv_get(f"attention:{job.id}"):
            stuck = [t for t in tasks if t.status in (TaskStatus.FAILED, TaskStatus.BLOCKED)]
            if stuck and not any(k.startswith("task:") for k in self.runs):
                self.store.kv_set(f"attention:{job.id}", True)
                self.notifier.notify(
                    "crew: job needs attention",
                    f"{job.name}: {len(stuck)} task(s) failed or blocked.",
                )

    async def _request_merge(self, job_id: str) -> None:
        if job_id in self._merge_requested:
            return
        self._merge_requested.add(job_id)
        try:
            job = self.board.set_job_status(job_id, JobStatus.AWAITING_MERGE, "all tasks done")
            base = job.base_branch or "main"
            self.notifier.notify("crew: job finished", f"{job.name} is done. Approve the merge.")
            self.bus.emit(
                EventKind.CHAT_PLANNER,
                job_id=job_id,
                agent="planner",
                text=f"All tasks for **{job.name}** are done and reviewed. The result is on "
                f"branch `{git_ops.job_branch(job_id)}`. Approve the merge into `{base}` "
                "(press `a`) or deny to keep it on the branch.",
            )
            approved = await self.approvals.request(
                kind="merge",
                label=f"Merge {git_ops.job_branch(job_id)} into {base}",
                reason=f"job {job.name} finished",
                agent="planner",
                job_id=job_id,
            )
            if not approved:
                self.board.set_job_status(job_id, JobStatus.DONE, "merge declined; branch kept")
                return
            try:
                commit = await git_ops.merge_job_into_base(
                    Path(job.path), job_id, base, job.spec.goal if job.spec else job.name
                )
            except git_ops.GitError as exc:
                self.bus.emit(
                    EventKind.CHAT_PLANNER,
                    job_id=job_id,
                    agent="planner",
                    text=f"Merge into `{base}` failed: {exc}",
                    error=True,
                )
                self._merge_requested.discard(job_id)
                self.board.set_job_status(job_id, JobStatus.ACTIVE, "merge failed")
                return
            self.board.set_job_status(job_id, JobStatus.DONE, f"merged into {base} ({commit[:8]})")
            self.bus.emit(
                EventKind.CHAT_PLANNER,
                job_id=job_id,
                agent="planner",
                text=f"Merged into `{base}` ({commit[:8]}). Job complete.",
            )
            self.notifier.notify("crew: job merged", f"{job.name} merged into {base}.")
        finally:
            if self.board.job(job_id).status == JobStatus.AWAITING_MERGE:
                self._merge_requested.discard(job_id)

    # ------------------------------------------------------------------ running one agent

    async def _execute(
        self,
        req: AgentRequest,
        *,
        entry_key: str | None = None,
        on_session: Callable[[str], object] | None = None,
    ) -> RunResult:
        role = req.role
        live_cost = 0.0
        tool_labels: dict[str, str] = {}
        final: RunResult | None = None
        run = self.backend.start(req)
        ids: dict[str, Any] = {"agent": role.value, "job_id": req.job_id, "task_id": req.task_id}

        def touch() -> None:
            entry = self.runs.get(entry_key) if entry_key else None
            if entry:
                entry.last_activity = time.monotonic()

        async for ev in run.events():
            touch()
            match ev:
                case SessionStarted(session_id=sid):
                    if on_session and sid:
                        on_session(sid)
                case TextOut(text=text):
                    self.bus.emit(EventKind.AGENT_TEXT, **ids, text=text[:4000])
                    self.cards.set(
                        role, AgentState.THINKING, task_id=req.task_id, job_id=req.job_id
                    )
                case ToolCall(tool_use_id=tid, name=name, input=inp):
                    label = describe(name, inp, req.cwd)
                    tool_labels[tid] = label
                    self.bus.emit(
                        EventKind.AGENT_TOOL_CALL, **ids, tool=name, label=label, tool_use_id=tid
                    )
                    self.cards.set(
                        role, AgentState.TOOL, task_id=req.task_id, detail=label, job_id=req.job_id
                    )
                case ToolResult(tool_use_id=tid, is_error=err, preview=preview):
                    self.bus.emit(
                        EventKind.AGENT_TOOL_RESULT,
                        **ids,
                        tool_use_id=tid,
                        label=tool_labels.get(tid, ""),
                        is_error=err,
                        preview=preview,
                    )
                    self.cards.set(
                        role, AgentState.THINKING, task_id=req.task_id, job_id=req.job_id
                    )
                case UsageUpdate() as u:
                    usd = estimate_usd(
                        u.model or req.model,
                        u.input_tokens,
                        u.output_tokens,
                        u.cache_read_tokens,
                        u.cache_write_tokens,
                    )
                    live_cost += usd
                    self.cards.add_usage(
                        role,
                        u.input_tokens + u.cache_read_tokens + u.cache_write_tokens,
                        u.output_tokens,
                        usd,
                        job_id=req.job_id,
                        task_id=req.task_id,
                    )
                    self.budget.add(req.job_id, usd)
                case RateLimit() as rl:
                    await self._on_rate_limit(rl, entry_key)
                case RunResult() as res:
                    final = res
        if final is None:
            final = RunResult(ok=False, subtype="no_result", session_id=None)
        if final.session_id and on_session:
            on_session(final.session_id)
        if final.cost_usd is not None:
            # Replace the live estimate with the SDK's figure for this run.
            delta = final.cost_usd - live_cost
            self.cards.add_usage(role, 0, 0, delta, job_id=req.job_id, task_id=req.task_id)
            self.budget.add(req.job_id, delta)
            if req.task_id:
                t = self.board.task(req.task_id)
                self.store.save_task(t.model_copy(update={"cost_usd": t.cost_usd + final.cost_usd}))
        return final

    async def _on_rate_limit(self, rl: RateLimit, entry_key: str | None) -> None:
        info = {
            "status": rl.status,
            "limit_type": rl.limit_type,
            "utilization": rl.utilization,
            "overage_status": rl.overage_status,
            "resets_at": rl.resets_at,
        }
        prev = self.store.kv_get("rate_info") or {}
        self.store.kv_set("rate_info", info)
        if (
            rl.overage_status in ("allowed", "allowed_warning")
            and prev.get("overage_status") != rl.overage_status
        ):
            self.bus.emit(
                EventKind.NOTICE,
                message="Usage credits (paid extra usage) are ON for your account. crew still "
                "stops at your plan limit, but turn them off at claude.ai > Settings > Usage "
                "to be sure nothing is ever billed.",
            )
        if rl.status == "allowed_warning":
            pct = f" ({rl.utilization:.0%} used)" if rl.utilization is not None else ""
            self.bus.emit(
                EventKind.NOTICE, message=f"approaching usage limit{pct}", limit_type=rl.limit_type
            )
            return
        if rl.status != "rejected":
            return
        # Hard stop: never let work continue on paid overage / usage credits.
        resets = rl.resets_at or (time.time() + 15 * 60)
        self.quota_until = resets
        self.store.kv_set("quota_until", resets)
        when = datetime.fromtimestamp(resets, UTC).astimezone().strftime("%H:%M")
        self.bus.emit(
            EventKind.QUOTA_LIMITED,
            message=f"usage limit reached; resuming at {when}",
            resets_at=resets,
            limit_type=rl.limit_type,
            overage_status=rl.overage_status,
        )
        self.notifier.notify(
            "crew paused: usage limit", f"Your Claude plan limit was reached. Resuming at {when}."
        )
        self._spawn(self._stop_runs(StopReason.QUOTA))

    # ------------------------------------------------------------------ views

    def _read_roots(self, job_id: str | None) -> list[Path]:
        if not job_id:
            return []
        try:
            # The job's own folder plus every worktree crew made for it (integration + tasks).
            return [Path(self.board.job(job_id).path), self.worktrees_root / job_id]
        except KeyError:
            return []

    def _publish_game(self, kind: EventKind, **data: Any) -> None:
        # Deferred to the next loop turn so a reward is never published from inside
        # another event's publish (keeps the event order: cause first, reward second).
        def go() -> None:
            self.bus.emit(kind, **data)
            for a in data.get("achievements") or []:
                self.notifier.notify(f"Achievement unlocked: {a['name']}", a["desc"])
            for u in data.get("level_ups") or []:
                self.notifier.notify("Level up!", f"{u['who'].title()} reached level {u['level']}")

        try:
            asyncio.get_running_loop().call_soon(go)
        except RuntimeError:
            go()

    def clear_finished(self) -> list[str]:
        """Remove finished projects (and ones whose folder was deleted) from the board.

        Their history stays in the database; crew's private worktrees are deleted. The
        user's project folders are never touched."""
        busy = {e.task_id for e in self.runs.values()}
        cleared: list[str] = []
        for job in self.store.list_jobs():
            if job.archived:
                continue
            finished = job.status in (JobStatus.DONE, JobStatus.CANCELLED, JobStatus.FAILED)
            gone = not Path(job.path).is_dir()
            tasks = self.board.tasks(job.id)
            if not (finished or gone) or any(t.id in busy for t in tasks):
                continue
            for t in tasks:
                if t.status not in TERMINAL:
                    self.board.cancel(t.id, "project cleared")
            git_ops.remove_tree(self.worktrees_root / job.id)
            self.board.update_job(job.id, archived=True)
            cleared.append(job.id)
        return cleared

    def snapshot(self) -> dict[str, Any]:
        jobs = [j for j in self.store.list_jobs() if not j.archived]
        live = {j.id for j in jobs}
        return {
            "jobs": [j.model_dump(mode="json") for j in jobs],
            "tasks": [t.model_dump(mode="json") for t in self.board.tasks() if t.job_id in live],
            "agents": self.cards.snapshot(),
            "approvals": self.approvals.list(),
            "budget": self.budget.snapshot(),
            "paused": self.paused,
            "quota_until": self.quota_until,
            "rate_info": self.store.kv_get("rate_info"),
            "game": self.game.profile(),
            "running": [
                {"key": e.key, "role": e.role.value, "task_id": e.task_id}
                for e in self.runs.values()
            ],
            "last_event_id": self.store.last_event_id(),
        }


__all__ = ["Orchestrator", "Purpose"]
