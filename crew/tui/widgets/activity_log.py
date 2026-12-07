"""Scrolling, filterable activity log."""

from __future__ import annotations

from collections.abc import Iterable

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import Input, RichLog

from crew.events.models import Event, EventKind
from crew.tui.widgets.styling import AGENT_COLOR, short_time

QUIET = frozenset({EventKind.AGENT_USAGE, EventKind.BUDGET, EventKind.AGENT_STATE,
                   EventKind.TASK_UPDATED})
KIND_STYLE = {
    EventKind.PERMISSION_DENIED: "#f38ba8",
    EventKind.APPROVAL_REQUESTED: "bold #cba6f7",
    EventKind.QUOTA_LIMITED: "bold #fab387",
    EventKind.TASK_STATUS: "#a6e3a1",
    EventKind.AGENT_TOOL_CALL: "",
    EventKind.NOTICE: "#fab387",
    EventKind.GAME: "bold #f9e2af",
}


ICONS = {
    EventKind.AGENT_TOOL_CALL: "⚔",
    EventKind.AGENT_TOOL_RESULT: "✖",
    EventKind.TASK_STATUS: "◆",
    EventKind.TASK_CREATED: "✚",
    EventKind.GAME: "★",
    EventKind.APPROVAL_REQUESTED: "⚑",
    EventKind.APPROVAL_RESOLVED: "⚑",
    EventKind.PERMISSION_DENIED: "⛔",
    EventKind.QUOTA_LIMITED: "⏳",
    EventKind.CHAT_USER: "✉",
    EventKind.CHAT_PLANNER: "✉",
    EventKind.JOB_UPDATED: "⚐",
    EventKind.JOB_CREATED: "⚐",
}


def format_line(ev: Event) -> Text:
    who = ev.agent or "crew"
    line = Text.assemble(
        (short_time(ev.ts) + " ", "dim"),
        (ICONS.get(ev.kind, "·") + " ", KIND_STYLE.get(ev.kind) or "dim"),
        (f"{who:<8} ", AGENT_COLOR.get(who, "dim")),
    )
    if ev.kind == EventKind.AGENT_TOOL_RESULT and ev.data.get("is_error"):
        line.append(ev.summary(), style="#f38ba8")
    else:
        line.append(ev.summary(), style=KIND_STYLE.get(ev.kind, ""))
    return line


class ActivityLog(Vertical):
    BORDER_TITLE = "Activity"

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.filter_text = ""
        self.show_quiet = False

    def compose(self) -> ComposeResult:
        yield Input(placeholder="filter (agent, task id, text) - Esc to close", id="log-filter")
        yield RichLog(id="log", max_lines=2000, wrap=False, markup=False, auto_scroll=True)

    def matches(self, ev: Event) -> bool:
        if not self.show_quiet and ev.kind in QUIET:
            return False
        if (not self.show_quiet and ev.kind == EventKind.AGENT_TOOL_RESULT
                and not ev.data.get("is_error")):
            return False
        if ev.kind == EventKind.AGENT_TEXT and ev.agent == "planner":
            return False  # shown in the chat panel as the Planner's reply
        if not self.filter_text:
            return True
        hay = f"{ev.agent} {ev.task_id} {ev.job_id} {ev.kind.value} {ev.summary()}".lower()
        return all(part in hay for part in self.filter_text.lower().split())

    def write_events(self, events: Iterable[Event]) -> None:
        log = self.query_one("#log", RichLog)
        for ev in events:
            if self.matches(ev):
                log.write(format_line(ev))

    def rebuild(self, events: Iterable[Event]) -> None:
        self.query_one("#log", RichLog).clear()
        self.write_events(events)
        self.border_subtitle = f"filter: {self.filter_text}" if self.filter_text else ""
