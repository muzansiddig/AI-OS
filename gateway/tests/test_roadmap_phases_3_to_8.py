"""Tests for Roadmap Phases 3–8: Async Jobs/DLQ, Circuit Breakers, Metrics, Fallback, Semantic Memory, and Dashboard APIs."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.main import STATIC_DIR, app, get_safe_config
from app.memory.semantic_memory import SemanticMemoryStore
from app.memory.session import OwnershipError
from app.observability.circuit_breaker import CircuitBreakerRegistry, CircuitState
from app.observability.metrics import MetricsRegistry
from app.orchestration.job_queue import JobQueueManager, JobState
from app.security.auth import DEFAULT_SCOPES, Principal
from app.services.dispatcher import Dispatcher
from app.storage.database import Database


def test_phase3_async_job_queue_exponential_backoff_dlq_and_ownership(tmp_path: Path):
    db = Database(tmp_path / "jobs.db")
    q = JobQueueManager(database=db, base_backoff_seconds=2.0, max_backoff_seconds=10.0)

    # Exponential backoff math
    assert q.compute_backoff(1) == 2.0
    assert q.compute_backoff(2) == 4.0
    assert q.compute_backoff(3) == 8.0
    assert q.compute_backoff(4) == 10.0  # capped

    # 1. Transient failure retries and succeeds on attempt 2
    j1 = q.enqueue(owner_id="alice", prompt="Research SQLite WAL", max_attempts=3)
    assert j1["state"] == JobState.QUEUED.value

    # Bob cannot inspect or cancel Alice's job
    with pytest.raises(OwnershipError):
        q.get_job("bob", j1["job_id"])
    with pytest.raises(OwnershipError):
        q.cancel_job("bob", j1["job_id"])

    calls = 0

    def flaky_executor(job: dict) -> dict:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"state": "FAILED", "retryable": True, "error": "temporary timeout"}
        return {"state": "COMPLETED", "task_id": "t_ok", "response": "Done"}

    t0 = time.time() + 10.0
    after_1 = q.process_one(flaky_executor, now=t0)
    assert after_1 is not None and after_1["state"] == JobState.RETRY_SCHEDULED.value
    assert after_1["attempts"] == 1
    # Not due yet before backoff elapses
    assert q.process_one(flaky_executor, now=t0 + 1.0) is None
    # Due after backoff -> completes
    after_2 = q.process_one(flaky_executor, now=t0 + 3.0)
    assert after_2 is not None and after_2["state"] == JobState.COMPLETED.value
    assert after_2["attempts"] == 2

    # 2. Exhausted retries move job to Dead-Letter Queue (DLQ)
    j2 = q.enqueue(owner_id="alice", prompt="Always failing job", max_attempts=2)
    t1 = t0 + 100.0
    q.process_one(lambda j: {"state": "FAILED", "retryable": True, "error": "boom 1"}, now=t1)
    final_j2 = q.process_one(lambda j: {"state": "FAILED", "retryable": True, "error": "boom 2"}, now=t1 + 5.0)
    assert final_j2 is not None and final_j2["state"] == JobState.DEAD_LETTER.value

    dlq_alice = q.list_dead_letters("alice")
    assert len(dlq_alice) == 1 and dlq_alice[0]["job_id"] == j2["job_id"]
    assert q.list_dead_letters("bob") == []

    # 3. Job cancellation works cleanly
    j3 = q.enqueue(owner_id="alice", prompt="Cancel me")
    cancelled = q.cancel_job("alice", j3["job_id"])
    assert cancelled["state"] == JobState.CANCELLED.value


def test_phase4_agent_execution_records_and_schema_v2(tmp_path: Path):
    db = Database(tmp_path / "exec.db")
    assert db.schema_version() >= 3
    db.record_agent_execution(
        execution_id="exec_1",
        trace_id="tr_abc",
        span_id="sp_123",
        owner_id="alice",
        task_id="t1",
        service_name="autogpt",
        status="completed",
        status_code=200,
        duration_ms=42.5,
    )
    alice_recs = db.list_agent_executions("alice")
    assert len(alice_recs) == 1
    assert alice_recs[0]["trace_id"] == "tr_abc"
    assert db.list_agent_executions("bob") == []


def test_phase5_and_phase6_circuit_breaker_metrics_and_safe_fallback(tmp_path: Path):
    breakers = CircuitBreakerRegistry(failure_threshold=2, recovery_timeout_seconds=10.0)
    assert breakers.allow_request("autogpt", now=100.0) == (True, CircuitState.CLOSED)
    breakers.record_failure("autogpt", "timeout", now=101.0)
    assert breakers.state("autogpt", now=102.0) == CircuitState.CLOSED
    breakers.record_failure("autogpt", "timeout", now=103.0)
    assert breakers.allow_request("autogpt", now=104.0) == (False, CircuitState.OPEN)

    # Safe capability fallback routes autogpt -> crewai while autogpt breaker is OPEN
    disp = Dispatcher(breakers=breakers, database=Database(tmp_path / "cb.db"))
    selected, used_fallback = disp.select_service_with_fallback("autogpt", allow_fallback=True, now=104.0)
    assert selected == "crewai" and used_fallback is True

    # Never escalates high-risk open_interpreter or coding into another arbitrary service
    breakers.record_failure("openhands", "err", now=101.0)
    breakers.record_failure("openhands", "err", now=102.0)
    sel_oh, fb_oh = disp.select_service_with_fallback("openhands", allow_fallback=True, now=104.0)
    assert sel_oh == "openhands" and fb_oh is False

    # After cooldown -> HALF_OPEN -> success closes breaker again
    assert breakers.allow_request("autogpt", now=115.0) == (True, CircuitState.HALF_OPEN)
    breakers.record_success("autogpt")
    assert breakers.state("autogpt", now=116.0) == CircuitState.CLOSED

    # Metrics snapshot + Prometheus exposition
    m = MetricsRegistry()
    m.record_http("POST", "/chat", 200, 12.5)
    m.record_http("GET", "/memory", 401, 1.2)
    m.record_service_call("crewai", True, 20.0)
    snap = m.snapshot(job_stats={"COMPLETED": 2}, breaker_stats=breakers.snapshot())
    assert snap["http"]["total_requests"] == 2
    assert snap["http"]["error_requests"] == 1
    prom = m.to_prometheus(job_stats={"COMPLETED": 2}, breaker_stats=breakers.snapshot())
    assert "ai_os_http_requests_total 2" in prom
    assert 'ai_os_jobs_count{state="COMPLETED"} 2' in prom


def test_phase7_multilingual_semantic_memory_project_preferences_and_isolation(tmp_path: Path):
    db = Database(tmp_path / "sem.db")
    mem = SemanticMemoryStore(database=db, enabled=True)

    mem.upsert(
        owner_id="alice",
        namespace="project",
        scope_id="ai-os",
        key="storage_choice",
        content="AI-OS uses SQLite WAL mode for local persistence on 16GB Windows.",
        tags=["sqlite", "architecture"],
    )
    mem.upsert(
        owner_id="alice",
        namespace="preference",
        key="language",
        content="المستخدم يفضل الردود التقنية الواضحة والمختصرة باللغة العربية أو الإنجليزية.",
        tags=["ar", "style"],
    )
    mem.upsert(
        owner_id="bob",
        namespace="project",
        scope_id="ai-os",
        key="bob_secret",
        content="Bob private SQLite WAL deployment note.",
    )

    # English retrieval finds Alice's SQLite project memory and NEVER leaks Bob's
    en_hits = mem.search(owner_id="alice", query="SQLite WAL persistence")
    assert len(en_hits) >= 1
    assert en_hits[0]["key"] == "storage_choice"
    assert en_hits[0]["trusted"] is False
    assert all(h["owner_id"] == "alice" for h in en_hits)

    # Arabic retrieval finds Alice's preference memory
    ar_hits = mem.search(owner_id="alice", query="الردود التقنية العربية", namespace="preference")
    assert len(ar_hits) == 1
    assert ar_hits[0]["key"] == "language"
    assert ar_hits[0]["trusted"] is False


def test_phase8_dashboard_routes_safe_config_and_auth_enforcement():
    # Verify /config/safe exposes zero secrets
    alice = Principal("alice", DEFAULT_SCOPES, "fp")
    cfg = get_safe_config(alice)
    serialized = str(cfg).lower()
    assert "api_key" not in serialized
    assert "internal_token" not in serialized
    assert cfg["db_schema_version"] >= 3

    # Verify all new Phase 3-8 routes exist and require auth
    route_map = {r.path: r for r in app.routes if isinstance(r, APIRoute)}
    for path in [
        "/jobs",
        "/jobs/dlq",
        "/jobs/{job_id}",
        "/jobs/{job_id}/cancel",
        "/executions",
        "/metrics",
        "/config/safe",
        "/workspace/files",
        "/memory/scoped",
        "/memory/search",
    ]:
        assert path in route_map, f"Missing route {path}"
        dep_names = [d.call.__name__ for d in route_map[path].dependant.dependencies if getattr(d, "call", None)]
        assert "_dependency" in dep_names, f"Route {path} is not protected by auth!"

    # Verify Web Console UI wires up all Phase 8 tabs
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    for ep in ["/jobs", "/jobs/dlq", "/workspace/files", "/metrics", "/audit", "/config/safe", "/memory/search"]:
        assert ep in js
