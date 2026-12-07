"""Shared colors and glyphs so every panel uses the same visual language."""

from __future__ import annotations

from datetime import datetime

from rich.text import Text

STATUS_STYLE: dict[str, tuple[str, str]] = {
    "in_progress": ("●", "bold #f9e2af"),
    "review": ("◆", "bold #cba6f7"),
    "ready": ("○", "#94e2d5"),
    "backlog": ("·", "#7f849c"),
    "blocked": ("■", "bold #fab387"),
    "failed": ("✖", "bold #f38ba8"),
    "done": ("✔", "#a6e3a1"),
    "cancelled": ("–", "#585b70"),
}
STATUS_LABEL = {
    "in_progress": "running",
    "review": "review",
    "ready": "ready",
    "backlog": "backlog",
    "blocked": "blocked",
    "failed": "failed",
    "done": "done",
    "cancelled": "cancelled",
}
AGENT_STATE_STYLE = {
    "idle": "#7f849c",
    "thinking": "bold #89b4fa",
    "running tool": "bold #f9e2af",
    "waiting": "bold #cba6f7",
    "paused": "#7f849c",
    "error": "bold #f38ba8",
}
AGENT_COLOR = {"planner": "#cba6f7", "operator": "#94e2d5", "engineer": "#f9e2af",
               "user": "#a6e3a1"}
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
ACTIVE_STATES = frozenset({"thinking", "running tool"})


def meter(frac: float, width: int, color: str) -> Text:
    """Thin progress bar: coloured filled part, dim remainder (font-safe glyphs)."""
    frac = min(max(frac, 0.0), 1.0)
    full = round(frac * width)
    if frac > 0 and full == 0:
        full = 1
    return Text.assemble(("━" * full, color), ("━" * (width - full), "#45475a"))


def status_text(status: str, with_label: bool = True) -> Text:
    glyph, style = STATUS_STYLE.get(status, ("?", ""))
    label = f" {STATUS_LABEL.get(status, status)}" if with_label else ""
    return Text(f"{glyph}{label}", style=style)


def short_time(ts: datetime) -> str:
    return ts.astimezone().strftime("%H:%M:%S")


def money(v: float) -> str:
    return f"${v:,.2f}"


def tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)
