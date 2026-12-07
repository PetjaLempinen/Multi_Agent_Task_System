"""In-process event bus. Publishing persists the event (SQLite + JSONL) and fans it out."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from crew.board.store import Store
from crew.events.audit import AuditLog
from crew.events.models import Event, EventKind

log = logging.getLogger(__name__)


class Subscription:
    def __init__(self, bus: EventBus, maxsize: int) -> None:
        self._bus = bus
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=maxsize)
        self.lagged = False

    async def get(self) -> Event | None:
        """Next event, or None once the subscription is closed (e.g. it fell behind)."""
        return await self.queue.get()

    def close(self) -> None:
        self._bus.unsubscribe(self)


class EventBus:
    def __init__(self, store: Store, audit: AuditLog | None = None) -> None:
        self.store = store
        self.audit = audit
        self._subs: set[Subscription] = set()
        self._listeners: list[Callable[[Event], None]] = []

    def add_listener(self, fn: Callable[[Event], None]) -> None:
        """Called synchronously after every publish (after subscribers are fed)."""
        self._listeners.append(fn)

    def subscribe(self, maxsize: int = 10_000) -> Subscription:
        sub = Subscription(self, maxsize)
        self._subs.add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self._subs.discard(sub)

    def publish(self, event: Event) -> Event:
        """Persist and broadcast. Synchronous so it can be called from any coroutine."""
        stored = self.store.append_event(event)
        if self.audit is not None:
            try:
                self.audit.write(stored)
            except OSError:
                log.exception("audit write failed")
        for sub in list(self._subs):
            try:
                sub.queue.put_nowait(stored)
            except asyncio.QueueFull:
                # A slow client: drop it; it reconnects and replays from its last id.
                sub.lagged = True
                self._subs.discard(sub)
                while not sub.queue.empty():
                    sub.queue.get_nowait()
                sub.queue.put_nowait(None)
        for fn in list(self._listeners):
            try:
                fn(stored)
            except Exception:
                log.exception("event listener failed")
        return stored

    def emit(
        self,
        kind: EventKind,
        *,
        job_id: str | None = None,
        task_id: str | None = None,
        agent: str | None = None,
        **data: Any,
    ) -> Event:
        return self.publish(
            Event(kind=kind, job_id=job_id, task_id=task_id, agent=agent, data=data)
        )
