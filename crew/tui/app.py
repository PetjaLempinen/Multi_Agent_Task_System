"""The `crew` dashboard: chat with the Planner, live task board, agent cards and activity log.

The TUI is only a client. Closing it (q) leaves the daemon and agents running; reopening it
rebuilds the full state from the daemon's snapshot and event log.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from rich.text import Text
from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import DataTable, Footer, Input

from crew.config.models import AgentRole
from crew.daemon.client import DaemonClient, DaemonError
from crew.events.models import Event, EventKind
from crew.tui.state import ViewState
from crew.tui.widgets.activity_log import QUIET, ActivityLog
from crew.tui.widgets.agent_card import AgentCard
from crew.tui.widgets.board import BoardPanel
from crew.tui.widgets.chat import HELP, ChatInput, ChatPanel, system_message
from crew.tui.widgets.dialogs import ApprovalScreen, ConfirmScreen, DiffScreen
from crew.tui.widgets.game_fx import CelebrationScreen, HeroBar, TrophyScreen
from crew.tui.widgets.status_bar import StatusBar

ClientFactory = Callable[[int | None], Awaitable[DaemonClient]]
ROLES = tuple(r.value for r in AgentRole)


async def _default_client(since: int | None) -> DaemonClient:
    return await DaemonClient.open(start=True, since=since)


class CrewApp(App[None]):
    TITLE = "crew"
    CSS_PATH = "theme.tcss"
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (120, "-wide")]
    VERTICAL_BREAKPOINTS = [(0, "-short"), (32, "-tall")]
    ENABLE_COMMAND_PALETTE = False

    BINDINGS = [
        Binding("p", "toggle_pause", "Pause/resume"),
        Binding("c", "cancel_task", "Cancel"),
        Binding("r", "retry_task", "Retry"),
        Binding("a", "approve", "Approve"),
        Binding("d", "diff", "Diff"),
        Binding("l", "focus_logs", "Logs"),
        Binding("f", "filter_logs", "Filter", show=False),
        Binding("i", "focus_chat", "Chat", show=False),
        Binding("1", "pane('chat')", "Chat", show=False),
        Binding("2", "pane('board')", "Board", show=False),
        Binding("3", "pane('agents')", "Agents", show=False),
        Binding("z", "maximize", "Zoom", show=False),
        Binding("t", "trophies", "Trophies"),
        Binding("q", "quit_ui", "Quit UI"),
        Binding("Q", "stop_daemon", "Stop daemon"),
        # Function keys work everywhere, including while typing in the chat input.
        Binding("f1", "focus_chat", "Chat", priority=True),
        Binding("f2", "pane('board')", "Board", priority=True),
        Binding("f3", "pane('agents')", "Agents", priority=True),
        Binding("f4", "focus_logs", "Logs", priority=True),
        Binding("f8", "approve", "Approve", priority=True),
        Binding("f9", "toggle_pause", "Pause", priority=True),
        Binding("f6", "trophies", "Trophies", priority=True),
    ]

    def __init__(
        self,
        default_path: str | None = None,
        client_factory: ClientFactory | None = None,
    ) -> None:
        super().__init__()
        self.state = ViewState()
        self.client: DaemonClient | None = None
        self.client_factory = client_factory or _default_client
        self.connection = "connecting"
        self.pending: list[Event] = []
        self.new_job_path: str | None = default_path
        self.new_job_mode = default_path is not None
        self._exiting = False
        self._last_detail: str | None = None
        self._chat_job: str | None = None

    # ------------------------------------------------------------------ layout

    def compose(self) -> ComposeResult:
        yield HeroBar(id="hero")
        with Horizontal(id="main"):
            yield ChatPanel(id="chat")
            yield BoardPanel(id="board")
            with VerticalScroll(id="agents") as agents:
                agents.border_title = "Agents"
                for role in ROLES:
                    yield AgentCard(role)
        yield ActivityLog(id="activity")
        yield StatusBar(id="status")
        yield Footer()

    def on_mount(self) -> None:
        self.theme = "catppuccin-mocha"
        self.screen.add_class("pane-chat")
        self.query_one(ChatInput).focus()
        self._focused_initially = False
        self.set_interval(0.1, self._drain_events)
        self.set_interval(0.12, self._spin)
        self.set_interval(0.35, lambda: self.query_one(HeroBar).tick())
        self.set_interval(1.0, self._refresh_status)
        self.set_interval(30.0, self._resync)
        self._connect_loop()

    # ------------------------------------------------------------------ connection

    @work(exclusive=True, group="connection")
    async def _connect_loop(self) -> None:
        since: int | None = None
        while not self._exiting:
            self.connection = "connecting"
            self._refresh_status()
            try:
                client = await self.client_factory(since)
            except Exception as exc:
                self.connection = f"offline: {str(exc)[:60]}"
                self._refresh_status()
                await asyncio.sleep(2)
                continue
            self.client = client
            self.state.load_snapshot(client.snapshot)
            if self._chat_job is None or self._chat_job not in self.state.jobs:
                self._chat_job = None
            client.on_event(self.pending.append)
            self.connection = "connected"
            if not self._focused_initially:
                self._focused_initially = True
                cur = self.state.jobs.get(self.state.current_job or "")
                if cur and cur.get("status") in ("done", "cancelled"):
                    # The last project is finished: a new message starts a new project.
                    self.new_job_mode = True
                    self._chat_job = None
                    self.state.dirty.add("chat")
                elif self.state.jobs and not self.new_job_mode:
                    # Returning user: land on the board so single-key shortcuts work at once.
                    self.action_pane("board")
            self._refresh_status()
            await client.closed.wait()
            since = client.last_event_id or None
            self.client = None
            if client.close_reason != "lagged":
                self.connection = "disconnected"
                self._refresh_status()
                await asyncio.sleep(1)

    async def _command(self, cmd: str, **args: Any) -> Any:
        if self.client is None:
            self.notify("Not connected to the daemon.", severity="error")
            return None
        try:
            return await self.client.command(cmd, **args)
        except (DaemonError, TimeoutError) as exc:
            self.notify(str(exc), severity="error", timeout=6)
            return None

    async def _resync(self) -> None:
        snap = await self._command("status") if self.client else None
        if isinstance(snap, dict):
            last = self.state.snapshot_event_id
            self.state.load_snapshot(snap)
            self.state.snapshot_event_id = max(last, self.state.snapshot_event_id)

    # ------------------------------------------------------------------ rendering

    def _drain_events(self) -> None:
        if self.pending:
            batch = self.pending[:]
            self.pending.clear()  # in place: the client holds a reference to .append
            for ev in batch:
                self.state.apply(ev)
                if ev.kind == EventKind.GAME and (ev.id or 0) > self.state.snapshot_event_id:
                    self._celebrate(ev)
                if ev.kind == EventKind.APPROVAL_REQUESTED:
                    self.bell()
                    self.notify(f"Approval needed: {ev.data.get('label')}", title="crew",
                                severity="warning", timeout=8)
            self.query_one(ActivityLog).write_events(batch)
        d = self.state.dirty
        if not d:
            return
        if {"tasks", "jobs"} & d:
            self._render_board()
        if "agents" in d:
            for role in ROLES:
                card_data = self.state.agents.get(role)
                if card_data:
                    self.query_one(f"#card-{role}", AgentCard).set_data(card_data)
        if {"chat", "jobs"} & d:
            self._render_chat()
        if "status" in d or "approvals" in d:
            self._refresh_status()
        if {"game", "agents"} & d:
            self._render_game()
        self.state.dirty.clear()

    def _render_game(self) -> None:
        profile = self.state.game
        self.query_one(HeroBar).set_profile(profile)
        players = profile.get("players") or {}
        for role in ROLES:
            self.query_one(f"#card-{role}", AgentCard).set_player(players.get(role))

    def _celebrate(self, ev: Event) -> None:
        d = ev.data
        if d.get("mission"):
            job = self.state.jobs.get(str(ev.job_id or ""), {})
            self.push_screen(CelebrationScreen(d, str(job.get("name") or "Mission")))
            return
        for u in d.get("level_ups") or []:
            self.notify(f"{str(u['who']).title()} reached Lv {u['level']} · {u.get('title', '')}",
                        title="⬆ LEVEL UP!", timeout=6)
        for a in d.get("achievements") or []:
            self.notify(f"{a['icon']}  {a['name']}: {a['desc']}",
                        title="🏆 Achievement unlocked", timeout=8)
        gained: dict[str, int] = {}
        for r in d.get("rewards") or []:
            gained[str(r["who"])] = gained.get(str(r["who"]), 0) + int(r["xp"])
        big = {w: x for w, x in gained.items() if x >= 40}
        if big:
            first = (d.get("rewards") or [{}])[0].get("why", "")
            msg = "  ".join(f"{w.title()} +{x} XP" for w, x in big.items())
            self.notify(f"{msg}\n{first}", title="★ Reward", timeout=4)

    def action_trophies(self) -> None:
        self.push_screen(TrophyScreen(self.state.game))

    def _render_board(self) -> None:
        board = self.query_one(BoardPanel)
        job = self.state.current_job
        board.update_tasks(self.state.job_tasks(job), self.state.counts(job))
        j = self.state.jobs.get(job or "")
        board.border_title = f"⚔ {j['name']}" if j else "⚔ Mission"
        self._render_detail(force=True)

    def _render_detail(self, force: bool = False) -> None:
        board = self.query_one(BoardPanel)
        tid = board.selected_task_id()
        if not force and tid == self._last_detail:
            return
        self._last_detail = tid
        task = self.state.tasks.get(tid or "")
        log = [e for e in self.state.task_log.get(tid or "", []) if e.kind not in QUIET]
        board.show_detail(task, log)

    def _render_chat(self) -> None:
        chat = self.query_one(ChatPanel)
        job_id = None if self.new_job_mode else self.state.current_job
        header = Text()
        if job_id and job_id in self.state.jobs:
            j = self.state.jobs[job_id]
            header.append(f"{j['name']} ", style="bold")
            header.append(f"[{j.get('status')}]\n", style="dim")
            path = str(j.get("path") or "")
            room = max(16, chat.size.width - 4)
            if len(path) > room:
                path = "…" + path[-(room - 1):]
            header.append(path, style="dim")
        else:
            where = self.new_job_path or "~/crew-workspaces/<name>"
            header.append("New job", style="bold")
            header.append(f" in {where}. Describe what you want.", style="dim")
        chat.set_header(header)
        events = self.state.chat.get(job_id or "", [])
        key = f"{job_id}:{len(events)}"
        if key == self._chat_job:
            return
        self._chat_job = key
        intro = None if events else (
            "Tell the Planner what you want built, researched or organized. It writes a "
            "spec and a task plan; the Operator and Engineer then work in the background.\n\n"
            + HELP
        )
        chat.show(events, intro=intro)

    def _refresh_status(self) -> None:
        self.query_one(StatusBar).render_state(self.state, self.connection)
        n = len(self.state.approvals)
        self.query_one("#agents").border_subtitle = f"{n} waiting for you" if n else ""

    def _spin(self) -> None:
        for card in self.query(AgentCard):
            card.tick()

    @on(DataTable.RowHighlighted, "#task-table")
    def _row_changed(self) -> None:
        self._render_detail()

    # ------------------------------------------------------------------ chat input

    @on(ChatInput.Submitted)
    async def _submitted(self, msg: ChatInput.Submitted) -> None:
        text = msg.text
        if text.startswith("/"):
            await self._slash(text)
            return
        job_id = None if self.new_job_mode else self.state.current_job
        res = await self._command("chat", text=text, job_id=job_id,
                                  path=self.new_job_path if job_id is None else None)
        if isinstance(res, dict) and res.get("job_id"):
            self.state.current_job = res["job_id"]
            self.new_job_mode = False
            self.new_job_path = None
            self.state.dirty |= {"chat", "tasks", "jobs"}

    async def _slash(self, text: str) -> None:
        cmd, _, arg = text[1:].partition(" ")
        arg = arg.strip()
        chat = self.query_one(ChatPanel)
        match cmd.lower():
            case "new":
                self.new_job_mode = True
                self.new_job_path = str(Path(arg).expanduser().resolve()) if arg else None
                self._chat_job = None
                self.state.dirty.add("chat")
            case "jobs":
                lines = [f"- `{j['id']}` {j['name']} [{j.get('status')}]"
                         for j in self.state.jobs.values()] or ["(no jobs yet)"]
                chat.append(system_message("**Jobs**\n" + "\n".join(lines)))
            case "job":
                if arg in self.state.jobs:
                    self.state.current_job = arg
                    self.new_job_mode = False
                    self._chat_job = None
                    await self._load_job_chat(arg)
                    self.state.dirty |= {"chat", "tasks", "jobs", "status"}
                else:
                    self.notify(f"No job {arg!r}. Try /jobs.", severity="warning")
            case "status":
                if self.state.current_job:
                    await self._command("chat", text="Give me a short status summary.",
                                        job_id=self.state.current_job)
            case "clear":
                res = await self._command("clear")
                n = len(res.get("cleared", [])) if isinstance(res, dict) else 0
                self.new_job_mode = True
                self.new_job_path = None
                self._chat_job = None
                self.state.dirty |= {"chat", "tasks", "jobs", "status"}
                self.notify(f"Cleared {n} finished project{'s' if n != 1 else ''}."
                            if n else "Nothing to clear: no finished projects.")
            case "pause":
                await self.action_toggle_pause(force=True)
            case "resume":
                await self.action_toggle_pause(force=False)
            case "help" | "?":
                chat.append(system_message(HELP))
            case _:
                self.notify(f"Unknown command /{cmd}. Try /help.", severity="warning")

    async def _load_job_chat(self, job_id: str) -> None:
        raw = await self._command("events", since=0, limit=5000, job_id=job_id)
        if isinstance(raw, list):
            evs = [Event.model_validate(r) for r in raw]
            self.state.chat[job_id] = [e for e in evs if e.kind in
                                       (EventKind.CHAT_USER, EventKind.CHAT_PLANNER)]

    # ------------------------------------------------------------------ actions

    def _selected_task(self) -> str | None:
        return self.query_one(BoardPanel).selected_task_id()

    async def action_toggle_pause(self, force: bool | None = None) -> None:
        pause = (not self.state.paused) if force is None else force
        await self._command("pause" if pause else "resume")

    @work
    async def action_cancel_task(self) -> None:
        tid = self._selected_task()
        if not tid:
            self.notify("Select a task on the board first.")
            return
        if await self.push_screen_wait(ConfirmScreen(f"Cancel task {tid}?")):
            await self._command("cancel", task_id=tid)

    async def action_retry_task(self) -> None:
        tid = self._selected_task()
        if tid and await self._command("retry", task_id=tid) is not None:
            self.notify(f"{tid} queued for retry.")

    @work
    async def action_approve(self) -> None:
        pending = list(self.state.approvals.values())
        if not pending:
            self.notify("Nothing is waiting for approval.")
            return
        choice = await self.push_screen_wait(ApprovalScreen(pending))
        if choice:
            approval_id, approve = choice
            await self._command("approve", id=approval_id, approve=approve)

    @work
    async def action_diff(self) -> None:
        tid = self._selected_task()
        if not tid:
            self.notify("Select a task on the board first.")
            return
        res = await self._command("diff", task_id=tid, timeout=30)
        if isinstance(res, dict):
            title = self.state.tasks.get(tid, {}).get("title", tid)
            await self.push_screen_wait(DiffScreen(f"Diff: {title} ({tid})", res["diff"]))

    def action_focus_logs(self) -> None:
        if self.screen.has_class("-narrow"):
            for p in ("chat", "board", "agents"):
                self.screen.remove_class(f"pane-{p}")
            self.screen.add_class("pane-board")
        self.query_one("#log").focus()

    def action_focus_chat(self) -> None:
        self.action_pane("chat")
        self.query_one(ChatInput).focus()

    def action_filter_logs(self) -> None:
        log = self.query_one(ActivityLog)
        log.add_class("-filtering")
        self.query_one("#log-filter", Input).focus()

    @on(Input.Changed, "#log-filter")
    def _filter_changed(self, event: Input.Changed) -> None:
        log = self.query_one(ActivityLog)
        log.filter_text = event.value.strip()
        log.rebuild(self.state.events)

    @on(Input.Submitted, "#log-filter")
    def _filter_done(self) -> None:
        self.query_one("#log").focus()

    def on_key(self, event: Any) -> None:
        if event.key == "escape":
            log = self.query_one(ActivityLog)
            if log.has_class("-filtering"):
                filt = self.query_one("#log-filter", Input)
                if not filt.value:
                    log.remove_class("-filtering")
                self.query_one("#log").focus()

    def action_pane(self, pane: str) -> None:
        for p in ("chat", "board", "agents"):
            self.screen.set_class(p == pane, f"pane-{p}")
        target = {"chat": "#chat-input", "board": "#task-table", "agents": "#agents"}[pane]
        with contextlib.suppress(Exception):
            self.query_one(target).focus()

    def action_maximize(self) -> None:
        if self.screen.maximized is not None:
            self.screen.minimize()
            return
        focused = self.focused
        if focused is not None:
            self.screen.maximize(focused)

    async def action_quit_ui(self) -> None:
        self._exiting = True
        if self.client:
            await self.client.close()
        self.exit()

    @work
    async def action_stop_daemon(self) -> None:
        if await self.push_screen_wait(
            ConfirmScreen("Stop the crew daemon? Running agents are interrupted and resume "
                          "next time it starts.")
        ):
            self._exiting = True
            await self._command("stop")
            if self.client:
                await self.client.close()
            self.exit()


def run_tui(default_path: str | None = None) -> int:
    CrewApp(default_path=default_path).run()
    return 0
