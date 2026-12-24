"""Tests for honest agency defaults, failure modes, LLM-path derivation, and sample-data labeling."""

from __future__ import annotations

import sys
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.agency.manager import AgencyManager
from app.agency.specialists import template_covers
from app.artifacts.manager import ArtifactManager
from app.memory.semantic_memory import SemanticMemoryStore
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal
from app.storage.database import Database


def _make_isolated_manager(
    tmp_path: Path,
    *,
    use_live_ollama: bool = False,
    scheduler: ModelScheduler | None = None,
) -> tuple[AgencyManager, Principal]:
    db = Database(tmp_path / "honesty.db")
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    mgr = AgencyManager(
        database=db,
        workspace_root=ws,
        artifact_mgr=ArtifactManager(database=db),
        memory_store=SemanticMemoryStore(database=db, enabled=True),
        scheduler=scheduler or ModelScheduler(max_concurrency=1),
        use_live_ollama=use_live_ollama,
    )
    return mgr, Principal("alice", DEFAULT_SCOPES, "fp_alice")


def test_demo_review_loop_flags_default_to_false(tmp_path: Path):
    """Both demo flags must default to False unless explicitly opted in."""
    mgr, _alice = _make_isolated_manager(tmp_path, use_live_ollama=False)

    swe_nodes = mgr.build_agency_plan(
        objective="Build a task management application",
        agency_type="software_engineering",
    )
    backend_node = next(n for n in swe_nodes if n.agent_id == "backend_developer_agent")
    assert backend_node.inputs["inject_defect_for_review_loop"] is False

    research_nodes = mgr.build_agency_plan(
        objective="Research local productivity tools",
        agency_type="research",
    )
    market_node = next(n for n in research_nodes if n.agent_id == "research_agent")
    assert market_node.inputs["simulate_incomplete_first_draft"] is False


def test_template_covers_matches_only_task_management_objectives():
    assert template_covers("Build a small working task-management application")
    assert template_covers("Build a TaskFlow app with SQLite")
    assert template_covers("Build a todo list application")
    assert not template_covers("Build a veterinary appointment system")
    assert not template_covers("Build a veterinary clinic booking API with background tasks")
    assert not template_covers("Build a multitasking scheduler for a kernel")


def test_uncovered_software_objective_fails_without_working_llm(tmp_path: Path):
    """Without a working LLM, an objective outside the TaskFlow template must fail clearly without TaskFlow output."""
    vet_objective = "Build a veterinary appointment system with patient records and scheduling"

    # Case 1: Deterministic mode (use_live_ollama=False)
    mgr_det, alice = _make_isolated_manager(tmp_path / "det", use_live_ollama=False)
    run_det = mgr_det.run_agency(
        principal=alice,
        objective=vet_objective,
        agency_type="software_engineering",
    )
    assert run_det["state"] == "FAILED"
    assert run_det["error"] and "Unsupported" in run_det["error"]
    assert run_det["artifacts"] == []
    assert run_det["final_report"] == ""
    assert any(ev.get("event") == "unsupported_without_llm" for ev in run_det["trace"])
    assert not list((tmp_path / "det" / "ws").rglob("task_app.py"))

    # Case 2: Live Ollama enabled but unreachable with fallback allowed
    dead_sched = ModelScheduler(max_concurrency=1, ollama_base_url="http://127.0.0.1:19999", default_timeout=0.5)
    mgr_dead, alice2 = _make_isolated_manager(tmp_path / "dead", use_live_ollama=True, scheduler=dead_sched)
    run_dead = mgr_dead.run_agency(
        principal=alice2,
        objective=vet_objective,
        agency_type="software_engineering",
        allow_deterministic_fallback=True,
    )
    assert run_dead["state"] == "FAILED"
    assert run_dead["error"] and "Unsupported" in run_dead["error"]
    assert run_dead["artifacts"] == []
    assert not list((tmp_path / "dead" / "ws").rglob("task_app.py"))

