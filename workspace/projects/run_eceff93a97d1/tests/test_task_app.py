"""Comprehensive QA, Security, Persistence, Concurrency, API & Frontend Contract Suite for TaskFlow."""

from __future__ import annotations

import ast
import re
import shutil
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.routing import APIRoute

APP_ROOT = Path(__file__).resolve().parents[1]
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

from app.api import app as fastapi_app
from app.database import SCHEMA_VERSION, TaskDatabase
from app.task_app import (
    AuthError,
    ConflictError,
    NotFoundError,
    TaskManagerService,
    ValidationError,
)


def test_registration_validation_and_duplicate_conflict(tmp_path: Path):
    svc = TaskManagerService(tmp_path / "tf.db")
    u = svc.register_user("alice_01", "StrongPass!123")
    assert u["username"] == "alice_01"

    # Duplicate username (case-insensitive) raises ConflictError (409)
    with pytest.raises(ConflictError):
        svc.register_user("ALICE_01", "AnotherPass!123")

    # Invalid usernames & weak passwords rejected (422)
    with pytest.raises(ValidationError):
        svc.register_user("a", "StrongPass!123")
    with pytest.raises(ValidationError):
        svc.register_user("bad user!", "StrongPass!123")
    with pytest.raises(ValidationError):
        svc.register_user("valid_user", "short")


def test_authentication_token_revocation_and_tampering(tmp_path: Path):
    svc = TaskManagerService(tmp_path / "auth.db")
    svc.register_user("alice", "StrongPass!123")
    tok = svc.login("alice", "StrongPass!123")
    assert svc.authenticate(tok)["username"] == "alice"

    # Wrong password rejected
    with pytest.raises(AuthError):
        svc.login("alice", "WrongPass!999")

    # Tampered / forged / blank tokens rejected
    for bad in ["", "   ", tok[:-1] + ("A" if tok[-1] != "A" else "B"), "forged.jwt.token"]:
        with pytest.raises(AuthError):
            svc.authenticate(bad)

    # Logout revokes token permanently
    assert svc.logout(tok) is True
    with pytest.raises(AuthError):
        svc.authenticate(tok)


def test_full_crud_filters_summary_and_input_validation(tmp_path: Path):
    svc = TaskManagerService(tmp_path / "crud.db")
    svc.register_user("alice", "StrongPass!123")
    tok = svc.login("alice", "StrongPass!123")

    t1 = svc.create_task(tok, "Design DB", "Add WAL & indexes", priority="high", due_date="2026-12-01")
    t2 = svc.create_task(tok, "Write Docs", "Update README", priority="low")
    assert t1["status"] == "todo" and t1["priority"] == "high" and t1["due_date"] == "2026-12-01"

    # Invalid inputs rejected
    with pytest.raises(ValidationError):
        svc.create_task(tok, "   ")
    with pytest.raises(ValidationError):
        svc.create_task(tok, "Bad prio", priority="urgent")
    with pytest.raises(ValidationError):
        svc.create_task(tok, "Bad date", due_date="12/01/2026")
    with pytest.raises(ValidationError):
        svc.update_task(tok, t1["id"], status="archived")

    # Update & filters
    svc.update_task(tok, t1["id"], status="in_progress", title="Design SQLite DB")
    svc.update_task(tok, t2["id"], status="done")

    assert len(svc.list_tasks(tok, status="in_progress")) == 1
    assert len(svc.list_tasks(tok, priority="low")) == 1
    assert len(svc.list_tasks(tok, search="SQLite")) == 1
    assert svc.get_summary(tok) == {"total": 2, "todo": 0, "in_progress": 1, "done": 1}

    # Get & Delete
    assert svc.get_task(tok, t1["id"])["title"] == "Design SQLite DB"
    assert svc.delete_task(tok, t1["id"]) is True
    with pytest.raises(NotFoundError):
        svc.get_task(tok, t1["id"])


def test_strict_cross_user_isolation(tmp_path: Path):
    svc = TaskManagerService(tmp_path / "iso.db")
    svc.register_user("alice", "AlicePass!123")
    svc.register_user("bob", "BobPass!12345")
    tok_a = svc.login("alice", "AlicePass!123")
    tok_b = svc.login("bob", "BobPass!12345")

    t_alice = svc.create_task(tok_a, "Alice confidential task", priority="high")
    assert svc.list_tasks(tok_b) == []
    assert svc.get_summary(tok_b) == {"total": 0, "todo": 0, "in_progress": 0, "done": 0}

    with pytest.raises(NotFoundError):
        svc.get_task(tok_b, t_alice["id"])
    with pytest.raises(NotFoundError):
        svc.update_task(tok_b, t_alice["id"], status="done")
    with pytest.raises(NotFoundError):
        svc.delete_task(tok_b, t_alice["id"])


def test_database_migrations_constraints_indexes_and_restart_persistence(tmp_path: Path):
    db_file = tmp_path / "persist.db"
    svc1 = TaskManagerService(db_file)
    assert svc1.db.schema_version() == SCHEMA_VERSION

    # Verify indexes and DB-level CHECK constraints exist
    conn = sqlite3.connect(str(db_file))
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert {"idx_tokens_user", "idx_tasks_owner_status", "idx_tasks_owner_updated"}.issubset(indexes)

    svc1.register_user("alice", "AlicePass!123")
    tok = svc1.login("alice", "AlicePass!123")
    created = svc1.create_task(tok, "Survive restart", priority="high")

    # Direct invalid status insert violates SQLite CHECK constraint
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tasks (owner_id, title, status, created_at, updated_at) VALUES (?, 'x', 'invalid_status', 1, 1)",
            (created["owner_id"],),
        )
    conn.close()

    # Restart simulation: brand-new TaskManagerService instance reads persisted user, token, and task
    svc2 = TaskManagerService(db_file)
    tasks = svc2.list_tasks(tok)
    assert len(tasks) == 1 and tasks[0]["title"] == "Survive restart"


def test_concurrent_task_operations_under_threads(tmp_path: Path):
    svc = TaskManagerService(tmp_path / "concurrent.db")
    svc.register_user("alice", "AlicePass!123")
    tok = svc.login("alice", "AlicePass!123")

    def worker(idx: int) -> int:
        t = svc.create_task(tok, f"Concurrent task #{idx}", priority="medium")
        svc.update_task(tok, t["id"], status="done")
        return t["id"]

    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(pool.map(worker, range(20)))

    assert len(set(ids)) == 20
    assert svc.get_summary(tok) == {"total": 20, "todo": 0, "in_progress": 0, "done": 20}


def test_fastapi_routes_frontend_js_syntax_and_api_contract():
    # 1. Verify FastAPI routes exist and OpenAPI schema compiles cleanly
    routes = {r.path for r in fastapi_app.routes if isinstance(r, APIRoute)}
    expected = {
        "/",
        "/health",
        "/api/v1/auth/register",
        "/api/v1/auth/login",
        "/api/v1/auth/logout",
        "/api/v1/auth/me",
        "/api/v1/tasks",
        "/api/v1/tasks/summary",
        "/api/v1/tasks/{task_id}",
    }
    assert expected.issubset(routes)
    schema = fastapi_app.openapi()
    assert schema["info"]["title"] == "TaskFlow Task Management API"

    # 2. Verify frontend files exist and JS passes `node --check`
    fe_html = APP_ROOT / "frontend" / "index.html"
    fe_css = APP_ROOT / "frontend" / "styles.css"
    fe_js = APP_ROOT / "frontend" / "app.js"
    assert fe_html.is_file() and fe_html.stat().st_size > 2000
    assert fe_css.is_file() and fe_css.stat().st_size > 1500
    assert fe_js.is_file() and fe_js.stat().st_size > 3000

    node = shutil.which("node")
    if node:
        proc = subprocess.run([node, "--check", str(fe_js)], capture_output=True, text=True, timeout=10)
        assert proc.returncode == 0, f"JS syntax error: {proc.stderr}"

    # 3. Verify EVERY `/api/v1/...` call in frontend/app.js matches a real FastAPI route
    js_src = fe_js.read_text(encoding="utf-8")
    norm_be = {re.sub(r"\{[^}]+\}", "{param}", r) for r in routes}
    for raw_call in set(re.findall(r"['\"`](/api/v1/[^'\"`?]+)", js_src)):
        norm_fe = re.sub(r"\$\{[^}]+\}", "{param}", raw_call)
        assert norm_fe in norm_be, f"Frontend calls nonexistent backend endpoint: {raw_call}"


def test_static_security_audit_zero_findings():
    """Independent AST + pattern security check across all TaskFlow Python source files."""
    for py_file in sorted((APP_ROOT / "app").glob("*.py")):
        src = py_file.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=py_file.name)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                assert fn not in {"eval", "exec", "system", "popen"}, f"Dangerous call {fn} in {py_file.name}"
        assert "Traceback" not in src
