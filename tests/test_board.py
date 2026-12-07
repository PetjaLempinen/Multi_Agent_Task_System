from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from crew.board.board import Board, InvalidTransition, backoff_seconds
from crew.board.models import JobStatus, Spec, TaskDraft, TaskGraph, TaskStatus, utcnow
from crew.events.bus import EventBus
from crew.events.models import EventKind
from tests.conftest import make_graph


def _ids(board: Board, job_id: str) -> dict[str, str]:
    return {t.key: t.id for t in board.tasks(job_id)}


def _status(board: Board, task_id: str) -> TaskStatus:
    return board.task(task_id).status


def test_plan_creates_ready_and_backlog(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "build it")
    board.apply_plan(job.id, make_graph(("a", "engineer", []), ("b", "operator", ["a"])))
    ids = _ids(board, job.id)
    assert _status(board, ids["a"]) == TaskStatus.READY
    assert _status(board, ids["b"]) == TaskStatus.BACKLOG
    assert board.job(job.id).status == JobStatus.ACTIVE
    assert board.job(job.id).spec is not None


def test_done_promotes_dependents(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(
        job.id,
        make_graph(("a", "engineer", []), ("b", "engineer", []), ("c", "operator", ["a", "b"])),
    )
    ids = _ids(board, job.id)
    for key in ("a", "b"):
        board.start(ids[key])
        board.transition(ids[key], TaskStatus.REVIEW)
    board.transition(ids["a"], TaskStatus.DONE)
    assert _status(board, ids["c"]) == TaskStatus.BACKLOG
    board.transition(ids["b"], TaskStatus.DONE)
    assert _status(board, ids["c"]) == TaskStatus.READY


def test_failed_dependency_blocks_then_retry_unblocks(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(
        job.id,
        make_graph(("a", "engineer", []), ("b", "operator", ["a"]), ("c", "operator", ["b"])),
    )
    ids = _ids(board, job.id)
    board.start(ids["a"])
    board.transition(ids["a"], TaskStatus.FAILED, "boom")
    assert _status(board, ids["b"]) == TaskStatus.BLOCKED
    assert _status(board, ids["c"]) == TaskStatus.BLOCKED  # transitively
    board.retry(ids["a"])
    assert _status(board, ids["a"]) == TaskStatus.READY
    assert _status(board, ids["b"]) == TaskStatus.BACKLOG
    assert _status(board, ids["c"]) == TaskStatus.BACKLOG


def test_retry_with_backoff_then_give_up(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "engineer", [])), max_attempts=2)
    tid = _ids(board, job.id)["a"]
    now = utcnow()

    board.start(tid)
    t = board.fail_attempt(tid, "tests failed", base_backoff=10, max_backoff=100, now=now)
    assert t.status == TaskStatus.READY
    assert t.not_before == now + timedelta(seconds=10)
    assert board.ready_tasks(now=now) == []  # still backing off
    assert [x.id for x in board.ready_tasks(now=now + timedelta(seconds=11))] == [tid]

    board.start(tid)
    t = board.fail_attempt(tid, "still failing", base_backoff=10, max_backoff=100, now=now)
    assert t.status == TaskStatus.FAILED
    assert t.attempts == 2
    assert t.error == "still failing"


def test_backoff_is_exponential_and_capped() -> None:
    assert [backoff_seconds(n, 15, 100) for n in range(5)] == [0, 15, 30, 60, 100]


def test_ready_tasks_order_by_priority(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(
        job.id,
        make_graph(
            ("low", "engineer", []),
            ("high", "engineer", []),
            ("op", "operator", []),
            priority={"high": 0, "low": 3},
        ),
    )
    from crew.config.models import AgentRole

    keys = [t.key for t in board.ready_tasks(assignee=AgentRole.ENGINEER)]
    assert keys == ["high", "low"]


def test_paused_job_tasks_not_ready(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "engineer", [])))
    board.set_job_status(job.id, JobStatus.PAUSED)
    assert board.ready_tasks() == []
    board.set_job_status(job.id, JobStatus.ACTIVE)
    assert len(board.ready_tasks()) == 1


def test_requeue_does_not_consume_attempt(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "engineer", [])))
    tid = _ids(board, job.id)["a"]
    board.start(tid)
    assert board.task(tid).attempts == 1
    t = board.requeue(tid, "daemon restarted")
    assert t.status == TaskStatus.READY and t.attempts == 0


def test_invalid_transition_raises(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "engineer", [])))
    tid = _ids(board, job.id)["a"]
    with pytest.raises(InvalidTransition):
        board.transition(tid, TaskStatus.DONE)


def test_replan_updates_adds_and_cancels(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "engineer", []), ("b", "operator", ["a"])))
    ids = _ids(board, job.id)
    board.start(ids["a"])  # running tasks are left alone by a re-plan
    board.apply_plan(job.id, make_graph(("a", "engineer", []), ("c", "operator", ["a"])))
    after = {t.key: t for t in board.tasks(job.id)}
    assert after["a"].status == TaskStatus.IN_PROGRESS
    assert after["b"].status == TaskStatus.CANCELLED
    assert after["c"].status == TaskStatus.BACKLOG
    assert after["c"].depends_on == [ids["a"]]


def test_job_settled(board: Board) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "operator", [])))
    tid = _ids(board, job.id)["a"]
    assert not board.job_settled(job.id)
    board.start(tid)
    board.transition(tid, TaskStatus.DONE)
    assert board.job_settled(job.id)
    assert board.progress(job.id)["done"] == 1


# --- plan validation ---------------------------------------------------------


def _draft(key: str, deps: list[str]) -> TaskDraft:
    return TaskDraft(
        key=key,
        title=f"task {key}",
        description="d",
        assignee="engineer",
        depends_on=deps,
        definition_of_done=["x"],
    )


def test_graph_rejects_cycles() -> None:
    with pytest.raises(ValidationError, match="cycle"):
        TaskGraph(
            spec=Spec(goal="g", acceptance_criteria=["c"]),
            tasks=[_draft("a", ["b"]), _draft("b", ["a"])],
        )


def test_graph_rejects_unknown_dependency() -> None:
    with pytest.raises(ValidationError, match="unknown"):
        TaskGraph(spec=Spec(goal="g", acceptance_criteria=["c"]), tasks=[_draft("a", ["zz"])])


def test_graph_rejects_duplicate_keys() -> None:
    with pytest.raises(ValidationError, match="unique"):
        TaskGraph(
            spec=Spec(goal="g", acceptance_criteria=["c"]), tasks=[_draft("a", []), _draft("a", [])]
        )


# --- events ------------------------------------------------------------------


def test_every_change_is_an_event_and_replayable(board: Board, tmp_path: Path) -> None:
    job = board.create_job("demo", "/tmp/demo", "x")
    board.apply_plan(job.id, make_graph(("a", "engineer", [])))
    events = board.store.events_since(0)
    kinds = [e.kind for e in events]
    assert kinds[0] == EventKind.JOB_CREATED
    assert EventKind.TASK_CREATED in kinds
    assert EventKind.TASK_STATUS in kinds
    assert [e.id for e in events] == sorted(e.id for e in events if e.id is not None)
    later = board.store.events_since(events[2].id or 0)
    assert later == events[3:]
    audit_files = list((tmp_path / "logs").glob("*.jsonl"))
    assert audit_files and len(audit_files[0].read_text().splitlines()) == len(events)


async def test_subscribers_receive_events(board: Board, bus: EventBus) -> None:
    sub = bus.subscribe()
    board.create_job("demo", "/tmp/demo", "x")
    ev = await asyncio.wait_for(sub.get(), 1)
    assert ev is not None and ev.kind == EventKind.JOB_CREATED
    sub.close()


async def test_slow_subscriber_is_dropped(bus: EventBus) -> None:
    sub = bus.subscribe(maxsize=2)
    for i in range(5):
        bus.emit(EventKind.NOTICE, message=f"n{i}")
    assert sub.lagged
    assert await sub.get() is None  # signals "reconnect and replay"


async def test_scratch_dir_is_never_committed(tmp_path: Path) -> None:
    from crew.agents import git_ops

    repo = tmp_path / "r"
    await git_ops.ensure_repo(repo)
    await git_ops.ensure_repo(repo)  # idempotent
    (repo / ".crew-tmp").mkdir()
    (repo / ".crew-tmp" / "junk.txt").write_text("x")
    (repo / "real.txt").write_text("y")
    assert await git_ops.commit_all(repo, "c") is not None
    files = (await git_ops.git(repo, "ls-files")).out.split()
    assert "real.txt" in files and not any(f.startswith(".crew-tmp") for f in files)
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert exclude.count(".crew-tmp/") == 1
