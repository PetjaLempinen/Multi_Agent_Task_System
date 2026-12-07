"""Pending approvals (answered from the TUI) and the permission gate agents run through."""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from crew.agents.backend import GateDecision
from crew.agents.cards import AgentCards, AgentState
from crew.agents.policy import Policy, Tier
from crew.board.models import utcnow
from crew.config.models import AgentRole
from crew.daemon.notify import Notifier
from crew.events.bus import EventBus
from crew.events.models import EventKind


@dataclass
class Pending:
    id: str
    kind: str  # "tool" or "merge"
    label: str
    reason: str
    agent: str | None
    job_id: str | None
    task_id: str | None
    created_at: str
    future: asyncio.Future[bool] = field(repr=False)
    detail: str = ""  # the full command / path / URL, shown untruncated to the user

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "label": self.label,
            "reason": self.reason,
            "agent": self.agent,
            "job_id": self.job_id,
            "task_id": self.task_id,
            "created_at": self.created_at,
            "detail": self.detail,
        }


class ApprovalManager:
    def __init__(self, bus: EventBus, notifier: Notifier) -> None:
        self.bus = bus
        self.notifier = notifier
        self.pending: dict[str, Pending] = {}

    async def request(
        self,
        *,
        kind: str,
        label: str,
        reason: str,
        agent: str | None = None,
        job_id: str | None = None,
        task_id: str | None = None,
        detail: str = "",
    ) -> bool:
        """Wait (indefinitely) for the user to approve or deny in the TUI or CLI."""
        loop = asyncio.get_running_loop()
        p = Pending(
            id=secrets.token_hex(3),
            kind=kind,
            label=label,
            reason=reason,
            agent=agent,
            job_id=job_id,
            task_id=task_id,
            created_at=utcnow().isoformat(),
            future=loop.create_future(),
            detail=detail[:4000],
        )
        self.pending[p.id] = p
        data = {k: v for k, v in p.public().items() if k not in ("agent", "job_id", "task_id")}
        data["approval_kind"] = data.pop("kind")
        self.bus.emit(
            EventKind.APPROVAL_REQUESTED, job_id=job_id, task_id=task_id, agent=agent, **data
        )
        self.notifier.notify("crew: approval needed", f"{label}\n{reason}")
        try:
            return await p.future
        finally:
            self.pending.pop(p.id, None)

    def resolve(self, approval_id: str, approve: bool) -> bool:
        p = self.pending.get(approval_id)
        if p is None or p.future.done():
            return False
        p.future.set_result(approve)
        self.bus.emit(
            EventKind.APPROVAL_RESOLVED,
            job_id=p.job_id,
            task_id=p.task_id,
            agent=p.agent,
            id=p.id,
            label=p.label,
            decision="approved" if approve else "denied",
        )
        return True

    def list(self) -> list[dict[str, Any]]:
        return [p.public() for p in self.pending.values()]


def full_detail(tool_name: str, tool_input: dict[str, Any]) -> str:
    """The complete thing the agent wants to do, so the user never approves a truncated label."""
    for key in ("command", "file_path", "path", "url", "notebook_path"):
        if tool_input.get(key):
            extra = f"\nin: {tool_input['cwd']}" if tool_input.get("cwd") else ""
            return f"{tool_name}: {tool_input[key]}{extra}"


    return f"{tool_name}: {json.dumps(tool_input, ensure_ascii=False)[:4000]}"


class CrewGate:
    """PermissionGate: classify with Policy; deny, allow, or wait for the user."""

    def __init__(
        self,
        policy: Policy,
        approvals: ApprovalManager,
        cards: AgentCards,
        bus: EventBus,
        read_roots: Callable[[str | None], list[Path]],
    ) -> None:
        self.policy = policy
        self.approvals = approvals
        self.cards = cards
        self.bus = bus
        self.read_roots = read_roots

    async def decide(
        self,
        role: AgentRole,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        cwd: Path,
        job_id: str | None,
        task_id: str | None,
    ) -> GateDecision:
        d = self.policy.classify(
            tool_name, tool_input, cwd=cwd, write_roots=[cwd], read_roots=self.read_roots(job_id)
        )
        if d.tier == Tier.ALLOW:
            return GateDecision(True, d.reason)
        if d.tier == Tier.DENY:
            self.bus.emit(
                EventKind.PERMISSION_DENIED,
                agent=role.value,
                job_id=job_id,
                task_id=task_id,
                label=d.label,
                reason=d.reason,
            )
            return GateDecision(False, f"Blocked by crew policy: {d.reason}. Do not retry this.")
        self.cards.set(
            role, AgentState.WAITING, task_id=task_id, detail=f"approval: {d.label}", job_id=job_id
        )
        approved = await self.approvals.request(
            kind="tool",
            label=d.label,
            reason=d.reason,
            agent=role.value,
            job_id=job_id,
            task_id=task_id,
            detail=full_detail(tool_name, tool_input),
        )
        self.cards.set(role, AgentState.THINKING, task_id=task_id, job_id=job_id)
        if approved:
            return GateDecision(True, "approved by user")
        return GateDecision(False, "The user denied this action. Choose another approach.")
