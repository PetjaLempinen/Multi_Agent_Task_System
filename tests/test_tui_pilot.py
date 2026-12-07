"""Drive the real Textual app against an in-process daemon on the mock backend."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import pytest
from textual.pilot import Pilot

from crew.agents.mock_backend import MockBackend
from crew.board.store import Store
from crew.daemon.client import DaemonClient
from crew.daemon.lifecycle import DaemonInfo
from crew.daemon.notify import NullNotifier
from crew.daemon.orchestrator import Orchestrator
from crew.daemon.server import DaemonServer
from crew.events.bus import EventBus
from crew.tui.app import CrewApp
from crew.tui.widgets.agent_card import AgentCard
from crew.tui.widgets.board import BoardPanel
from crew.tui.widgets.chat import ChatInput
from crew.tui.widgets.dialogs import ApprovalScreen
from tests.test_orchestrator_mock import make_config


@pytest.fixture
async def daemon(tmp_path: Path) -> AsyncIterator[tuple[Orchestrator, DaemonInfo]]:
    store = Store(tmp_path / "state.db")
    orch = Orchestrator(make_config(tmp_path), store, EventBus(store),
                        MockBackend(step_delay=0.05), NullNotifier(),
                        worktrees_root=tmp_path / "wt", tick_seconds=0.02)
    server = DaemonServer(orch, "tok")
    port = await server.start()
    loop = asyncio.create_task(orch.run_forever())
    yield orch, DaemonInfo(0, "127.0.0.1", port, "tok", 0)
    await orch.shutdown()
    loop.cancel()
    await asyncio.gather(loop, return_exceptions=True)
    await server.close()
    store.close()


def factory(info: DaemonInfo):  # type: ignore[no-untyped-def]
    async def make(since: int | None) -> DaemonClient:
        c = DaemonClient(info)
        await c.connect(since)
        return c

    return make


async def wait_for(pilot: Pilot[None], pred: Callable[[], bool], timeout: float = 20) -> None:
    for _ in range(int(timeout / 0.05)):
        if pred():
            return
        await pilot.pause(0.05)
    raise AssertionError("condition not met in TUI")


@pytest.mark.parametrize("size", [(80, 24), (160, 45)])
async def test_full_job_from_the_dashboard(daemon: tuple[Orchestrator, DaemonInfo],
                                           size: tuple[int, int]) -> None:
    orch, info = daemon
    app = CrewApp(client_factory=factory(info))
    async with app.run_test(size=size) as pilot:
        await wait_for(pilot, lambda: app.connection == "connected")
        narrow = size[0] < 120
        assert app.screen.has_class("-narrow") is narrow

        # Type a request (letters must go to the input, not trigger shortcuts like q/p/a).
        chat = app.query_one(ChatInput)
        chat.focus()
        await pilot.press(*"build a quick parser")
        assert chat.text == "build a quick parser"
        await pilot.press("enter")
        await wait_for(pilot, lambda: app.state.current_job is not None)
        await wait_for(pilot, lambda: len(app.state.tasks) == 2)

        # Board shows the tasks; agent cards come alive.
        if narrow:
            await pilot.press("escape", "2")
            assert app.screen.has_class("pane-board")
        board = app.query_one(BoardPanel)
        await wait_for(pilot, lambda: board.table.row_count == 2)

        # Merge approval: press a, approve in the dialog.
        await wait_for(pilot, lambda: bool(app.state.approvals), timeout=30)
        assert "approval" in str(app.query_one("#status").render())
        app.query_one("#task-table").focus()
        await pilot.press("a")
        await wait_for(pilot, lambda: isinstance(app.screen, ApprovalScreen))
        await pilot.press("a")
        job_id = app.state.current_job
        assert job_id
        await wait_for(pilot, lambda: app.state.jobs[job_id].get("status") == "done")
        assert orch.board.job(job_id).status.value == "done"
        assert app.state.agents["operator"]["output_tokens"] > 0

        # Diff dialog opens for the selected task (empty after merge) and closes.
        await pilot.press("d")
        await pilot.pause(0.3)
        await pilot.press("escape")

        # Quit the UI: the daemon keeps running.
        await pilot.press("q")
    assert not orch._stopping


async def test_reopening_restores_state(daemon: tuple[Orchestrator, DaemonInfo]) -> None:
    orch, info = daemon
    job_id = await orch.chat("make a widget")
    for _ in range(400):
        if orch.approvals.list():
            break
        await asyncio.sleep(0.05)
    app = CrewApp(client_factory=factory(info))
    async with app.run_test(size=(140, 40)) as pilot:
        await wait_for(pilot, lambda: app.connection == "connected")
        await pilot.pause(0.3)
        assert app.state.current_job == job_id
        assert {t["status"] for t in app.state.tasks.values()} == {"done"}
        assert app.state.approvals
        assert app.state.chat.get(job_id)  # chat history replayed
        cards = {c.role: c.data for c in app.query(AgentCard)}
        assert cards["engineer"]["cost_usd"] > 0


async def test_pause_key_and_slash_commands(daemon: tuple[Orchestrator, DaemonInfo]) -> None:
    orch, info = daemon
    app = CrewApp(client_factory=factory(info))
    async with app.run_test(size=(140, 40)) as pilot:
        await wait_for(pilot, lambda: app.connection == "connected")
        app.query_one("#task-table").focus()
        await pilot.press("p")
        await wait_for(pilot, lambda: orch.paused)
        await wait_for(pilot, lambda: app.state.paused)
        assert "PAUSED" in str(app.query_one("#status").render())
        await pilot.press("p")
        await wait_for(pilot, lambda: not orch.paused)

        chat = app.query_one(ChatInput)
        chat.focus()
        await pilot.press(*"/new C:/tmp/somewhere", "enter")
        assert app.new_job_mode and app.new_job_path
        await pilot.press(*"/help", "enter")
        await pilot.press("escape")
        await pilot.press("f")
        await pilot.press(*"planner")
        assert app.query_one("#activity").filter_text == "planner"  # type: ignore[attr-defined]
