"""`crew` command line."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from typing import Any

from crew import __version__


def _print(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def _ascii_safe() -> None:
    # Windows consoles may not be UTF-8; never crash on an arrow or ellipsis.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(errors="replace")


# --------------------------------------------------------------------------- formatting


def format_status(snap: dict[str, Any]) -> str:
    lines: list[str] = []
    state = "PAUSED" if snap.get("paused") else "running"
    if snap.get("quota_until"):
        import datetime as dt

        when = dt.datetime.fromtimestamp(float(snap["quota_until"])).strftime("%H:%M")
        state = f"waiting for usage limit reset ({when})"
    from crew.usage import bar, crew_share, extra_usage, plan_status

    share = crew_share(snap.get("budget", {}))
    plan, _ = plan_status(snap.get("rate_info"), snap.get("quota_until"))
    extra = extra_usage(snap.get("rate_info"))
    lines.append(f"crew daemon: {state}")
    lines.append(
        f"Pro plan: {plan} | crew today: {bar(share, ascii_only=True)} {share:.0%}"
        " of its daily allowance"
        + (f" | extra usage: {extra}" if extra else "")
    )
    lines.append("")
    lines.append("Agents:")
    for a in snap.get("agents", []):
        task = f" [{a['task_id']}]" if a.get("task_id") else ""
        detail = f" - {a['detail']}" if a.get("detail") else ""
        lines.append(
            f"  {a['role']:<9} {a['model']:<7} {a['state']:<13}{task}{detail}"
        )
    tasks_by_job: dict[str, list[dict[str, Any]]] = {}
    for t in snap.get("tasks", []):
        tasks_by_job.setdefault(t["job_id"], []).append(t)
    for job in snap.get("jobs", [])[-8:]:
        lines.append("")
        lines.append(f"Job {job['id']} {job['name']} [{job['status']}]  {job['path']}")
        for t in tasks_by_job.get(job["id"], []):
            lines.append(
                f"  {t['status']:<12} {t['id']:<16} {t['assignee']:<9} {t['title']}"
                + (
                    f"  ! {t['error'][:70]}"
                    if t.get("error") and t["status"] in ("failed", "blocked")
                    else ""
                )
            )
    pend = snap.get("approvals", [])
    if pend:
        lines.append("")
        lines.append("Pending approvals (crew approve <id> [--deny]):")
        for p in pend:
            lines.append(f"  {p['id']}  {p['label']}  ({p['reason']})")
            if p.get("detail"):
                lines.extend(f"          | {ln}" for ln in str(p["detail"]).splitlines())
    return "\n".join(lines)


# --------------------------------------------------------------------------- commands


async def _client(start: bool = True) -> Any:
    from crew.daemon.client import DaemonClient

    return await DaemonClient.open(start=start)


async def cmd_run(text: str, path: str | None, follow: bool) -> int:
    c = await _client()
    try:
        res = await c.command("chat", text=text, path=path)
        job_id = res["job_id"]
        _print(f"Job {job_id} created. The Planner is working on it in the background.")
        _print("Open the dashboard with `crew`, or watch with `crew logs --follow`.")
        if follow:
            await _follow(c, job_id)
    finally:
        await c.close()
    return 0


async def _follow(c: Any, job_id: str | None) -> None:
    from crew.events.models import Event

    def show(ev: Event) -> None:
        if job_id and ev.job_id not in (None, job_id):
            return
        who = ev.agent or "-"
        _print(f"{ev.ts.astimezone():%H:%M:%S} {who:<9} {ev.kind.value:<18} {ev.summary()}")

    c.on_event(show)
    await c.closed.wait()


async def cmd_status() -> int:
    c = await _client(start=False)
    try:
        _print(format_status(await c.command("status")))
    finally:
        await c.close()
    return 0


async def cmd_logs(follow: bool, job: str | None, limit: int) -> int:
    from crew.daemon.client import DaemonClient
    from crew.events.models import Event

    c = await DaemonClient.open(start=False)
    try:
        start = max(0, int(c.snapshot.get("last_event_id", 0)) - limit)
        for raw in await c.command("events", since=start, limit=limit, job_id=job):
            ev = Event.model_validate(raw)
            who = ev.agent or "-"
            _print(f"{ev.ts.astimezone():%H:%M:%S} {who:<9} {ev.kind.value:<18} {ev.summary()}")
        if follow:
            c.last_event_id = int(c.snapshot.get("last_event_id", 0))
            await _follow(c, job)
    finally:
        await c.close()
    return 0


async def cmd_simple(name: str, **args: Any) -> int:
    c = await _client(start=False)
    try:
        res = await c.command(name, **args)
        _print(f"ok: {res}")
    finally:
        await c.close()
    return 0


def _tui(path: str | None = None) -> int:
    from crew.tui.app import run_tui

    return run_tui(default_path=path)


# --------------------------------------------------------------------------- entry point


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="crew",
        description="Local multi-agent system: Planner, Operator and Engineer agents.",
    )
    p.add_argument("--version", action="version", version=f"crew {__version__}")
    sub = p.add_subparsers(dest="command")

    sub.add_parser("ui", help="open the dashboard (default)")
    d = sub.add_parser("daemon", help="run the background orchestrator in this terminal")
    d.add_argument("--mock", action="store_true", help="use the zero-token mock backend")

    r = sub.add_parser("run", help="hand a task to the Planner without opening the UI")
    r.add_argument("task")
    r.add_argument("--path", help="project folder (default: ~/crew-workspaces/<name>)")
    r.add_argument("--follow", "-f", action="store_true", help="stream progress")

    n = sub.add_parser("new", help="open the dashboard with a project folder selected")
    n.add_argument("path")

    sub.add_parser("status", help="one-shot text summary")
    lg = sub.add_parser("logs", help="show the activity log")
    lg.add_argument("--follow", "-f", action="store_true")
    lg.add_argument("--job")
    lg.add_argument("-n", type=int, default=60, help="number of past events")
    sub.add_parser("stop", help="stop the daemon (running work is resumed next start)")
    sub.add_parser("pause", help="pause all agents")
    sub.add_parser("resume", help="resume all agents")
    sub.add_parser("clear", help="remove finished projects from the board (folders are kept)")
    a = sub.add_parser("approve", help="approve (or --deny) a pending action")
    a.add_argument("id")
    a.add_argument("--deny", action="store_true")
    c = sub.add_parser("cancel", help="cancel a task")
    c.add_argument("task_id")
    rt = sub.add_parser("retry", help="retry a failed/blocked/cancelled task")
    rt.add_argument("task_id")
    sub.add_parser("doctor", help="check login, git and configuration")
    return p


def doctor() -> int:
    import shutil

    from crew.config.loader import crew_home, ensure_global_config, load_config
    from crew.daemon.lifecycle import (
        auth_status,
        claude_binary,
        running_daemon,
        subscription_problem,
    )

    ok = True
    _print(f"crew {__version__}  home: {crew_home()}")
    _print(f"config: {ensure_global_config()}")
    try:
        cfg = load_config()
        _print(
            "config valid: yes  models: "
            + ", ".join(f"{r.value}={a.model}" for r, a in cfg.agents.items())
        )
    except Exception as exc:
        ok = False
        _print(f"config valid: NO - {exc}")
    _print(f"git: {shutil.which('git') or 'NOT FOUND'}")
    ok &= bool(shutil.which("git"))
    _print(f"claude binary: {claude_binary() or 'NOT FOUND'}")
    st = auth_status()
    problem = subscription_problem(st)
    _print(
        f"login: {st.get('authMethod')} / {st.get('subscriptionType')} -> "
        + ("OK (subscription, no API billing)" if not problem else f"PROBLEM: {problem}")
    )
    ok &= problem is None
    info = running_daemon()
    _print(f"daemon: {'running on port ' + str(info.port) if info else 'not running'}")
    _print("")
    _print(
        "Reminder: keep 'Usage credits' OFF at claude.ai > Settings > Usage so a plan limit can"
        " never turn into paid usage."
    )
    return 0 if ok else 1


def main(argv: Sequence[str] | None = None) -> int:
    _ascii_safe()
    args = build_parser().parse_args(argv)
    cmd = args.command
    try:
        if cmd in (None, "ui"):
            return _tui()
        if cmd == "new":
            return _tui(args.path)
        if cmd == "daemon":
            from crew.daemon.lifecycle import run_daemon

            return run_daemon("mock" if args.mock else None)
        if cmd == "doctor":
            return doctor()
        if cmd == "run":
            return asyncio.run(cmd_run(args.task, args.path, args.follow))
        if cmd == "status":
            return asyncio.run(cmd_status())
        if cmd == "logs":
            return asyncio.run(cmd_logs(args.follow, args.job, args.n))
        if cmd == "approve":
            return asyncio.run(cmd_simple("approve", id=args.id, approve=not args.deny))
        if cmd in ("stop", "pause", "resume", "clear"):
            return asyncio.run(cmd_simple(cmd))
        if cmd in ("cancel", "retry"):
            return asyncio.run(cmd_simple(cmd, task_id=args.task_id))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        from crew.daemon.client import DaemonError

        if isinstance(exc, DaemonError | ConnectionError | OSError | TimeoutError):
            sys.stderr.write(f"crew: {exc}\n")
            return 1
        raise
    return 0
