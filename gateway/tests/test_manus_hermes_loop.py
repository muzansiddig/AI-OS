"""End-to-end tests for the Manus (autonomous agency execution) x Hermes (skill extraction, approval, reuse, metrics, rollback) loop."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.main import app
from app.memory.semantic_memory import SemanticMemoryStore
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal
from app.skills.evolution import SkillEvolutionEngine
from app.storage.database import Database


def test_manus_hermes_closed_loop_extract_approve_reuse_and_metrics(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "manus_hermes.db")
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    skill_engine = SkillEvolutionEngine(database=db)

    seen_prompts: list[str] = []

    def _backend(agent_id: str, system_prompt: str, user_prompt: str) -> str:
        seen_prompts.append(user_prompt)
        if agent_id == "agency_manager":
            return json.dumps(
                {
                    "agency_type": "research",
                    "rationale": "Research and write a concise brief.",
                    "tasks": [
                        {
                            "task_id": "t_research",
                            "objective": "Research local Python packaging tools and summarize trade-offs.",
                            "agent_id": "research_agent",
                            "dependencies": [],
                            "review_agent_id": None,
                            "fallback_agent_id": None,
                        }
                    ],
                }
            )
        return json.dumps(
            {
                "reasoning": "Summarize findings clearly.",
                "decision": "complete_research",
                "selected_tools": [],
                "generated_files": [],
                "architecture_choices": {},
                "review_verdict": None,
                "next_recommendations": [],
            }
        )

    sched = ModelScheduler(test_backend=_backend)
    mgr = AgencyManager(
        database=db,
        workspace_root=ws,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=sched,
        use_live_ollama=True,
        skill_engine=skill_engine,
    )
    principal = Principal("hermes_user", DEFAULT_SCOPES, "fp_hermes")

    # 1. First Manus run completes and proposes a pending Hermes skill (NOT auto-activated)
    run1 = mgr.run_agency(
        principal=principal,
        objective="Research Python packaging tools uv and pip-audit",
        agency_type="research",
    )
    assert run1["state"] == "COMPLETED"
    assert run1["matched_skills"] == []
    proposed = run1.get("proposed_skill")
    assert proposed is not None
    assert proposed["active"] is False
    assert proposed["status"] == "pending_approval_and_eval"
    skill_name = proposed["skill_name"]
    version = proposed["version"]

    # 2. Second run before approval does NOT inject unapproved skill
    run_unapproved = mgr.run_agency(
        principal=principal,
        objective="Research Python packaging tools uv and pip-audit again",
        agency_type="research",
    )
    assert run_unapproved["state"] == "COMPLETED"
    assert run_unapproved["matched_skills"] == []

    # 3. User explicitly approves the extracted Hermes skill
    approved = skill_engine.approve_version(
        skill_name=skill_name,
        version=version,
        principal_id=principal.owner_id,
    )
    assert approved["active"] is True
    assert approved["eval_passed"] is True

    # 4. Subsequent similar Manus run matches, injects, and records metrics for the approved skill
    seen_prompts.clear()
    run2 = mgr.run_agency(
        principal=principal,
        objective="Research Python packaging tools uv and pip-audit for CI",
        agency_type="research",
    )
    assert run2["state"] == "COMPLETED"
    assert len(run2["matched_skills"]) == 1
    assert run2["matched_skills"][0]["skill_name"] == skill_name
    assert any("PRIOR APPROVED SKILLS" in p and skill_name in p for p in seen_prompts)

    metrics = skill_engine.get_version_metrics(skill_name, version)
    assert metrics["total_runs"] == 1
    assert metrics["success_rate"] == 1.0


def test_skills_evolution_api_endpoints(monkeypatch, tmp_path: Path) -> None:
    from app.routers import skills as skills_router

    db = Database(db_path=tmp_path / "skills_api.db")
    engine = SkillEvolutionEngine(database=db)
    monkeypatch.setattr(skills_router, "skill_evolution", engine)

    prop = engine.extract_skill_proposal(
        task_objective="Build a clean FastAPI health endpoint",
        steps=["Write app.py", "Run pytest"],
        tools_used=["workspace_write_file", "sandbox_run_tests"],
        verification_method="pytest passes",
        skill_name="fastapi-health",
    )
    assert prop["active"] is False

    # Propose a second version with an eval function
    v2 = engine.propose_improved_version(
        skill_name="fastapi-health",
        base_version="1.0.0",
        improved_body="# fastapi-health\n\n## Execution Steps\n1. Write app.py\n2. Add /ready\n3. Run pytest",
        eval_fn=lambda txt: "/ready" in txt,
    )
    assert v2["proposed_version"] == "1.0.1"
    assert v2["new_eval_passed"] is True

    from app.security.auth import auth_manager

    auth_manager.configure(api_key="test-api-key")
    headers = {"Authorization": "Bearer test-api-key"}
    client = TestClient(app)
    evo_resp = client.get("/skills/evolution", headers=headers)
    assert evo_resp.status_code == 200
    items = evo_resp.json()["skills"]
    assert len(items) == 1
    assert items[0]["skill_name"] == "fastapi-health"
    assert items[0]["active"] is False

    app_resp = client.post("/skills/fastapi-health/approve", params={"version": "1.0.1"}, headers=headers)
    assert app_resp.status_code == 200
    assert app_resp.json()["active"] is True

    rb_resp = client.post("/skills/fastapi-health/rollback", params={"target_version": "1.0.0"}, headers=headers)
    assert rb_resp.status_code == 200
    assert rb_resp.json()["active_version"] == "1.0.0"

    deact_resp = client.post("/skills/fastapi-health/deactivate", headers=headers)
    assert deact_resp.status_code == 200
    assert deact_resp.json()["active"] is False
