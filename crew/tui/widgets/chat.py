"""Chat with the Planner: message history plus a multiline input with `/` commands."""

from __future__ import annotations

from rich.console import Group, RenderableType
from rich.markdown import Markdown
from rich.text import Text
from textual import events
from textual.app import ComposeResult
from textual.containers import Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Static, TextArea

from crew.events.models import Event, EventKind
from crew.tui.widgets.styling import AGENT_COLOR, short_time

HELP = """\
**Commands**
- `/new [path]` start a new job (optionally in an existing folder), then type the request
- `/jobs` list jobs   `/job <id>` switch job   `/status` ask the Planner for a summary
- `/clear` remove finished projects from the board (your folders are kept)
- `/pause`  `/resume`  `/help`

Enter sends, Ctrl+N inserts a new line, Esc leaves the input (then use the single-key shortcuts).
"""


class ChatInput(TextArea):
    """Multiline input: Enter sends, Ctrl+N inserts a newline, Esc leaves."""

    class Submitted(Message):
        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            event.prevent_default()
            event.stop()
            text = self.text.strip()
            if text:
                self.post_message(self.Submitted(text))
                self.clear()
            return
        if event.key == "ctrl+n":
            event.prevent_default()
            event.stop()
            self.insert("\n")
            return
        if event.key == "escape":
            event.prevent_default()
            event.stop()
            self.screen.focus_next()
            return
        await super()._on_key(event)


class ChatMessage(Static):
    def __init__(self, renderable: RenderableType, classes: str = "") -> None:
        super().__init__(renderable, classes=f"chat-msg {classes}".strip())


def render_event(ev: Event) -> ChatMessage:
    who = "You" if ev.kind == EventKind.CHAT_USER else "Planner"
    color = AGENT_COLOR["user" if who == "You" else "planner"]
    head = Text.assemble((who, f"bold {color}"), ("  " + short_time(ev.ts), "dim"))
    text = str(ev.data.get("text", ""))
    body: RenderableType = Markdown(text) if who == "Planner" else Text(text)
    cls = "from-user" if who == "You" else "from-planner"
    if ev.data.get("error"):
        cls += " error"
    return ChatMessage(Group(head, body), classes=cls)


def system_message(markdown: str) -> ChatMessage:
    return ChatMessage(Markdown(markdown), classes="from-system")


class ChatPanel(Vertical):
    BORDER_TITLE = "Planner"

    def compose(self) -> ComposeResult:
        yield Static("", id="chat-header")
        yield VerticalScroll(id="chat-log")
        yield ChatInput(id="chat-input", soft_wrap=True, show_line_numbers=False,
                        tab_behavior="focus",
                        placeholder="Message the Planner…  Enter send · Ctrl+N newline · Esc leave")

    def set_header(self, text: Text) -> None:
        self.query_one("#chat-header", Static).update(text)

    def show(self, events: list[Event], intro: str | None = None) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.remove_children()
        widgets: list[ChatMessage] = []
        if intro:
            widgets.append(system_message(intro))
        widgets.extend(render_event(e) for e in events)
        if widgets:
            log.mount_all(widgets)
        log.scroll_end(animate=False)

    def append(self, widget: ChatMessage) -> None:
        log = self.query_one("#chat-log", VerticalScroll)
        log.mount(widget)
        log.scroll_end(animate=False)
