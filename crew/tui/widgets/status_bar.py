"""Bottom status line: plan usage, crew's share today, approvals, job, connection."""

from __future__ import annotations

import time
from datetime import datetime

from rich.text import Text
from textual.widgets import Static

from crew.tui.state import ViewState
from crew.tui.widgets.styling import meter
from crew.usage import crew_share, extra_usage, plan_status


def _elapsed(since_iso: str | None) -> str:
    if not since_iso:
        return "–"
    try:
        start = datetime.fromisoformat(since_iso)
    except ValueError:
        return "–"
    secs = int(time.time() - start.timestamp())
    h, rem = divmod(max(0, secs), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class StatusBar(Static):
    def render_state(self, state: ViewState, connection: str) -> None:
        job = state.jobs.get(state.current_job or "")
        conn_style = {"connected": "#a6e3a1", "connecting": "#f9e2af"}.get(connection, "#f38ba8")
        t = Text()
        t.append(f" ● {connection} ", style=f"bold {conn_style}")
        if state.quota_until:
            when = datetime.fromtimestamp(float(state.quota_until)).strftime("%H:%M")
            t.append(f" USAGE LIMIT – resumes {when} ", style="bold black on #fab387")
        elif state.paused:
            t.append(" PAUSED ", style="bold black on #f9e2af")
        n = len(state.approvals)
        if n:
            t.append(f" {n} approval{'s' if n > 1 else ''} pending (a/F8) ",
                     style="bold black on #cba6f7")
        compact = bool(self.size.width) and self.size.width < 110
        plan, level = plan_status(state.rate_info, state.quota_until)
        plan_style = {"ok": "#a6e3a1", "warn": "bold #f9e2af", "limit": "bold #f38ba8"}.get(
            level, "dim")
        t.append("  Pro: ", style="dim")
        t.append(plan, style=plan_style)
        share = crew_share(state.budget)
        t.append("  crew today ", style="dim")
        t.append_text(meter(share, 6 if compact else 10, "#f9e2af" if share >= 0.8 else "#89b4fa"))
        t.append(f" {share:.0%}", style="dim")
        extra = extra_usage(state.rate_info)
        if extra == "ON":
            t.append("  extra usage: ON", style="bold #f38ba8")
        elif extra == "off" and not compact:
            t.append("  extra usage: off", style="dim #a6e3a1")
        if job:
            name = str(job.get("name"))
            if compact and len(name) > 18:
                name = name[:17] + "…"
            t.append(f"  {name} [{job.get('status')}]", style="")
            t.append(f"  ⏱ {_elapsed(job.get('created_at'))}", style="dim")
        self.update(t)
