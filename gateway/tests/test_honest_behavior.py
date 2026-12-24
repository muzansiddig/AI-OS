"""Tests for honest agency defaults, failure modes, LLM-path derivation, and sample-data labeling."""

from __future__ import annotations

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
