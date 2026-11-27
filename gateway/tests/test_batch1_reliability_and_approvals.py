"""Batch 1 verification tests: atomic job claiming, lease recovery, idempotency races,
SQLite WAL concurrency, Dispatcher owner isolation, action-bound expiring approvals,
durable EventBus with Last-Event-ID replay, and /chat/async + /jobs/{id}/events contracts.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app import main as main_mod
from app.main import app, cancel_job, chat_async, get_job_event_history, stream_job_events
from app.memory.session import MemoryManager, OwnershipError
from app.observability.event_bus import ExecutionEventBus
from app.orchestration.job_queue import JobQueueManager, JobState
from app.orchestration.orchestrator import Orchestrator, TaskState
from app.schemas.request import JobCreateRequest
from app.security.auth import DEFAULT_SCOPES, Principal
from app.services.dispatcher import Dispatcher
from app.storage.database import SCHEMA_VERSION, Database


def test_schema_v6_migration_and_concurrent_wal_readers_and_writers(tmp_path: Path):
    db = Database(tmp_path / "batch1_wal.db", pool_size=6)
    assert db.schema_version() == SCHEMA_VERSION
    assert SCHEMA_VERSION >= 6
    with db.connection() as conn:
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        assert {"jobs", "approvals", "execution_events", "system_state"}.issubset(tables)

    # Concurrent readers + writers must complete cleanly without global lock deadlocks
    errors: list[Exception] = []

    def _writer(idx: int) -> None:
        try:
            for j in range(5):
                db.record_audit("wal_stress", "ok", owner_id=f"user_{idx}", resource=f"r_{j}")
        except Exception as exc:
            errors.append(exc)

    def _reader() -> None:
        try:
            for _ in range(10):
                db.list_audit_logs(limit=20)
        except Exception as exc:
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_writer, i) for i in range(4)] + [pool.submit(_reader) for _ in range(4)]
        for f in futs:
            f.result()

    assert errors == []
    assert len(db.list_audit_logs(limit=50)) == 20
    db.close_connections()


def test_aud003_concurrent_atomic_job_claiming_never_double_claims(tmp_path: Path):
    db = Database(tmp_path / "atomic_claim.db")
    q = JobQueueManager(database=db, default_lease_seconds=30.0)
    enqueued = q.enqueue(owner_id="alice", prompt="Analyze report", scopes={"chat", "tasks"})

    barrier = threading.Barrier(10)

    def _claim(worker_idx: int):
        barrier.wait()
        return q.claim_next_due_job(worker_id=f"w_{worker_idx}")

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_claim, range(10)))

    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    assert winners[0]["job_id"] == enqueued["job_id"]
    assert winners[0]["attempts"] == 1
    assert winners[0]["worker_id"].startswith("w_")
    assert winners[0]["lease_expires_at"] is not None
    db.close_connections()


def test_aud004_concurrent_idempotent_enqueue_has_zero_integrity_errors(tmp_path: Path):
    db = Database(tmp_path / "idem_race.db")
    q = JobQueueManager(database=db)
    barrier = threading.Barrier(10)

    def _submit(_idx: int):
        barrier.wait()
        return q.enqueue(
            owner_id="alice",
            prompt="Run idempotent build",
            idempotency_key="same-key-001",
            scopes={"chat", "tasks"},
        )

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(_submit, range(10)))

    unique_ids = {r["job_id"] for r in results}
    assert len(unique_ids) == 1
    assert sum(1 for r in results if r["deduplicated"] is False) == 1
    assert sum(1 for r in results if r["deduplicated"] is True) == 9
    assert len(q.list_jobs("alice")) == 1
    db.close_connections()


def test_aud003_expired_lease_reclamation_and_cancel_cannot_be_overwritten(tmp_path: Path):
    db = Database(tmp_path / "lease_and_cancel.db")
    q = JobQueueManager(database=db, default_lease_seconds=2.0)

    # 1. Idempotent job with expired lease -> RETRY_SCHEDULED
    j_idem = q.enqueue(owner_id="alice", prompt="Idempotent step", max_attempts=3, idempotent=True)
    # 2. Non-idempotent job with expired lease -> INTERRUPTED_NEEDS_REVIEW
    j_non_idem = q.enqueue(owner_id="alice", prompt="Delete file", max_attempts=3, idempotent=False)
    # 3. Exhausted attempts job with expired lease -> DEAD_LETTER
    j_exhaust = q.enqueue(owner_id="alice", prompt="One-shot job", max_attempts=1, idempotent=True)

    t0 = time.time()
    assert q.claim_next_due_job(now=t0, lease_seconds=2.0) is not None
    assert q.claim_next_due_job(now=t0, lease_seconds=2.0) is not None
    assert q.claim_next_due_job(now=t0, lease_seconds=2.0) is not None

    # Before lease expiry -> nothing reclaimed
    early = q.reclaim_expired_leases(now=t0 + 1.0)
    assert early == {"requeued": [], "dead_lettered": [], "needs_review": []}

    # After lease expiry -> deterministically recovered without restart
    recovered = q.reclaim_expired_leases(now=t0 + 5.0)
    assert j_idem["job_id"] in recovered["requeued"]
    assert j_non_idem["job_id"] in recovered["needs_review"]
    assert j_exhaust["job_id"] in recovered["dead_lettered"]

    assert q.get_job("alice", j_idem["job_id"])["state"] == JobState.RETRY_SCHEDULED.value
    assert q.get_job("alice", j_non_idem["job_id"])["state"] == JobState.INTERRUPTED_NEEDS_REVIEW.value
    assert q.get_job("alice", j_exhaust["job_id"])["state"] == JobState.DEAD_LETTER.value

    # 4. Mid-flight cancel cannot be overwritten by a late _finish_job()
    j_cancel = q.enqueue(owner_id="alice", prompt="Long task")
    claimed = q.claim_next_due_job(now=t0 + 10.0)
    assert claimed is not None and claimed["job_id"] == j_cancel["job_id"]
    cancelled = q.cancel_job("alice", j_cancel["job_id"])
    assert cancelled["state"] == JobState.CANCELLED.value
    # Late worker completion must be rejected by state guard
    assert q._finish_job(j_cancel["job_id"], JobState.COMPLETED, result={"ok": True}) is False
    assert q.get_job("alice", j_cancel["job_id"])["state"] == JobState.CANCELLED.value
    db.close_connections()


def test_aud001_dispatcher_records_caller_owner_id_without_leaking_to_local_user(tmp_path: Path, monkeypatch):
    from app.services.registry import ServiceRegistry

    db = Database(tmp_path / "owner_exec.db")
    disp = Dispatcher(database=db, registry=ServiceRegistry())

    async def _fake_chat(service, payload, timeout=None, request_id=None):
        return {
            "success": True,
            "status_code": 200,
            "data": {"status": "completed", "result": {"summary": "researched"}},
            "duration_ms": 12.5,
        }

    from app.services import dispatcher as disp_mod

    monkeypatch.setattr(disp_mod.client, "chat", _fake_chat)

    alice = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp_alice")
    orch = Orchestrator(database=db, memory=MemoryManager(database=db), disp=disp)

    # Exercise Orchestrator -> Dispatcher owner propagation directly without needing Proactor socketpair
    coro = disp.dispatch(
        "autogpt",
        {"prompt": "Research AI-OS"},
        owner_id=alice.owner_id,
        task_id="task_alice_1",
        job_id="job_alice_1",
        request_id="req_alice_1",
    )
    # Run synchronously via bare coroutine driver (no sockets created)
    res = _run_coro_without_loop(coro)
    assert res["success"] is True

    alice_execs = db.list_agent_executions("alice")
    local_execs = db.list_agent_executions("local_user")
    assert len(alice_execs) == 1
    assert alice_execs[0]["task_id"] == "task_alice_1"
    assert alice_execs[0]["job_id"] == "job_alice_1"
    assert local_execs == []

    # Direct dispatch with omitted owner_id must NEVER leak into "local_user"
    res2 = _run_coro_without_loop(disp.dispatch("autogpt", {"prompt": "Internal probe"}))
    assert res2["success"] is True
    assert db.list_agent_executions("local_user") == []
    assert len(db.list_agent_executions("system_internal")) == 1
    db.close_connections()


def _run_coro_without_loop(coro):
    """Drive a coroutine whose awaits complete synchronously (no event-loop socketpair required)."""
    try:
        coro.send(None)
    except StopIteration as stop:
        return stop.value
    raise AssertionError("Coroutine suspended unexpectedly in synchronous test double")


def test_aud002_atomic_approval_double_approve_expiry_and_tamper_rejection(tmp_path: Path):
    db = Database(tmp_path / "approvals.db")
    orch = Orchestrator(database=db, memory=MemoryManager(database=db), approval_ttl_seconds=60.0)
    alice = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp_alice")

    # 1. Concurrent double-approve race -> EXACTLY ONE execution
    paused = orch.execute_sync(principal=alice, prompt="Delete all temporary files in workspace")
    assert paused["state"] == TaskState.WAITING_FOR_APPROVAL.value
    assert paused["approval_id"] is not None
    assert paused["approval_expires_at"] is not None

    exec_count = 0
    count_lock = threading.Lock()

    def _runner(step, payload):
        nonlocal exec_count
        with count_lock:
            exec_count += 1
        return {"success": True, "data": {"status": "completed", "summary": "executed once"}}

    barrier = threading.Barrier(8)
    outcomes: list[tuple[str, object]] = []
    out_lock = threading.Lock()

    def _approve_worker(_idx: int):
        barrier.wait()
        try:
            res = orch.decide_approval_sync(
                principal=alice,
                task_id=paused["task_id"],
                decision="approve",
                step_runner=_runner,
            )
            with out_lock:
                outcomes.append(("ok", res))
        except ValueError as exc:
            with out_lock:
                outcomes.append(("conflict", str(exc)))

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(_approve_worker, range(8)))

    ok_outcomes = [o for o in outcomes if o[0] == "ok"]
    conflict_outcomes = [o for o in outcomes if o[0] == "conflict"]
    assert len(ok_outcomes) == 1
    assert len(conflict_outcomes) == 7
    assert exec_count == 1
    apr = orch.get_approval("alice", paused["task_id"])
    assert apr is not None and apr["status"] == "consumed"

    # 2. Approval expiration -> rejected and marked expired
    paused_exp = orch.execute_sync(principal=alice, prompt="Delete old logs in workspace")
    assert paused_exp["state"] == TaskState.WAITING_FOR_APPROVAL.value
    future_ts = float(paused_exp["approval_expires_at"]) + 10.0
    with pytest.raises(ValueError, match="expired"):
        orch.decide_approval_sync(
            principal=alice,
            task_id=paused_exp["task_id"],
            decision="approve",
            step_runner=_runner,
            now=future_ts,
        )
    assert orch.get_approval("alice", paused_exp["task_id"])["status"] == "expired"
    assert orch.get_task("alice", paused_exp["task_id"])["state"] == TaskState.CANCELLED.value

    # 3. Parameter/prompt tampering after approval requested -> invalidated & blocked!
    paused_tamper = orch.execute_sync(principal=alice, prompt="Delete draft file in workspace")
    assert paused_tamper["state"] == TaskState.WAITING_FOR_APPROVAL.value
    with db.write_transaction() as conn:
        conn.execute(
            "UPDATE tasks SET prompt = ? WHERE task_id = ?",
            ("Delete ALL files and wipe everything", paused_tamper["task_id"]),
        )
    with pytest.raises(ValueError, match="invalidated"):
        orch.decide_approval_sync(
            principal=alice,
            task_id=paused_tamper["task_id"],
            decision="approve",
            step_runner=_runner,
        )
    assert orch.get_approval("alice", paused_tamper["task_id"])["status"] == "invalidated"
    assert exec_count == 1  # Still never executed!
    db.close_connections()


def test_aud006_durable_event_bus_restart_replay_last_event_id_and_ownership(tmp_path: Path):
    db = Database(tmp_path / "durable_events.db")
    bus1 = ExecutionEventBus(database=db)
    q1 = JobQueueManager(database=db, event_bus=bus1)

    job = q1.enqueue(owner_id="alice", prompt="Build report")
    jid = job["job_id"]
    claimed = q1.claim_next_due_job()
    assert claimed is not None
    assert q1._finish_job(jid, JobState.COMPLETED, result={"ok": True}) is True
    bus1.emit(run_id=jid, owner_id="alice", stage="lifecycle", event_type="job_completed", status="completed", stream_type="job")

    # Simulate Gateway restart: brand new ExecutionEventBus instance pointing at same SQLite DB
    bus2 = ExecutionEventBus(database=db)
    full_history = bus2.get_history("alice", jid)
    assert [e["event_type"] for e in full_history] == ["job_queued", "job_started", "job_completed"]
    assert all(isinstance(e["seq"], int) for e in full_history)

    # Last-Event-ID cursor replay by event_id and by numeric seq
    after_first = bus2.get_history("alice", jid, last_event_id=full_history[0]["event_id"])
    assert [e["event_type"] for e in after_first] == ["job_started", "job_completed"]

    after_second_seq = bus2.get_history("alice", jid, last_event_id=str(full_history[1]["seq"]))
    assert [e["event_type"] for e in after_second_seq] == ["job_completed"]

    # Post-restart ownership isolation: bob MUST get PermissionError even though bus2 has empty RAM cache!
    with pytest.raises(PermissionError):
        bus2.get_history("bob", jid)
    db.close_connections()


def test_api_chat_async_and_job_event_history_and_owner_isolation(tmp_path: Path, monkeypatch):
    # Verify middleware stack and route contracts on FastAPI app
    app.build_middleware_stack()
    routes = {(tuple(sorted(r.methods - {"HEAD", "OPTIONS"})), r.path) for r in app.routes if isinstance(r, APIRoute)}
    assert (("POST",), "/chat") in routes
    assert (("POST",), "/chat/async") in routes
    assert (("POST",), "/jobs") in routes
    assert (("GET",), "/jobs/{job_id}/events") in routes
    assert (("GET",), "/jobs/{job_id}/events/history") in routes
    assert (("GET",), "/runs/{run_id}/events") in routes

    # Wire isolated temp DB, queue, and durable event bus into Gateway endpoint handlers
    db = Database(tmp_path / "api_batch1.db")
    bus = ExecutionEventBus(database=db)
    q = JobQueueManager(database=db, event_bus=bus)
    monkeypatch.setattr(main_mod, "db", db)
    monkeypatch.setattr(main_mod, "job_queue", q)
    monkeypatch.setattr(main_mod, "execution_event_bus", bus)

    alice = Principal(owner_id="alice", scopes=frozenset({"chat", "tasks", "services"}), token_fingerprint="fp_a")
    bob = Principal(owner_id="bob", scopes=frozenset({"chat", "tasks", "services"}), token_fingerprint="fp_b")

    # POST /chat/async returns durable job with idempotent=False and exact caller scopes
    body = chat_async(
        JobCreateRequest(prompt="Hello async", idempotency_key="chat-async-001", idempotent=False),
        principal=alice,
    )
    jid = body["job_id"]
    assert body["idempotent"] is False
    assert body["deduplicated"] is False
    assert set(body["scopes"]) == {"chat", "tasks", "services"}

    # Duplicate submission with same idempotency_key deduplicates cleanly
    dup = chat_async(
        JobCreateRequest(prompt="Hello async", idempotency_key="chat-async-001"),
        principal=alice,
    )
    assert dup["job_id"] == jid
    assert dup["deduplicated"] is True

    # Job event history is accessible to alice and blocked for bob (OwnershipError -> 403 handler)
    ev_resp = get_job_event_history(jid, last_event_id=None, principal=alice)
    events = ev_resp["events"]
    assert any(e["event_type"] == "job_queued" for e in events)

    with pytest.raises(OwnershipError):
        get_job_event_history(jid, last_event_id=None, principal=bob)

    # SSE stream endpoint rejects bob before creating any stream
    class _FakeReq:
        headers: dict[str, str] = {}

    with pytest.raises(OwnershipError):
        _run_coro_without_loop(stream_job_events(jid, _FakeReq(), last_event_id=None, principal=bob))

    # Cancel job cleanly and confirm job_cancelled event appears strictly after Last-Event-ID cursor
    last_id = events[-1]["event_id"]
    cancelled = cancel_job(jid, principal=alice)
    assert cancelled["state"] == JobState.CANCELLED.value

    ev_delta = get_job_event_history(jid, last_event_id=last_id, principal=alice)
    assert [e["event_type"] for e in ev_delta["events"]] == ["job_cancelled"]
    db.close_connections()
