"""Acceptance tests for P2.2/P3/P4 Evolution:
- Arbitrary non-TaskFlow LLM-generated project build + real pytest defect repair + VerificationEngine
- Memory provenance (`source_agent_id`, `source_task_id`) & conflict versioning
- Canonical ExecutionEventBus SSE formatting & owner isolation
- Windows JobObject resource-capped allowlisted subprocess execution
- New Gateway routes & Dashboard wiring
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.main import STATIC_DIR, app
from app.memory.semantic_memory import SemanticMemoryStore
from app.observability.event_bus import ExecutionEventBus, execution_event_bus
from app.orchestration.model_scheduler import ModelScheduler
from app.orchestration.tool_executor import LocalToolExecutor
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.sandbox import run_allowlisted_subprocess
from app.storage.database import Database


def test_arbitrary_non_taskflow_project_generation_qa_defect_repair_and_verification(tmp_path: Path):
    """Proves coding specialists build an arbitrary non-TaskFlow project (Inventory Tracker),
    real pytest catches a rev-0 bug, rev-1 repairs it, AST scan passes, DecisionEngine records
    decisions, ExecutionEventBus emits lifecycle events, and VerificationEngine verifies evidence!
    """
    buggy_inventory_py = '''"""Inventory Tracker service (rev 0 - intentionally missing stock check)."""

class InventoryError(ValueError):
    pass

class InventoryService:
    def __init__(self):
        self._stock = {}

    def add_item(self, sku: str, qty: int) -> int:
        if qty < 0:
            raise InventoryError("Negative quantity not allowed")
        self._stock[sku] = self._stock.get(sku, 0) + qty
        return self._stock[sku]

    def sell_item(self, sku: str, qty: int) -> int:
        # BUG: allows selling more than available stock!
        self._stock[sku] = self._stock.get(sku, 0) - qty
        return self._stock[sku]
'''

    fixed_inventory_py = '''"""Inventory Tracker service (rev 1 - repaired stock validation)."""

class InventoryError(ValueError):
    pass

class InventoryService:
    def __init__(self):
        self._stock = {}

    def add_item(self, sku: str, qty: int) -> int:
        if qty < 0:
            raise InventoryError("Negative quantity not allowed")
        self._stock[sku] = self._stock.get(sku, 0) + qty
        return self._stock[sku]

    def sell_item(self, sku: str, qty: int) -> int:
        if qty <= 0 or self._stock.get(sku, 0) < qty:
            raise InventoryError("Insufficient stock")
        self._stock[sku] = self._stock[sku] - qty
        return self._stock[sku]
'''

    inventory_test_py = '''import sys
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.inventory import InventoryError, InventoryService

def test_inventory_add_and_sell_rejects_oversell():
    svc = InventoryService()
    assert svc.add_item("SKU-1", 5) == 5
    assert svc.sell_item("SKU-1", 3) == 2
    with pytest.raises(InventoryError):
        svc.sell_item("SKU-1", 10)
'''

    def inventory_llm_double(agent_id: str, _sys_p: str, user_p: str) -> str:
        if agent_id == "agency_manager":
            return json.dumps(
                {
                    "agency_type": "software_engineering",
                    "rationale": "Custom Inventory Tracker DAG",
                    "tasks": [
                        {"task_id": "t_backend", "objective": "Build Inventory Tracker", "agent_id": "backend_developer_agent", "dependencies": [], "review_agent_id": "qa_engineer_agent"},
                        {"task_id": "t_sec", "objective": "AST security audit", "agent_id": "security_reviewer_agent", "dependencies": ["t_backend"]},
                        {"task_id": "t_doc", "objective": "Final report", "agent_id": "technical_writer_agent", "dependencies": ["t_sec"]},
                    ],
                }
            )
        if agent_id == "backend_developer_agent":
            is_revision = "Reviewer feedback to address" in user_p
            return json.dumps(
                {
                    "reasoning": "Fixing oversell bug per QA feedback" if is_revision else "Implementing InventoryService",
                    "decision": "Write app/inventory.py",
                    "generated_files": [
                        {"path": "app/__init__.py", "content": "", "media_type": "text/x-python"},
                        {"path": "app/inventory.py", "content": fixed_inventory_py if is_revision else buggy_inventory_py, "media_type": "text/x-python"},
                    ],
                }
            )
        if agent_id == "qa_engineer_agent":
            return json.dumps(
                {
                    "reasoning": "Write pytest suite verifying oversell rejection",
                    "decision": "Create tests/test_inventory.py and run pytest",
                    "generated_files": [
                        {"path": "tests/test_inventory.py", "content": inventory_test_py, "media_type": "text/x-python"},
                    ],
                }
            )
        return json.dumps({"reasoning": "proceed", "decision": "execute"})

    ws = tmp_path / "ws"
    ws.mkdir()
    db = Database(tmp_path / "inv.db")
    sched = ModelScheduler(max_concurrency=1, test_backend=inventory_llm_double)
    mgr = AgencyManager(
        database=db,
        workspace_root=ws,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=sched,
        use_live_ollama=True,
    )
    alice = Principal("alice", DEFAULT_SCOPES, "fp_a")
    run = mgr.run_agency(
        principal=alice,
        objective="Build a Python Inventory Tracker service with add_item and sell_item stock validation",
        agency_type="software_engineering",
    )

    assert run["state"] == "COMPLETED", f"Inventory run failed: {run['error']}"
    proj_dir = ws / "owners" / "alice" / "projects" / run["run_id"]
    assert (proj_dir / "app" / "inventory.py").is_file()
    assert (proj_dir / "tests" / "test_inventory.py").is_file()
    # Proof that hardcoded TaskFlow template was NOT used!
    assert not (proj_dir / "app" / "task_app.py").exists()

    trace = run["trace"]
    backend_events = [e for e in trace if e.get("event") == "agent_executed" and e.get("agent_id") == "backend_developer_agent"]
    assert len(backend_events) == 2
    assert all(e["execution_mode"] == "llm_generated_code" for e in backend_events)

    qa_reviews = [e for e in trace if e.get("event") == "reviewer_evaluated" and e.get("agent_id") == "qa_engineer_agent"]
    assert len(qa_reviews) == 2
    assert qa_reviews[0]["approved"] is False
    assert qa_reviews[1]["approved"] is True

    # Independent VerificationEngine coding check recorded & passed
    code_verifs = [e for e in trace if e.get("event") == "independent_coding_verification"]
    assert len(code_verifs) == 1 and code_verifs[0]["independently_verified"] is True

    # DecisionEngine persisted decision record with verified_success outcome
    decisions = db.list_decisions("alice")
    assert len(decisions) >= 1 and decisions[0]["outcome"] == "verified_success"

    # ExecutionEventBus captured lifecycle events
    ev_hist = execution_event_bus.get_history("alice", run["run_id"])
    ev_types = {e["event_type"] for e in ev_hist}
    assert {"plan_finalized", "agent_executed", "run_completed"}.issubset(ev_types)
    db.close_connections()


def test_memory_provenance_conflict_versioning_and_audit(tmp_path: Path):
    db = Database(tmp_path / "mem_prov.db")
    store = SemanticMemoryStore(database=db, enabled=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    te = LocalToolExecutor(workspace_root=ws, database=db, memory_store=store)
    alice = Principal("alice", DEFAULT_SCOPES, "fp_a")

    r1 = te.execute(
        tool_name="memory_store",
        arguments={"namespace": "project", "scope_id": "proj1", "key": "api_style", "content": "Use REST /api/v1"},
        principal=alice,
        task_id="t_1",
        agent_id="research_agent",
    )
    assert r1.success is True
    item1 = r1.output["stored"]
    assert item1["version"] == 1
    assert item1["source_agent_id"] == "research_agent"
    assert item1["source_task_id"] == "t_1"
    assert item1["conflict_updated"] is False

    # Conflicting update increments version & records audit trail
    r2 = te.execute(
        tool_name="memory_store",
        arguments={"namespace": "project", "scope_id": "proj1", "key": "api_style", "content": "Use REST /api/v2"},
        principal=alice,
        task_id="t_2",
        agent_id="software_architect_agent",
    )
    assert r2.success is True
    item2 = r2.output["stored"]
    assert item2["version"] == 2
    assert item2["source_agent_id"] == "software_architect_agent"
    assert item2["conflict_updated"] is True

    audits = db.list_audit_logs("alice")
    assert any(a["event_type"] == "memory_conflict_updated" for a in audits)
    db.close_connections()


def test_execution_event_bus_owner_isolation_and_sse_formatting():
    bus = ExecutionEventBus()
    ev = bus.emit(
        run_id="run_sse_01",
        owner_id="alice",
        stage="execution",
        event_type="agent_executed",
        status="ok",
        agent_id="backend_developer_agent",
        payload={"task_id": "t1"},
    )
    sse = ev.to_sse()
    assert f"id: {ev.event_id}" in sse
    assert "event: agent_executed" in sse
    assert '"backend_developer_agent"' in sse

    assert len(bus.get_history("alice", "run_sse_01")) == 1
    with pytest.raises(PermissionError):
        bus.get_history("bob", "run_sse_01")


def test_windows_job_object_resource_capped_subprocess(tmp_path: Path):
    ws = tmp_path / "capped_ws"
    ws.mkdir()
    sample = ws / "ok_mod.py"
    sample.write_text("X = 42\n", encoding="utf-8")
    res = run_allowlisted_subprocess(
        ["python", "-m", "py_compile", "ok_mod.py"],
        cwd=ws,
        timeout=15.0,
        max_memory_mb=512,
    )
    assert res.passed is True
    assert res.returncode == 0


def test_new_routes_registered_on_gateway_and_dashboard_wired():
    # Ensure Starlette middleware stack builds cleanly with zero signature errors (catches ASGI __init__(app=...) bugs!)
    stack = app.build_middleware_stack()
    assert stack is not None

    routes = {r.path for r in app.routes if isinstance(r, APIRoute)}
    for expected in (
        "/capabilities",
        "/decisions",
        "/admin/kill-switch",
        "/agency/runs/{run_id}/cancel",
        "/runs/{run_id}/events",
        "/runs/{run_id}/events/history",
    ):
        assert expected in routes, f"Missing route: {expected}"

    html_src = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    js_src = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "killSwitchBtn" in html_src and "decisionsList" in html_src
    assert "/decisions" in js_src and "/admin/kill-switch" in js_src
