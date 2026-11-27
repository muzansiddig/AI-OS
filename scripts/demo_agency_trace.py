"""Capture a verbatim end-to-end Software Engineering Agency execution trace for verification evidence."""

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "gateway"))

from app.agency.manager import AgencyManager
from app.artifacts.manager import ArtifactManager
from app.memory.semantic_memory import SemanticMemoryStore
from app.security.auth import DEFAULT_SCOPES, Principal
from app.storage.database import Database


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="ai_os_trace_") as tmp:
        p = Path(tmp)
        db = Database(p / "trace.db")
        mgr = AgencyManager(
            database=db,
            workspace_root=p,
            artifact_mgr=ArtifactManager(db),
            memory_store=SemanticMemoryStore(db, enabled=True),
        )
        run = mgr.run_agency(
            principal=Principal("demo_user", DEFAULT_SCOPES, "fp"),
            objective="Build a small working task-management application with authentication, CRUD operations, a database, and automated tests.",
            agency_type="software_engineering",
            options={"inject_defect_for_review_loop": True},
        )
        print(f"RUN_ID: {run['run_id']} | STATE: {run['state']} | ARTIFACTS: {len(run['artifacts'])}")
        print("PLAN:")
        for step in run["plan"]:
            print(f"  - {step['task_id']} ({step['agent_id']}) deps={step['dependencies']} review_by={step['review_agent_id']}")
        print("TRACE:")
        for ev in run["trace"]:
            et = ev.get("event")
            if et == "parallel_batch_started":
                print(f"  [PARALLEL_BATCH] tasks={ev['task_ids']}")
            elif et in ("agent_executed", "reviewer_evaluated"):
                tools = [(tc["tool"], tc["success"], f"{tc['duration_ms']}ms") for tc in ev.get("tool_calls", [])]
                print(
                    f"  [{et}] task={ev.get('task_id')} agent={ev.get('agent_id')} "
                    f"ctx={ev.get('context_id')} rev={ev.get('revision')} ok={ev.get('success')} "
                    f"approved={ev.get('approved')} dur={ev.get('duration_ms')}ms tools={tools}"
                )
                print(f"      SUMMARY: {ev.get('summary')}")
                if ev.get("defects"):
                    print(f"      DEFECTS: {ev['defects']}")


if __name__ == "__main__":
    main()
