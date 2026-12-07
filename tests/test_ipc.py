"""Daemon server <-> client over a real localhost WebSocket."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

from crew.agents.mock_backend import MockBackend
from crew.board.models import TaskStatus
from crew.board.store import Store
from crew.daemon.client import DaemonClient, DaemonError
from crew.daemon.lifecycle import DaemonInfo
from crew.daemon.notify import NullNotifier
from crew.daemon.orchestrator import Orchestrator
from crew.daemon.server import DaemonServer
from crew.events.bus import EventBus
from crew.events.models import Event, EventKind
from tests.test_orchestrator_mock import make_config

TOKEN = "test-token"


@pytest.fixture
async def daemon(tmp_path: Path) -> AsyncIterator[tuple[Orchestrator, DaemonInfo]]:
    store = Store(tmp_path / "state.db")
    orch = Orchestrator(
        make_config(tmp_path),
        store,
        EventBus(store),
        MockBackend(),
        NullNotifier(),
        worktrees_root=tmp_path / "wt",
        tick_seconds=0.01,
    )
    server = DaemonServer(orch, TOKEN)
    port = await server.start()
    loop = asyncio.create_task(orch.run_forever())
    yield orch, DaemonInfo(pid=0, host="127.0.0.1", port=port, token=TOKEN, started_at=0)
    await orch.shutdown()
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    await server.close()
    store.close()


async def test_bad_token_is_refused(daemon: tuple[Orchestrator, DaemonInfo]) -> None:
    _, info = daemon
    async with connect(info.url) as ws:
        await ws.send(json.dumps({"type": "hello", "token": "wrong"}))
        assert json.loads(await ws.recv()) == {"type": "bye", "reason": "unauthorized"}
    with pytest.raises(DaemonError, match="refused"):
        await DaemonClient(DaemonInfo(0, info.host, info.port, "wrong", 0)).connect()


async def test_chat_streams_events_and_commands_work(
    daemon: tuple[Orchestrator, DaemonInfo],
) -> None:
    orch, info = daemon
    client = DaemonClient(info)
    await client.connect()
    seen: list[Event] = []
    client.on_event(seen.append)
    try:
        res = await client.command("chat", text="make a thing")
        job_id = res["job_id"]
        for _ in range(500):
            if any(e.kind == EventKind.APPROVAL_REQUESTED for e in seen):
                break
            await asyncio.sleep(0.02)
        kinds = {e.kind for e in seen}
        assert {EventKind.CHAT_USER, EventKind.TASK_STATUS, EventKind.AGENT_TOOL_CALL} <= kinds
        ids = [e.id for e in seen]
        assert ids == sorted(ids) and len(ids) == len(set(ids))  # ordered, no duplicates

        snap = await client.command("status")
        assert snap["approvals"] and snap["approvals"][0]["kind"] == "merge"
        await client.command("approve", id=snap["approvals"][0]["id"], approve=True)
        for _ in range(300):
            if orch.board.job(job_id).status.value == "done":
                break
            await asyncio.sleep(0.02)
        assert orch.board.job(job_id).status.value == "done"

        with pytest.raises(DaemonError, match="unknown command"):
            await client.command("explode")
        with pytest.raises(DaemonError, match="empty"):
            await client.command("chat", text="  ")
        task_id = orch.board.tasks(job_id)[0].id
        assert (await client.command("diff", task_id=task_id))["diff"] == ""  # merged
        assert orch.board.task(task_id).status == TaskStatus.DONE
    finally:
        await client.close()


async def test_reconnect_replays_only_missed_events(
    daemon: tuple[Orchestrator, DaemonInfo],
) -> None:
    orch, info = daemon
    first = DaemonClient(info)
    await first.connect()
    orch.bus.emit(EventKind.NOTICE, message="one")
    await asyncio.sleep(0.1)
    last = orch.store.last_event_id()
    await first.close()

    orch.bus.emit(EventKind.NOTICE, message="two (while disconnected)")
    second = DaemonClient(info)
    got: list[Event] = []
    second.on_event(got.append)
    await second.connect(since=last)
    await asyncio.sleep(0.2)
    await second.close()
    assert [e.data.get("message") for e in got] == ["two (while disconnected)"]
