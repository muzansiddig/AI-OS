"""Tests for honest agency defaults, failure modes, LLM-path derivation, and sample-data labeling."""

from __future__ import annotations

import json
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


def test_llm_path_derives_prd_and_requirements_from_objective_without_taskflow(tmp_path: Path):
    """On the LLM path, PRD and requirements must derive from the user's objective without hardcoded TaskFlow text."""
    vet_objective = "Build a veterinary appointment booking service for pet clinics"

    def vet_llm_double(agent_id: str, _sys_p: str, user_p: str) -> str:
        if agent_id == "agency_manager":
            return json.dumps(
                {
                    "agency_type": "software_engineering",
                    "rationale": "Veterinary clinic booking PRD and requirements flow",
                    "tasks": [
                        {"task_id": "t_prd", "objective": "Write PRD", "agent_id": "product_manager_agent", "dependencies": []},
                        {"task_id": "t_req", "objective": "Analyze requirements", "agent_id": "requirements_analyst_agent", "dependencies": ["t_prd"]},
                        {"task_id": "t_arch", "objective": "Design architecture", "agent_id": "software_architect_agent", "dependencies": ["t_req"]},
                    ],
                }
            )
        if agent_id == "product_manager_agent":
            assert "veterinary appointment booking" in user_p.lower()
            return json.dumps(
                {
                    "reasoning": "Focus on pet clinic scheduling and conflict prevention.",
                    "decision": "Support pet registration and vet slot booking",
                    "architecture_choices": {
                        "product": "VetCare Appointment Scheduler",
                        "functional_requirements": [
                            "Register pets and owner contact profiles",
                            "Schedule, reschedule, and cancel vet appointments without double-booking",
                        ],
                        "acceptance_criteria": [
                            "Double-booking the same veterinarian slot returns an error",
                            "Automated tests pass with exit code 0",
                        ],
                    },
                }
            )
        if agent_id == "requirements_analyst_agent":
            return json.dumps(
                {
                    "reasoning": "Decompose clinic entities and slot validation edge cases.",
                    "decision": "Define pets, veterinarians, and appointments entities",
                    "architecture_choices": {
                        "data_entities": ["pet_owners", "pets", "veterinarians", "appointments"],
                        "edge_cases": [
                            "Booking an already-occupied veterinarian time slot returns 409 Conflict",
                            "Cancelling an unknown appointment returns 404 Not Found",
                        ],
                    },
                }
            )
        if agent_id == "software_architect_agent":
            return json.dumps(
                {
                    "reasoning": "Design clinic booking API and SQLite schema.",
                    "decision": "Expose /api/v1 booking routes backed by vet_clinic SQLite tables",
                    "architecture_choices": {
                        "api_prefix": "/api/v1",
                        "modules": {"backend": "app/vet_booking.py", "tests": "tests/test_vet_booking.py"},
                        "database": "SQLite WAL (pet_owners, pets, veterinarians, appointments)",
                    },
                }
            )
        return json.dumps({"reasoning": "proceed", "decision": "execute"})

    sched = ModelScheduler(max_concurrency=1, test_backend=vet_llm_double)
    mgr, alice = _make_isolated_manager(tmp_path, use_live_ollama=True, scheduler=sched)
    run = mgr.run_agency(
        principal=alice,
        objective=vet_objective,
        agency_type="software_engineering",
    )

    assert run["state"] == "COMPLETED", f"Unexpected error: {run['error']}"
    proj_dir = tmp_path / "ws" / "owners" / "alice" / "projects" / run["run_id"]
    prd_text = (proj_dir / "prd.json").read_text(encoding="utf-8")
    req_text = (proj_dir / "requirements_spec.json").read_text(encoding="utf-8")
    prd = json.loads(prd_text)
    spec = json.loads(req_text)

    assert prd["source"] == "llm_derived"
    assert prd["product"] == "VetCare Appointment Scheduler"
    assert prd["objective"] == vet_objective
    assert "TaskFlow" not in prd_text
    assert "PBKDF2" not in prd_text

    assert spec["source"] == "llm_derived"
    assert spec["objective"] == vet_objective
    assert spec["data_entities"] == ["pet_owners", "pets", "veterinarians", "appointments"]
    assert "task_fields" not in spec
    assert "TaskFlow" not in req_text
    assert "Blank task title" not in req_text

    arch_text = (proj_dir / "architecture.json").read_text(encoding="utf-8")
    arch = json.loads(arch_text)
    assert arch["source"] == "llm_derived"
    assert arch["objective"] == vet_objective
    assert arch["modules"]["backend"] == "app/vet_booking.py"
    assert "task_app.py" not in arch_text
    assert "test_task_app.py" not in arch_text
    assert "users, tokens, tasks" not in arch_text

    # Stored memory summary must also be objective-derived, not hardcoded TaskFlow
    stored = mgr._memory.list_items(owner_id=alice.owner_id, namespace="project", scope_id=run["run_id"])
    assert stored and all("TaskFlow" not in item["content"] for item in stored)


def test_research_agent_labels_hardcoded_competitors_as_sample_data(tmp_path: Path):
    """Built-in research competitors and derived pricing/report must be explicitly labeled as sample data."""
    mgr, alice = _make_isolated_manager(tmp_path, use_live_ollama=False)
    run = mgr.run_agency(
        principal=alice,
        objective="Research the local productivity software market",
        agency_type="research",
    )
    assert run["state"] == "COMPLETED", f"Unexpected error: {run['error']}"
    proj_dir = tmp_path / "ws" / "owners" / "alice" / "projects" / run["run_id"]

    mr = json.loads((proj_dir / "market_research.json").read_text(encoding="utf-8"))
    assert mr["data_source"] == "built_in_sample_data"
    assert mr["is_sample_data"] is True
    assert "SAMPLE DATA ONLY" in (mr["sample_data_notice"] or "")
    assert all(c.get("is_sample_data") is True for c in mr["competitors"])

    pricing = json.loads((proj_dir / "pricing_comparison.json").read_text(encoding="utf-8"))
    assert pricing["data_source"] == "built_in_sample_data"
    assert pricing["is_sample_data"] is True

    assert "hardcoded sample data" in run["final_report"].lower()


def test_research_agent_uses_user_supplied_json_evidence_file(tmp_path: Path):
    """When a user supplies a structured JSON evidence_file, research_agent uses it instead of sample data."""
    mgr, alice = _make_isolated_manager(tmp_path, use_live_ollama=False)
    ev_dir = tmp_path / "ws" / "uploads"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "vet_competitors.json").write_text(
        json.dumps(
            {
                "competitors": [
                    {"name": "VetCloud A", "pricing_usd_month": 49},
                    {"name": "ClinicSoft B", "pricing_usd_month": 79},
                    {"name": "PetDesk C", "pricing_usd_month": 99},
                ]
            }
        ),
        encoding="utf-8",
    )

    run = mgr.run_agency(
        principal=alice,
        objective="Research veterinary clinic software pricing",
        agency_type="research",
        options={"evidence_file": "uploads/vet_competitors.json"},
    )
    assert run["state"] == "COMPLETED", f"Unexpected error: {run['error']}"
    proj_dir = tmp_path / "ws" / "owners" / "alice" / "projects" / run["run_id"]

    mr = json.loads((proj_dir / "market_research.json").read_text(encoding="utf-8"))
    assert mr["data_source"] == "user_evidence_file"
    assert mr["is_sample_data"] is False
    assert [c["name"] for c in mr["competitors"]] == ["VetCloud A", "ClinicSoft B", "PetDesk C"]

    pricing = json.loads((proj_dir / "pricing_comparison.json").read_text(encoding="utf-8"))
    assert pricing["data_source"] == "user_evidence_file"
    assert pricing["is_sample_data"] is False
    assert pricing["min_price_usd"] == 49.0
    assert pricing["max_price_usd"] == 99.0



