"""A scripted AgentBackend for tests and demos: real files and git commits, zero tokens.

Default behaviour per purpose:
- plan:   Planner calls `propose_plan` with a 2-task plan (operator scaffold -> engineer feature).
- work:   the agent writes a file in its worktree (through the permission gate) and commits it.
- review: the Operator approves.

Pass `overrides` to script specific (role, purpose) behaviour in tests.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from crew.agents import git_ops
from crew.agents.backend import (
    AgentEvent,
    AgentRequest,
    RunResult,
    SessionStarted,
    TextOut,
    ToolCall,
    ToolError,
    ToolResult,
    UsageUpdate,
)
from crew.config.models import AgentRole

Script = Callable[[AgentRequest, int], AsyncIterator[AgentEvent]]

DEFAULT_PLAN: dict[str, Any] = {
    "spec": {
        "goal": "Deliver the requested change",
        "scope": ["scaffold", "feature"],
        "acceptance_criteria": ["feature file exists", "work is committed"],
        "assumptions": ["mock run"],
    },
    "tasks": [
        {
            "key": "scaffold",
            "title": "Scaffold the project",
            "description": "Create the project skeleton.",
            "assignee": "operator",
            "priority": 0,
            "depends_on": [],
            "definition_of_done": ["skeleton committed"],
        },
        {
            "key": "feature",
            "title": "Implement the feature",
            "description": "Implement the feature with tests.",
            "assignee": "engineer",
            "priority": 1,
            "depends_on": ["scaffold"],
            "definition_of_done": ["feature committed", "tests pass"],
        },
    ],
}


class _MockRun:
    def __init__(self, gen: AsyncIterator[AgentEvent]) -> None:
        self._gen = gen

    def events(self) -> AsyncIterator[AgentEvent]:
        return self._gen

    async def interrupt(self) -> None:
        await self._gen.aclose()  # type: ignore[attr-defined]


class MockBackend:
    name = "mock"

    def __init__(
        self,
        overrides: dict[tuple[AgentRole, str], Script] | None = None,
        *,
        plan: dict[str, Any] | None = None,
        step_delay: float = 0.0,
    ) -> None:
        self.overrides = overrides or {}
        self.plan = plan or DEFAULT_PLAN
        self.step_delay = step_delay
        self.calls: Counter[tuple[str, str, str | None]] = Counter()
        self.requests: list[AgentRequest] = []

    def start(self, request: AgentRequest) -> _MockRun:
        key = (request.role.value, request.purpose, request.task_id or request.job_id)
        self.calls[key] += 1
        self.requests.append(request)
        n = self.calls[key]
        script = self.overrides.get((request.role, request.purpose))
        if script is not None:
            return _MockRun(script(request, n))
        default = {"plan": self._plan, "work": self._work, "review": self._review}
        return _MockRun(default[request.purpose](request, n))

    async def _pause(self) -> None:
        await asyncio.sleep(self.step_delay)

    async def _plan(self, req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield SessionStarted(session_id=f"mock-plan-{req.job_id}")
        await self._pause()
        if req.prompt.startswith("[daemon]"):
            yield TextOut("Noted the failure; no re-plan needed in mock mode.")
            yield RunResult(True, "success", f"mock-plan-{req.job_id}", text="Acknowledged.")
            return
        tool = next(t for t in req.custom_tools if t.name == "propose_plan")
        yield ToolCall("plan-1", "mcp__crew__propose_plan", {"tasks": len(self.plan["tasks"])})
        try:
            out = await tool.handler(json.loads(json.dumps(self.plan)))
            yield ToolResult("plan-1", False, out)
        except ToolError as exc:
            yield ToolResult("plan-1", True, str(exc))
        yield UsageUpdate(req.model, input_tokens=1200, output_tokens=300)
        text = "Planned 2 tasks: scaffold (Operator), then feature (Engineer)."
        yield TextOut(text)
        yield RunResult(True, "success", f"mock-plan-{req.job_id}", text=text, cost_usd=0.01)

    async def _work(self, req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        sid = f"mock-{req.task_id}-{n}"
        yield SessionStarted(session_id=sid)
        await self._pause()
        name = f"{req.role.value}_{req.task_id}.txt".replace("-", "_")
        target = req.cwd / name
        yield ToolCall("w1", "Write", {"file_path": str(target), "content": "..."})
        if req.gate is not None:
            d = await req.gate.decide(
                req.role,
                "Write",
                {"file_path": str(target)},
                cwd=req.cwd,
                job_id=req.job_id,
                task_id=req.task_id,
            )
            if not d.allow:
                yield ToolResult("w1", True, d.reason)
                yield RunResult(
                    True,
                    "success",
                    sid,
                    structured={"outcome": "failed", "summary": f"write refused: {d.reason}"},
                )
                return
        target.write_text(f"work for {req.task_id}\n", encoding="utf-8")
        yield ToolResult("w1", False, "ok")
        await self._pause()
        yield ToolCall("b1", "Bash", {"command": "git add -A && git commit -m 'feat: mock'"})
        commit = await git_ops.commit_all(req.cwd, f"feat: mock work for {req.task_id}")
        yield ToolResult("b1", False, "committed")
        yield UsageUpdate(req.model, input_tokens=3000, output_tokens=800)
        yield RunResult(
            True,
            "success",
            sid,
            structured={
                "outcome": "completed",
                "summary": f"Created {name}.",
                "files_changed": [name],
                "tests_run": 1,
                "tests_passed": 1,
                "commit": commit,
            },
            cost_usd=0.02,
        )

    async def _review(self, req: AgentRequest, n: int) -> AsyncIterator[AgentEvent]:
        yield SessionStarted(session_id=f"mock-review-{req.task_id}-{n}")
        await self._pause()
        yield ToolCall("r1", "Bash", {"command": "pytest -q"})
        yield ToolResult("r1", False, "1 passed")
        yield RunResult(
            True,
            "success",
            None,
            structured={
                "approved": True,
                "checks": [{"criterion": "tests pass", "met": True, "evidence": "1 passed"}],
                "feedback": "",
            },
            cost_usd=0.005,
        )


def files_in(path: Path) -> list[str]:
    return sorted(p.name for p in path.iterdir() if p.is_file())
