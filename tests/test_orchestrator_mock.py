"""End-to-end orchestrator tests on the mock backend: real git, real SQLite, zero tokens."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest

from crew.agents.backend import (
    AgentEvent,
    AgentRequest,
    RateLimit,
    RunResult,
    SessionStarted,
    ToolCall,
)
from crew.agents.mock_backend import MockBackend
from crew.board.models import JobStatus, TaskStatus
from crew.board.store import Store
from crew.config.models import AgentRole, CrewConfig
from crew.daemon.notify import NullNotifier
from crew.daemon.orchestrator import Orchestrator
from crew.events.bus import EventBus
from crew.events.models import EventKind


def make_config(tmp_path: Path, **budget: float) -> CrewConfig:
    return CrewConfig.model_validate(
        {
            "workspaces": {"root": str(tmp_path / "ws")},
            "scheduler": {
                "backoff_base_s": 0,
                "backoff_max_s": 0,
                "max_attempts": 2,
                "max_parallel_engineers": 2,
            },
            "budget": {"per_task_usd": 3, "per_job_usd": 15, "per_day_usd": 30, **budget},
            "permissions": {"network_allowlist": ["pypi.org"]},
        }
    )


class Harness:
    def __init__(self, tmp_path: Path, backend: MockBackend, **budget: float) -> None:
        self.tmp = tmp_path
        self.store = Store(tmp_path / "state.db")
        self.bus = EventBus(self.store)
        self.notifier = NullNotifier()
        self.backend = backend
        self.orch = Orchestrator(
            make_config(tmp_path, **budget),
            self.store,
            self.bus,
            backend,
            self.notifier,
            worktrees_root=tmp_path / "worktrees",
            tick_seconds=0.01,
        )
        self.loop_task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Harness:
        self.loop_task = asyncio.create_task(self.orch.run_forever())
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.orch.shutdown()
        if self.loop_task:
            self.loop_task.cancel()
            await asyncio.gather(self.loop_task, return_exceptions=True)
        self.store.close()

    async def until(self, pred: Callable[[], bool], timeout: float = 20) -> None:
        deadline = time.monotonic() + timeout
        while not pred():
            if time.monotonic() > deadline:
                kinds = [e.summary() for e in self.store.events_since(0)][-25:]
                raise AssertionError("condition not met; recent events:\n" + "\n".join(kinds))
            await asyncio.sleep(0.02)

    def tasks(self, job_id: str) -> dict[str, TaskStatus]:
        return {t.key: t.status for t in self.orch.board.tasks(job_id)}

    def kinds(self) -> list[EventKind]:
        return [e.kind for e in self.store.events_since(0)]

    def pending(self, kind: str) -> list[dict[str, object]]:
        return [p for p in self.orch.approvals.list() if p["kind"] == kind]


async def test_full_job_flow_with_merge_approval(tmp_path: Path) -> None:
    async with Harness(tmp_path, MockBackend()) as h:
        job_id = await h.orch.chat("build a csv tool")
        await h.until(lambda: bool(h.pending("merge")))
        assert h.tasks(job_id) == {"scaffold": TaskStatus.DONE, "feature": TaskStatus.DONE}
        job = h.orch.board.job(job_id)
        assert job.status == JobStatus.AWAITING_MERGE
        ws = Path(job.path)
        assert not any(p.name.endswith(".txt") for p in ws.iterdir())  # main untouched so far

        h.orch.approvals.resolve(str(h.pending("merge")[0]["id"]), True)
        await h.until(lambda: h.orch.board.job(job_id).status == JobStatus.DONE)
        names = {p.name for p in ws.iterdir()}
        assert any(n.startswith("operator_") for n in names)
        assert any(n.startswith("engineer_") for n in names)

        kinds = h.kinds()
        for k in (
            EventKind.CHAT_USER,
            EventKind.CHAT_PLANNER,
            EventKind.AGENT_TOOL_CALL,
            EventKind.AGENT_USAGE,
            EventKind.TASK_STATUS,
        ):
            assert k in kinds
        # engineer work went through QA review by the operator
        assert any(r.purpose == "review" for r in h.backend.requests)
        assert ("crew: job merged", f"{job.name} merged into main.") in h.notifier.sent
        # worktrees cleaned up after merge
        assert not any((tmp_path / "worktrees" / job_id).glob(f"{job_id}-*"))


async def test_qa_rejection_sends_task_back_with_feedback(tmp_path: Path) -> None:
    async def strict_review(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield RunResult(
            True,
            "success",
            None,
            structured={"approved": n > 1, "checks": [], "feedback": "add edge-case tests"},
        )

    backend = MockBackend({(AgentRole.OPERATOR, "review"): strict_review})
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: bool(h.pending("merge")))
        feature = next(t for t in h.orch.board.tasks(job_id) if t.key == "feature")
        assert feature.attempts == 2
        assert "add edge-case tests" in feature.feedback
        second = [r for r in backend.requests if r.purpose == "work" and r.task_id == feature.id][
            -1
        ]
        assert "add edge-case tests" in second.prompt


async def test_repeated_failure_fails_task_blocks_dependents_and_replans(tmp_path: Path) -> None:
    async def failing(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield RunResult(
            True, "success", None, structured={"outcome": "failed", "summary": "cannot scaffold"}
        )

    backend = MockBackend({(AgentRole.OPERATOR, "work"): failing})
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: h.tasks(job_id).get("feature") == TaskStatus.BLOCKED)
        assert h.tasks(job_id)["scaffold"] == TaskStatus.FAILED
        await h.until(
            lambda: any(
                r.purpose == "plan" and r.prompt.startswith("[daemon]") for r in backend.requests
            )
        )
        assert any(t == "crew: task failed" for t, _ in h.notifier.sent)


async def test_approval_tier_waits_for_user(tmp_path: Path) -> None:
    async def pusher(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield SessionStarted("s1")
        assert req.gate is not None
        d = await req.gate.decide(
            req.role,
            "Bash",
            {"command": "git push origin main"},
            cwd=req.cwd,
            job_id=req.job_id,
            task_id=req.task_id,
        )
        yield ToolCall("t1", "Bash", {"command": "git push"})
        yield RunResult(
            True,
            "success",
            "s1",
            structured={
                "outcome": "completed" if d.allow else "failed",
                "summary": f"push allowed={d.allow}",
            },
        )

    backend = MockBackend({(AgentRole.OPERATOR, "work"): pusher})
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: bool(h.pending("tool")))
        p = h.pending("tool")[0]
        assert "git push" in str(p["label"])
        assert p["detail"] == "Bash: git push origin main"
        assert h.orch.cards.cards[AgentRole.OPERATOR].state.value == "waiting"
        h.orch.approvals.resolve(str(p["id"]), True)
        await h.until(lambda: h.tasks(job_id)["scaffold"] == TaskStatus.DONE)


async def test_secrets_are_hard_denied(tmp_path: Path) -> None:
    async def snoop(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        assert req.gate is not None
        d = await req.gate.decide(
            req.role,
            "Read",
            {"file_path": ".env"},
            cwd=req.cwd,
            job_id=req.job_id,
            task_id=req.task_id,
        )
        assert not d.allow
        yield RunResult(
            True,
            "success",
            None,
            structured={"outcome": "completed", "summary": "ok without secrets"},
        )

    backend = MockBackend({(AgentRole.OPERATOR, "work"): snoop})
    async with Harness(tmp_path, backend) as h:
        await h.orch.chat("x")
        await h.until(lambda: EventKind.PERMISSION_DENIED in h.kinds())
        assert not h.pending("tool")


async def test_pause_requeues_and_resume_continues_session(tmp_path: Path) -> None:
    gate = asyncio.Event()

    async def slow(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield SessionStarted(f"sess-{n}")
        if req.resume is None:
            await gate.wait()  # blocks until paused (cancelled)
        yield RunResult(
            True, "success", f"sess-{n}", structured={"outcome": "completed", "summary": "done"}
        )

    backend = MockBackend({(AgentRole.OPERATOR, "work"): slow})
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: h.tasks(job_id).get("scaffold") == TaskStatus.IN_PROGRESS)
        await h.orch.pause_all()
        task = next(t for t in h.orch.board.tasks(job_id) if t.key == "scaffold")
        assert task.status == TaskStatus.READY and task.resumable and task.attempts == 0
        h.orch.resume_all()
        await h.until(lambda: h.tasks(job_id)["scaffold"] == TaskStatus.DONE)
        resumed = [r for r in backend.requests if r.purpose == "work" and r.resume]
        assert resumed and resumed[0].resume == "sess-1"
        assert "interrupted" in resumed[0].prompt


async def test_crash_recovery_requeues_in_progress(tmp_path: Path) -> None:
    store = Store(tmp_path / "state.db")
    bus = EventBus(store)
    orch = Orchestrator(
        make_config(tmp_path),
        store,
        bus,
        MockBackend(),
        NullNotifier(),
        worktrees_root=tmp_path / "worktrees",
    )
    job = await orch.new_job("x")
    from tests.conftest import make_graph

    orch.board.apply_plan(job.id, make_graph(("a", "engineer", [])))
    t = orch.board.tasks(job.id)[0]
    wt = tmp_path / "worktrees" / job.id / t.id
    wt.mkdir(parents=True)
    orch.board.start(t.id, worktree=str(wt), session_id="sess-crash")
    store.close()

    # "restart"
    store2 = Store(tmp_path / "state.db")
    orch2 = Orchestrator(
        make_config(tmp_path),
        store2,
        EventBus(store2),
        MockBackend(),
        NullNotifier(),
        worktrees_root=tmp_path / "worktrees",
    )
    orch2.recover()
    t2 = orch2.board.task(t.id)
    assert t2.status == TaskStatus.READY
    assert t2.resumable and t2.session_id == "sess-crash"
    assert t2.attempts == 0
    store2.close()


async def test_usage_limit_stops_work_and_waits_for_reset(tmp_path: Path) -> None:
    async def limited(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield SessionStarted("s")
        yield RateLimit(
            status="rejected",
            resets_at=time.time() + 3600,
            limit_type="five_hour",
            overage_status="allowed",
        )
        await asyncio.sleep(10)  # would keep going; the orchestrator must stop it
        yield RunResult(True, "success", "s", structured={"outcome": "completed", "summary": "x"})

    backend = MockBackend({(AgentRole.OPERATOR, "work"): limited})
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: EventKind.QUOTA_LIMITED in h.kinds())
        await h.until(lambda: h.tasks(job_id)["scaffold"] == TaskStatus.READY)
        assert h.orch.quota_until is not None
        await asyncio.sleep(0.2)
        assert h.tasks(job_id)["scaffold"] == TaskStatus.READY  # not re-dispatched
        assert any("usage limit" in t for t, _ in h.notifier.sent)


async def test_job_budget_pauses_job(tmp_path: Path) -> None:
    async with Harness(tmp_path, MockBackend(), per_job_usd=0.015) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: h.orch.board.job(job_id).status == JobStatus.PAUSED)
        assert any("allowance" in b for _, b in h.notifier.sent)


async def test_cancel_running_task(tmp_path: Path) -> None:
    async def forever(req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield SessionStarted("s")
        await asyncio.sleep(60)
        yield RunResult(True, "success", "s", structured={"outcome": "completed", "summary": "x"})

    backend = MockBackend({(AgentRole.OPERATOR, "work"): forever})
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: h.tasks(job_id).get("scaffold") == TaskStatus.IN_PROGRESS)
        tid = next(t.id for t in h.orch.board.tasks(job_id) if t.key == "scaffold")
        await h.orch.cancel_task(tid)
        assert h.tasks(job_id) == {"scaffold": TaskStatus.CANCELLED, "feature": TaskStatus.BLOCKED}
        h.orch.retry_task(tid)
        assert h.tasks(job_id)["scaffold"] in (TaskStatus.READY, TaskStatus.IN_PROGRESS)


@pytest.mark.parametrize("bad", [{"tasks": []}, {"spec": {}, "tasks": [{"key": "A B"}]}])
async def test_invalid_plan_is_rejected_back_to_planner(
    tmp_path: Path, bad: dict[str, object]
) -> None:
    backend = MockBackend(plan=bad)
    async with Harness(tmp_path, backend) as h:
        job_id = await h.orch.chat("x")
        await h.until(lambda: EventKind.AGENT_TOOL_RESULT in h.kinds())
        results = [e for e in h.store.events_since(0) if e.kind == EventKind.AGENT_TOOL_RESULT]
        assert results[0].data["is_error"] is True
        assert "plan rejected" in results[0].data["preview"]
        assert h.orch.board.tasks(job_id) == []


async def test_clear_finished_and_deleted_folder(tmp_path: Path) -> None:
    from crew.agents import git_ops

    async with Harness(tmp_path, MockBackend()) as h:
        job_id = await h.orch.chat("build a csv tool")
        await h.until(lambda: bool(h.pending("merge")))
        h.orch.approvals.resolve(str(h.pending("merge")[0]["id"]), True)
        await h.until(lambda: h.orch.board.job(job_id).status == JobStatus.DONE)

        # The user deletes the project folder, then writes to the old project.
        ws = Path(h.orch.board.job(job_id).path)
        git_ops.remove_tree(ws)
        assert not ws.exists()
        calls = len(h.backend.requests)
        await h.orch.chat("clear everything", job_id=job_id)
        replies = [e for e in h.orch.store.recent_events(50) if e.kind == EventKind.CHAT_PLANNER]
        assert "no longer exists" in str(replies[-1].data.get("text"))
        assert len(h.backend.requests) == calls  # no agent was started in a missing folder

        assert h.orch.clear_finished() == [job_id]
        snap = h.orch.snapshot()
        assert snap["jobs"] == [] and snap["tasks"] == []
        assert h.orch.clear_finished() == []  # idempotent
