"""Phase 9 Dedicated Acceptance Suite: Preflight, Dynamic LLM Planning, Plan Rejection/Replan, and Causal Model Evidence.

HONEST TEST DISCLOSURE:
- Tests using `test_backend` (`source="test_double"`) verify CAUSAL WIRING between model output and
  downstream manager planning, tool selection, architecture propagation, code generation, and reviews.
- They are explicitly labeled `source="test_double"` and NEVER constitute proof of live Ollama execution.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.memory.semantic_memory import SemanticMemoryStore
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal
from app.storage.database import Database


def test_preflight_requires_deliberate_fallback_decision_when_ollama_unavailable(tmp_path: Path):
    """Phase 2: When Ollama is unreachable and allow_deterministic_fallback=False, fail closed cleanly."""
    db = Database(tmp_path / "preflight.db")
    sched = ModelScheduler(max_concurrency=1, ollama_base_url="http://127.0.0.1:19999", default_timeout=0.5)
    mgr = AgencyManager(
        database=db,
        workspace_root=tmp_path,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=sched,
        use_live_ollama=True,
    )
    alice = Principal("alice", DEFAULT_SCOPES, "fp")

    run = mgr.run_agency(
        principal=alice,
        objective="Build a task management app",
        agency_type="software_engineering",
        allow_deterministic_fallback=False,
    )
    assert run["state"] == "NEEDS_FALLBACK_DECISION"
    assert any(ev.get("event") == "ollama_preflight" and ev.get("ready_for_llm") is False for ev in run["trace"])
    assert "allow_deterministic_fallback=True" in (run["error"] or "")


def test_manager_rejects_invalid_llm_plan_and_accepts_revised_plan(tmp_path: Path):
    """Phase 4: Manager validates LLM-proposed DAG, rejects unknown agent / cycle, and requests revised plan."""
    plan_attempts = 0

    def plan_test_double(agent_id: str, system_prompt: str, user_prompt: str) -> str:
        nonlocal plan_attempts
        if agent_id == "agency_manager":
            plan_attempts += 1
            if plan_attempts == 1:
                # Invalid plan: references unknown agent 'hallucinated_agent'
                return json.dumps(
                    {
                        "agency_type": "research",
                        "rationale": "Bad first draft",
                        "tasks": [
                            {"task_id": "t1", "objective": "Do research", "agent_id": "hallucinated_agent", "dependencies": []}
                        ],
                    }
                )
            # Valid revised plan after Manager rejection feedback!
            assert "hallucinated_agent" in user_prompt
            return json.dumps(
                {
                    "agency_type": "research",
                    "rationale": "Revised valid 2-agent DAG",
                    "tasks": [
                        {"task_id": "t_tech", "objective": "Assess local constraints", "agent_id": "technical_research_agent", "dependencies": []},
                        {"task_id": "t_doc", "objective": "Write report", "agent_id": "technical_writer_agent", "dependencies": ["t_tech"]},
                    ],
                }
            )
        return json.dumps({"reasoning": "proceed", "decision": "execute role", "selected_tools": []})

    db = Database(tmp_path / "replan.db")
    sched = ModelScheduler(max_concurrency=1, test_backend=plan_test_double)
    mgr = AgencyManager(
        database=db,
        workspace_root=tmp_path,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=sched,
        use_live_ollama=True,
    )
    alice = Principal("alice", DEFAULT_SCOPES, "fp")
    run = mgr.run_agency(principal=alice, objective="Evaluate local SQLite architecture", agency_type="research")

    assert run["state"] == "COMPLETED"
    assert plan_attempts == 2
    assert any(ev.get("event") == "manager_plan_rejected" for ev in run["trace"])
    assert any(ev.get("event") == "manager_plan_accepted" for ev in run["trace"])
    assert any(ev.get("event") == "plan_finalized" and ev.get("plan_source") == "llm_dynamic_plan" for ev in run["trace"])


def test_causal_evidence_changing_model_output_changes_tools_architecture_and_generated_code(tmp_path: Path):
    """Phase 9 Causal Proof: changing the model decision causally alters tool calls, api_prefix, backend & frontend code."""

    def run_with_model_choice(subdir: str, chosen_prefix: str, chosen_adr_file: str) -> dict:
        def causal_double(agent_id: str, system_prompt: str, user_prompt: str) -> str:
            if agent_id == "agency_manager":
                return json.dumps(
                    {
                        "agency_type": "software_engineering",
                        "rationale": "Full Phase 4 SWE DAG",
                        "tasks": [
                            {"task_id": "t_prd", "objective": "Write PRD", "agent_id": "product_manager_agent", "dependencies": []},
                            {"task_id": "t_req", "objective": "Analyze requirements", "agent_id": "requirements_analyst_agent", "dependencies": ["t_prd"]},
                            {"task_id": "t_arch", "objective": "Design architecture", "agent_id": "software_architect_agent", "dependencies": ["t_req"]},
                            {"task_id": "t_backend", "objective": "Build backend", "agent_id": "backend_developer_agent", "dependencies": ["t_arch"], "review_agent_id": "qa_engineer_agent"},
                            {"task_id": "t_frontend", "objective": "Build frontend", "agent_id": "frontend_developer_agent", "dependencies": ["t_arch"]},
                            {"task_id": "t_int", "objective": "Verify integration", "agent_id": "integration_engineer_agent", "dependencies": ["t_backend", "t_frontend"]},
                            {"task_id": "t_sec", "objective": "Security scan", "agent_id": "security_reviewer_agent", "dependencies": ["t_int"]},
                            {"task_id": "t_doc", "objective": "Write report", "agent_id": "technical_writer_agent", "dependencies": ["t_sec"]},
                        ],
                    }
                )
            if agent_id == "software_architect_agent":
                return json.dumps(
                    {
                        "reasoning": f"Selecting {chosen_prefix} based on versioning strategy.",
                        "decision": f"Use {chosen_prefix} and record ADR in {chosen_adr_file}",
                        "selected_tools": [
                            {
                                "tool": "workspace_write_file",
                                "arguments": {"path": chosen_adr_file, "content": f"# ADR\nChosen API prefix: {chosen_prefix}\n"},
                            }
                        ],
                        "architecture_choices": {"api_prefix": chosen_prefix, "extra_task_fields": ["priority"]},
                    }
                )
            return json.dumps({"reasoning": f"{agent_id} decision", "decision": "execute", "selected_tools": []})

        ws = tmp_path / subdir
        ws.mkdir(parents=True, exist_ok=True)
        db = Database(ws / "causal.db")
        sched = ModelScheduler(max_concurrency=1, test_backend=causal_double)
        mgr = AgencyManager(
            database=db,
            workspace_root=ws,
            artifact_mgr=ArtifactManager(db),
            memory_store=SemanticMemoryStore(db, enabled=True),
            scheduler=sched,
            use_live_ollama=True,
        )
        alice = Principal("alice", DEFAULT_SCOPES, "fp")
        run = mgr.run_agency(
            principal=alice,
            objective="Build a task management app",
            agency_type="software_engineering",
            options={"inject_defect_for_review_loop": True},
        )
        assert run["state"] == "COMPLETED", f"Run {subdir} failed: {run['error']}"
        return {"run": run, "ws": ws}

    out_a = run_with_model_choice("run_a", "/api/v1", "adr_v1.md")
    out_b = run_with_model_choice("run_b", "/api/v2", "adr_v2.md")

    proj_a = out_a["ws"] / "owners" / "alice" / "projects" / out_a["run"]["run_id"]
    proj_b = out_b["ws"] / "owners" / "alice" / "projects" / out_b["run"]["run_id"]

    # Causal proof 1: Model-selected tool created distinct ADR artifacts
    assert (proj_a / "adr_v1.md").is_file() and not (proj_a / "adr_v2.md").exists()
    assert (proj_b / "adr_v2.md").is_file() and not (proj_b / "adr_v1.md").exists()

    # Causal proof 2: Architect's model choice causally propagated to Backend API AND Frontend JS!
    assert '"/api/v1/tasks"' in (proj_a / "app" / "api.py").read_text(encoding="utf-8")
    assert '"/api/v1/tasks"' in (proj_a / "frontend" / "app.js").read_text(encoding="utf-8")
    assert '"/api/v2/tasks"' in (proj_b / "app" / "api.py").read_text(encoding="utf-8")
    assert '"/api/v2/tasks"' in (proj_b / "frontend" / "app.js").read_text(encoding="utf-8")

    # Causal proof 3: Integration Engineer verified JS syntax & API contract matched for BOTH /api/v1 and /api/v2!
    int_a = json.loads((proj_a / "integration_report.json").read_text(encoding="utf-8"))
    int_b = json.loads((proj_b / "integration_report.json").read_text(encoding="utf-8"))
    assert int_a["passed"] is True and int_a["api_contract"]["contract_valid"] is True
    assert int_b["passed"] is True and int_b["api_contract"]["contract_valid"] is True

    # Execution mode honestly marked llm_autonomous (with source="test_double", never pretending to be live Ollama!)
    arch_ev = next(ev for ev in out_a["run"]["trace"] if ev.get("agent_id") == "software_architect_agent")
    assert arch_ev["execution_mode"] == "llm_autonomous"
    assert arch_ev["llm_inference"]["source"] == "test_double"
