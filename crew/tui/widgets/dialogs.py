"""Modal screens: diff viewer, approvals, confirmation."""

from __future__ import annotations

from typing import Any

from rich.syntax import Syntax
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Label, OptionList, RichLog, Static
from textual.widgets.option_list import Option


class DiffScreen(ModalScreen[None]):
    BINDINGS = [Binding("escape,q,d", "dismiss", "Close")]

    def __init__(self, title: str, diff: str) -> None:
        super().__init__()
        self.title_text = title
        self.diff = diff

    def compose(self) -> ComposeResult:
        with Vertical(id="diff-box", classes="dialog"):
            yield Label(Text(self.title_text, style="bold"))
            log = RichLog(id="diff-log", wrap=False, highlight=False, markup=False)
            yield log
            yield Label(Text("Esc to close", style="dim"))

    def on_mount(self) -> None:
        log = self.query_one("#diff-log", RichLog)
        if self.diff.strip():
            log.write(Syntax(self.diff, "diff", theme="monokai", word_wrap=False))
        else:
            log.write(Text("No changes on this task's branch (yet, or already merged).",
                           style="dim"))


class ApprovalScreen(ModalScreen[tuple[str, bool] | None]):
    """Pick a pending approval; Enter/a approves, x denies."""

    BINDINGS = [
        Binding("a,enter", "decide(True)", "Approve"),
        Binding("x,n", "decide(False)", "Deny"),
        Binding("escape", "dismiss(None)", "Close"),
    ]

    def __init__(self, approvals: list[dict[str, Any]]) -> None:
        super().__init__()
        self.approvals = approvals

    def compose(self) -> ComposeResult:
        with Vertical(id="approval-box", classes="dialog"):
            yield Label(Text("Pending approvals", style="bold"))
            options = []
            for p in self.approvals:
                label = Text.assemble(
                    (f"{p.get('agent') or 'crew'}: ", "bold"), str(p.get("label")), "\n",
                    (f"   {p.get('reason')}  ({p.get('task_id') or p.get('job_id') or ''})",
                     "dim"),
                )
                if p.get("detail"):
                    label.append("\n")
                    label.append(str(p["detail"]), style="#f9e2af")
                options.append(Option(label, id=str(p["id"])))
            yield OptionList(*options, id="approval-list")
            yield Static(Text("a/Enter approve   x deny   Esc close", style="dim"))

    def action_decide(self, approve: bool) -> None:
        ol = self.query_one("#approval-list", OptionList)
        if ol.highlighted is None:
            return
        option = ol.get_option_at_index(ol.highlighted)
        self.dismiss((str(option.id), approve))


class ConfirmScreen(ModalScreen[bool]):
    BINDINGS = [Binding("y", "answer(True)", "Yes"), Binding("n,escape", "answer(False)", "No")]

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-box", classes="dialog"):
            yield Label(self.question)
            with Horizontal(id="confirm-buttons"):
                yield Button("Yes (y)", id="yes", variant="error")
                yield Button("No (n)", id="no", variant="primary")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "yes")

    def action_answer(self, value: bool) -> None:
        self.dismiss(value)
