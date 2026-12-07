"""One compact row per agent: name and model, state with spinner, last action."""

from __future__ import annotations

from typing import Any

from rich.console import Group
from rich.text import Text
from textual.widgets import Static

from crew.tui.widgets.game_fx import PLAYER_ICON, xp_bar
from crew.tui.widgets.styling import (
    ACTIVE_STATES,
    AGENT_COLOR,
    AGENT_STATE_STYLE,
    SPINNER,
)


class AgentCard(Static):
    def __init__(self, role: str) -> None:
        super().__init__("", id=f"card-{role}", classes="agent-card")
        self.role = role
        self.data: dict[str, Any] = {"role": role, "state": "idle"}
        self.player: dict[str, Any] = {}
        self.frame = 0

    def set_player(self, player: dict[str, Any] | None) -> None:
        self.player = player or {}
        self.refresh_card()

    def set_data(self, data: dict[str, Any]) -> None:
        self.data = data
        self.refresh_card()

    def tick(self) -> None:
        if self.data.get("state") in ACTIVE_STATES:
            self.frame = (self.frame + 1) % len(SPINNER)
            self.refresh_card()

    def refresh_card(self) -> None:
        d = self.data
        state = str(d.get("state", "idle"))
        style = AGENT_STATE_STYLE.get(state, "")
        color = AGENT_COLOR.get(self.role, "white")
        spin = SPINNER[self.frame] if state in ACTIVE_STATES else "●" if state != "idle" else "○"
        runs = int(d.get("active_runs") or 0)
        pl = self.player or {"level": 1, "into": 0, "need": 100, "title": ""}
        head = Text.assemble(
            (f"{PLAYER_ICON.get(self.role, '✦')} {self.role.upper()}", f"bold {color}"),
            (f"  Lv {pl['level']}", "bold #f9e2af"),
            (f"  {pl.get('title', '')}", color),
        )
        xp = xp_bar(int(pl["into"]), int(pl["need"]), 12, color)
        xp.append(f" {pl['into']}/{pl['need']}", style="dim")
        xp.append("  " + str(d.get("model", "")), style="dim italic")
        status = Text.assemble(
            (f"{spin} {state}", style),
            (f" ×{runs}" if runs > 1 else "", "dim"),
            (f"  #{str(d['task_id']).rsplit('-', 1)[-1]}" if d.get("task_id") else "", "dim"),
        )
        detail = str(d.get("detail") or "").replace("\n", " ")
        last = Text(detail or "—", style="dim", overflow="ellipsis", no_wrap=True)
        self.update(Group(head, xp, status, last))
        self.set_class(state in ACTIVE_STATES, "-active")
        self.set_class(state == "waiting", "-waiting")
        self.set_class(state == "error", "-error")
        self.styles.border_left = ("outer", color if state != "idle" else "#45475a")
