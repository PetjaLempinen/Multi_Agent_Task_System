"""Typed configuration for crew, loaded from crew.config.yaml."""

from __future__ import annotations

import re
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Effort = Literal["low", "medium", "high", "xhigh", "max"]


class AgentRole(StrEnum):
    PLANNER = "planner"
    OPERATOR = "operator"
    ENGINEER = "engineer"


# Models that would bill outside a Pro/Max subscription (usage credits) are refused:
# Fable/Mythos draw on usage credits on Pro, and `[1m]` context variants require them.
_FORBIDDEN_MODEL = re.compile(r"(fable|mythos|\[1m\])", re.IGNORECASE)
_ALLOWED_MODEL = re.compile(r"^(opus|sonnet|haiku|claude-(opus|sonnet|haiku)-[0-9][0-9a-z\-]*)$")


def check_model(value: str | None) -> str | None:
    if value is None:
        return None
    v = value.strip()
    if _FORBIDDEN_MODEL.search(v):
        raise ValueError(
            f"model {v!r} is not allowed: it bills usage credits beyond a Pro subscription"
        )
    if not _ALLOWED_MODEL.match(v):
        raise ValueError(
            f"model {v!r} is not recognized; "
            "use opus, sonnet, haiku or a claude-opus/sonnet/haiku id"
        )
    return v


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentConfig(_Strict):
    model: str
    fallback_model: str | None = None
    effort: Effort = "high"
    review_effort: Effort | None = None
    max_turns: int = Field(default=50, ge=1, le=500)
    prompt_mode: Literal["lean", "claude_code"] = "lean"

    @field_validator("model")
    @classmethod
    def _model(cls, v: str) -> str:
        checked = check_model(v)
        assert checked is not None
        return checked

    @field_validator("fallback_model")
    @classmethod
    def _fallback(cls, v: str | None) -> str | None:
        return check_model(v)


class SchedulerConfig(_Strict):
    max_parallel_engineers: int = Field(default=1, ge=1, le=8)
    max_parallel_operators: int = Field(default=1, ge=1, le=4)
    max_attempts: int = Field(default=3, ge=1, le=10)
    backoff_base_s: float = Field(default=15, ge=0)
    backoff_max_s: float = Field(default=600, ge=0)
    task_timeout_s: float = Field(default=2400, gt=0)
    stuck_after_s: float = Field(default=900, gt=0)


class BudgetConfig(_Strict):
    per_task_usd: float = Field(default=3.0, gt=0)
    per_job_usd: float = Field(default=15.0, gt=0)
    per_day_usd: float = Field(default=30.0, gt=0)


class WorkspacesConfig(_Strict):
    root: Path = Path("~/crew-workspaces")

    @field_validator("root")
    @classmethod
    def _expand(cls, v: Path) -> Path:
        return v.expanduser()


class PermissionsConfig(_Strict):
    network_allowlist: list[str] = Field(default_factory=list)
    extra_secret_globs: list[str] = Field(default_factory=list)


class NotificationsConfig(_Strict):
    toast: bool = True


class DaemonConfig(_Strict):
    host: Literal["127.0.0.1", "localhost", "::1"] = "127.0.0.1"
    port: int = Field(default=0, ge=0, le=65535)


def _default_agents() -> dict[AgentRole, AgentConfig]:
    return {
        AgentRole.PLANNER: AgentConfig(
            model="opus", fallback_model="sonnet", effort="high", max_turns=40
        ),
        AgentRole.OPERATOR: AgentConfig(
            model="haiku", effort="low", review_effort="medium", max_turns=30
        ),
        AgentRole.ENGINEER: AgentConfig(
            model="sonnet",
            fallback_model="haiku",
            effort="high",
            max_turns=80,
            prompt_mode="claude_code",
        ),
    }


class CrewConfig(_Strict):
    auth: Literal["subscription"] = "subscription"
    agents: dict[AgentRole, AgentConfig] = Field(default_factory=_default_agents)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    budget: BudgetConfig = Field(default_factory=BudgetConfig)
    workspaces: WorkspacesConfig = Field(default_factory=WorkspacesConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    daemon: DaemonConfig = Field(default_factory=DaemonConfig)

    @field_validator("agents")
    @classmethod
    def _all_roles(cls, v: dict[AgentRole, AgentConfig]) -> dict[AgentRole, AgentConfig]:
        missing = set(AgentRole) - set(v)
        if missing:
            defaults = _default_agents()
            for role in missing:
                v[role] = defaults[role]
        return v

    def agent(self, role: AgentRole) -> AgentConfig:
        return self.agents[role]
