"""Game visuals: gradient block-letter banners, XP bars, the hero bar, the mission-complete
celebration (with confetti) and the trophy room."""

from __future__ import annotations

import random
from typing import Any

from rich.console import Group, RenderableType
from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.screen import ModalScreen
from textual.widgets import Static

# Neon gradient used for banners and the logo.
NEON = ("#f5c2e7", "#cba6f7", "#b4befe", "#89b4fa", "#74c7ec", "#94e2d5", "#a6e3a1")
GOLD = ("#fab387", "#f9e2af", "#fff4c2", "#f9e2af", "#fab387")
PLAYER_COLOR = {
    "commander": "#f9e2af",
    "planner": "#cba6f7",
    "operator": "#94e2d5",
    "engineer": "#fab387",
}
PLAYER_ICON = {"commander": "♛", "planner": "✦", "operator": "⛨", "engineer": "⚒"}

# 3-row block font (only the letters crew's banners use).
FONT: dict[str, tuple[str, str, str]] = {
    "A": ("█▀█", "█▀█", "▀ ▀"),
    "C": ("█▀▀", "█  ", "▀▀▀"),
    "D": ("█▀▄", "█ █", "▀▀ "),
    "E": ("█▀▀", "█▀▀", "▀▀▀"),
    "B": ("█▀▄", "█▀▄", "▀▀ "),
    "F": ("█▀▀", "█▀ ", "▀  "),
    "G": ("█▀▀", "█ █", "▀▀▀"),
    "H": ("█ █", "█▀█", "▀ ▀"),
    "I": ("█", "█", "▀"),
    "K": ("█ █", "█▀▄", "▀ ▀"),
    "Y": ("█ █", " █ ", " ▀ "),
    "!": ("█", "▀", "▀"),
    "L": ("█  ", "█  ", "▀▀▀"),
    "M": ("█▄ ▄█", "█ ▀ █", "▀   ▀"),
    "N": ("█▄ █", "█ ▀█", "▀  ▀"),
    "O": ("█▀█", "█ █", "▀▀▀"),
    "P": ("█▀█", "█▀▀", "▀  "),
    "R": ("█▀▄", "█▀▄", "▀ ▀"),
    "S": ("█▀▀", "▀▀█", "▀▀▀"),
    "T": ("▀█▀", " █ ", " ▀ "),
    "U": ("█ █", "█ █", "▀▀▀"),
    "V": ("█ █", "█ █", " ▀ "),
    "W": ("█   █", "█ █ █", "▀▀ ▀▀"),
    " ": ("  ", "  ", "  "),
}


def banner(text: str, palette: tuple[str, ...] = NEON, shift: int = 0) -> Text:
    """Big 3-row letters with a left-to-right colour gradient (shift animates it)."""
    rows = ["", "", ""]
    for ch in text.upper():
        glyph = FONT.get(ch, FONT[" "])
        for i in range(3):
            rows[i] += glyph[i] + " "
    width = max(len(r) for r in rows) or 1
    out = Text(justify="center")
    for i, row in enumerate(rows):
        for x, ch in enumerate(row):
            color = palette[((x * len(palette)) // width + shift) % len(palette)]
            out.append(ch, style=f"bold {color}")
        if i < 2:
            out.append("\n")
    return out


def gradient(text: str, palette: tuple[str, ...] = NEON, shift: int = 0) -> Text:
    out = Text()
    n = max(len(text), 1)
    for i, ch in enumerate(text):
        out.append(ch, style=f"bold {palette[((i * len(palette)) // n + shift) % len(palette)]}")
    return out


def xp_bar(into: int, need: int, width: int, color: str) -> Text:
    frac = 0.0 if need <= 0 else min(max(into / need, 0.0), 1.0)
    full = round(frac * width)
    return Text.assemble(("▰" * full, f"bold {color}"), ("▱" * (width - full), "#45475a"))


class HeroBar(Static):
    """Top bar: logo, Commander rank/level/XP, trophies, streak, missions."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__("", **kwargs)
        self.profile: dict[str, Any] = {}
        self.shift = 0

    def set_profile(self, profile: dict[str, Any] | None) -> None:
        self.profile = profile or {}
        self.refresh_bar()

    def tick(self) -> None:
        self.shift = (self.shift + 1) % len(NEON)
        self.refresh_bar()

    def refresh_bar(self) -> None:
        prof = self.profile
        me = (prof.get("players") or {}).get("commander") or {
            "level": 1, "into": 0, "need": 100, "title": "Recruit", "xp": 0}
        compact = bool(self.size.width) and self.size.width < 110
        t = Text()
        t.append(" ")
        t.append_text(gradient("◆ C R E W" if not compact else "◆CREW", NEON, self.shift))
        t.append("   ")
        t.append("♛ ", style="bold #f9e2af")
        t.append(f"{me['title']} ", style="bold #f9e2af")
        t.append(f"Lv {me['level']} ", style="bold")
        t.append_text(xp_bar(int(me["into"]), int(me["need"]), 8 if compact else 14, "#f9e2af"))
        t.append(f" {me['into']}/{me['need']} XP", style="dim")
        t.append(f"   🏆 {prof.get('unlocked', 0)}/{prof.get('total', 12)}", style="#f9e2af")
        streak = int(prof.get("streak", 0))
        if streak:
            t.append(f"   🔥 {streak}", style="bold #fab387")
        if not compact:
            t.append(f"   🚀 {prof.get('missions', 0)} shipped", style="#89b4fa")
            t.append("   t: trophies", style="dim")
        self.update(t)


# --------------------------------------------------------------------------- celebration

CONFETTI = "✦✧•◆★✶·⬥"


class CelebrationScreen(ModalScreen[None]):
    """MISSION COMPLETE: animated banner, confetti, stats, XP and unlocked achievements."""

    BINDINGS = [Binding("enter,escape,space,q", "dismiss(None)", "Continue")]

    def __init__(self, game: dict[str, Any], job_name: str) -> None:
        super().__init__()
        self.game = game
        self.job_name = job_name
        self.frame = 0
        self.particles: list[list[float]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="celebrate-box"):
            yield Static("", id="confetti-top")
            yield Static("", id="celebrate-banner")
            yield Static("", id="celebrate-body")
            yield Static("", id="confetti-bottom")

    def on_mount(self) -> None:
        self.query_one("#celebrate-body", Static).update(self._body())
        self._tick_confetti()
        self.set_interval(0.08, self._tick_confetti)

    def _confetti_row(self, width: int, density: float) -> Text:
        out = Text()
        for _ in range(width):
            if random.random() < density:
                out.append(random.choice(CONFETTI), style=random.choice(NEON + GOLD))
            else:
                out.append(" ")
        return out

    def _tick_confetti(self) -> None:
        self.frame += 1
        width = max(20, self.query_one("#celebrate-box").size.width - 4)
        density = max(0.04, 0.35 - self.frame * 0.006)
        top = Text("\n").join(self._confetti_row(width, density) for _ in range(2))
        bottom = Text("\n").join(self._confetti_row(width, density * 0.6) for _ in range(2))
        self.query_one("#confetti-top", Static).update(top)
        self.query_one("#confetti-bottom", Static).update(bottom)
        palette = GOLD if (self.frame // 6) % 2 else NEON
        big = Group(
            banner("MISSION", palette, self.frame // 2),
            banner("COMPLETE", palette, self.frame // 2 + 2),
        )
        self.query_one("#celebrate-banner", Static).update(big)

    def _body(self) -> RenderableType:
        g = self.game
        m = g.get("mission") or {}
        lines: list[RenderableType] = [Text(self.job_name, style="bold #cdd6f4", justify="center")]
        stats = Text(justify="center")
        stats.append(f"⚔ {m.get('quests', 0)} quests", style="bold #89b4fa")
        if m.get("tests"):
            stats.append(f"   🧪 {m['tests']} tests passing", style="bold #a6e3a1")
        if m.get("minutes") is not None:
            stats.append(f"   ⏱ {m['minutes']:.0f} min", style="bold #f9e2af")
        stats.append(f"   ↻ {m.get('retries', 0)} retries", style="bold #fab387")
        lines += [Text(""), stats, Text("")]
        xp = Text(f"+{m.get('xp', 0)} XP earned this mission", style="bold #f9e2af",
                  justify="center")
        lines.append(xp)
        for u in g.get("level_ups") or []:
            who = str(u["who"])
            lines.append(Text(f"⬆ LEVEL UP!  {who.title()} reached Lv {u['level']}"
                              f"  ({u.get('title', '')})",
                              style=f"bold {PLAYER_COLOR.get(who, '#f9e2af')}", justify="center"))
        achs = g.get("achievements") or []
        if achs:
            lines.append(Text(""))
            lines.append(Text("ACHIEVEMENTS UNLOCKED", style="bold #cba6f7", justify="center"))
            for a in achs:
                lines.append(Text(f"{a['icon']}  {a['name']} — {a['desc']}", justify="center",
                                  style="#cdd6f4"))
        lines += [Text(""), Text("The code is merged into main.  Press Enter to continue",
                                 style="dim", justify="center")]
        return Group(*lines)


# --------------------------------------------------------------------------- trophies

class TrophyScreen(ModalScreen[None]):
    """The trophy room: your rank, the party's levels and every achievement."""

    BINDINGS = [Binding("escape,t,q,enter,f6", "dismiss(None)", "Close")]

    def __init__(self, profile: dict[str, Any]) -> None:
        super().__init__()
        self.profile = profile

    def compose(self) -> ComposeResult:
        with Vertical(id="trophy-box", classes="dialog"):
            yield Static(banner("TROPHIES", GOLD), id="trophy-banner")
            yield Static(self._body(), id="trophy-body")

    def _body(self) -> RenderableType:
        prof = self.profile
        players = prof.get("players") or {}
        parts: list[RenderableType] = []
        for who in ("commander", "planner", "operator", "engineer"):
            p = players.get(who) or {"level": 1, "into": 0, "need": 100, "title": "", "xp": 0}
            color = PLAYER_COLOR[who]
            row = Text()
            row.append(f" {PLAYER_ICON[who]} {who.title():<10}", style=f"bold {color}")
            row.append(f"{p['title']:<11}", style=color)
            row.append(f"Lv {p['level']:<3} ", style="bold")
            row.append_text(xp_bar(int(p["into"]), int(p["need"]), 20, color))
            row.append(f"  {p['xp']} XP", style="dim")
            parts.append(row)
        parts.append(Text(""))
        head = Text()
        head.append(f" 🏆 {prof.get('unlocked', 0)} / {prof.get('total', 0)} achievements",
                    style="bold #f9e2af")
        head.append(f"    🚀 {prof.get('missions', 0)} missions shipped", style="#89b4fa")
        head.append(f"    🔥 {prof.get('streak', 0)} day streak", style="#fab387")
        parts.append(head)
        parts.append(Text(""))
        for a in prof.get("achievements") or []:
            if a.get("unlocked"):
                parts.append(Text.assemble(
                    (f"  {a['icon']}  ", ""), (f"{a['name']:<16}", "bold #a6e3a1"),
                    (a["desc"], "#cdd6f4")))
            else:
                parts.append(Text.assemble(
                    ("  🔒  ", "dim"), (f"{a['name']:<16}", "#585b70"), (a["desc"], "#585b70")))
        parts.append(Text("\n  Esc to close", style="dim"))
        return Group(*parts)
