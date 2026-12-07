"""Task board: kanban-style counts, the task table, and the selected task's details."""

from __future__ import annotations

from typing import Any

from rich.console import Group, RenderableType
from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.widgets import DataTable, Static

from crew.events.models import Event
from crew.tui.widgets.styling import (
    AGENT_COLOR,
    STATUS_LABEL,
    STATUS_STYLE,
    meter,
    short_time,
    status_text,
)

COLUMNS = ("st", "title", "agent")


def counts_bar(counts: dict[str, int]) -> Text:
    total = sum(n for k, n in counts.items() if k != "cancelled")
    done = counts.get("done", 0)
    out = Text()
    if not total:
        return Text("No mission yet. Tell the Planner what to build to start one.",
                    style="dim italic")
    out.append("MISSION ", style="bold #cba6f7")
    out.append_text(meter(done / total, 18, "#a6e3a1"))
    out.append(f" {round(100 * done / total)}%", style="bold #a6e3a1")
    out.append(f"  ·  {done}/{total} quests", style="bold")
    for s in ("in_progress", "review", "blocked", "failed"):
        if counts.get(s):
            glyph, style = STATUS_STYLE[s]
            out.append(f"   {glyph} {counts[s]} {STATUS_LABEL[s]}", style=style)
    return out


class BoardPanel(Vertical):
    BORDER_TITLE = "Tasks"

    def compose(self) -> ComposeResult:
        yield Static("", id="board-counts")
        table: DataTable[Any] = DataTable(id="task-table", cursor_type="row", zebra_stripes=False)
        yield table
        with VerticalScroll(id="task-detail-scroll"):
            yield Static("Select a task to see its details.", id="task-detail")

    def on_mount(self) -> None:
        table = self.query_one("#task-table", DataTable)
        table.add_column(" ", key="st", width=2)
        table.add_column("Quest", key="title")
        table.add_column("Hero", key="agent", width=9)

    @property
    def table(self) -> DataTable[Any]:
        return self.query_one("#task-table", DataTable)

    def selected_task_id(self) -> str | None:
        table = self.table
        if table.row_count == 0:
            return None
        try:
            row_key, _ = table.coordinate_to_cell_key(table.cursor_coordinate)
        except Exception:
            return None
        return str(row_key.value) if row_key.value is not None else None

    def update_tasks(self, tasks: list[dict[str, Any]], counts: dict[str, int]) -> None:
        self.query_one("#board-counts", Static).update(counts_bar(counts))
        table = self.table
        selected = self.selected_task_id()
        wanted = [str(t["id"]) for t in tasks]
        current = [str(k.value) for k in table.rows]
        if wanted == current:
            for t in tasks:  # same rows in the same order: update cells in place (no flicker)
                for col, val in zip(COLUMNS, self._cells(t), strict=True):
                    table.update_cell(str(t["id"]), col, val)
        else:
            table.clear()
            for t in tasks:
                table.add_row(*self._cells(t), key=str(t["id"]))
            if selected in wanted:
                table.move_cursor(row=wanted.index(selected), animate=False)

    @staticmethod
    def _cells(t: dict[str, Any]) -> tuple[RenderableType, ...]:
        status = str(t.get("status", ""))
        agent = str(t.get("assignee", ""))
        title = Text(str(t.get("title", "")), style="dim" if status == "done" else "")
        if status in ("failed", "blocked") and t.get("error"):
            title.append("  " + str(t["error"])[:60], style="dim italic")
        return (
            status_text(status, with_label=False),
            title,
            Text(agent, style=AGENT_COLOR.get(agent, "")),
        )

    def show_detail(self, task: dict[str, Any] | None, log: list[Event]) -> None:
        target = self.query_one("#task-detail", Static)
        if task is None:
            target.update(Text("Select a task to see its details.", style="dim"))
            return
        parts: list[RenderableType] = []
        head = Text.assemble(
            status_text(str(task.get("status"))), "  ",
            (str(task.get("title")), "bold"),
            (f"   {task.get('assignee')} · try {task.get('attempts', 0)}/"
             f"{task.get('max_attempts', 3)}", "dim"),
        )
        parts.append(head)
        if task.get("description"):
            parts.append(Text(str(task["description"])))
        dod = task.get("definition_of_done") or []
        if dod:
            parts.append(Text("\nObjectives", style="bold #cba6f7"))
            mark = "✓" if task.get("status") == "done" else "☐"
            parts.extend(Text(f"  {mark} {d}") for d in dod)
        if task.get("error") and task.get("status") in ("failed", "blocked", "ready"):
            parts.append(Text(f"Last error: {task['error']}", style="#f38ba8"))
        result = task.get("result")
        if isinstance(result, dict):
            parts.append(Text("\nLoot", style="bold #f9e2af"))
            parts.append(Text(f"  {result.get('outcome')}: {result.get('summary')}"))
            if result.get("tests_run"):
                parts.append(Text(f"  tests {result.get('tests_passed')}/{result.get('tests_run')}"
                                  f"  commit {str(result.get('commit') or '')[:8]}", style="dim"))
        review = task.get("review")
        if isinstance(review, dict):
            ok = "approved" if review.get("approved") else "changes requested"
            parts.append(Text(f"QA: {ok}. {review.get('feedback') or ''}", style="#cba6f7"))
        if log:
            parts.append(Text("\nBattle log", style="bold #89b4fa"))
            prefix = f"{task['id']}: "
            for ev in log[-6:]:
                line = ev.summary().removeprefix(prefix)
                parts.append(Text(f"  {short_time(ev.ts)} {ev.agent or 'crew':<8} {line}",
                                  style="dim", no_wrap=True, overflow="ellipsis"))
        target.update(Group(*parts))
