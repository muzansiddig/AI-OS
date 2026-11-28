"""Comprehensive verification suite for Phase 1: AI Observability — Trace Architecture.

Covers every required invariant without requiring loopback sockets (runs identically in Windows sandbox & CI):
1. Request creates distinct task_id, run_id, and trace_id (never mixed with request_id).
2. Every dispatch in a run carries the same task_id, run_id, and trace_id via HTTP headers (not prompt text).
3. Re-executing a task keeps task_id and creates a new run_id and new trace_id.
4. Step retry inside a run keeps the same run_id and trace_id and increments attempt.
5. agent_executions persists run_id; real v7 -> v8 schema migration preserves legacy rows with NULL run_id.
6. Execution events and SSE frames carry task_id, run_id, trace_id, and step_id.
7. Event replay after restart works with fresh Database + ExecutionEventBus instances and Last-Event-ID.
8. Ownership checks block cross-user reads of tasks, runs, traces, and events.
9. Legacy requests without traceparent continue working; valid traceparent is extracted; Prometheus has no task_id/owner_id labels.
10. Failures in span recording or span exporters never stop or fail task execution.
11. Late step completion cannot turn a CANCELLED task or run into COMPLETED.
12. Structured JSON logger emits separated request_id, trace_id, task_id, run_id and redacts secrets/headers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

import app.main as main_mod
import app.orchestration.orchestrator as orch_mod
import app.services.dispatcher as disp_mod
from app.core.logger import JsonFormatter, bind_log_context, request_id_var, run_id_var, task_id_var, trace_id_var
from app.memory.session import MemoryManager, OwnershipError
from app.observability.circuit_breaker import CircuitBreakerRegistry
from app.observability.event_bus import ExecutionEvent, ExecutionEventBus
from app.observability.metrics import format_traceparent, metrics, new_span_id, new_trace_id, parse_traceparent
from app.orchestration.orchestrator import Orchestrator, TaskState
from app.security.auth import DEFAULT_SCOPES, Principal
from app.services.dispatcher import Dispatcher
from app.services.registry import ServiceRegistry
from app.storage.database import (
    SCHEMA_VERSION,
    Database,
    _MIGRATION_V1,
    _MIGRATION_V2,
    _MIGRATION_V3,
    _MIGRATION_V4,
    _MIGRATION_V5,
    _MIGRATION_V6,
    _MIGRATION_V7,
)


def _principal(owner_id: str) -> Principal:
    return Principal(owner_id=owner_id, scopes=DEFAULT_SCOPES, token_fingerprint=f"fp_{owner_id}")


def _build_orchestrator(tmp_path: Path, db_name: str = "trace.db"):
    db = Database(tmp_path / db_name)
    mem = MemoryManager(database=db)
    bus = ExecutionEventBus(database=db)
    disp = Dispatcher(breakers=CircuitBreakerRegistry(), database=db, registry=ServiceRegistry())
    orch = Orchestrator(database=db, memory=mem, disp=disp, event_bus=bus)
    return db, mem, bus, disp, orch


def _drive_coro_sync(coro):
    """Drive a coroutine whose awaits resolve synchronously (no ProactorEventLoop socketpair needed)."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("Coroutine suspended unexpectedly in synchronous test double")


def _patch_async_helpers_for_sandbox(monkeypatch):
    """Replace asyncio.to_thread and asyncio.gather with zero-socket synchronous coroutines."""

    async def _sync_to_thread(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    async def _sync_gather(*coros):
        results = []
        for c in coros:
            results.append(await c)
        return results

    class _ImmediateSemaphore:
        def __init__(self, value: int = 1):
            self._value = value

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

    monkeypatch.setattr(orch_mod.asyncio, "to_thread", _sync_to_thread)
    monkeypatch.setattr(orch_mod.asyncio, "gather", _sync_gather)
    monkeypatch.setattr(orch_mod.asyncio, "Semaphore", _ImmediateSemaphore)


# ---------------------------------------------------------------------------
# 1 & 2. Request creates task_id/run_id/trace_id; every dispatch carries same IDs via HTTP headers
# ---------------------------------------------------------------------------


def test_1_and_2_dispatch_carries_task_run_trace_via_headers_not_prompt(tmp_path: Path, monkeypatch):
    _patch_async_helpers_for_sandbox(monkeypatch)
    db, _mem, _bus, _disp, orch = _build_orchestrator(tmp_path)
    alice = _principal("alice")
    captured_calls: list[dict] = []

    async def _fake_chat(service, payload, timeout=None, request_id=None, trace_headers=None):
        captured_calls.append(
            {
                "service": service,
                "payload": dict(payload),
                "request_id": request_id,
                "trace_headers": dict(trace_headers or {}),
            }
        )
        return {
            "success": True,
            "status_code": 200,
            "data": {"status": "completed", "result": {"summary": "Listed files safely."}},
            "duration_ms": 12.0,
        }

    monkeypatch.setattr(disp_mod.client, "chat", _fake_chat)

    res = _drive_coro_sync(
        orch.execute_async(
            principal=alice,
            prompt="Run a multi-agent workflow with a team of agents",
            request_id="req_http_only_123",
            trace_id="4bf92f3577b34da6a3ce929d0e0e4736",
        )
    )

    assert res["state"] == TaskState.COMPLETED.value
    assert res["request_id"] == "req_http_only_123"
    assert res["task_id"].startswith("task_")
    assert res["run_id"].startswith("run_")
    assert res["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    # request_id and trace_id must NEVER be mixed
    assert res["request_id"] != res["trace_id"]

    assert len(captured_calls) >= 1
    for call in captured_calls:
        # Trace context sent via HTTP headers, NOT injected into prompt text
        assert call["request_id"] == "req_http_only_123"
        hdrs = call["trace_headers"]
        assert hdrs["X-Trace-ID"] == res["trace_id"]
        assert hdrs["X-AI-OS-Task-ID"] == res["task_id"]
        assert hdrs["X-AI-OS-Run-ID"] == res["run_id"]
        assert hdrs["X-AI-OS-Step-ID"].startswith("step_")
        parsed_tp = parse_traceparent(hdrs["traceparent"])
        assert parsed_tp is not None
        assert parsed_tp[0] == "4bf92f3577b34da6a3ce929d0e0e4736"
        assert res["run_id"] not in call["payload"]["prompt"]
        assert res["trace_id"] not in call["payload"]["prompt"]

    # End-to-end lookup: task_id -> run_id -> trace_id -> planning + execution + dispatch + verification
    runs = db.list_task_runs("alice", task_id=res["task_id"])
    assert len(runs) == 1
    assert runs[0]["run_id"] == res["run_id"]
    assert runs[0]["trace_id"] == res["trace_id"]
    assert runs[0]["status"] == TaskState.COMPLETED.value
    assert runs[0]["ended_at"] is not None

    trace = db.get_trace("alice", res["trace_id"])
    assert trace is not None
    stages = {s["stage"] for s in trace["spans"]}
    assert {"lifecycle", "planning", "execution", "agent_dispatch", "verification"}.issubset(stages)
    assert len(trace["executions"]) == len(captured_calls)
    assert all(e["run_id"] == res["run_id"] and e["trace_id"] == res["trace_id"] for e in trace["executions"])
    db.close_connections()


# ---------------------------------------------------------------------------
# 3. Re-executing a task creates a new run_id and new trace_id while preserving task_id
# ---------------------------------------------------------------------------


def test_3_rerun_task_creates_new_run_id_and_new_trace_id(tmp_path: Path):
    db, _mem, _bus, _disp, orch = _build_orchestrator(tmp_path)
    alice = _principal("alice")

    def _ok_runner(step, payload):
        return {"success": True, "status_code": 200, "data": {"status": "completed", "result": {"summary": "done"}}}

    first = orch.execute_sync(
        principal=alice,
        prompt="Run a multi-agent workflow with a team of agents",
        request_id="req_first",
        step_runner=_ok_runner,
    )
    second = orch.rerun_task_sync(
        principal=alice,
        task_id=first["task_id"],
        request_id="req_second",
        step_runner=_ok_runner,
    )

    assert second["task_id"] == first["task_id"]
    assert second["run_id"] != first["run_id"]
    assert second["trace_id"] != first["trace_id"]
    assert first["trace_id"] != first["request_id"]
    assert second["trace_id"] != second["request_id"]

    runs = db.list_task_runs("alice", task_id=first["task_id"])
    assert len(runs) == 2
    assert {r["run_id"] for r in runs} == {first["run_id"], second["run_id"]}
    assert {r["trace_id"] for r in runs} == {first["trace_id"], second["trace_id"]}
    db.close_connections()


# ---------------------------------------------------------------------------
# 4 & 5. Step retry inside a run keeps same run_id & trace_id, increments attempt, persists run_id
# ---------------------------------------------------------------------------


def test_4_and_5_step_retry_keeps_run_and_trace_increments_attempt_and_persists_run_id(tmp_path: Path, monkeypatch):
    _patch_async_helpers_for_sandbox(monkeypatch)
    db, _mem, _bus, _disp, orch = _build_orchestrator(tmp_path)
    alice = _principal("alice")
    call_counter = {"n": 0}

    async def _flaky_chat(service, payload, timeout=None, request_id=None, trace_headers=None):
        call_counter["n"] += 1
        if call_counter["n"] == 1:
            return {"success": False, "status_code": 503, "error": "transient_error", "message": "Try again"}
        return {
            "success": True,
            "status_code": 200,
            "data": {"status": "completed", "result": {"summary": "Succeeded on retry"}},
            "duration_ms": 9.0,
        }

    monkeypatch.setattr(disp_mod.client, "chat", _flaky_chat)

    res = _drive_coro_sync(
        orch.execute_async(
            principal=alice,
            prompt="Run a multi-agent workflow with a team of agents",
            request_id="req_retry_test",
        )
    )

    assert res["state"] == TaskState.COMPLETED.value
    assert call_counter["n"] == 2
    assert res["steps"][0]["attempts"] == 2

    execs = db.list_agent_executions("alice", run_id=res["run_id"])
    execs_sorted = sorted(execs, key=lambda r: r["attempt"])
    assert len(execs_sorted) == 2
    assert [e["attempt"] for e in execs_sorted] == [1, 2]
    assert [e["status"] for e in execs_sorted] == ["failed", "completed"]
    assert all(e["task_id"] == res["task_id"] for e in execs_sorted)
    assert all(e["run_id"] == res["run_id"] for e in execs_sorted)
    assert all(e["trace_id"] == res["trace_id"] for e in execs_sorted)
    assert execs_sorted[0]["span_id"] != execs_sorted[1]["span_id"]

    trace = db.get_trace("alice", res["trace_id"])
    assert trace is not None
    retry_events = [e for e in trace["events"] if e["event_type"] == "step_retry"]
    assert len(retry_events) == 1
    assert retry_events[0]["run_id"] == res["run_id"]
    assert retry_events[0]["trace_id"] == res["trace_id"]
    assert retry_events[0]["payload"]["attempt"] == 2
    db.close_connections()


def test_5_real_v7_to_v8_migration_preserves_legacy_data(tmp_path: Path):
    """Build an authentic schema v7 SQLite database with pre-existing rows, then upgrade via Database()."""
    db_file = tmp_path / "old_schema_v7.db"
    raw = sqlite3.connect(str(db_file))
    try:
        raw.executescript(_MIGRATION_V1)
        now = time.time()
        raw.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (1, ?)", (now,))
        for ver, script in (
            (2, _MIGRATION_V2),
            (3, _MIGRATION_V3),
            (4, _MIGRATION_V4),
            (5, _MIGRATION_V5),
            (6, _MIGRATION_V6),
            (7, _MIGRATION_V7),
        ):
            raw.executescript(script)
            raw.execute("INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)", (ver, now))
        # Seed pre-v8 legacy rows in tasks, agent_executions, and execution_events
        raw.execute(
            """
            INSERT INTO tasks (task_id, owner_id, session_id, prompt, intent, state, risk_level,
                               requires_approval, approval_status, plan_json, results_json, error,
                               created_at, updated_at)
            VALUES ('task_v7_old', 'alice', 'sess_v7', 'old prompt', 'file_operations', 'COMPLETED',
                    'low', 0, NULL, '{}', '{}', NULL, ?, ?)
            """,
            (now, now),
        )
        raw.execute(
            """
            INSERT INTO agent_executions (
                execution_id, trace_id, span_id, owner_id, task_id, job_id,
                service_name, attempt, status, status_code, duration_ms, error_code, created_at
            ) VALUES ('exec_v7_legacy', 'tr_v7_legacy', 'sp_v7_legacy', 'alice', 'task_v7_old', NULL,
                      'open_interpreter', 1, 'completed', 200, 15.0, NULL, ?)
            """,
            (now,),
        )
        raw.execute(
            """
            INSERT INTO execution_events (
                event_id, stream_id, stream_type, owner_id, stage, event_type, status,
                agent_id, payload_json, created_at
            ) VALUES ('ev_v7_legacy', 'run_v7_legacy', 'run', 'alice', 'lifecycle', 'run_completed',
                      'completed', NULL, '{}', ?)
            """,
            (now,),
        )
        raw.commit()
    finally:
        raw.close()

    # Open with Database() -> applies _MIGRATION_V8 cleanly without deleting or breaking legacy data
    upgraded = Database(db_file)
    assert upgraded.schema_version() == SCHEMA_VERSION >= 8

    legacy_execs = upgraded.list_agent_executions("alice")
    assert len(legacy_execs) == 1
    assert legacy_execs[0]["execution_id"] == "exec_v7_legacy"
    assert legacy_execs[0]["run_id"] is None

    bus = ExecutionEventBus(database=upgraded)
    legacy_events = bus.get_history("alice", "run_v7_legacy")
    assert len(legacy_events) == 1
    assert legacy_events[0]["event_id"] == "ev_v7_legacy"
    assert legacy_events[0]["run_id"] == "run_v7_legacy"

    # New v8 writes succeed on the upgraded DB
    created_run = upgraded.create_task_run(
        run_id="run_new_v8",
        task_id="task_v7_old",
        owner_id="alice",
        session_id="sess_v7",
        trace_id="tr_new_v8",
    )
    assert created_run["run_id"] == "run_new_v8"
    upgraded.close_connections()


# ---------------------------------------------------------------------------
# 6 & 7. Events & SSE carry execution IDs and replay after application restart
# ---------------------------------------------------------------------------


def test_6_and_7_events_sse_carry_ids_and_replay_after_restart(tmp_path: Path):
    db_file = tmp_path / "replay.db"
    db1 = Database(db_file)
    mem1 = MemoryManager(database=db1)
    bus1 = ExecutionEventBus(database=db1)
    disp1 = Dispatcher(breakers=CircuitBreakerRegistry(), database=db1, registry=ServiceRegistry())
    orch1 = Orchestrator(database=db1, memory=mem1, disp=disp1, event_bus=bus1)
    alice = _principal("alice")

    res = orch1.execute_sync(
        principal=alice,
        prompt="Run a multi-agent workflow with a team of agents",
        request_id="req_sse_1",
        step_runner=lambda step, payload: {
            "success": True,
            "status_code": 200,
            "data": {"status": "completed", "result": {"summary": "ok"}},
        },
    )
    run_id = res["run_id"]
    task_id = res["task_id"]
    trace_id = res["trace_id"]

    # Simulate full application restart: close DB, create brand-new Database & ExecutionEventBus
    db1.close_connections()
    db2 = Database(db_file)
    bus2 = ExecutionEventBus(database=db2)

    replayed = bus2.get_history("alice", run_id)
    assert len(replayed) >= 4
    for ev_dict in replayed:
        assert ev_dict["task_id"] == task_id
        assert ev_dict["run_id"] == run_id
        assert ev_dict["trace_id"] == trace_id
        # Verify exact SSE serialization format carries all trace IDs
        sse_chunk = ExecutionEvent(**ev_dict).to_sse()
        data_line = next(line for line in sse_chunk.splitlines() if line.startswith("data: "))
        parsed_frame = json.loads(data_line[6:])
        assert parsed_frame["task_id"] == task_id
        assert parsed_frame["run_id"] == run_id
        assert parsed_frame["trace_id"] == trace_id

    step_events = [e for e in replayed if e["event_type"] in {"step_started", "step_completed"}]
    assert len(step_events) >= 2
    assert all(e["step_id"] and e["step_id"].startswith("step_") for e in step_events)

    # Last-Event-ID replay resumes strictly after cursor
    resumed = bus2.get_history("alice", run_id, last_event_id=replayed[0]["event_id"])
    assert len(resumed) == len(replayed) - 1
    assert resumed[0]["event_id"] == replayed[1]["event_id"]
    db2.close_connections()


# ---------------------------------------------------------------------------
# 8. Ownership check prevents reading another user's task, run, trace, or events
# ---------------------------------------------------------------------------


def test_8_ownership_blocks_cross_user_task_run_trace_and_events(tmp_path: Path):
    db, _mem, bus, _disp, orch = _build_orchestrator(tmp_path)
    alice = _principal("alice")

    res = orch.execute_sync(
        principal=alice,
        prompt="Run a multi-agent workflow with a team of agents",
        step_runner=lambda step, payload: {
            "success": True,
            "status_code": 200,
            "data": {"status": "completed", "result": {"summary": "alice secret data"}},
        },
    )

    with pytest.raises(OwnershipError):
        orch.get_task("bob", res["task_id"])

    with pytest.raises(PermissionError):
        db.get_task_run("bob", res["run_id"])

    with pytest.raises(PermissionError):
        db.get_trace("bob", res["trace_id"])

    with pytest.raises(PermissionError):
        bus.get_history("bob", res["run_id"])

    # Post-restart ownership isolation (fresh bus with empty memory cache)
    fresh_bus = ExecutionEventBus(database=db)
    with pytest.raises(PermissionError):
        fresh_bus.verify_access("bob", res["run_id"])

    assert db.list_task_runs("bob", task_id=res["task_id"]) == []
    db.close_connections()


# ---------------------------------------------------------------------------
# 9. Legacy requests without traceparent continue working; valid traceparent extracted; low-cardinality Prometheus
# ---------------------------------------------------------------------------


def test_9_w3c_traceparent_legacy_fallback_middleware_and_prometheus_cardinality():
    parsed = parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")
    assert parsed == ("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7")

    assert parse_traceparent(None) is None
    assert parse_traceparent("not-a-traceparent") is None
    assert parse_traceparent("00-00000000000000000000000000000000-00f067aa0ba902b7-01") is None
    assert parse_traceparent("00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01") is None
    assert parse_traceparent("ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01") is None

    tp = format_traceparent(new_trace_id(), new_span_id())
    assert parse_traceparent(tp) is not None

    from starlette.requests import Request
    from starlette.responses import JSONResponse

    def _invoke_middleware(headers: list[tuple[bytes, bytes]]):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": "/health",
            "raw_path": b"/health",
            "query_string": b"",
            "headers": headers,
            "client": ("127.0.0.1", 12345),
            "server": ("127.0.0.1", 8000),
        }
        req = Request(scope)
        captured_vars: dict[str, str] = {}

        async def _next(r: Request):
            captured_vars["request_id"] = request_id_var.get()
            captured_vars["trace_id"] = trace_id_var.get()
            return JSONResponse({"ok": True})

        resp = _drive_coro_sync(main_mod.request_context_middleware(req, _next))
        return resp, captured_vars

    # Legacy request without traceparent or X-Trace-ID
    resp_legacy, vars_legacy = _invoke_middleware([])
    assert resp_legacy.status_code == 200
    assert resp_legacy.headers["X-Request-ID"].startswith("req_")
    assert resp_legacy.headers["X-Trace-ID"].startswith("tr_")
    assert resp_legacy.headers["X-Request-ID"] != resp_legacy.headers["X-Trace-ID"]
    assert parse_traceparent(resp_legacy.headers["traceparent"]) is not None
    assert vars_legacy["request_id"] == resp_legacy.headers["X-Request-ID"]
    assert vars_legacy["trace_id"] == resp_legacy.headers["X-Trace-ID"]

    # Request WITH valid W3C traceparent
    resp_tp, vars_tp = _invoke_middleware(
        [
            (b"x-request-id", b"req_caller_77"),
            (b"traceparent", b"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"),
        ]
    )
    assert resp_tp.headers["X-Request-ID"] == "req_caller_77"
    assert resp_tp.headers["X-Trace-ID"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    parsed_out = parse_traceparent(resp_tp.headers["traceparent"])
    assert parsed_out is not None and parsed_out[0] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert vars_tp["request_id"] == "req_caller_77"
    assert vars_tp["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"

    # Prometheus metrics MUST NEVER expose high-cardinality task_id or owner_id labels
    prom_text = metrics.to_prometheus()
    assert "task_id=" not in prom_text
    assert "owner_id=" not in prom_text


# ---------------------------------------------------------------------------
# 10. Failure in span recording or exporter NEVER stops task execution
# ---------------------------------------------------------------------------


def test_10_span_or_exporter_failure_never_stops_execution(tmp_path: Path, monkeypatch):
    _patch_async_helpers_for_sandbox(monkeypatch)
    db, _mem, _bus, _disp, orch = _build_orchestrator(tmp_path)
    alice = _principal("alice")

    def _exploding_exporter(span):
        raise RuntimeError("OTLP exporter connection refused!")

    def _exploding_db_span(**kwargs):
        raise sqlite3.OperationalError("simulated span table failure")

    metrics.register_span_exporter(_exploding_exporter)
    monkeypatch.setattr(db, "record_execution_span", _exploding_db_span)
    try:
        async def _fake_chat(service, payload, timeout=None, request_id=None, trace_headers=None):
            return {
                "success": True,
                "status_code": 200,
                "data": {"status": "completed", "result": {"summary": "resilient execution"}},
                "duration_ms": 5.0,
            }

        monkeypatch.setattr(disp_mod.client, "chat", _fake_chat)

        res = _drive_coro_sync(
            orch.execute_async(
                principal=alice,
                prompt="Run a multi-agent workflow with a team of agents",
                request_id="req_resilient",
            )
        )
        assert res["state"] == TaskState.COMPLETED.value
        assert res["run_id"].startswith("run_")
        assert res["trace_id"] != res["request_id"]
    finally:
        metrics.clear_span_exporters()
        db.close_connections()


# ---------------------------------------------------------------------------
# 11. Late step result MUST NOT turn a CANCELLED task or run into COMPLETED
# ---------------------------------------------------------------------------


def test_11_late_result_cannot_overwrite_cancelled_task_or_run(tmp_path: Path):
    db, _mem, _bus, _disp, orch = _build_orchestrator(tmp_path)
    alice = _principal("alice")

    def _runner_that_races_with_cancel(step, payload):
        # Extract real task_id from payload ("<task_id>:<step_id>") and cancel mid-flight!
        tid = payload["task_id"].split(":", 1)[0]
        orch.cancel_task("alice", tid)
        # Simulate a late worker returning a successful result AFTER cancellation committed
        return {
            "success": True,
            "status_code": 200,
            "data": {"status": "completed", "result": {"summary": "late success result"}},
        }

    res = orch.execute_sync(
        principal=alice,
        prompt="Run a multi-agent workflow with a team of agents",
        step_runner=_runner_that_races_with_cancel,
    )

    assert res["state"] == TaskState.CANCELLED.value
    persisted_task = orch.get_task("alice", res["task_id"])
    assert persisted_task is not None
    assert persisted_task["state"] == TaskState.CANCELLED.value

    persisted_run = db.get_task_run("alice", res["run_id"])
    assert persisted_run is not None
    assert persisted_run["status"] == TaskState.CANCELLED.value

    # Even a direct late update_task_run(status="COMPLETED") cannot overwrite CANCELLED
    assert db.update_task_run(res["run_id"], status="COMPLETED") is False
    assert db.get_task_run("alice", res["run_id"])["status"] == TaskState.CANCELLED.value
    db.close_connections()


# ---------------------------------------------------------------------------
# 12. Structured JSON logger emits separated IDs and redacts sensitive fields
# ---------------------------------------------------------------------------


def test_12_structured_logger_includes_separated_ids_and_redacts_sensitive_fields():
    formatter = JsonFormatter()
    with bind_log_context(
        request_id="req_abc",
        trace_id="tr_xyz",
        task_id="task_111",
        run_id="run_222",
    ):
        rec = logging.LogRecord(
            name="ai_os.gateway",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="execution_trace_test",
            args=(),
            exc_info=None,
        )
        rec.fields = {
            "authorization": "Bearer super_secret_token",
            "x-api-key": "sk-1234567890abcdef123456",
            "stage": "planning",
        }
        parsed = json.loads(formatter.format(rec))

    assert parsed["request_id"] == "req_abc"
    assert parsed["trace_id"] == "tr_xyz"
    assert parsed["task_id"] == "task_111"
    assert parsed["run_id"] == "run_222"
    assert parsed["fields"]["authorization"] == "[REDACTED]"
    assert parsed["fields"]["x-api-key"] == "[REDACTED]"
    assert parsed["fields"]["stage"] == "planning"
    assert task_id_var.get() is None
    assert run_id_var.get() is None
