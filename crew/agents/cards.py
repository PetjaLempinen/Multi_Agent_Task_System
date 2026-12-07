"""Live status of each agent (what the TUI's agent cards show)."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from crew.board.models import utcnow
from crew.config.models import AgentRole, CrewConfig
from crew.events.bus import EventBus
from crew.events.models import EventKind


class AgentState(StrEnum):
    IDLE = "idle"
    THINKING = "thinking"
    TOOL = "running tool"
    WAITING = "waiting"
    PAUSED = "paused"
    ERROR = "error"


class AgentCard(BaseModel):
    role: AgentRole
    model: str
    state: AgentState = AgentState.IDLE
    task_id: str | None = None
    detail: str = ""
    active_runs: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0  # API-equivalent, all time
    updated_at: datetime = Field(default_factory=utcnow)


class AgentCards:
    def __init__(self, bus: EventBus, config: CrewConfig) -> None:
        self.bus = bus
        saved = bus.store.kv_get("agent_cards", {}) or {}
        self.cards: dict[AgentRole, AgentCard] = {}
        for role in AgentRole:
            card = AgentCard(role=role, model=config.agent(role).model)
            prev = saved.get(role.value) or {}
            card.input_tokens = int(prev.get("input_tokens", 0))
            card.output_tokens = int(prev.get("output_tokens", 0))
            card.cost_usd = float(prev.get("cost_usd", 0.0))
            self.cards[role] = card

    def _persist(self) -> None:
        self.bus.store.kv_set(
            "agent_cards",
            {
                r.value: {
                    "input_tokens": c.input_tokens,
                    "output_tokens": c.output_tokens,
                    "cost_usd": c.cost_usd,
                }
                for r, c in self.cards.items()
            },
        )

    def set(
        self,
        role: AgentRole,
        state: AgentState,
        *,
        task_id: str | None = None,
        detail: str | None = None,
        job_id: str | None = None,
    ) -> None:
        card = self.cards[role]
        changed = (state, task_id, detail) != (card.state, card.task_id, card.detail)
        card.state = state
        card.task_id = task_id
        if detail is not None:
            card.detail = detail
        card.updated_at = utcnow()
        if changed:
            self.bus.emit(
                EventKind.AGENT_STATE,
                agent=role.value,
                job_id=job_id,
                task_id=task_id,
                state=state.value,
                detail=card.detail,
                active_runs=card.active_runs,
            )

    def run_started(self, role: AgentRole) -> None:
        self.cards[role].active_runs += 1

    def run_finished(self, role: AgentRole) -> None:
        card = self.cards[role]
        card.active_runs = max(0, card.active_runs - 1)
        if card.active_runs == 0:
            self.set(role, AgentState.IDLE, task_id=None)

    def add_usage(
        self,
        role: AgentRole,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        *,
        job_id: str | None = None,
        task_id: str | None = None,
    ) -> None:
        card = self.cards[role]
        card.input_tokens += input_tokens
        card.output_tokens += output_tokens
        card.cost_usd = max(0.0, card.cost_usd + cost_usd)
        self._persist()
        self.bus.emit(
            EventKind.AGENT_USAGE,
            agent=role.value,
            job_id=job_id,
            task_id=task_id,
            input_tokens=card.input_tokens,
            output_tokens=card.output_tokens,
            cost_usd=round(card.cost_usd, 4),
        )

    def snapshot(self) -> list[dict[str, object]]:
        return [c.model_dump(mode="json") for c in self.cards.values()]
