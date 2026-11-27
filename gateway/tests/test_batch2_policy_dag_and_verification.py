"""Batch 2 verification tests: Contextual ALLOW/ASK/DENY PolicyEngine, DAG validation & budgets,
controlled parallelism & timeout budgets, VerificationEngine integration in Orchestrator,
and async blocking-I/O offload checks.
"""

from __future__ import annotations

import inspect
import sys
import threading
import time
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.config import settings
from app.intelligence.verifier import VerificationEngine
from app.memory.session import MemoryManager
from app.orchestration.orchestrator import Orchestrator, TaskState
from app.orchestration.task_planner import PlanStep, PlanValidationError, TaskPlanner
from app.routing.intent_engine import RiskLevel
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.policy import PolicyEffect, PolicyEngine, PolicyRule
from app.storage.database import Database


def test_aud007_contextual_policy_allow_ask_deny_and_deny_by_default(tmp_path: Path):
    db = Database(tmp_path / "policy_b2.db")
    pe = PolicyEngine(database=db, workspace_root=tmp_path)
    alice = Principal(owner_id="alice", scopes=frozenset({"chat"}), token_fingerprint="fp_a")
    bob = Principal(owner_id="bob", scopes=frozenset({"chat"}), token_fingerprint="fp_b")

    # 1. Deny-by-default on unrecognized action
    d_unknown = pe.evaluate_tool_call(
        principal=alice,
        tool_name="autogpt",
        required_scope="chat",
        risk_level=RiskLevel.LOW,
        arguments={"prompt": "Research"},
        action="arbitrary_syscall",
    )
    assert d_unknown.allowed is False
    assert d_unknown.effect == PolicyEffect.DENY
    assert d_unknown.code == "deny_by_default"

    # 2. Contextual ASK rule on specific session triggers approval even for LOW risk
    pe.add_rule(
        PolicyRule(
            rule_id="ask_restricted_session",
            effect=PolicyEffect.ASK,
            reason="Session requires explicit human sign-off for research",
            owner_pattern="alice",
            session_pattern="sess_strict_*",
            service_pattern="autogpt",
        )
    )
    d_ask = pe.evaluate_tool_call(
        principal=alice,
        tool_name="autogpt",
        required_scope="chat",
        risk_level=RiskLevel.LOW,
        arguments={"prompt": "Research"},
        session_id="sess_strict_01",
        service="autogpt",
        capability="research",
        action="plan",
    )
    assert d_ask.allowed is False
    assert d_ask.requires_approval is True
    assert d_ask.effect == PolicyEffect.ASK
    assert d_ask.matched_rule_id == "ask_restricted_session"

    # Normal session for alice is still ALLOWED
    d_allow = pe.evaluate_tool_call(
        principal=alice,
        tool_name="autogpt",
        required_scope="chat",
        risk_level=RiskLevel.LOW,
        arguments={"prompt": "Research"},
        session_id="sess_normal_01",
        service="autogpt",
        capability="research",
        action="plan",
    )
    assert d_allow.allowed is True
    assert d_allow.effect == PolicyEffect.ALLOW

    # 3. Contextual DENY rule overrides ALLOW/ASK and CANNOT be bypassed even with approval_granted=True
    pe.add_rule(
        PolicyRule(
            rule_id="allow_bob_all",
            effect=PolicyEffect.ALLOW,
            reason="General allow",
            owner_pattern="bob",
        )
    )
    pe.add_rule(
        PolicyRule(
            rule_id="deny_bob_browser",
            effect=PolicyEffect.DENY,
            reason="Browser access disabled for bob",
            owner_pattern="bob",
            service_pattern="browser_use",
        )
    )
    d_deny = pe.evaluate_tool_call(
        principal=bob,
        tool_name="browser_use",
        required_scope="chat",
        risk_level=RiskLevel.LOW,
        arguments={"prompt": "Browse https://example.com"},
        session_id="sess_bob",
        service="browser_use",
        capability="web_browsing",
        action="browse",
        approval_granted=True,
    )
    assert d_deny.allowed is False
    assert d_deny.requires_approval is False
    assert d_deny.effect == PolicyEffect.DENY
    assert d_deny.code == "policy_denied"
    assert d_deny.matched_rule_id == "deny_bob_browser"

    audits = db.list_audit_logs(owner_id="bob", limit=5)
    assert audits and audits[0]["details"]["effect"] == "DENY"
    assert audits[0]["details"]["matched_rule_id"] == "deny_bob_browser"
    db.close_connections()


def test_aud007_orchestrator_enforces_contextual_session_ask_and_deny(tmp_path: Path):
    db = Database(tmp_path / "orch_policy.db")
    pe = PolicyEngine(database=db)
    pe.add_rule(
        PolicyRule(
            rule_id="deny_alice_coding",
            effect=PolicyEffect.DENY,
            reason="Coding service disabled for alice",
            owner_pattern="alice",
            service_pattern="openhands",
        )
    )
    pe.add_rule(
        PolicyRule(
            rule_id="ask_alice_research_strict",
            effect=PolicyEffect.ASK,
            reason="Strict session approval required",
            owner_pattern="alice",
            session_pattern="sess_strict",
            service_pattern="autogpt",
        )
    )
    orch = Orchestrator(database=db, memory=MemoryManager(database=db), policy=pe)
    alice = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp_a")

    # Contextual DENY blocks coding task cleanly
    denied = orch.execute_sync(principal=alice, prompt="Build a FastAPI endpoint code")
    assert denied["state"] == TaskState.FAILED.value
    assert "deny_alice_coding" in denied["response"]

    # Contextual ASK pauses research task with durable approval record
    paused = orch.execute_sync(
        principal=alice,
        prompt="Research distributed systems benchmarks",
        session_id="sess_strict",
    )
    assert paused["state"] == TaskState.WAITING_FOR_APPROVAL.value
    assert paused["approval_id"] is not None
    db.close_connections()


def test_aud015_task_planner_dag_validation_cycles_depth_size_budgets_and_scopes():
    planner = TaskPlanner()

    def _step(sid: str, deps: list[str], tool: str = "autogpt", **kw) -> PlanStep:
        return PlanStep(
            step_id=sid,
            objective=f"Run {sid}",
            dependencies=deps,
            assigned_agent_or_tool=tool,
            expected_result="ok",
            verification_condition="ok",
            **kw,
        )

    # 1. Valid parallel gather + join DAG -> accurate depth=2, width=2
    valid = [
        _step("s1", [], "autogpt"),
        _step("s2", [], "browser_use"),
        _step("s3", ["s1", "s2"], "openhands", idempotent=False, max_retries=0),
    ]
    summary = planner.validate_plan(valid, max_steps=5, max_depth=3)
    assert summary.step_count == 3
    assert summary.max_depth == 2
    assert summary.max_parallel_width == 2
    assert summary.execution_order[-1] == "s3"

    # 2. Cycle detection
    with pytest.raises(PlanValidationError, match="Cycle"):
        planner.validate_plan([_step("a", ["b"]), _step("b", ["a"])])

    # 3. Unknown dependency
    with pytest.raises(PlanValidationError, match="unknown step"):
        planner.validate_plan([_step("a", ["missing"])])

    # 4. Duplicate step_id
    with pytest.raises(PlanValidationError, match="Duplicate"):
        planner.validate_plan([_step("a", []), _step("a", [])])

    # 5. Exceeds max_steps
    with pytest.raises(PlanValidationError, match="maximum step limit"):
        planner.validate_plan([_step("s1", []), _step("s2", []), _step("s3", [])], max_steps=2)

    # 6. Exceeds max_depth
    chain = [_step("s1", []), _step("s2", ["s1"]), _step("s3", ["s2"]), _step("s4", ["s3"])]
    with pytest.raises(PlanValidationError, match="maximum depth limit"):
        planner.validate_plan(chain, max_depth=3)

    # 7. Unregistered tool rejected
    with pytest.raises(PlanValidationError, match="unregistered tool"):
        planner.validate_plan([_step("s1", [], tool="evil_shell")])

    # 8. Non-idempotent retry rejected
    with pytest.raises(PlanValidationError, match="Non-idempotent"):
        planner.validate_plan([_step("s1", [], tool="openhands", idempotent=False, max_retries=1)])

    # 9. Unauthorized principal scope rejected
    no_chat = Principal(owner_id="bob", scopes=frozenset({"services"}), token_fingerprint="fp_b")
    with pytest.raises(PlanValidationError, match="lacks required capability scope"):
        planner.validate_plan([_step("s1", [], tool="autogpt")], principal=no_chat)


def test_aud015_verifier_rejects_empty_or_hallucinated_artifacts_and_orchestrator_enforces_it(tmp_path: Path):
    # 1. Direct VerificationEngine checks
    rep_empty = VerificationEngine.verify_step_outcome(
        step_id="step_1",
        service_name="autogpt",
        result={"success": True, "data": {}},
    )
    assert rep_empty.agent_reported_success is True
    assert rep_empty.independently_verified is False

    rep_missing_art = VerificationEngine.verify_step_outcome(
        step_id="step_1",
        service_name="openhands",
        result={"success": True, "data": {"summary": "done", "artifacts": [str(tmp_path / "ghost.py")]}},
        workspace_root=tmp_path,
    )
    assert rep_missing_art.independently_verified is False
    assert any("does not exist" in d for d in rep_missing_art.defects)

    real_file = tmp_path / "real.py"
    real_file.write_text("print('ok')\n", encoding="utf-8")
    rep_real = VerificationEngine.verify_step_outcome(
        step_id="step_1",
        service_name="openhands",
        result={"success": True, "data": {"summary": "done", "artifacts": [str(real_file)]}},
        workspace_root=tmp_path,
    )
    assert rep_real.independently_verified is True

    # 2. Orchestrator rejects deceptive empty `success=True` payload during VERIFYING stage
    db = Database(tmp_path / "orch_verify.db")
    orch = Orchestrator(database=db, memory=MemoryManager(database=db))
    alice = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp_a")

    res = orch.execute_sync(
        principal=alice,
        prompt="Research distributed consensus",
        step_runner=lambda step, payload: {"success": True, "data": {}},
    )
    assert res["state"] == TaskState.FAILED.value
    assert "verification failed" in res["response"].lower()
    db.close_connections()


def test_aud015_controlled_concurrency_and_overall_timeout_budget(tmp_path: Path, monkeypatch):
    db = Database(tmp_path / "orch_budget.db")
    orch = Orchestrator(database=db, memory=MemoryManager(database=db))
    alice = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp_a")

    # 1. Concurrency cap: max_concurrent_steps=1 serializes parallel gather steps strictly
    monkeypatch.setattr(settings, "max_concurrent_steps", 1)
    active = 0
    peak_active = 0
    lock = threading.Lock()

    def _tracked_runner(step, payload):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return {"success": True, "data": {"summary": f"done {step.step_id}"}}

    res = orch.execute_sync(
        principal=alice,
        prompt="Research cloud security, browse https://example.com and then build a FastAPI endpoint",
        step_runner=_tracked_runner,
    )
    assert res["state"] == TaskState.COMPLETED.value
    assert peak_active == 1

    # 2. Overall task timeout budget aborts remaining dependent steps cleanly
    def _slow_runner(step, payload):
        time.sleep(0.12)
        return {"success": True, "data": {"summary": "slow step finished"}}

    timed_out = orch.execute_sync(
        principal=alice,
        prompt="Research cloud security, browse https://example.com and then build a FastAPI endpoint",
        step_runner=_slow_runner,
        task_timeout_seconds=0.06,
    )
    assert timed_out["state"] == TaskState.FAILED.value
    assert "timeout budget" in timed_out["response"].lower()
    db.close_connections()


def test_aud009_async_hot_paths_offload_blocking_db_and_policy_io():
    from app import main as main_mod

    exec_src = inspect.getsource(Orchestrator.execute_async)
    decide_src = inspect.getsource(Orchestrator.decide_approval_async)
    ready_src = inspect.getsource(main_mod.readiness)
    chat_src = inspect.getsource(main_mod.chat)

    assert "asyncio.to_thread" in exec_src
    assert "asyncio.to_thread" in decide_src
    assert "asyncio.to_thread" in ready_src
    assert "asyncio.to_thread" in chat_src
