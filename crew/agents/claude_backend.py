"""AgentBackend implemented with the Claude Agent SDK, authenticated by your Claude Code login."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator
from typing import Any, cast

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ClaudeSDKError,
    CLINotFoundError,
    HookContext,
    HookMatcher,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    tool,
)

from crew.agents.backend import (
    AgentEvent,
    AgentRequest,
    BackendError,
    CustomTool,
    RateLimit,
    RunResult,
    SessionStarted,
    TextOut,
    ToolCall,
    ToolError,
    ToolResult,
    UsageUpdate,
)

log = logging.getLogger(__name__)

MCP_SERVER = "crew"
# Variables that would make Claude Code bill an API account or a cloud provider instead of
# using the subscription login. The daemon removes them from its own environment at start.
BILLING_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_PROFILE",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
    "ANTHROPIC_FEDERATION_RULE_ID",
)
# Tools the harness itself adds; never subject to the permission gate.
_INTERNAL_TOOLS = frozenset({"StructuredOutput"})


def scrub_billing_env() -> list[str]:
    """Remove API-billing variables from this process's environment. Returns what was removed."""
    removed = [v for v in BILLING_ENV_VARS if v in os.environ]
    for v in removed:
        del os.environ[v]
    return removed


def _preview(content: Any, limit: int = 300) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = [str(c.get("text", "")) if isinstance(c, dict) else str(c) for c in content]
        text = "\n".join(p for p in parts if p)
    else:
        text = json.dumps(content, default=str)
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _to_sdk_tool(t: CustomTool) -> Any:
    async def handler(args: dict[str, Any]) -> dict[str, Any]:
        try:
            text = await t.handler(args)
        except ToolError as exc:
            return {"content": [{"type": "text", "text": f"Error: {exc}"}], "is_error": True}
        return {"content": [{"type": "text", "text": text}]}

    return tool(t.name, t.description, t.input_schema)(handler)


class _ClaudeRun:
    def __init__(self, request: AgentRequest) -> None:
        self.request = request
        self._client: ClaudeSDKClient | None = None
        self._interrupted = False

    def _options(self) -> ClaudeAgentOptions:
        req = self.request
        gate = req.gate

        async def pre_tool_use(
            input_data: dict[str, Any], tool_use_id: str | None, context: HookContext
        ) -> dict[str, Any]:
            name = str(input_data.get("tool_name", ""))
            if name in _INTERNAL_TOOLS or name.startswith(f"mcp__{MCP_SERVER}__"):
                decision_allow, reason = True, "crew tool"
            elif gate is None:
                decision_allow, reason = False, "no permission gate configured"
            else:
                d = await gate.decide(
                    req.role,
                    name,
                    dict(input_data.get("tool_input") or {}),
                    cwd=req.cwd,
                    job_id=req.job_id,
                    task_id=req.task_id,
                )
                decision_allow, reason = d.allow, d.reason
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "allow" if decision_allow else "deny",
                    "permissionDecisionReason": reason,
                }
            }

        async def can_use_tool(
            tool_name: str, tool_input: dict[str, Any], context: ToolPermissionContext
        ) -> PermissionResultAllow | PermissionResultDeny:
            # Reached only for calls Claude Code refuses to auto-approve even after our hook
            # (e.g. critical-path removals). Treat as a fresh decision through the gate.
            if gate is None:
                return PermissionResultDeny(message="no permission gate configured")
            d = await gate.decide(
                req.role,
                tool_name,
                tool_input,
                cwd=req.cwd,
                job_id=req.job_id,
                task_id=req.task_id,
            )
            if d.allow:
                return PermissionResultAllow(updated_input=tool_input)
            return PermissionResultDeny(message=d.reason or "denied by crew policy")

        if req.prompt_mode == "claude_code":
            system_prompt: Any = {
                "type": "preset",
                "preset": "claude_code",
                "append": req.system_prompt,
            }
        else:
            system_prompt = req.system_prompt

        mcp_servers: dict[str, Any] = {}
        allowed: list[str] = []
        if req.custom_tools:
            mcp_servers[MCP_SERVER] = create_sdk_mcp_server(
                name=MCP_SERVER, tools=[_to_sdk_tool(t) for t in req.custom_tools]
            )
            allowed = [f"mcp__{MCP_SERVER}__{t.name}" for t in req.custom_tools]

        fallback = req.fallback_model if req.fallback_model != req.model else None
        return ClaudeAgentOptions(
            model=req.model,
            fallback_model=fallback,
            effort=req.effort,
            max_turns=req.max_turns,
            cwd=str(req.cwd),
            add_dirs=[str(p) for p in req.add_dirs],
            system_prompt=system_prompt,
            tools=req.builtin_tools,
            allowed_tools=allowed,
            mcp_servers=mcp_servers,
            permission_mode="default",
            setting_sources=[],  # ignore ~/.claude settings, hooks and CLAUDE.md
            hooks={
                "PreToolUse": [HookMatcher(hooks=[cast(Any, pre_tool_use)], timeout=7 * 24 * 3600)]
            },
            can_use_tool=can_use_tool,
            output_format=(
                {"type": "json_schema", "schema": req.output_schema} if req.output_schema else None
            ),
            resume=req.resume,
            max_budget_usd=req.max_budget_usd,
            stderr=lambda line: log.debug("claude[%s]: %s", req.role.value, line),
        )

    async def events(self) -> AsyncIterator[AgentEvent]:
        try:
            client = ClaudeSDKClient(options=self._options())
            self._client = client
            await client.connect()
        except CLINotFoundError as exc:
            raise BackendError(f"Claude Code binary not found: {exc}") from exc
        except ClaudeSDKError as exc:
            raise BackendError(f"could not start Claude Code: {exc}") from exc

        structured_tool_ids: set[str] = set()
        seen_usage: dict[str, tuple[int, int, int, int]] = {}
        got_result = False
        try:
            await client.query(self.request.prompt)
            async for msg in client.receive_response():
                if isinstance(msg, SystemMessage):
                    if msg.subtype == "init":
                        yield SessionStarted(
                            session_id=str(msg.data.get("session_id", "")),
                            model=msg.data.get("model"),
                        )
                elif isinstance(msg, AssistantMessage):
                    for block in msg.content:
                        if isinstance(block, TextBlock) and block.text.strip():
                            yield TextOut(block.text)
                        elif isinstance(block, ToolUseBlock):
                            if block.name in _INTERNAL_TOOLS:
                                structured_tool_ids.add(block.id)
                                continue
                            yield ToolCall(block.id, block.name, dict(block.input))
                    if msg.usage:
                        # One API response can arrive as several AssistantMessages sharing a
                        # message_id and usage; emit only the growth since the last fragment.
                        u = msg.usage
                        now = (
                            int(u.get("input_tokens") or 0),
                            int(u.get("output_tokens") or 0),
                            int(u.get("cache_read_input_tokens") or 0),
                            int(u.get("cache_creation_input_tokens") or 0),
                        )
                        key = msg.message_id or f"anon-{id(msg)}"
                        prev = seen_usage.get(key, (0, 0, 0, 0))
                        seen_usage[key] = tuple(max(a, b) for a, b in zip(now, prev, strict=True))  # type: ignore[assignment]
                        delta = [max(0, a - b) for a, b in zip(now, prev, strict=True)]
                        if any(delta):
                            yield UsageUpdate(msg.model, *delta)
                    if msg.error == "rate_limit":
                        yield RateLimit(status="rejected")
                elif isinstance(msg, UserMessage) and isinstance(msg.content, list):
                    for block in msg.content:
                        if (
                            isinstance(block, ToolResultBlock)
                            and block.tool_use_id not in structured_tool_ids
                        ):
                            yield ToolResult(
                                block.tool_use_id, bool(block.is_error), _preview(block.content)
                            )
                elif isinstance(msg, RateLimitEvent):
                    info = msg.rate_limit_info
                    yield RateLimit(
                        status=info.status,
                        resets_at=float(info.resets_at) if info.resets_at else None,
                        limit_type=info.rate_limit_type,
                        utilization=info.utilization,
                        overage_status=info.overage_status,
                    )
                elif isinstance(msg, ResultMessage):
                    got_result = True
                    refused = msg.stop_reason == "refusal"
                    yield RunResult(
                        ok=(not msg.is_error and not refused and msg.subtype == "success"),
                        subtype=msg.subtype,
                        session_id=msg.session_id,
                        text=msg.result,
                        structured=msg.structured_output,
                        cost_usd=msg.total_cost_usd,
                        errors=list(msg.errors or []) + (["model refused"] if refused else []),
                        num_turns=msg.num_turns,
                        stop_reason=msg.stop_reason,
                    )
        except ClaudeSDKError as exc:
            if not self._interrupted:
                raise BackendError(str(exc)) from exc
        finally:
            with contextlib.suppress(Exception):
                await client.disconnect()
        if not got_result and self._interrupted:
            yield RunResult(ok=False, subtype="interrupted", session_id=None)

    async def interrupt(self) -> None:
        self._interrupted = True
        if self._client is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._client.interrupt(), timeout=10)


class ClaudeBackend:
    name = "claude"

    def start(self, request: AgentRequest) -> _ClaudeRun:
        return _ClaudeRun(request)
