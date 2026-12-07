"""Async client for the daemon's WebSocket API (used by the CLI and the TUI)."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
from collections.abc import Awaitable, Callable
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed

from crew.daemon.lifecycle import DaemonInfo, running_daemon, spawn_daemon
from crew.events.models import Event

EventHandler = Callable[[Event], Awaitable[None] | None]


class DaemonError(RuntimeError):
    pass


class DaemonClient:
    def __init__(self, info: DaemonInfo) -> None:
        self.info = info
        self.ws: ClientConnection | None = None
        self.snapshot: dict[str, Any] = {}
        self.last_event_id = 0
        self._ids = itertools.count(1)
        self._waiting: dict[int, asyncio.Future[Any]] = {}
        self._handlers: list[EventHandler] = []
        self._reader: asyncio.Task[None] | None = None
        self.closed = asyncio.Event()
        self.close_reason = ""

    @classmethod
    async def open(cls, *, start: bool = True, since: int | None = None) -> DaemonClient:
        info = running_daemon()
        if info is None:
            if not start:
                raise DaemonError("crew daemon is not running (start it with `crew daemon`)")
            info = await asyncio.to_thread(spawn_daemon)
        client = cls(info)
        await client.connect(since)
        return client

    def on_event(self, handler: EventHandler) -> None:
        self._handlers.append(handler)

    async def connect(self, since: int | None = None) -> None:
        self.closed.clear()
        self.ws = await connect(self.info.url, max_size=8 * 2**20, open_timeout=10)
        await self.ws.send(json.dumps({"type": "hello", "token": self.info.token, "since": since}))
        first = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
        if first.get("type") != "snapshot":
            raise DaemonError(f"daemon refused connection: {first.get('reason', first)}")
        self.snapshot = first["data"]
        self._reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        assert self.ws is not None
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                kind = msg.get("type")
                if kind == "event":
                    ev = Event.model_validate(msg["event"])
                    if ev.id is not None and ev.id <= self.last_event_id:
                        continue
                    self.last_event_id = ev.id or self.last_event_id
                    for h in list(self._handlers):
                        res = h(ev)
                        if asyncio.iscoroutine(res):
                            await res
                elif kind == "reply":
                    fut = self._waiting.pop(int(msg["id"]), None)
                    if fut and not fut.done():
                        if msg.get("ok"):
                            fut.set_result(msg.get("data"))
                        else:
                            fut.set_exception(DaemonError(str(msg.get("error"))))
                elif kind == "bye":
                    self.close_reason = str(msg.get("reason", ""))
        except ConnectionClosed:
            pass
        finally:
            for fut in self._waiting.values():
                if not fut.done():
                    fut.set_exception(DaemonError("connection to daemon lost"))
            self._waiting.clear()
            self.closed.set()

    async def command(self, cmd: str, timeout: float = 60, **args: Any) -> Any:
        if self.ws is None or self.closed.is_set():
            raise DaemonError("not connected to the daemon")
        cid = next(self._ids)
        fut: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._waiting[cid] = fut
        await self.ws.send(json.dumps({"type": "cmd", "id": cid, "cmd": cmd, "args": args}))
        return await asyncio.wait_for(fut, timeout)

    async def close(self) -> None:
        if self.ws is not None:
            with contextlib.suppress(Exception):
                await self.ws.close()
        if self._reader is not None:
            self._reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._reader
