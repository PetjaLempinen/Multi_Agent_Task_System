"""WebSocket server on localhost: streams events and accepts commands."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.server import Server, ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from crew.daemon.orchestrator import Orchestrator
from crew.daemon.protocol import REPLAY_LIMIT
from crew.events.models import Event

log = logging.getLogger(__name__)


def _event_msg(ev: Event) -> str:
    return json.dumps({"type": "event", "event": ev.model_dump(mode="json")})


class DaemonServer:
    def __init__(
        self,
        orch: Orchestrator,
        token: str,
        host: str = "127.0.0.1",
        port: int = 0,
        on_stop: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        self.orch = orch
        self.token = token
        self.host = host
        self.port = port
        self.on_stop = on_stop
        self._server: Server | None = None

    async def start(self) -> int:
        self._server = await serve(
            self._handle, self.host, self.port, max_size=8 * 2**20, ping_interval=20
        )
        sock = next(iter(self._server.sockets))
        self.port = int(sock.getsockname()[1])
        return self.port

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 5)

    async def _handle(self, ws: ServerConnection) -> None:
        try:
            hello = json.loads(await asyncio.wait_for(ws.recv(), 10))
        except (TimeoutError, ConnectionClosed, json.JSONDecodeError):
            return
        if hello.get("type") != "hello" or not hmac.compare_digest(
            str(hello.get("token", "")), self.token
        ):
            await ws.send(json.dumps({"type": "bye", "reason": "unauthorized"}))
            await ws.close()
            return

        bus = self.orch.bus
        sub = bus.subscribe()
        try:
            await ws.send(
                json.dumps({"type": "snapshot", "data": self.orch.snapshot()}, default=str)
            )
            since = hello.get("since")
            backlog = (
                bus.store.events_since(int(since), limit=5000)
                if isinstance(since, int)
                else bus.store.recent_events(REPLAY_LIMIT)
            )
            last = 0
            for ev in backlog:
                await ws.send(_event_msg(ev))
                last = ev.id or last
            sender = asyncio.create_task(self._pump(ws, sub, last))
            try:
                async for raw in ws:
                    await self._command(ws, raw)
            finally:
                sender.cancel()
        except ConnectionClosed:
            pass
        finally:
            sub.close()

    async def _pump(self, ws: ServerConnection, sub: Any, after: int) -> None:
        try:
            while True:
                ev = await sub.get()
                if ev is None:  # fell behind: tell the client to reconnect and replay
                    await ws.send(json.dumps({"type": "bye", "reason": "lagged"}))
                    await ws.close()
                    return
                if (ev.id or 0) <= after:
                    continue
                await ws.send(_event_msg(ev))
        except ConnectionClosed:
            return

    async def _command(self, ws: ServerConnection, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        if msg.get("type") != "cmd":
            return
        cid = msg.get("id")
        cmd = str(msg.get("cmd", ""))
        args = msg.get("args") or {}
        try:
            data = await self.dispatch(cmd, args)
            reply = {"type": "reply", "id": cid, "ok": True, "data": data, "error": None}
        except Exception as exc:  # report every command failure to the client
            log.info("command %s failed: %s", cmd, exc)
            reply = {"type": "reply", "id": cid, "ok": False, "data": None, "error": str(exc)}
        with contextlib.suppress(ConnectionClosed):
            await ws.send(json.dumps(reply, default=str))
        if cmd == "stop" and reply["ok"] and self.on_stop is not None:
            stopper = self.on_stop
            asyncio.get_running_loop().call_later(0.2, lambda: asyncio.ensure_future(stopper()))

    async def dispatch(self, cmd: str, args: dict[str, Any]) -> Any:
        o = self.orch
        match cmd:
            case "chat":
                text = str(args.get("text", "")).strip()
                if not text:
                    raise ValueError("empty message")
                job_id = await o.chat(text, job_id=args.get("job_id"), path=args.get("path"))
                return {"job_id": job_id}
            case "status":
                return o.snapshot()
            case "pause":
                await o.pause_all()
                return {"paused": True}
            case "resume":
                o.resume_all()
                return {"paused": False}
            case "cancel":
                return (await o.cancel_task(str(args["task_id"]))).model_dump(mode="json")
            case "retry":
                return o.retry_task(str(args["task_id"])).model_dump(mode="json")
            case "approve":
                ok = o.approvals.resolve(str(args["id"]), bool(args.get("approve", True)))
                if not ok:
                    raise ValueError("no such pending approval")
                return {"resolved": True}
            case "diff":
                return {"diff": await o.task_diff(str(args["task_id"]))}
            case "events":
                evs = o.store.events_since(
                    int(args.get("since", 0)),
                    limit=int(args.get("limit", 500)),
                    job_id=args.get("job_id"),
                )
                return [e.model_dump(mode="json") for e in evs]
            case "clear":
                return {"cleared": o.clear_finished()}
            case "stop":
                return {"stopping": True}
            case _:
                raise ValueError(f"unknown command {cmd!r}")
