"""Backend-neutral interface for running one agent turn.

The orchestrator talks only to `AgentBackend`. `ClaudeBackend` implements it with the Claude
Agent SDK; `MockBackend` implements it with scripted behaviour so tests cost no tokens.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from crew.config.models import AgentRole, Effort


class ToolError(Exception):
    """Raised by a custom tool handler; the message is returned to the agent as an error."""


@dataclass(frozen=True)
class CustomTool:
    """An in-process tool exposed to an agent (served as MCP tool `mcp__crew__<name>`)."""

    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[dict[str, Any]], Awaitable[str]]


@dataclass(frozen=True)
class GateDecision:
    allow: bool
    reason: str = ""


class PermissionGate(Protocol):
    """Decides each tool call. May wait for the user (approval tier)."""

    async def decide(
        self,
        role: AgentRole,
        tool_name: str,
        tool_input: dict[str, Any],
        *,
        cwd: Path,
        job_id: str | None,
        task_id: str | None,
    ) -> GateDecision: ...


Purpose = Literal["plan", "work", "review"]


@dataclass
class AgentRequest:
    role: AgentRole
    purpose: Purpose
    prompt: str
    system_prompt: str
    cwd: Path
    model: str
    effort: Effort
    max_turns: int
    prompt_mode: Literal["lean", "claude_code"] = "lean"
    fallback_model: str | None = None
    output_schema: dict[str, Any] | None = None
    resume: str | None = None
    max_budget_usd: float | None = None
    builtin_tools: list[str] | None = None  # None = all Claude Code tools
    custom_tools: list[CustomTool] = field(default_factory=list)
    gate: PermissionGate | None = None
    add_dirs: list[Path] = field(default_factory=list)
    job_id: str | None = None
    task_id: str | None = None


# --- events a run yields ---------------------------------------------------------


@dataclass(frozen=True)
class SessionStarted:
    session_id: str
    model: str | None = None


@dataclass(frozen=True)
class TextOut:
    text: str


@dataclass(frozen=True)
class ToolCall:
    tool_use_id: str
    name: str
    input: dict[str, Any]


@dataclass(frozen=True)
class ToolResult:
    tool_use_id: str
    is_error: bool
    preview: str


@dataclass(frozen=True)
class UsageUpdate:
    model: str | None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


@dataclass(frozen=True)
class RateLimit:
    status: Literal["allowed", "allowed_warning", "rejected"]
    resets_at: float | None = None  # unix seconds
    limit_type: str | None = None
    utilization: float | None = None
    overage_status: str | None = None


@dataclass(frozen=True)
class RunResult:
    ok: bool
    subtype: str
    session_id: str | None
    text: str | None = None
    structured: Any = None
    cost_usd: float | None = None
    errors: list[str] = field(default_factory=list)
    num_turns: int = 0
    stop_reason: str | None = None


AgentEvent = SessionStarted | TextOut | ToolCall | ToolResult | UsageUpdate | RateLimit | RunResult


class AgentRun(Protocol):
    def events(self) -> AsyncIterator[AgentEvent]: ...

    async def interrupt(self) -> None: ...


class AgentBackend(Protocol):
    name: str

    def start(self, request: AgentRequest) -> AgentRun: ...


class BackendError(RuntimeError):
    """The backend could not run at all (CLI missing, not logged in, process crash)."""
