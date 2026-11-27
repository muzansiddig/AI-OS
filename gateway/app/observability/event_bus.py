"""Canonical ExecutionEvent Bus supporting owner-isolated event history and SSE live streaming."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator


@dataclass(frozen=True)
class ExecutionEvent:
    event_id: str
    run_id: str
    owner_id: str
    stage: str  # "planning" | "decision" | "execution" | "review" | "verification" | "lifecycle"
    event_type: str
    status: str
    timestamp: float
    agent_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "run_id": self.run_id,
            "owner_id": self.owner_id,
            "stage": self.stage,
            "event_type": self.event_type,
            "status": self.status,
            "timestamp": self.timestamp,
            "agent_id": self.agent_id,
            "payload": dict(self.payload),
        }

    def to_sse(self) -> str:
        return f"id: {self.event_id}\nevent: {self.event_type}\ndata: {json.dumps(self.to_dict(), ensure_ascii=False, default=str)}\n\n"


class ExecutionEventBus:
    """Thread-safe bounded event history + async subscriber fan-out for SSE streaming."""

    def __init__(self, *, max_events_per_run: int = 200, max_tracked_runs: int = 100) -> None:
        self._max_events = max(10, max_events_per_run)
        self._max_runs = max(10, max_tracked_runs)
        self._lock = threading.Lock()
        self._history: dict[str, deque[ExecutionEvent]] = {}
        self._run_order: deque[str] = deque()
        self._run_owners: dict[str, str] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[ExecutionEvent]]]] = defaultdict(list)

    def emit(
        self,
        *,
        run_id: str,
        owner_id: str,
        stage: str,
        event_type: str,
        status: str = "info",
        agent_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> ExecutionEvent:
        ev = ExecutionEvent(
            event_id=f"ev_{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            owner_id=owner_id,
            stage=stage,
            event_type=event_type,
            status=status,
            timestamp=round(time.time(), 3),
            agent_id=agent_id,
            payload=dict(payload or {}),
        )
        with self._lock:
            if run_id not in self._history:
                if len(self._run_order) >= self._max_runs:
                    evicted = self._run_order.popleft()
                    self._history.pop(evicted, None)
                    self._run_owners.pop(evicted, None)
                    self._subscribers.pop(evicted, None)
                self._history[run_id] = deque(maxlen=self._max_events)
                self._run_order.append(run_id)
                self._run_owners[run_id] = owner_id
            self._history[run_id].append(ev)
            subs = list(self._subscribers.get(run_id, []))

        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, ev)
            except Exception:
                pass
        return ev

    def get_history(self, owner_id: str, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            known_owner = self._run_owners.get(run_id)
            if known_owner is not None and known_owner != owner_id:
                raise PermissionError("Execution event stream belongs to a different principal.")
            events = list(self._history.get(run_id, []))
        return [e.to_dict() for e in events]

    async def stream_sse(
        self,
        owner_id: str,
        run_id: str,
        *,
        heartbeat_seconds: float = 15.0,
    ) -> AsyncIterator[str]:
        """Yield historical events followed by live SSE updates until terminal event or client disconnect."""
        history = self.get_history(owner_id, run_id)
        for item in history:
            ev = ExecutionEvent(**item)
            yield ev.to_sse()
            if ev.event_type in {"run_completed", "run_failed", "run_cancelled"}:
                return

        loop = asyncio.get_running_loop()
        q: asyncio.Queue[ExecutionEvent] = asyncio.Queue(maxsize=128)
        sub_entry = (loop, q)
        with self._lock:
            self._subscribers[run_id].append(sub_entry)
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=heartbeat_seconds)
                    yield ev.to_sse()
                    if ev.event_type in {"run_completed", "run_failed", "run_cancelled"}:
                        break
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(run_id, [])
                if sub_entry in subs:
                    subs.remove(sub_entry)


execution_event_bus = ExecutionEventBus()
