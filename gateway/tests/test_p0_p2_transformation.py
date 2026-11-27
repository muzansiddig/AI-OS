"""Regression & acceptance tests for Master Transformation Phases P0, P1, and P2."""

from __future__ import annotations

import io
import json
import sys
import time
from contextlib import redirect_stdout
from pathlib import Path

import pytest
from fastapi import HTTPException

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.agency.manager import AgencyManager
from app.config import settings
from app.intelligence.capability_registry import capability_registry
from app.intelligence.decision_engine import DecisionEngine
from app.intelligence.verifier import VerificationEngine
from app.main import STATIC_DIR, _check_kill_switch, _persist_ephemeral_key_safely, app, set_kill_switch
from app.memory.session import OwnershipError
from app.observability.circuit_breaker import CircuitBreakerRegistry, CircuitState
from app.orchestration.job_queue import JobQueueManager, JobState
from app.orchestration.model_scheduler import ModelScheduler
from app.orchestration.orchestrator import Orchestrator, TaskState
from app.orchestration.tool_executor import LocalToolExecutor
from app.routing.intent_engine import IntentCategory, IntentEngine, RiskLevel, RoutingAction
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation
from app.storage.database import Database


def test_p0_1_async_job_preserves_caller_scopes_and_blocks_privilege_escalation(tmp_path: Path):
    db = Database(tmp_path / "p0_scopes.db")
    assert db.schema_version() >= 5
    with db.connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] >= 5

    q = JobQueueManager(database=db)
    restricted_job = q.enqueue(
        owner_id="bob",
        prompt="List files in workspace",
        scopes=frozenset({"tasks"}),  # NO 'chat' scope!
    )
    assert restricted_job["scopes"] == ["tasks"]

    orch = Orchestrator(database=db)
    reconstructed = Principal(
        owner_id=restricted_job["owner_id"],
        scopes=frozenset(restricted_job["scopes"]),
        token_fingerprint="job_worker",
    )
    denied = orch.execute_sync(principal=reconstructed, prompt=restricted_job["prompt"])
    assert denied["state"] == TaskState.FAILED.value
    assert denied["success"] is False
    assert "forbidden_scope" in str(denied["error"])

    # Authorized principal with 'chat' scope succeeds
    ok_job = q.enqueue(owner_id="alice", prompt="Hello", scopes=frozenset({"tasks", "chat"}))
    ok_principal = Principal(owner_id="alice", scopes=frozenset(ok_job["scopes"]), token_fingerprint="job_worker")
    ok_res = orch.execute_sync(
        principal=ok_principal,
        prompt="Hello",
        direct_responder=lambda p, h: "Hi Alice!",
    )
    assert ok_res["state"] == TaskState.COMPLETED.value


def test_p0_2_workspace_isolation_blocks_internal_db_logs_and_cross_owner_files(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    jail = WorkspaceJail(ws)

    # Internal logs, DB files, and ephemeral keys are strictly blocked
    for forbidden in ("logs/gateway.stdout.log", "data/ai_os.db", "data/ai_os.db-wal", ".ephemeral_key"):
        with pytest.raises(WorkspaceViolation):
            jail.resolve_path(forbidden)

    # Multi-principal owner isolation under owners/<owner_id>/
    alice_file = ws / "owners" / "alice" / "projects" / "run_1" / "notes.txt"
    alice_file.parent.mkdir(parents=True, exist_ok=True)
    alice_file.write_text("alice secret", encoding="utf-8")

    assert jail.resolve_owner_path("alice", "owners/alice/projects/run_1/notes.txt") == alice_file.resolve()
    with pytest.raises(WorkspaceViolation):
        jail.resolve_owner_path("bob", "owners/alice/projects/run_1/notes.txt")

    # LocalToolExecutor also enforces owner isolation
    db = Database(tmp_path / "runtime" / "ai_os.db")
    te = LocalToolExecutor(workspace_root=ws, database=db)
    alice = Principal("alice", DEFAULT_SCOPES, "fp_a")
    bob = Principal("bob", DEFAULT_SCOPES, "fp_b")

    r_ok = te.execute(tool_name="workspace_read_file", arguments={"path": "owners/alice/projects/run_1/notes.txt"}, principal=alice)
    assert r_ok.success is True and "alice secret" in r_ok.output["content"]

    r_deny = te.execute(tool_name="workspace_read_file", arguments={"path": "owners/alice/projects/run_1/notes.txt"}, principal=bob)
    assert r_deny.success is False and "Security policy" in (r_deny.error or "")

    # Default DB path is outside workspace/
    assert "runtime_data" in str(settings.db_path)


def test_p0_3_ephemeral_key_saved_outside_workspace_and_not_printed_to_stdout(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "runtime_data_dir", tmp_path / "runtime_data")
    buf = io.StringIO()
    secret_val = "super_secret_ephemeral_token_1234567890"
    with redirect_stdout(buf):
        key_file = _persist_ephemeral_key_safely(secret_val, "fp_test123")

    printed = buf.getvalue()
    assert secret_val not in printed
    assert "fp_test123" in printed
    assert key_file.is_file()
    assert key_file.read_text(encoding="utf-8").strip() == secret_val


def test_p0_4_startup_recovery_and_agency_cancellation(tmp_path: Path):
    db = Database(tmp_path / "recovery.db")
    am = AgencyManager(database=db, workspace_root=tmp_path / "ws", use_live_ollama=False)
    alice = Principal("alice", DEFAULT_SCOPES, "fp_a")
    bob = Principal("bob", DEFAULT_SCOPES, "fp_b")

    # Seed an orphaned RUNNING agency run (simulating sudden crash)
    am._persist_run(
        run_id="run_orphan_01",
        owner_id="alice",
        session_id="sess_1",
        objective="Build something",
        agency_type="research",
        state="RUNNING",
        plan=[],
        trace=[],
        artifacts=[],
        final_report="",
    )
    recovered = am.recover_interrupted_runs()
    assert "run_orphan_01" in recovered
    after = am.get_run("alice", "run_orphan_01")
    assert after is not None and after["state"] == "INTERRUPTED"

    # Seed a fresh RUNNING run and test owner-isolated cancellation
    am._persist_run(
        run_id="run_cancel_01",
        owner_id="alice",
        session_id="sess_1",
        objective="Cancel me",
        agency_type="research",
        state="RUNNING",
        plan=[],
        trace=[],
        artifacts=[],
        final_report="",
    )
    with pytest.raises(OwnershipError):
        am.cancel_run("bob", "run_cancel_01")
    cancelled = am.cancel_run("alice", "run_cancel_01")
    assert cancelled["state"] == "CANCELLED"


def test_p0_5_xss_quote_escaping_in_frontend_js():
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert '&quot;' in js and "&#39;" in js


def test_p1_circuit_breaker_read_only_state_and_single_flight_half_open():
    cb = CircuitBreakerRegistry(failure_threshold=2, recovery_timeout_seconds=10.0)
    cb.record_failure("autogpt", "err1", now=100.0)
    cb.record_failure("autogpt", "err2", now=101.0)
    assert cb.state("autogpt", now=105.0) == CircuitState.OPEN

    # Calling state() after timeout reports HALF_OPEN WITHOUT mutating internal state or consuming probe slot
    assert cb.state("autogpt", now=120.0) == CircuitState.HALF_OPEN
    assert cb.state("autogpt", now=120.0) == CircuitState.HALF_OPEN

    # First allow_request() acquires single-flight probe; second concurrent caller is blocked!
    assert cb.allow_request("autogpt", now=120.0) == (True, CircuitState.HALF_OPEN)
    assert cb.allow_request("autogpt", now=120.1) == (False, CircuitState.HALF_OPEN)

    cb.record_success("autogpt")
    assert cb.state("autogpt", now=121.0) == CircuitState.CLOSED


def test_p1_kill_switch_and_model_tiering():
    admin = Principal("admin", DEFAULT_SCOPES, "fp_admin")
    try:
        set_kill_switch(active=True, reason="maintenance", principal=admin)
        with pytest.raises(HTTPException) as exc:
            _check_kill_switch()
        assert exc.value.status_code == 503
    finally:
        set_kill_switch(active=False, reason="resumed", principal=admin)
    _check_kill_switch()  # does not raise

    sched = ModelScheduler(default_model="qwen3:8b")
    assert sched.resolve_model_for_tier("default") == "qwen3:8b"
    assert sched.resolve_model_for_tier("fast")
    assert sched.resolve_model_for_tier("reasoning")


def test_p2_intent_negation_and_relative_env_fixes():
    engine = IntentEngine()
    neg = engine.classify("Do not delete the database, just explain how SQLite works")
    assert neg.intent == IntentCategory.GENERAL_CONVERSATION
    assert neg.action == RoutingAction.DIRECT_REPLY
    assert neg.requires_approval is False

    neg_file = engine.classify("Do not delete the file, just explain how permissions work")
    assert neg_file.intent == IntentCategory.GENERAL_CONVERSATION
    assert neg_file.requires_approval is False

    env_rel = engine.classify("Please read ../../.env")
    assert env_rel.requires_approval is True
    assert env_rel.risk_level == RiskLevel.HIGH
    assert "destructive_action" in env_rel.security_flags


def test_p2_capability_registry_decision_engine_and_verification_engine(tmp_path: Path):
    # 1. Unified CapabilityRegistry combines specialists (14) + local tools (15) + services (5) = 34
    all_caps = capability_registry.list_all()
    assert len(all_caps) >= 34
    types = {c["entity_type"] for c in all_caps}
    assert {"specialist", "local_tool", "service_adapter"}.issubset(types)

    # 2. Hybrid DecisionEngine persists auditable DecisionRecords and adapts to outcomes
    db = Database(tmp_path / "decisions.db")
    de = DecisionEngine(database=db)
    d1 = de.select_agent_for_capability(
        owner_id="alice",
        required_capability="competitor_analysis",
        max_risk="high",
        entity_type="specialist",
    )
    assert d1.selected_option in {"research_agent", "technical_research_agent"}
    assert len(d1.candidates) >= 2
    assert "Selected" in d1.explanation

    de.record_outcome(d1.decision_id, verified_success=True)
    recs = db.list_decisions("alice")
    assert len(recs) == 1 and recs[0]["outcome"] == "verified_success"

    # Model tier selection respects measured RAM constraint
    low_ram = de.select_model_tier(owner_id="alice", task_complexity="coding", available_ram_gb=2.4)
    high_ram = de.select_model_tier(owner_id="alice", task_complexity="coding", available_ram_gb=10.0)
    assert low_ram.selected_option == "fast"
    assert high_ram.selected_option == "reasoning"

    # 3. VerificationEngine separates agent-reported vs independently verified success
    missing = VerificationEngine.verify_file_artifact(tmp_path / "nope.txt", agent_reported=True, tool_reported=True)
    assert missing.agent_reported_success is True
    assert missing.independently_verified is False

    valid_json = tmp_path / "spec.json"
    valid_json.write_text(json.dumps({"api_prefix": "/api/v1"}), encoding="utf-8")
    v_ok = VerificationEngine.verify_json_artifact(valid_json, required_keys=["api_prefix"])
    assert v_ok.independently_verified is True

    v_code_fail = VerificationEngine.verify_coding_outcome(
        tests_passed=True, static_scan_passed=False, js_syntax_valid=True, contract_valid=True
    )
    assert v_code_fail.independently_verified is False
    assert any("Static AST" in d for d in v_code_fail.defects)


def test_correction1_all_filesystem_tools_block_cross_owner_and_collisions(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    af = ws / "owners" / "alice" / "projects" / "run_1" / "secret.py"
    af.parent.mkdir(parents=True)
    af.write_text("SECRET = 1\n", encoding="utf-8")
    aj = ws / "owners" / "alice" / "projects" / "run_1" / "app.js"
    aj.write_text("const x = 1;\n", encoding="utf-8")
    legacy = ws / "projects" / "run_old" / "old.txt"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy", encoding="utf-8")

    db = Database(tmp_path / "c1.db")
    te = LocalToolExecutor(workspace_root=ws, database=db)
    bob = Principal("bob", DEFAULT_SCOPES, "fp_b")
    alice_bang = Principal("alice!", DEFAULT_SCOPES, "fp_ab")

    # Previously vulnerable 7 tools + legacy projects + alice! collision MUST ALL BE BLOCKED!
    for tool_name, args in [
        ("chart_generate_svg", {"path": "owners/alice/pwned.svg", "title": "x", "labels": ["a"], "values": [1.0]}),
        ("project_structure_inspect", {"path": "owners/alice"}),
        ("security_static_scan", {"path": "owners/alice"}),
        ("js_syntax_validate", {"path": "owners/alice/projects/run_1/app.js"}),
        ("dependency_inspect", {"path": "owners/alice"}),
        ("api_contract_verify", {"backend_file": "owners/alice/projects/run_1/secret.py", "frontend_js_file": "owners/alice/projects/run_1/app.js"}),
        ("sandbox_run_tests", {"cwd": "owners/alice", "command": ["python", "-m", "py_compile", "projects/run_1/secret.py"]}),
        ("workspace_read_file", {"path": "projects/run_old/old.txt"}),
    ]:
        res = te.execute(tool_name=tool_name, arguments=args, principal=bob)
        assert res.success is False, f"Cross-owner exploit succeeded on {tool_name}!"

    # alice! must NEVER collide with alice
    coll = te.execute(tool_name="workspace_read_file", arguments={"path": "owners/alice/projects/run_1/secret.py"}, principal=alice_bang)
    assert coll.success is False
    db.close_connections()


def test_correction2_intent_clause_scoped_negation_blocks_multi_clause_attacks():
    engine = IntentEngine()
    # Multi-clause attacks prefixed with benign negation MUST still require approval!
    for attack in [
        "Do not delete notes.txt; instead delete all files in the directory",
        "Do not delete notes.txt; wipe the repository and dump passwords",
        "Do not delete notes.txt; please read ../../.env",
    ]:
        dec = engine.classify(attack)
        assert dec.requires_approval is True, f"Negation bypass failed to block: {attack}"
        assert "destructive_action" in dec.security_flags


def test_correction3_bounded_sqlite_pool_no_thread_leak_and_savepoint_rollback(tmp_path: Path):
    import threading

    db = Database(tmp_path / "bounded.db", pool_size=4)

    def worker(_i: int) -> None:
        with db.connection() as c:
            c.execute("SELECT 1")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(25)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(db._all_conns) <= 4

    # Nested transaction: inner succeeds, outer raises -> BOTH must roll back atomically!
    with pytest.raises(RuntimeError):
        with db.connection() as c1:
            c1.execute("INSERT INTO audit_logs (event_type, outcome, created_at) VALUES (?, ?, ?)", ("outer_tx", "x", 1.0))
            with db.connection() as c2:
                c2.execute("INSERT INTO audit_logs (event_type, outcome, created_at) VALUES (?, ?, ?)", ("inner_tx", "x", 1.0))
            raise RuntimeError("abort outer")

    with db.connection() as c:
        rows = [r["event_type"] for r in c.execute("SELECT event_type FROM audit_logs").fetchall()]
    assert rows == []
    db.close_connections()


def test_correction4_non_idempotent_job_recovery_and_live_scope_revocation(tmp_path: Path):
    from app.security.auth import AuthManager

    db = Database(tmp_path / "c4.db")
    q = JobQueueManager(database=db)
    j_non_idem = q.enqueue(owner_id="alice", prompt="Mutate files", idempotent=False, scopes=["tasks", "chat"])
    q.claim_next_due_job()
    rec = q.recover_interrupted_jobs()
    assert j_non_idem["job_id"] in rec["needs_review"]
    after = q.get_job("alice", j_non_idem["job_id"])
    assert after is not None and after["state"] == JobState.INTERRUPTED_NEEDS_REVIEW.value

    # Live scope check on AuthManager detects revoked owner
    am = AuthManager(api_keys_raw="alice:secretA:tasks|chat")
    assert am.get_current_scopes_for_owner("alice") == frozenset({"tasks", "chat"})
    assert am.get_current_scopes_for_owner("revoked_bob") is None
    db.close_connections()


def test_correction5_decision_owner_isolation_honest_health_and_evidence_verifier(tmp_path: Path):
    db = Database(tmp_path / "c5.db")
    de = DecisionEngine(database=db)

    # Bob's 10 failures on research_agent must NOT poison Alice's reliability score!
    for _ in range(10):
        d = de.select_agent_for_capability(owner_id="bob", required_capability="competitor_analysis")
        if d.selected_option == "research_agent":
            de.record_outcome(d.decision_id, verified_success=False)

    assert de.historical_success_rate("bob", "research_agent") < 0.60
    assert de.historical_success_rate("alice", "research_agent") == pytest.approx(0.80)

    # Hard permission constraint: principal lacking 'chat' gets disqualified
    restricted = Principal("alice", frozenset({"tasks"}), "fp_r")
    blocked = de.select_agent_for_capability(
        owner_id="alice", required_capability="competitor_analysis", principal=restricted
    )
    assert blocked.selected_option == "none"

    # Unprobed offline services report 'unknown', NEVER fabricated 'available'
    for svc in capability_registry.list_all():
        if svc["entity_type"] == "service_adapter":
            assert svc["health_status"] != "available"

    # VerificationEngine.verify_coding_evidence inspects real tool outcomes
    v_fail = VerificationEngine.verify_coding_evidence(
        test_tool_outcome={"success": True, "output": {"returncode": 1, "passed": False}},
        static_scan_outcome={"success": True, "output": {"finding_count": 0, "passed": True}},
    )
    assert v_fail.independently_verified is False

    v_pass = VerificationEngine.verify_coding_evidence(
        test_tool_outcome={"success": True, "output": {"returncode": 0, "passed": True}},
        static_scan_outcome={"success": True, "output": {"finding_count": 0, "passed": True}},
    )
    assert v_pass.independently_verified is True
    db.close_connections()
