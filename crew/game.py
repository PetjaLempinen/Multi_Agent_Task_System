"""crew's game layer: XP, levels, ranks, achievements and streaks.

Everything is derived from the append-only event log, so it is deterministic, survives
restarts, and old history counts too (the engine replays events it has not seen yet).
Rewards are announced as GAME events, which the dashboard turns into toasts, level-up
flashes and the mission-complete celebration.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from crew.board.store import Store
from crew.events.models import Event, EventKind

log = logging.getLogger(__name__)

PLAYERS = ("commander", "planner", "operator", "engineer")

CLASS_NAME = {
    "commander": "Commander",
    "planner": "Strategist",
    "operator": "Guardian",
    "engineer": "Builder",
}
COMMANDER_RANKS = (
    (1, "Recruit"),
    (3, "Captain"),
    (5, "Commander"),
    (8, "Admiral"),
    (12, "Legend"),
)

# XP rules -------------------------------------------------------------------------------
XP_QUEST_DONE = 100
XP_FIRST_TRY_BONUS = 50
XP_PER_TEST = 2
XP_TEST_CAP = 60
XP_REVIEW_APPROVED = 40
XP_REVIEW_CAUGHT = 25
XP_PLAN = 80
XP_REPLAN = 30
XP_MISSION_COMMANDER = 300
XP_MISSION_PARTY = 50
XP_APPROVAL = 5


@dataclass(frozen=True)
class Achievement:
    id: str
    icon: str
    name: str
    desc: str


ACHIEVEMENTS: tuple[Achievement, ...] = (
    Achievement("first_mission", "🚀", "First Launch", "Ship your first mission"),
    Achievement("flawless", "💎", "Flawless", "Ship a mission with zero retries"),
    Achievement("speedrun", "⚡", "Speedrun", "Ship a mission in under 15 minutes"),
    Achievement("test_titan", "🧪", "Test Titan", "50+ passing tests in one quest"),
    Achievement("sharp_eye", "🦅", "Sharp Eye", "QA sends work back and it gets fixed"),
    Achievement("comeback", "🔁", "Comeback", "A failed quest is completed after all"),
    Achievement("night_owl", "🦉", "Night Owl", "Ship a mission between 00:00 and 05:00"),
    Achievement("on_fire", "🔥", "On Fire", "Ship missions on 3 days in a row"),
    Achievement("gatekeeper", "🛡", "Gatekeeper", "Answer 10 approval requests"),
    Achievement("veteran", "🎖", "Veteran", "Ship 5 missions"),
    Achievement("big_plan", "🗺", "Grand Strategy", "A plan with 6+ quests"),
    Achievement("legend", "👑", "Living Legend", "Reach Commander level 12"),
)
ACH_BY_ID = {a.id: a for a in ACHIEVEMENTS}


def level_for(xp: int) -> int:
    """Level n needs 50*n*(n-1) XP: 0, 100, 300, 600, 1000, 1500 ..."""
    level = 1
    while xp >= 50 * (level + 1) * level:
        level += 1
    return level


def level_floor(level: int) -> int:
    return 50 * level * (level - 1)


def rank_for(level: int) -> str:
    title = COMMANDER_RANKS[0][1]
    for need, name in COMMANDER_RANKS:
        if level >= need:
            title = name
    return title


def _empty_state() -> dict[str, Any]:
    return {
        "last_event_id": 0,
        "xp": {p: 0 for p in PLAYERS},
        "achievements": {},
        "ship_days": [],
        "missions": 0,
        "approvals": 0,
        "planned_jobs": [],
        "rejected_tasks": [],
        "failed_tasks": [],
        "job_xp": {},
        "job_started": {},
        "job_retries": {},
        "job_quests": {},
    }


class GameEngine:
    KV = "game"

    def __init__(self, store: Store, publish: Any = None) -> None:
        """`publish(kind, job_id=..., **data)` emits GAME events; None = silent."""
        self.store = store
        self.publish = publish
        self.state: dict[str, Any] = _empty_state() | (store.kv_get(self.KV) or {})
        for p in PLAYERS:
            self.state["xp"].setdefault(p, 0)

    # ----------------------------------------------------------------- public

    def catch_up(self) -> int:
        """Process events not seen yet (first run: the whole history), without fanfare."""
        n = 0
        after = int(self.state["last_event_id"])
        while True:
            batch = self.store.events_since(after, limit=2000)
            if not batch:
                break
            for ev in batch:
                self._handle(ev, announce=False)
                after = int(ev.id or after)
                n += 1
        self._save()
        return n

    def on_event(self, ev: Event) -> None:
        if ev.kind == EventKind.GAME or not ev.id or ev.id <= self.state["last_event_id"]:
            return
        try:
            self._handle(ev, announce=self.publish is not None)
        except Exception:  # the game must never disturb real work
            log.exception("game engine failed on event %s", ev.id)
        self._save()

    def profile(self) -> dict[str, Any]:
        players = {}
        for p in PLAYERS:
            xp = int(self.state["xp"].get(p, 0))
            lvl = level_for(xp)
            players[p] = {
                "xp": xp,
                "level": lvl,
                "into": xp - level_floor(lvl),
                "need": level_floor(lvl + 1) - level_floor(lvl),
                "title": rank_for(lvl) if p == "commander" else CLASS_NAME[p],
            }
        unlocked = self.state["achievements"]
        return {
            "players": players,
            "achievements": [
                {"id": a.id, "icon": a.icon, "name": a.name, "desc": a.desc,
                 "unlocked": unlocked.get(a.id)}
                for a in ACHIEVEMENTS
            ],
            "unlocked": len(unlocked),
            "total": len(ACHIEVEMENTS),
            "missions": self.state["missions"],
            "streak": self._streak(),
        }

    # ----------------------------------------------------------------- rules

    def _handle(self, ev: Event, *, announce: bool) -> None:
        self.state["last_event_id"] = int(ev.id or 0)
        d = ev.data
        job = ev.job_id
        rewards: list[tuple[str, int, str]] = []
        unlocks: list[str] = []
        mission: dict[str, Any] | None = None

        if ev.kind == EventKind.JOB_CREATED and job:
            self.state["job_started"][job] = ev.ts.isoformat()

        elif ev.kind == EventKind.TASK_CREATED and job:
            self.state["job_quests"][job] = self.state["job_quests"].get(job, 0) + 1
            if self.state["job_quests"][job] >= 6:
                unlocks.append("big_plan")

        elif ev.kind == EventKind.JOB_UPDATED and job and d.get("status") == "active":
            if "plan" in str(d.get("reason") or ""):
                if job in self.state["planned_jobs"]:
                    rewards.append(("planner", XP_REPLAN, "re-planned the mission"))
                else:
                    self.state["planned_jobs"].append(job)
                    rewards.append(("planner", XP_PLAN, "drew up the battle plan"))

        elif ev.kind == EventKind.TASK_STATUS and ev.task_id:
            old, new = d.get("old"), d.get("new")
            task = self.store.get_task(ev.task_id)
            who = str(task.assignee.value if task else "engineer")
            if new == "done":
                title = task.title if task else ev.task_id
                rewards.append((who, XP_QUEST_DONE, f"completed '{title}'"))
                if task and task.attempts <= 1:
                    rewards.append((who, XP_FIRST_TRY_BONUS, "first-try bonus"))
                tests = int((task.result.tests_passed if task and task.result else 0) or 0)
                if tests:
                    rewards.append((who, min(tests * XP_PER_TEST, XP_TEST_CAP),
                                    f"{tests} tests passing"))
                if tests >= 50:
                    unlocks.append("test_titan")
                if old == "review":
                    rewards.append(("operator", XP_REVIEW_APPROVED, "approved the work"))
                if ev.task_id in self.state["rejected_tasks"]:
                    unlocks.append("sharp_eye")
                if ev.task_id in self.state["failed_tasks"]:
                    unlocks.append("comeback")
            elif old == "review" and new in ("ready", "backlog", "failed", "blocked"):
                rewards.append(("operator", XP_REVIEW_CAUGHT, "caught a problem in review"))
                if ev.task_id not in self.state["rejected_tasks"]:
                    self.state["rejected_tasks"].append(ev.task_id)
            if old == "in_progress" and new in ("ready", "failed"):
                if job:
                    self.state["job_retries"][job] = self.state["job_retries"].get(job, 0) + 1
                if new == "failed" and ev.task_id not in self.state["failed_tasks"]:
                    self.state["failed_tasks"].append(ev.task_id)

        elif ev.kind == EventKind.APPROVAL_RESOLVED:
            self.state["approvals"] += 1
            rewards.append(("commander", XP_APPROVAL, "made a command decision"))
            if self.state["approvals"] >= 10:
                unlocks.append("gatekeeper")

        elif ev.kind == EventKind.JOB_UPDATED and job and d.get("status") == "done":
            mission = self._mission_complete(ev, rewards, unlocks)

        # apply ------------------------------------------------------------------
        before = {p: level_for(self.state["xp"][p]) for p in PLAYERS}
        for who, xp, _ in rewards:
            if who in self.state["xp"]:
                self.state["xp"][who] += xp
                if job:
                    self.state["job_xp"][job] = self.state["job_xp"].get(job, 0) + xp
        if level_for(self.state["xp"]["commander"]) >= 12:
            unlocks.append("legend")
        new_achievements = [
            a for a in dict.fromkeys(unlocks) if a not in self.state["achievements"]
        ]
        for a in new_achievements:
            self.state["achievements"][a] = ev.ts.isoformat()
        level_ups = [
            (p, level_for(self.state["xp"][p])) for p in PLAYERS
            if level_for(self.state["xp"][p]) > before[p]
        ]
        if mission is not None and job:
            mission["xp"] = self.state["job_xp"].get(job, 0)

        if not announce or self.publish is None:
            return
        if not (rewards or new_achievements or mission):
            return
        self.publish(
            EventKind.GAME,
            job_id=job,
            task_id=ev.task_id,
            rewards=[{"who": w, "xp": x, "why": r} for w, x, r in rewards],
            level_ups=[{"who": p, "level": lv, "title": self._title(p, lv)} for p, lv in level_ups],
            achievements=[
                {"id": a, "icon": ACH_BY_ID[a].icon, "name": ACH_BY_ID[a].name,
                 "desc": ACH_BY_ID[a].desc}
                for a in new_achievements
            ],
            mission=mission,
            profile=self.profile(),
        )

    def _mission_complete(
        self, ev: Event, rewards: list[tuple[str, int, str]], unlocks: list[str]
    ) -> dict[str, Any]:
        job = ev.job_id or ""
        self.state["missions"] += 1
        rewards.append(("commander", XP_MISSION_COMMANDER, "shipped a mission"))
        for p in ("planner", "operator", "engineer"):
            rewards.append((p, XP_MISSION_PARTY, "mission bonus"))
        local = ev.ts.astimezone()
        day = local.date().isoformat()
        if day not in self.state["ship_days"]:
            self.state["ship_days"].append(day)
        unlocks.append("first_mission")
        retries = int(self.state["job_retries"].get(job, 0))
        if retries == 0:
            unlocks.append("flawless")
        started = self.state["job_started"].get(job)
        minutes = None
        if started:
            minutes = (ev.ts - datetime.fromisoformat(started)).total_seconds() / 60
            if minutes < 15:
                unlocks.append("speedrun")
        if local.hour < 5:
            unlocks.append("night_owl")
        if self._streak() >= 3:
            unlocks.append("on_fire")
        if self.state["missions"] >= 5:
            unlocks.append("veteran")
        quests = self.store.list_tasks(job)
        return {
            "job_id": job,
            "quests": sum(1 for t in quests if t.status.value == "done"),
            "retries": retries,
            "minutes": round(minutes, 1) if minutes is not None else None,
            "tests": sum(int(t.result.tests_passed or 0) for t in quests if t.result),
        }

    # ----------------------------------------------------------------- helpers

    def _streak(self) -> int:
        days = sorted({date.fromisoformat(d) for d in self.state["ship_days"]}, reverse=True)
        if not days:
            return 0
        today = datetime.now().date()
        if days[0] < today - timedelta(days=1):
            return 0
        streak, cur = 1, days[0]
        for d in days[1:]:
            if d == cur - timedelta(days=1):
                streak, cur = streak + 1, d
            else:
                break
        return streak

    @staticmethod
    def _title(player: str, level: int) -> str:
        return rank_for(level) if player == "commander" else CLASS_NAME[player]

    def _save(self) -> None:
        self.store.kv_set(self.KV, self.state)
