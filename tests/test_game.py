from __future__ import annotations

from pathlib import Path

from crew.agents.mock_backend import MockBackend
from crew.board.models import JobStatus
from crew.events.models import EventKind
from crew.game import GameEngine, level_floor, level_for, rank_for
from tests.test_orchestrator_mock import Harness


def test_level_curve_and_ranks() -> None:
    assert [level_for(x) for x in (0, 99, 100, 299, 300, 600, 1000)] == [1, 1, 2, 2, 3, 4, 5]
    assert level_floor(3) == 300
    assert rank_for(1) == "Recruit" and rank_for(5) == "Commander" and rank_for(20) == "Legend"


async def test_mission_awards_xp_achievements_and_celebration(tmp_path: Path) -> None:
    async with Harness(tmp_path, MockBackend()) as h:
        job_id = await h.orch.chat("build a csv tool")
        await h.until(lambda: bool(h.pending("merge")))
        h.orch.approvals.resolve(str(h.pending("merge")[0]["id"]), True)
        await h.until(lambda: h.orch.board.job(job_id).status == JobStatus.DONE)
        await h.until(lambda: h.orch.snapshot()["game"]["missions"] == 1)

        prof = h.orch.snapshot()["game"]
        p = prof["players"]
        assert p["planner"]["xp"] >= 80  # the plan
        assert p["engineer"]["xp"] >= 150 + 50  # quest + first try + mission bonus
        assert p["operator"]["xp"] >= 40  # approved the engineer's work in review
        assert p["commander"]["xp"] >= 300
        unlocked = {a["id"] for a in prof["achievements"] if a["unlocked"]}
        assert {"first_mission", "flawless", "speedrun"} <= unlocked

        games = [e for e in h.orch.store.recent_events(500) if e.kind == EventKind.GAME]
        missions = [e for e in games if e.data.get("mission")]
        assert len(missions) == 1
        m = missions[0].data["mission"]
        assert m["quests"] == 2 and m["retries"] == 0 and m["xp"] > 0
        assert any(a["id"] == "first_mission" for a in missions[0].data["achievements"])
        assert any(t == "Achievement unlocked: First Launch" for t, _ in h.notifier.sent)


async def test_history_is_replayed_once(tmp_path: Path) -> None:
    async with Harness(tmp_path, MockBackend()) as h:
        job_id = await h.orch.chat("build a csv tool")
        await h.until(lambda: bool(h.pending("merge")))
        h.orch.approvals.resolve(str(h.pending("merge")[0]["id"]), True)
        await h.until(lambda: h.orch.board.job(job_id).status == JobStatus.DONE)
        await h.until(lambda: h.orch.snapshot()["game"]["missions"] == 1)
        live = h.orch.game.profile()

        # A fresh engine with no saved state rebuilds the same score from the event log...
        h.orch.store.kv_set("game", None)
        fresh = GameEngine(h.orch.store)
        fresh.catch_up()
        assert fresh.profile()["players"] == live["players"]
        # ...and catching up again adds nothing.
        fresh.catch_up()
        assert fresh.profile()["players"] == live["players"]


def test_banner_font_covers_every_banner_word() -> None:
    from crew.tui.widgets.game_fx import FONT

    for word in ("CREW", "MISSION COMPLETE", "TROPHIES", "LEVEL UP!"):
        missing = {c for c in word if c not in FONT}
        assert not missing, (word, missing)
