from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from crew.board.board import Board
from crew.board.models import Spec, TaskDraft, TaskGraph
from crew.board.store import Store
from crew.events.audit import AuditLog
from crew.events.bus import EventBus


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CREW_HOME", str(tmp_path / "crew-home"))


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    s = Store(tmp_path / "state.db")
    yield s
    s.close()


@pytest.fixture
def bus(store: Store, tmp_path: Path) -> EventBus:
    return EventBus(store, AuditLog(tmp_path / "logs"))


@pytest.fixture
def board(store: Store, bus: EventBus) -> Board:
    return Board(store, bus)


def make_graph(
    *drafts: tuple[str, str, list[str]], priority: dict[str, int] | None = None
) -> TaskGraph:
    """drafts: (key, assignee, depends_on)."""
    priority = priority or {}
    return TaskGraph(
        spec=Spec(goal="test goal", acceptance_criteria=["it works"]),
        tasks=[
            TaskDraft(
                key=key,
                title=f"task {key}",
                description=f"do {key}",
                assignee=assignee,  # type: ignore[arg-type]
                priority=priority.get(key, 2),
                depends_on=deps,
                definition_of_done=[f"{key} done"],
            )
            for key, assignee, deps in drafts
        ],
    )
