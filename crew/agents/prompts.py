"""Load the agents' system prompts and build the per-task user prompts."""

from __future__ import annotations

import json
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from crew.board.models import Job, Task
from crew.config.models import AgentRole


def _prompt_dir() -> Path:
    try:
        bundled = resources.files("crew").joinpath("_prompts")
        if bundled.is_dir():
            return Path(str(bundled))
    except (ModuleNotFoundError, FileNotFoundError):
        pass
    return Path(__file__).resolve().parents[2] / "prompts"


@cache
def _read(name: str) -> str:
    return (_prompt_dir() / name).read_text(encoding="utf-8").strip()


def system_prompt(role: AgentRole) -> str:
    """Team charter + role prompt (every agent loads the charter)."""
    return f"{_read('team_charter.md')}\n\n---\n\n{_read(f'{role.value}.md')}"


def schema_for(model: type[BaseModel]) -> dict[str, Any]:
    """JSON Schema with `$ref`s inlined (simpler for tool and output schemas)."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].split("/")[-1]
                return inline(dict(defs[name]))
            return {k: inline(v) for k, v in node.items()}
        if isinstance(node, list):
            return [inline(v) for v in node]
        return node

    return dict(inline(schema))


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {i}" for i in items) or "- (none)"


def job_context(job: Job) -> str:
    lines = [f"Job {job.id}: {job.name}", f"Workspace: {job.path}"]
    if job.spec:
        lines += [
            f"Goal: {job.spec.goal}",
            "Acceptance criteria:",
            _bullets(job.spec.acceptance_criteria),
        ]
        if job.spec.constraints:
            lines += ["Constraints:", _bullets(job.spec.constraints)]
    return "\n".join(lines)


def work_prompt(job: Job, task: Task, deps: list[Task], resume: bool) -> str:
    if resume:
        return (
            "You were interrupted before finishing this task. Check the current state of the "
            "worktree (`git status`, `git log`), continue from where you left off, and finish "
            "with the structured result."
        )
    parts = [
        job_context(job),
        "",
        f"# Your task: {task.title} ({task.id}, attempt {task.attempts})",
        task.description,
        "",
        "## Definition of done",
        _bullets(task.definition_of_done),
    ]
    finished = [d for d in deps if d.result is not None]
    if finished:
        parts += ["", "## Finished tasks this one builds on (already in your worktree)"]
        parts += [f"- {d.title}: {d.result.summary}" for d in finished if d.result]
    if task.feedback:
        parts += ["", "## Feedback from previous attempts (address every point)"]
        parts += [f"- {f}" for f in task.feedback[-3:]]
    parts += ["", "When done, commit your work and return the TaskResult."]
    return "\n".join(parts)


def review_prompt(job: Job, task: Task, diffstat: str) -> str:
    result = task.result.model_dump_json(indent=1) if task.result else "{}"
    return "\n".join(
        [
            job_context(job),
            "",
            f"# QA review of Engineer task: {task.title} ({task.id})",
            task.description,
            "",
            "## Definition of done",
            _bullets(task.definition_of_done),
            "",
            "## Engineer's report",
            result,
            "",
            "## Changes on this branch (git diff --stat against the integration branch)",
            diffstat or "(no changes)",
            "",
            "Verify each definition-of-done item yourself (run the tests). "
            "Do not modify files. Return the ReviewVerdict.",
        ]
    )


def board_summary(job: Job, tasks: list[Task]) -> str:
    rows = []
    for t in tasks:
        row: dict[str, Any] = {
            "key": t.key,
            "id": t.id,
            "title": t.title,
            "assignee": t.assignee.value,
            "status": t.status.value,
            "attempts": f"{t.attempts}/{t.max_attempts}",
        }
        if t.error:
            row["error"] = t.error[:300]
        if t.result:
            row["result"] = t.result.summary[:300]
            if t.result.notes:
                row["notes"] = t.result.notes[:5]
        rows.append(row)
    return json.dumps(
        {"job": job.id, "name": job.name, "status": job.status.value, "tasks": rows}, indent=1
    )
