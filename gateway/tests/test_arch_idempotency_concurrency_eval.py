"""Phase 2 & 3 Architecture Tests: Agency Idempotency, ResourceLockRegistry, Task Timeout, Temp Cleanup, & Auto Evaluation."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.agency.manager import AgencyManager, ResourceLockRegistry
from app.artifacts.manager import ArtifactManager
from app.main import app
from app.memory.semantic_memory import SemanticMemoryStore
from app.orchestration.model_scheduler import ModelScheduler
from app.security.auth import DEFAULT_SCOPES, Principal, auth_manager
from app.storage.database import Database
from app.workspace import cleanup_expired_temp_files


def test_agency_idempotency_key_prevents_duplicate_execution_and_api_replay(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "idem.db")
    mgr = AgencyManager(
        database=db,
        workspace_root=tmp_path,
        artifact_mgr=ArtifactManager(db),
        memory_store=SemanticMemoryStore(db, enabled=True),
        scheduler=ModelScheduler(max_concurrency=1),
        use_live_ollama=False,
    )
    alice = Principal("alice", DEFAULT_SCOPES, "fp_a")
    bob = Principal("bob", DEFAULT_SCOPES, "fp_b")

    r1 = mgr.run_agency(
        principal=alice,
        objective="Research market pricing for cloud observability tools",
        agency_type="research",
        idempotency_key="idem-research-001",
    )
    assert r1["state"] == "COMPLETED"
    assert r1.get("idempotent_replay") is not True
    assert "cost_summary" in r1
    assert "evaluation_summary" in r1
    assert r1["evaluation_summary"]["eval_id"].startswith("eval_")

    # Replay with same owner + same idempotency_key -> returns cached run without re-executing
    r2 = mgr.run_agency(
        principal=alice,
        objective="Research market pricing for cloud observability tools",
        agency_type="research",
        idempotency_key="idem-research-001",
    )
    assert r2["run_id"] == r1["run_id"]
    assert r2["idempotent_replay"] is True

    # Different principal with same key is isolated -> gets a fresh run_id
    r_bob = mgr.run_agency(
        principal=bob,
        objective="Research market pricing for cloud observability tools",
        agency_type="research",
        idempotency_key="idem-research-001",
    )
    assert r_bob["run_id"] != r1["run_id"]
    assert r_bob.get("idempotent_replay") is not True

    # Verify evaluation persisted in DB
    evals = db.list_evaluations(owner_id="alice", run_id=r1["run_id"])
    assert len(evals) == 1


def test_resource_lock_registry_serializes_same_resource_key() -> None:
    reg = ResourceLockRegistry()
    active = 0
    max_active = 0
    guard = threading.Lock()

    def _worker() -> None:
        nonlocal active, max_active
        with reg.acquire("res:alice:shared_proj"):
            with guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.05)
            with guard:
                active -= 1

    threads = [threading.Thread(target=_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max_active == 1


def test_cleanup_expired_temp_files(tmp_path: Path) -> None:
    old_file = tmp_path / "stale.tmp"
    fresh_file = tmp_path / "fresh.tmp"
    old_file.write_text("old", encoding="utf-8")
    fresh_file.write_text("fresh", encoding="utf-8")
    now = time.time()
    os.utime(old_file, (now - 7200, now - 7200))
    os.utime(fresh_file, (now - 10, now - 10))

    removed = cleanup_expired_temp_files(tmp_path, max_age_seconds=3600, now=now)
    assert removed == 1
    assert not old_file.exists()
    assert fresh_file.exists()


def test_api_agency_run_idempotency_header() -> None:
    auth_manager.configure(api_key="test-arch-idem-key")
    client = TestClient(app)
    headers = {
        "Authorization": "Bearer test-arch-idem-key",
        "Idempotency-Key": "http-idem-agency-1",
    }
    payload = {
        "objective": "Research local AI gateway monitoring tools",
        "agency_type": "research",
    }
    resp1 = client.post("/agency/run", json=payload, headers=headers)
    assert resp1.status_code == 200
    resp2 = client.post("/agency/run", json=payload, headers=headers)
    assert resp2.status_code == 200
    assert resp2.json()["run_id"] == resp1.json()["run_id"]
    assert resp2.json()["idempotent_replay"] is True
