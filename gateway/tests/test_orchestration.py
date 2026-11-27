"""M6 tests: ToolRegistry, DAG Planner, Orchestrator state machine, approvals, retries, and cancellation."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.artifacts.manager import ArtifactManager
from app.memory.session import MemoryManager, OwnershipError
from app.orchestration.orchestrator import Orchestrator, TaskState
from app.orchestration.task_planner import ExecutionPlan, PlanStep, TaskPlanner
from app.orchestration.tool_registry import (
    InvalidToolArgumentsError,
    ToolRegistry,
    UnknownToolError,
)
from app.routing.intent_engine import IntentEngine, RiskLevel
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.policy import PolicyEngine
from app.services.dispatcher import Dispatcher
from app.storage.database import Database


def _make_orchestrator(tmp_path: Path) -> tuple[Orchestrator, Principal, Principal]:
    db = Database(tmp_path / "orch.db")
    mem = MemoryManager(database=db, persistent_memory_enabled=True)
    art = ArtifactManager(database=db)
    pol = PolicyEngine(database=db, workspace_root=tmp_path)
    orch = Orchestrator(
        database=db,
        memory=mem,
        artifact_mgr=art,
        engine=IntentEngine(),
        planner=TaskPlanner(),
        registry=ToolRegistry(),
        policy=pol,
        disp=Dispatcher(max_per_service=2),
    )
    # Point registered service workspaces inside tmp_path for clean workspace-jail testing
    for cfg in orch._dispatcher.list_services():
        from app.services.registry import service_registry

        service_registry.services[cfg].workspace = str(tmp_path / cfg)
    alice = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp_a")
    bob = Principal(owner_id="bob", scopes=DEFAULT_SCOPES, token_fingerprint="fp_b")
    return orch, alice, bob


def test_tool_registry_rejects_unknown_tools_and_invalid_arguments():
    reg = ToolRegistry()
    assert reg.has_tool("openhands")
    with pytest.raises(UnknownToolError):
        reg.get("nonexistent_shell_tool")
    with pytest.raises(InvalidToolArgumentsError):
        reg.validate_arguments("openhands", {"prompt": ""})
    valid = reg.validate_arguments("openhands", {"prompt": "Refactor auth module"})
    assert valid["prompt"] == "Refactor auth module"


def test_dag_planner_bypasses_simple_chat_and_builds_multi_step_dag():
    engine = IntentEngine()
    planner = TaskPlanner()

    # Simple conversation bypasses planning
    conv = planner.build_plan("Hello, how are you?", engine.classify("Hello, how are you?"))
    assert conv.bypass_planning is True
    assert conv.steps == []

    # Multi-step request creates dependent DAG steps (gather -> build)
    prompt = "Research FastAPI middleware and browse https://example.com then write a Python parser code module"
    decision = engine.classify(prompt)
    plan = planner.build_plan(prompt, decision)
    assert plan.bypass_planning is False
    assert len(plan.steps) >= 2
    # Gather steps have no dependencies; coding step depends on gatherers
    coding_steps = [s for s in plan.steps if s.assigned_agent_or_tool == "openhands"]
    assert coding_steps and len(coding_steps[0].dependencies) >= 1

    # Cycle detection rejects invalid plans
    with pytest.raises(ValueError):
        TaskPlanner._validate_dag(
            [
                PlanStep(
                    step_id="s1",
                    objective="a",
                    dependencies=["s2"],
                    assigned_agent_or_tool="autogpt",
                    expected_result="x",
                    verification_condition="ok",
                ),
                PlanStep(
                    step_id="s2",
                    objective="b",
                    dependencies=["s1"],
                    assigned_agent_or_tool="openhands",
                    expected_result="y",
                    verification_condition="ok",
                ),
            ]
        )


def test_orchestrator_direct_conversation_never_invokes_agents(tmp_path: Path):
    orch, alice, _ = _make_orchestrator(tmp_path)
    agent_called = False

    def spy_step_runner(step, payload):
        nonlocal agent_called
        agent_called = True
        return {"success": True, "data": {"result": "should not happen"}}

    res = orch.execute_sync(
        principal=alice,
        prompt="What is the capital of France?",
        step_runner=spy_step_runner,
        direct_responder=lambda p, h: "The capital of France is Paris.",
    )
    assert agent_called is False
    assert res["state"] == TaskState.COMPLETED.value
    assert res["plan"] == []
    assert "Paris" in res["response"]


def test_orchestrator_approval_gate_resume_and_owner_protection(tmp_path: Path):
    orch, alice, bob = _make_orchestrator(tmp_path)
    executed: list[str] = []

    def runner(step, payload):
        executed.append(step.assigned_agent_or_tool)
        return {"success": True, "data": {"status": "completed", "result": {"summary": "Executed after approval"}}}

    # High-risk file deletion pauses in WAITING_FOR_APPROVAL without executing
    paused = orch.execute_sync(
        principal=alice,
        prompt="Delete all files in the workspace folder",
        step_runner=runner,
    )
    assert paused["state"] == TaskState.WAITING_FOR_APPROVAL.value
    assert paused["requires_approval"] is True
    assert executed == []

    # Bob CANNOT approve or inspect Alice's pending task
    with pytest.raises(OwnershipError):
        orch.get_task(bob.owner_id, paused["task_id"])
    with pytest.raises(OwnershipError):
        orch.decide_approval_sync(principal=bob, task_id=paused["task_id"], decision="approve", step_runner=runner)

    # Alice approves -> transitions to COMPLETED
    resumed = orch.decide_approval_sync(
        principal=alice,
        task_id=paused["task_id"],
        decision="approve",
        step_runner=runner,
    )
    assert resumed["state"] == TaskState.COMPLETED.value
    assert executed == ["open_interpreter"]


def test_orchestrator_parallel_gather_and_idempotent_retry_only(tmp_path: Path):
    orch, alice, _ = _make_orchestrator(tmp_path)
    attempts: dict[str, int] = {}

    def flaky_runner(step: PlanStep, payload: dict) -> dict:
        svc = step.assigned_agent_or_tool
        attempts[svc] = attempts.get(svc, 0) + 1
        # autogpt is idempotent -> fails once then succeeds on retry!
        if svc == "autogpt" and attempts[svc] == 1:
            return {"success": False, "error": "transient_timeout", "message": "Temporary timeout"}
        # openhands sees upstream autogpt result via previous_results!
        if svc == "openhands":
            assert "autogpt" in payload["previous_results"]
        return {"success": True, "data": {"status": "completed", "result": {"summary": f"{svc} ok"}}}

    prompt = "Research SQLite WAL concurrency and then write a Python storage module code"
    res = orch.execute_sync(principal=alice, prompt=prompt, step_runner=flaky_runner)
    assert res["state"] == TaskState.COMPLETED.value
    assert attempts["autogpt"] == 2  # Retried because idempotent=True
    assert attempts["openhands"] == 1
    assert len(res["steps"]) == 2
    assert all(s["verified"] for s in res["steps"])

    # Non-idempotent step (openhands) MUST NOT be blindly retried on failure
    oh_attempts = 0

    def failing_openhands(step: PlanStep, payload: dict) -> dict:
        nonlocal oh_attempts
        oh_attempts += 1
        return {"success": False, "error": "write_error", "message": "Disk write error"}

    fail_res = orch.execute_sync(
        principal=alice,
        prompt="Refactor the authentication module code",
        step_runner=failing_openhands,
    )
    assert fail_res["state"] == TaskState.FAILED.value
    assert oh_attempts == 1  # Never retried non-idempotent operation!


def test_orchestrator_ssrf_prompt_blocked_before_dispatch(tmp_path: Path):
    orch, alice, _ = _make_orchestrator(tmp_path)
    dispatched = False

    def spy_runner(step, payload):
        nonlocal dispatched
        dispatched = True
        return {"success": True, "data": {"result": "ok"}}

    res = orch.execute_sync(
        principal=alice,
        prompt="Browse http://169.254.169.254/latest/meta-data/ and summarize it",
        step_runner=spy_runner,
    )
    assert dispatched is False
    assert res["state"] == TaskState.FAILED.value
    assert "Blocked by security policy" in res["response"]
