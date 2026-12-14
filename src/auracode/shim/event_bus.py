"""Mission Event Bus — Asynchronous WebSocket telemetry stream for Mission Command."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import AsyncIterator
from typing import Any

logger = logging.getLogger(__name__)


class MissionEventBus:
    """In-memory event bus broadcasting agent and system telemetry to web subscribers."""

    def __init__(self, max_history: int = 200) -> None:
        self.max_history = max_history
        self._lock = threading.RLock()
        self._history: deque[dict[str, Any]] = deque(maxlen=max_history)
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    @property
    def subscriber_count(self) -> int:
        """Return the number of actively connected subscribers."""
        with self._lock:
            return len(self._subscribers)

    def broadcast(self, event_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Broadcast an event to all connected subscriber queues and record in history.

        Safe to invoke from both the main asyncio thread and background worker threads.
        """
        event: dict[str, Any] = {
            "id": uuid.uuid4().hex[:8],
            "type": event_type,
            "timestamp": time.time(),
            "payload": payload,
        }
        with self._lock:
            self._history.append(event)
            subscribers = list(self._subscribers)

        for q in subscribers:
            try:
                # If queue belongs to a running loop in another thread, use threadsafe call
                q_loop = getattr(q, "_loop", None)
                try:
                    curr_loop = asyncio.get_running_loop()
                except RuntimeError:
                    curr_loop = None

                if q_loop and curr_loop != q_loop and q_loop.is_running():
                    q_loop.call_soon_threadsafe(q.put_nowait, event)
                else:
                    q.put_nowait(event)
            except Exception as exc:
                logger.debug(f"Failed to deliver event to subscriber queue: {exc}")

        return event

    async def subscribe(self) -> AsyncIterator[dict[str, Any]]:
        """Subscribe to the event stream, yielding events as they are broadcast."""
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        with self._lock:
            self._subscribers.add(q)
        try:
            while True:
                event = await q.get()
                yield event
        finally:
            with self._lock:
                self._subscribers.discard(q)

    def get_recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return the most recent events from the ring buffer up to limit."""
        with self._lock:
            events = list(self._history)
        return events[-limit:] if limit < len(events) else events

    def clear(self) -> None:
        """Clear all historical events."""
        with self._lock:
            self._history.clear()

    def bridge_black_events(
        self,
        store: Any,
        *,
        since_seq: int = 0,
        effort_id: str | None = None,
        limit: int = 100,
    ) -> int:
        """Poll BlackStore events since *since_seq* and broadcast onto MissionEventBus."""
        events = store.poll_events(since_seq=since_seq, effort_id=effort_id, limit=limit)
        highest_seq = since_seq
        for ev in events:
            seq = int(ev.get("seq", 0) or 0)
            if seq <= since_seq:
                continue
            ev_type = str(ev.get("event_type", "event") or "event")
            payload = dict(ev.get("payload") or {})
            payload.setdefault("seq", seq)
            if ev.get("effort_id"):
                payload.setdefault("effort_id", ev["effort_id"])
            if ev.get("ts"):
                payload.setdefault("ts", ev["ts"])
            self.broadcast(f"black.{ev_type}", payload)
            if seq > highest_seq:
                highest_seq = seq
        return highest_seq
