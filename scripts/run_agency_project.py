"""Run a complete AI-OS Software Engineering Agency project build into workspace/projects/<run_id>.

Uses real Ollama (`qwen3:8b`) through the centralized ModelScheduler whenever Ollama is reachable,
and prints every agent's verbatim model invocation, execution_mode, tool calls, artifacts, and
reviewer-rejection/revision/acceptance trace.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.memory.semantic_memory import SemanticMemoryStore
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.workspace_jail import normalize_owner_id
from app.storage.database import Database
from app.workspace import WORKSPACE


def main() -> None:
    parser = argparse.ArgumentParser(description="Execute AI-OS Software Engineering Agency workflow")
    parser.add_argument(
        "--objective",
        default="Build a small task-management project from scratch with authentication, SQLite CRUD persistence, frontend UI, and automated tests.",
    )
    parser.add_argument("--model", default="qwen3:8b")
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument(
        "--allow-fallback",
        action="store_true",
        help="Explicitly permit deterministic_fallback if Ollama is unreachable.",
    )
    args = parser.parse_args()

    db = Database()
    sched = ModelScheduler(max_concurrency=1, default_model=args.model, default_timeout=args.timeout)
    mgr = AgencyManager(
        database=db,
        workspace_root=WORKSPACE,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=sched,
        use_live_ollama=True,
    )
    run = mgr.run_agency(
        principal=Principal("local_user", DEFAULT_SCOPES, "fp_local"),
        objective=args.objective,
        agency_type="software_engineering",
        options={"inject_defect_for_review_loop": True},
        allow_deterministic_fallback=args.allow_fallback,
    )

    owner_slug = normalize_owner_id("local_user")
    project_dir = (WORKSPACE / "owners" / owner_slug / "projects" / run["run_id"]).resolve()
    print("=== AGENCY RUN SUMMARY ===")
    print(
        json.dumps(
            {
                "run_id": run["run_id"],
                "state": run["state"],
                "project_dir": str(project_dir),
                "artifact_count": len(run["artifacts"]),
                "model_scheduler_stats": sched.stats(),
            },
            indent=2,
        )
    )

    print("\n=== FULL AGENT EXECUTION TRACE ===")
    for ev in run["trace"]:
        et = ev.get("event")
        if et == "parallel_batch_started":
            print(f"\n[PARALLEL_BATCH] tasks={ev['task_ids']}")
        elif et in ("agent_executed", "reviewer_evaluated"):
            record = {
                "event": et,
                "task_id": ev.get("task_id"),
                "agent_id": ev.get("agent_id"),
                "context_id": ev.get("context_id"),
                "revision": ev.get("revision"),
                "execution_mode": ev.get("execution_mode"),
                "llm_inference": ev.get("llm_inference"),
                "tool_calls": [
                    {"tool": tc["tool"], "ok": tc["success"], "ms": tc["duration_ms"]}
                    for tc in ev.get("tool_calls", [])
                ],
                "approved": ev.get("approved"),
                "defects": ev.get("defects"),
                "summary": ev.get("summary"),
            }
            print(json.dumps(record, indent=2))

    print("\n=== DELIVERED PROJECT FILES ===")
    for p in sorted(project_dir.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            print(f"  - {p} ({p.stat().st_size} bytes)")
    db.close_connections()


if __name__ == "__main__":
    main()
