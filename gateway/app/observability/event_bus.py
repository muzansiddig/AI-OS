"""Canonical ExecutionEvent Bus supporting durable SQLite persistence, Last-Event-ID replay, owner isolation, and SSE streaming."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any, AsyncIterator

from app.core.logger import task_id_var, trace_id_var
from app.storage.database import Database, db as default_db

TERMINAL_EVENT_TYPES = frozenset(
    {
        "run_completed",
        "run_failed",
        "run_cancelled",
        "run_waiting_approval",
        "job_completed",
        "job_failed",
        "job_dead_lettered",
        "job_cancelled",
        "desktop_session_stopped",
    }
)

DESKTOP_EVENT_TYPES = frozenset(
    {
        "desktop_session_started",
        "desktop_window_matched",
        "desktop_action_started",
        "desktop_action_completed",
        "desktop_action_failed",
        "desktop_session_paused",
        "desktop_session_stopped",
        "desktop_permission_denied",
        "desktop_window_changed",
    }
)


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
    seq: int | None = None
    stream_type: str = "run"
    task_id: str | None = None
    trace_id: str | None = None
    step_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "event_id": self.event_id,
            "task_id": self.task_id,
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "step_id": self.step_id,
            "stream_type": self.stream_type,
            "owner_id": self.owner_id,
            "stage": self.stage,
            "event_type": self.event_type,
            "status": self.status,
            "timestamp": self.timestamp,
            "agent_id": self.agent_id,
            "payload": dict(self.payload),
        }

    def to_sse(self) -> str:
        return (
            f"id: {self.event_id}\n"
            f"event: {self.event_type}\n"
            f"data: {json.dumps(self.to_dict(), ensure_ascii=False, default=str)}\n\n"
        )


class ExecutionEventBus:
    """Thread-safe durable event bus with SQLite persistence, Last-Event-ID replay, zero-drop SSE subscribe, and DB ownership checks."""

    def __init__(
        self,
        *,
        database: Database | None = None,
        max_events_per_run: int = 200,
        max_tracked_runs: int = 100,
    ) -> None:
        self._db = database
        self._max_events = max(10, max_events_per_run)
        self._max_runs = max(10, max_tracked_runs)
        self._lock = threading.Lock()
        self._history: dict[str, deque[ExecutionEvent]] = {}
        self._run_order: deque[str] = deque()
        self._run_owners: dict[str, str] = {}
        self._subscribers: dict[str, list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[ExecutionEvent]]]] = defaultdict(list)
        self._mem_seq: int = 0
        self._dropped_events: int = 0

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
        stream_type: str = "run",
        task_id: str | None = None,
        trace_id: str | None = None,
        step_id: str | None = None,
        span_id: str | None = None,
        session_id: str | None = None,
    ) -> ExecutionEvent:
        ts = round(time.time(), 3)
        ev_id = f"ev_{uuid.uuid4().hex[:12]}"
        clean_payload = dict(payload or {})
        eff_task_id = (
            task_id
            or (str(clean_payload["task_id"]) if clean_payload.get("task_id") else None)
            or task_id_var.get()
        )
        ctx_trace = trace_id_var.get()
        eff_trace_id = (
            trace_id
            or (str(clean_payload["trace_id"]) if clean_payload.get("trace_id") else None)
            or (ctx_trace if ctx_trace and ctx_trace != "-" else None)
        )
        eff_step_id = (
            step_id
            or (str(clean_payload["step_id"]) if clean_payload.get("step_id") else None)
        )
        if eff_task_id is not None:
            clean_payload.setdefault("task_id", eff_task_id)
        if eff_trace_id is not None:
            clean_payload.setdefault("trace_id", eff_trace_id)
        if span_id is not None:
            clean_payload.setdefault("span_id", span_id)
        if session_id is not None:
            clean_payload.setdefault("session_id", session_id)
        seq: int | None = None

        if self._db is not None:
            with self._db.write_transaction() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO execution_events (
                        event_id, stream_id, stream_type, owner_id, stage,
                        event_type, status, agent_id, task_id, run_id, trace_id, step_id,
                        payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ev_id,
                        run_id,
                        stream_type,
                        owner_id,
                        stage,
                        event_type,
                        status,
                        agent_id,
                        eff_task_id,
                        run_id,
                        eff_trace_id,
                        eff_step_id,
                        json.dumps(clean_payload, ensure_ascii=False, default=str),
                        ts,
                    ),
                )
                seq = int(cur.lastrowid) if cur.lastrowid is not None else None

        with self._lock:
            if seq is None:
                self._mem_seq += 1
                seq = self._mem_seq
            ev = ExecutionEvent(
                event_id=ev_id,
                run_id=run_id,
                owner_id=owner_id,
                stage=stage,
                event_type=event_type,
                status=status,
                timestamp=ts,
                agent_id=agent_id,
                payload=clean_payload,
                seq=seq,
                stream_type=stream_type,
                task_id=eff_task_id,
                trace_id=eff_trace_id,
                step_id=eff_step_id,
            )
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
                loop.call_soon_threadsafe(self._enqueue_subscriber, q, ev)
            except Exception:
                with self._lock:
                    self._dropped_events += 1
        return ev

    def _enqueue_subscriber(self, q: asyncio.Queue[ExecutionEvent], ev: ExecutionEvent) -> None:
        try:
            q.put_nowait(ev)
        except asyncio.QueueFull:
            with self._lock:
                self._dropped_events += 1

    def verify_access(self, owner_id: str, run_id: str) -> None:
        """Authorize stream access using both in-memory registry and durable DB ownership (survives restarts)."""
        with self._lock:
            known_owner = self._run_owners.get(run_id)
        if known_owner is not None:
            if known_owner != owner_id:
                raise PermissionError("Execution event stream belongs to a different principal.")
            return
        if self._db is not None:
            db_owner = self._db.resolve_stream_owner(run_id)
            if db_owner is not None:
                with self._lock:
                    self._run_owners[run_id] = db_owner
                if db_owner != owner_id:
                    raise PermissionError("Execution event stream belongs to a different principal.")

    def get_history(
        self,
        owner_id: str,
        run_id: str,
        *,
        last_event_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        self.verify_access(owner_id, run_id)
        bounded_limit = max(1, min(limit, 500))

        if self._db is not None:
            after_seq = 0
            clean_cursor = (last_event_id or "").strip()
            with self._db.connection() as conn:
                if clean_cursor:
                    if clean_cursor.isdigit():
                        after_seq = int(clean_cursor)
                    else:
                        row = conn.execute(
                            "SELECT seq FROM execution_events WHERE stream_id = ? AND event_id = ? LIMIT 1",
                            (run_id, clean_cursor),
                        ).fetchone()
                        if row is not None:
                            after_seq = int(row["seq"])
                rows = conn.execute(
                    """
                    SELECT seq, event_id, stream_id, stream_type, owner_id, stage,
                           event_type, status, agent_id, task_id, run_id, trace_id, step_id,
                           payload_json, created_at
                    FROM execution_events
                    WHERE stream_id = ? AND seq > ?
                    ORDER BY seq ASC
                    LIMIT ?
                    """,
                    (run_id, after_seq, bounded_limit),
                ).fetchall()
            return [
                ExecutionEvent(
                    seq=int(r["seq"]),
                    event_id=str(r["event_id"]),
                    run_id=str(r["run_id"] or r["stream_id"]),
                    stream_type=str(r["stream_type"]),
                    owner_id=str(r["owner_id"]),
                    stage=str(r["stage"]),
                    event_type=str(r["event_type"]),
                    status=str(r["status"]),
                    agent_id=r["agent_id"],
                    task_id=r["task_id"],
                    trace_id=r["trace_id"],
                    step_id=r["step_id"],
                    payload=json.loads(r["payload_json"] or "{}"),
                    timestamp=float(r["created_at"]),
                ).to_dict()
                for r in rows
            ]

        with self._lock:
            events = list(self._history.get(run_id, []))

        clean_cursor = (last_event_id or "").strip()
        if clean_cursor:
            if clean_cursor.isdigit():
                cutoff = int(clean_cursor)
                events = [e for e in events if (e.seq or 0) > cutoff]
            else:
                for idx, e in enumerate(events):
                    if e.event_id == clean_cursor:
                        events = events[idx + 1 :]
                        break
        return [e.to_dict() for e in events[:bounded_limit]]

    async def stream_sse(
        self,
        owner_id: str,
        run_id: str,
        *,
        last_event_id: str | None = None,
        heartbeat_seconds: float = 15.0,
    ) -> AsyncIterator[str]:
        """Yield durable historical events (respecting Last-Event-ID) then live updates without subscribe-gap drops."""
        self.verify_access(owner_id, run_id)

        # Subscribe BEFORE reading backlog so zero events emitted mid-read are ever dropped
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[ExecutionEvent] = asyncio.Queue(maxsize=256)
        sub_entry = (loop, q)
        with self._lock:
            self._subscribers[run_id].append(sub_entry)

        seen_ids: set[str] = set()
        try:
            history = self.get_history(owner_id, run_id, last_event_id=last_event_id)
            for item in history:
                ev = ExecutionEvent(**item)
                seen_ids.add(ev.event_id)
                yield ev.to_sse()
                if ev.event_type in TERMINAL_EVENT_TYPES:
                    return

            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=heartbeat_seconds)
                    if ev.event_id in seen_ids:
                        continue
                    seen_ids.add(ev.event_id)
                    yield ev.to_sse()
                    if ev.event_type in TERMINAL_EVENT_TYPES:
                        break
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        finally:
            with self._lock:
                subs = self._subscribers.get(run_id, [])
                if sub_entry in subs:
                    subs.remove(sub_entry)

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "tracked_streams": len(self._history),
                "active_subscribers": sum(len(v) for v in self._subscribers.values()),
                "dropped_events": self._dropped_events,
            }


execution_event_bus = ExecutionEventBus(database=default_db)
