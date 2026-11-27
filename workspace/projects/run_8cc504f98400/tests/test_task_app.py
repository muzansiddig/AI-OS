"""Automated QA test suite for generated TaskFlow application."""
import sys
from pathlib import Path
import pytest

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from app.task_app import AuthError, NotFoundError, TaskManagerService


def test_auth_crud_persistence_and_owner_isolation(tmp_path: Path):
    db_file = tmp_path / "taskflow.db"
    svc = TaskManagerService(db_file)

    # Register & authenticate two distinct users
    svc.register_user("alice", "alice-strong-pass")
    svc.register_user("bob", "bob-strong-pass")
    tok_a = svc.login("alice", "alice-strong-pass")
    tok_b = svc.login("bob", "bob-strong-pass")

    # Reject bad password & missing token
    with pytest.raises(AuthError):
        svc.login("alice", "wrong-password")
    with pytest.raises(AuthError):
        svc.list_tasks("")

    # Alice creates & updates task
    t1 = svc.create_task(tok_a, "Ship v1", "Verify persistence")
    assert t1["status"] == "todo"
    updated = svc.update_task(tok_a, t1["id"], status="done")
    assert updated["status"] == "done"

    # Cross-owner isolation: Bob cannot see, update, or delete Alice's task!
    assert svc.list_tasks(tok_b) == []
    with pytest.raises(NotFoundError):
        svc.update_task(tok_b, t1["id"], status="todo")
    with pytest.raises(NotFoundError):
        svc.delete_task(tok_b, t1["id"])

    # Persistence across fresh service restart on same SQLite file
    svc_restarted = TaskManagerService(db_file)
    alice_tasks = svc_restarted.list_tasks(tok_a)
    assert len(alice_tasks) == 1 and alice_tasks[0]["status"] == "done"

    # Alice deletes her own task cleanly
    assert svc_restarted.delete_task(tok_a, t1["id"]) is True
    assert svc_restarted.list_tasks(tok_a) == []
