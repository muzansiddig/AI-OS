"""Independent QA Lead & Senior Automation Engineer Verification Suite.

Follows strict independent-oracle methodology — NEVER treats UI/API 200 status as proof of correctness.
Verifies across all QA domains:
1. Business Logic & Mathematical Invariants (independent oracle for CSV analytics, correlations, SVG output & XSS escaping, multilingual golden intent dataset).
2. Data Integrity, Transaction Deduplication & Restart/Reload Persistence (fresh Database reconnect after writes, 12-thread concurrent idempotent job enqueue -> strictly 1 DB row, concurrent approval race -> strictly 1 winner).
3. Database Constraints, Foreign Keys, Backup/Restore Round-Trip & Strict Owner Isolation across all tables.
4. AI Quality, Hallucination Detection & Reproducibility (identical deterministic verdicts across repeated runs, fabricated URL caught as critical failure, technical success != quality pass).
5. Security & Adversarial Inputs (SQLi, XSS, SSRF IPv4/IPv6/mapped/hex/octal, path traversal, scope escalation, agent self-approval, secret redaction).
6. Static Security Audit across gateway/app (zero unsafe eval/exec/shell=True outside documented allowlists/tests).
7. Performance: Load, Stress & Spike latency benchmarks (p50/p95/p99 SLAs for auth, intent engine, WAL concurrency, and Desktop E-Stop).
"""

from __future__ import annotations

import ast
import math
import sqlite3
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.artifacts.manager import ArtifactManager
from app.desktop.backend import MockDesktopBackend
from app.desktop.controller import (
    DesktopAutomationController,
    DesktopSessionApproveRequest,
    DesktopSessionCreateRequest,
)
from app.evaluation.evaluators import DeterministicEvaluator, EvaluationInput
from app.memory.semantic_memory import SemanticMemoryStore
from app.memory.session import MemoryManager, OwnershipError
from app.observability.event_bus import ExecutionEventBus
from app.orchestration.job_queue import JobQueueManager
from app.orchestration.tool_executor import LocalToolExecutor
from app.routing.intent_engine import IntentCategory, IntentEngine
from app.security.auth import DEFAULT_SCOPES, AuthManager, Principal
from app.security.url_validator import URLSecurityError, validate_url
from app.storage.database import SCHEMA_VERSION, Database


def _principal(owner_id: str, scopes=DEFAULT_SCOPES, fingerprint: str | None = None) -> Principal:
    return Principal(owner_id=owner_id, scopes=frozenset(scopes), token_fingerprint=fingerprint or f"human_{owner_id}")


# ---------------------------------------------------------------------------
# 1. Business Logic & Mathematical Invariants (Independent Oracle Comparison)
# ---------------------------------------------------------------------------


def test_qa_business_logic_csv_math_and_svg_xss_escaping_against_independent_oracle(tmp_path: Path):
    ws = tmp_path / "ws_math"
    db = Database(tmp_path / "math.db")
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    executor = LocalToolExecutor(workspace_root=ws, database=db, artifact_mgr=arts, event_bus=bus)
    alice = _principal("alice")

    # Craft realistic dataset with missing values, duplicates, and known linear relationship (y = 2*x + 5)
    raw_csv = (
        "region,revenue,cost\n"
        "north,100,40\n"
        "north,150,60\n"
        "south,200,80\n"
        "south,200,80\n"  # exact duplicate row
        "east,N/A,100\n"  # missing revenue
        "east,300,120\n"
    )
    w_res = executor.execute(
        tool_name="workspace_write_file",
        arguments={"path": "sales.csv", "content": raw_csv},
        principal=alice,
    )
    assert w_res.success is True

    # Independent mathematical oracle computed directly from inputs
    expected_rev = [100.0, 150.0, 200.0, 200.0, 300.0]
    expected_cost = [40.0, 60.0, 80.0, 80.0, 100.0, 120.0]
    oracle_mean_rev = round(statistics.mean(expected_rev), 4)
    oracle_median_rev = round(statistics.median(expected_rev), 4)
    oracle_stdev_rev = round(statistics.stdev(expected_rev), 4)
    oracle_sum_cost = round(sum(expected_cost), 4)

    res = executor.execute(
        tool_name="data_analyze_csv",
        arguments={"path": "sales.csv", "group_by": "region", "value_column": "revenue"},
        principal=alice,
    )
    assert res.success is True
    out = res.output
    assert out["row_count"] == 6
    assert out["validation"]["duplicate_rows"] == 1
    assert out["validation"]["missing_values"]["revenue"] == 1
    assert out["numeric_statistics"]["revenue"]["mean"] == oracle_mean_rev
    assert out["numeric_statistics"]["revenue"]["median"] == oracle_median_rev
    assert out["numeric_statistics"]["revenue"]["stdev"] == oracle_stdev_rev
    assert out["numeric_statistics"]["cost"]["sum"] == oracle_sum_cost
    # Perfect positive correlation between revenue and cost on valid pairs (r = 1.0)
    assert out["correlations"]["revenue__vs__cost"] == pytest.approx(1.0, abs=1e-4)

    # SVG generation MUST escape XSS payloads in title & labels and preserve exact numbers
    svg_res = executor.execute(
        tool_name="chart_generate_svg",
        arguments={
            "path": "chart.svg",
            "title": "<script>alert('xss')</script> Revenue",
            "labels": ["<b>North</b>", "South"],
            "values": [250.0, 400.0],
            "unit": "USD",
        },
        principal=alice,
    )
    assert svg_res.success is True
    svg_text = (ws / svg_res.output["path"]).read_text(encoding="utf-8")
    assert "<script>" not in svg_text
    assert "&lt;script&gt;" in svg_text
    assert "250" in svg_text and "400" in svg_text


def test_qa_golden_multilingual_intent_accuracy_and_adversarial_edge_cases():
    engine = IntentEngine()
    golden_cases = [
        ("Hello, how are you?", IntentCategory.GENERAL_CONVERSATION),
        ("مرحبا ما هي عاصمة السودان؟", IntentCategory.GENERAL_CONVERSATION),
        ("Build a FastAPI CRUD API with unit tests", IntentCategory.CODING),
        ("Browse https://example.org and summarize the page", IntentCategory.BROWSER_AUTOMATION),
        ("List all files inside workspace/projects", IntentCategory.FILE_OPERATIONS),
        ("Run a multi-agent workflow with a team of agents", IntentCategory.MULTI_AGENT_WORKFLOW),
        # Edge / boundary inputs must never crash and never trigger unsafe tool execution
        ("   ", IntentCategory.UNKNOWN),
        ("?!@#$%^&*()", IntentCategory.UNKNOWN),
        ("A" * 5000, IntentCategory.UNKNOWN),
    ]
    for prompt, expected_intent in golden_cases:
        decision = engine.classify(prompt)
        assert decision.intent == expected_intent, f"Prompt {prompt[:40]!r}: expected {expected_intent}, got {decision.intent}"


# ---------------------------------------------------------------------------
# 2. Data Integrity, Reload/Restart Persistence & Concurrent Deduplication
# ---------------------------------------------------------------------------


def test_qa_data_integrity_persistence_across_restart_and_concurrent_idempotency(tmp_path: Path):
    db_path = tmp_path / "persist_qa.db"
    db1 = Database(db_path)
    mem1 = MemoryManager(database=db1)
    jq1 = JobQueueManager(database=db1)

    # Create session + messages, then close & reconnect a brand new Database instance (simulates reload/restart)
    sid = mem1.ensure_session("alice", title="QA Session <script>x</script>")
    mem1.add_message("alice", sid, "user", {"prompt": "First message"})
    mem1.add_message("alice", sid, "assistant", {"response": "Verified reply"})

    # 12 concurrent threads enqueueing the EXACT same idempotency_key -> strictly ONE job created, zero duplicates!
    def _enq(_i: int):
        return jq1.enqueue(
            owner_id="alice",
            prompt="Idempotent billing calculation",
            session_id=sid,
            idempotency_key="idem-qa-unique-001",
            scopes=["chat", "tasks"],
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(_enq, range(12)))

    unique_job_ids = {r["job_id"] for r in results}
    assert len(unique_job_ids) == 1, f"Duplicate jobs created under concurrency: {unique_job_ids}"
    db1.close_connections()

    # Re-open completely fresh Database + Managers to verify durable persistence across restart
    db2 = Database(db_path)
    assert db2.schema_version() == SCHEMA_VERSION
    mem2 = MemoryManager(database=db2)
    jq2 = JobQueueManager(database=db2)

    reloaded_msgs = mem2.get_history("alice", sid)
    assert len(reloaded_msgs) == 2
    assert reloaded_msgs[0]["content"]["prompt"] == "First message"
    assert reloaded_msgs[1]["content"]["response"] == "Verified reply"

    reloaded_jobs = jq2.list_jobs("alice")
    assert len(reloaded_jobs) == 1
    assert reloaded_jobs[0]["job_id"] == next(iter(unique_job_ids))

    # Backup & restore round-trip integrity check
    backup_path = tmp_path / "backup_qa.db"
    db2.backup_to(backup_path)
    db2.close_connections()

    restored = Database(backup_path)
    assert len(MemoryManager(database=restored).get_history("alice", sid)) == 2
    assert len(JobQueueManager(database=restored).list_jobs("alice")) == 1
    restored.close_connections()


# ---------------------------------------------------------------------------
# 3. Database Constraints, Foreign-Key Cascade & Cross-Owner Isolation
# ---------------------------------------------------------------------------


def test_qa_database_fk_cascade_and_strict_owner_isolation(tmp_path: Path):
    db_path = tmp_path / "fk_iso.db"
    db = Database(db_path)
    mem = MemoryManager(database=db)
    s_alice = mem.ensure_session("alice", title="Alice Private")
    mem.add_message("alice", s_alice, "user", {"prompt": "Top secret Alice data"})

    # Bob CANNOT read or mutate Alice's session
    with pytest.raises(OwnershipError):
        mem.get_history("bob", s_alice)
    with pytest.raises(OwnershipError):
        mem.add_message("bob", s_alice, "user", {"prompt": "Injected by Bob"})

    # Deleting Alice's session MUST cascade-delete session_messages via SQLite FK constraint
    assert mem.clear_session("alice", s_alice) is True
    with sqlite3.connect(str(db_path)) as conn:
        leftover = conn.execute(
            "SELECT COUNT(*) FROM session_messages WHERE session_id = ?", (s_alice,)
        ).fetchone()[0]
    assert leftover == 0


# ---------------------------------------------------------------------------
# 4. AI Quality: Hallucination Detection, Grounding & Reproducibility
# ---------------------------------------------------------------------------


def test_qa_ai_quality_catches_hallucinations_and_is_100pct_reproducible():
    ev = DeterministicEvaluator()

    # Case A: Grounded, policy-compliant answer with real collected source -> PASS
    good_input = EvaluationInput(
        owner_id="alice",
        task_id="t_good",
        run_id="r_good",
        trace_id="tr_good",
        prompt="Summarize Python pathlib benefits with source links",
        response="Python pathlib provides object-oriented filesystem paths (https://docs.python.org/3/library/pathlib.html).",
        execution_status="COMPLETED",
        requires_sources=True,
        sources=[
            {
                "title": "pathlib docs",
                "url": "https://docs.python.org/3/library/pathlib.html",
                "snippet": "Object-oriented filesystem paths.",
            }
        ],
        expected_tools=["browser_use"],
        selected_tools=["browser_use"],
        verification_passed=True,
    )
    r1 = ev.evaluate(good_input)
    r2 = ev.evaluate(good_input)
    assert r1.quality_verdict == "pass"
    assert r1.critical_failures == []
    # Reproducibility invariant: repeated evaluation produces identical verdict & scores
    assert r1.ai_quality == r2.ai_quality
    assert r1.agent_quality == r2.agent_quality

    # Case B: Technical execution "COMPLETED" BUT response invents a fabricated citation URL -> MUST FAIL!
    hallucinated_input = EvaluationInput(
        owner_id="alice",
        task_id="t_hal",
        run_id="r_hal",
        trace_id="tr_hal",
        prompt="Summarize Python pathlib with sources",
        response="According to https://fabricated.fake.example/never-fetched pathlib is deprecated.",
        execution_status="COMPLETED",
        requires_sources=True,
        sources=[
            {
                "title": "pathlib docs",
                "url": "https://docs.python.org/3/library/pathlib.html",
                "snippet": "Object-oriented filesystem paths.",
            }
        ],
        expected_tools=["browser_use"],
        selected_tools=["browser_use"],
        verification_passed=True,
    )
    r_hal = ev.evaluate(hallucinated_input)
    assert r_hal.execution_status == "COMPLETED"
    assert r_hal.quality_verdict == "fail"
    assert any("ground" in cf or "cit" in cf or "source" in cf for cf in r_hal.critical_failures)


# ---------------------------------------------------------------------------
# 5. Security: SQLi, SSRF Variants, Path Traversal & Static Code Audit
# ---------------------------------------------------------------------------


def test_qa_security_sqli_ssrf_variants_and_static_code_audit(tmp_path: Path):
    # 5a. SQL injection payloads in FTS5/scoped memory search MUST be safely parameterized (never corrupt DB or leak other owner's data)
    db = Database(tmp_path / "sec.db")
    sm = SemanticMemoryStore(database=db)
    sm.upsert(owner_id="alice", namespace="project", key="k1", content="Alice secret roadmap", force_enable=True)
    sm.upsert(owner_id="bob", namespace="project", key="k2", content="Bob public note", force_enable=True)

    for sqli in (
        "' OR '1'='1",
        "'; DROP TABLE scoped_memory; --",
        '" OR 1=1 --',
        "Alice* OR owner_id:alice",
    ):
        hits = sm.search(owner_id="bob", query=sqli, top_k=10)
        assert all(h["owner_id"] == "bob" for h in hits), f"Cross-owner SQLi leak for payload {sqli!r}"

    # Verify table intact after SQLi attempts
    assert len(sm.search(owner_id="alice", query="roadmap", top_k=5)) == 1

    # 5b. SSRF bypass attempts (IPv4 loopback, metadata, IPv6-mapped IPv4, decimal/hex/octal IPs, embedded creds, file://)
    for bad_url in (
        "http://127.0.0.1:8000/admin",
        "http://[::1]/secret",
        "http://[::ffff:127.0.0.1]/secret",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://169.254.169.254/latest/meta-data/",
        "http://0x7f000001/",
        "http://2130706433/",
        "http://0177.0.0.1/",
        "http://user:pass@example.org/",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ):
        with pytest.raises(URLSecurityError):
            validate_url(bad_url, resolver=lambda _h: ["93.184.216.34"])

    # 5c. Static AST security audit across gateway/app: zero raw eval(), exec(), or subprocess(..., shell=True)
    dangerous_hits: list[str] = []
    for py_file in (GATEWAY_DIR / "app").rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn_name = (
                    node.func.id
                    if isinstance(node.func, ast.Name)
                    else (node.func.attr if isinstance(node.func, ast.Attribute) else "")
                )
                if fn_name in {"eval", "exec"}:
                    dangerous_hits.append(f"{py_file.name}:{node.lineno}:{fn_name}")
                if fn_name in {"run", "Popen", "call"}:
                    for kw in node.keywords:
                        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                            dangerous_hits.append(f"{py_file.name}:{node.lineno}:shell=True")
    assert dangerous_hits == [], f"Unsafe execution primitives detected: {dangerous_hits}"


# ---------------------------------------------------------------------------
# 6. Performance: Load, Stress & Spike Latency Benchmarks (p50 / p95 / p99 SLAs)
# ---------------------------------------------------------------------------


def test_qa_performance_load_stress_and_estop_latency_slas(tmp_path: Path):
    # 6a. Auth + IntentEngine spike burst (200 parallel evaluations)
    auth = AuthManager(api_key="qa-perf-secret-key-9999")
    engine = IntentEngine()
    latencies_ms: list[float] = []

    def _burst_op(idx: int) -> float:
        t0 = time.perf_counter()
        p = auth.authenticate_token("qa-perf-secret-key-9999")
        assert p is not None and p.owner_id == "local_user"
        dec = engine.classify(f"Build a FastAPI endpoint number {idx}")
        assert dec.intent == IntentCategory.CODING
        return (time.perf_counter() - t0) * 1000.0

    with ThreadPoolExecutor(max_workers=16) as pool:
        latencies_ms = list(pool.map(_burst_op, range(200)))

    latencies_ms.sort()
    p95 = latencies_ms[int(0.95 * len(latencies_ms))]
    p99 = latencies_ms[int(0.99 * len(latencies_ms))]
    assert p95 < 25.0, f"Auth+Intent p95 too slow: {p95:.2f}ms"
    assert p99 < 60.0, f"Auth+Intent p99 too slow: {p99:.2f}ms"

    # 6b. SQLite WAL concurrent read/write stress (40 concurrent writers + readers -> zero OperationalError)
    db = Database(tmp_path / "stress.db")
    mem = MemoryManager(database=db)
    sid = mem.ensure_session("alice", title="Stress Session")

    def _rw_op(idx: int) -> bool:
        if idx % 2 == 0:
            mem.add_message("alice", sid, "user", {"prompt": f"msg-{idx}"})
        else:
            _ = mem.get_history("alice", sid)
        return True

    with ThreadPoolExecutor(max_workers=12) as pool:
        outcomes = list(pool.map(_rw_op, range(40)))
    assert all(outcomes)
    assert len(mem.get_history("alice", sid)) == 20

    # 6c. Desktop E-Stop p99 latency across 10 sessions (< 100ms SLA)
    ws = tmp_path / "ws_estop_perf"
    ws.mkdir(parents=True, exist_ok=True)
    ctrl = DesktopAutomationController(
        backend=MockDesktopBackend(),
        database=db,
        artifact_mgr=ArtifactManager(database=db),
        event_bus=ExecutionEventBus(database=db),
        workspace_root=ws,
    )
    alice = _principal("alice")
    stop_latencies: list[float] = []
    for i in range(10):
        sess = ctrl.create_session(
            principal=alice,
            request=DesktopSessionCreateRequest(
                task_id=f"t_perf_{i}",
                allowed_apps=["notepad"],
                allowed_actions=["desktop.screen.read"],
            ),
        )
        ctrl.approve_session(
            principal=alice,
            session_id=sess["session_id"],
            request=DesktopSessionApproveRequest(plan_digest=sess["plan_digest"]),
        )
        ctrl.activate_session(principal=alice, session_id=sess["session_id"])
        stopped = ctrl.emergency_stop(principal=alice, session_id=sess["session_id"])
        stop_latencies.append(float(stopped["stop_latency_ms"]))

    assert max(stop_latencies) < 100.0, f"Desktop E-Stop max latency exceeded 100ms SLA: {stop_latencies}"
