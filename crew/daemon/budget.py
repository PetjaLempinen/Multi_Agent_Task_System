"""Spend tracking and caps (API-equivalent USD; measures subscription usage, nothing is billed)."""

from __future__ import annotations

from datetime import datetime

from crew.board.models import utcnow
from crew.board.store import Store
from crew.config.models import BudgetConfig
from crew.events.bus import EventBus
from crew.events.models import Event, EventKind


class Budget:
    def __init__(self, store: Store, bus: EventBus, config: BudgetConfig) -> None:
        self.store = store
        self.bus = bus
        self.config = config

    @staticmethod
    def _day_key(now: datetime | None = None) -> str:
        return f"spend:day:{(now or utcnow()).astimezone():%Y-%m-%d}"

    def spent_today(self) -> float:
        return float(self.store.kv_get(self._day_key(), 0.0))

    def spent_job(self, job_id: str) -> float:
        return float(self.store.kv_get(f"spend:job:{job_id}", 0.0))

    def add(self, job_id: str | None, usd: float) -> None:
        if usd == 0:
            return
        day = self._day_key()
        self.store.kv_set(day, max(0.0, self.spent_today() + usd))
        if job_id:
            self.store.kv_set(f"spend:job:{job_id}", max(0.0, self.spent_job(job_id) + usd))
        self.bus.publish(Event(kind=EventKind.BUDGET, job_id=job_id, data=self.snapshot(job_id)))

    def job_left(self, job_id: str) -> float:
        return self.config.per_job_usd - self.spent_job(job_id)

    def day_left(self) -> float:
        return self.config.per_day_usd - self.spent_today()

    def run_cap(self, job_id: str) -> float:
        """max_budget_usd for one agent run."""
        return max(0.0, min(self.config.per_task_usd, self.job_left(job_id), self.day_left()))

    def snapshot(self, job_id: str | None = None) -> dict[str, float]:
        snap = {
            "day_spent": round(self.spent_today(), 4),
            "day_cap": self.config.per_day_usd,
        }
        if job_id:
            snap["job_spent"] = round(self.spent_job(job_id), 4)
            snap["job_cap"] = self.config.per_job_usd
        return snap
