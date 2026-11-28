"""Phase 3 Verification Suite: Safe Local Workspace Editing, Staging, Diff, Allowlisted Tests & Approval Promotion.

All tests operate strictly inside pytest `tmp_path` temporary directories (never touching real host or user files).
Covers every required Phase 3 guarantee:
1. Successful file creation/edit inside allowed workspace + staging + unified diff + allowlisted tests + artifacts + approval promotion.
2. Rejection of paths escaping workspace or targeting another principal's workspace.
3. Rejection of commands outside the strict allowlist (shell, git push, python -c, etc.).
4. Blocking access to secret/credential files (.env, SSH keys, .pem, credentials.json) AND blocking self-modification
   of security policy, permissions, sandbox, or security test files.
5. Failing tests keep changes strictly in staging and refuse promotion (target workspace untouched).
6. Timeout and cancellation (both cancel_event and cancelled SQLite task) stop execution and prevent late completion/promotion.
7. EventBus logs tool start/command preview/verification/end linked to task_id/run_id/trace_id without leaking secrets.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.artifacts.manager import ArtifactManager
from app.observability.event_bus import ExecutionEventBus
from app.orchestration.tool_executor import LocalToolExecutor
from app.security.auth import DEFAULT_SCOPES, Principal
from app.storage.database import Database


def _principal(owner_id: str = "alice") -> Principal:
    return Principal(owner_id=owner_id, scopes=DEFAULT_SCOPES, token_fingerprint=f"fp_{owner_id}")


def _build_executor(tmp_path: Path, name: str = "p3"):
    ws_root = tmp_path / f"ws_{name}"
    ws_root.mkdir(parents=True, exist_ok=True)
    db = Database(tmp_path / f"{name}.db")
    arts = ArtifactManager(database=db)
    bus = ExecutionEventBus(database=db)
    executor = LocalToolExecutor(workspace_root=ws_root, database=db, artifact_mgr=arts, event_bus=bus)
    return ws_root, db, arts, bus, executor


# ---------------------------------------------------------------------------
# 1. File creation inside allowed workspace + Staging -> Diff -> Passing Tests -> Artifacts -> Approval Promotion
# ---------------------------------------------------------------------------


def test_1_create_file_stage_diff_allowlisted_tests_artifacts_and_approved_promotion(tmp_path: Path):
    ws_root, db, arts, bus, ex = _build_executor(tmp_path, "happy")
    alice = _principal("alice")
    bob = _principal("bob")

    # Direct file creation inside allowed owner workspace succeeds
    direct_out = ex.execute(
        tool_name="workspace_write_file",
        arguments={
            "path": "owners/alice/projects/calc/math_ops.py",
            "content": "def add(a: int, b: int) -> int:\n    return a + b\n",
        },
        principal=alice,
        task_id="task_p3_1",
        run_id="run_p3_1",
        trace_id="tr_p3_1",
        step_id="step_1",
    )
    assert direct_out.success is True
    assert direct_out.output["action"] == "created"
    assert (ws_root / "owners/alice/projects/calc/math_ops.py").is_file()

    # Stage an edit + a new unittest file and run allowlisted `python -m unittest` inside staging
    stage_out = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/calc",
            "changes": {
                "math_ops.py": "def add(a: int, b: int) -> int:\n    return a + b\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
                "test_math_ops.py": (
                    "import unittest\n"
                    "from math_ops import add, mul\n\n"
                    "class TestMathOps(unittest.TestCase):\n"
                    "    def test_ops(self):\n"
                    "        self.assertEqual(add(2, 3), 5)\n"
                    "        self.assertEqual(mul(3, 4), 12)\n"
                ),
            },
            "test_command": ["python", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
            "test_reason": "Verify staged math_ops changes pass unit tests",
            "timeout_seconds": 30.0,
        },
        principal=alice,
        task_id="task_p3_1",
        run_id="run_p3_1",
        trace_id="tr_p3_1",
        step_id="step_2",
    )

    assert stage_out.success is True
    data = stage_out.output
    assert data["status"] == "awaiting_approval"
    assert data["ready_for_promotion"] is True
    assert data["promoted"] is False
    assert data["created_files"] == ["test_math_ops.py"]
    assert data["modified_files"] == ["math_ops.py"]
    assert "+def mul(" in data["diff"]
    assert data["test_report"]["passed"] is True
    assert data["test_report"]["allowlisted"] is True
    assert data["test_report"]["reason"] == "Verify staged math_ops changes pass unit tests"

    # Target workspace MUST NOT be modified yet before explicit user approval!
    assert not (ws_root / "owners/alice/projects/calc/test_math_ops.py").exists()
    assert "mul" not in (ws_root / "owners/alice/projects/calc/math_ops.py").read_text(encoding="utf-8")

    # Diff & report artifacts are registered and linked to task_id/run_id/trace_id
    owner_arts = arts.list_for_owner("alice", task_id="task_p3_1")
    kinds = {a["metadata"].get("kind") for a in owner_arts}
    assert {"staging_diff", "staging_report"}.issubset(kinds)
    for a in owner_arts:
        if a["metadata"].get("kind") in {"staging_diff", "staging_report"}:
            assert a["metadata"]["run_id"] == "run_p3_1"
            assert a["metadata"]["trace_id"] == "tr_p3_1"

    # Promotion without approval is BLOCKED
    no_apr = ex.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": data["stage_id"], "approved": False, "expected_diff_hash": data["diff_hash"]},
        principal=alice,
        task_id="task_p3_1",
        run_id="run_p3_1",
        trace_id="tr_p3_1",
    )
    assert no_apr.success is False
    assert "approval" in (no_apr.error or "").lower()

    # Promotion with mismatched diff_hash is BLOCKED
    bad_hash = ex.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": data["stage_id"], "approved": True, "expected_diff_hash": "0" * 64},
        principal=alice,
        task_id="task_p3_1",
        run_id="run_p3_1",
        trace_id="tr_p3_1",
    )
    assert bad_hash.success is False
    assert "hash" in (bad_hash.error or "").lower()

    # Cross-owner promotion attempt by bob is BLOCKED
    bob_try = ex.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": data["stage_id"], "approved": True, "expected_diff_hash": data["diff_hash"]},
        principal=bob,
        task_id="task_p3_1",
        run_id="run_p3_1",
        trace_id="tr_p3_1",
    )
    assert bob_try.success is False

    # Explicit approval with matching diff_hash promotes cleanly to target workspace
    promoted = ex.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": data["stage_id"], "approved": True, "expected_diff_hash": data["diff_hash"]},
        principal=alice,
        task_id="task_p3_1",
        run_id="run_p3_1",
        trace_id="tr_p3_1",
        step_id="step_3",
    )
    assert promoted.success is True
    assert promoted.output["promoted"] is True
    assert (ws_root / "owners/alice/projects/calc/test_math_ops.py").is_file()
    assert "def mul(" in (ws_root / "owners/alice/projects/calc/math_ops.py").read_text(encoding="utf-8")

    # EventBus captured tool_started, command_planned, verification_completed, tool_completed, staging_promoted
    events = bus.get_history("alice", "run_p3_1")
    ev_types = [e["event_type"] for e in events]
    assert "tool_started" in ev_types
    assert "command_planned" in ev_types
    assert "verification_completed" in ev_types
    assert "tool_completed" in ev_types
    assert "staging_promoted" in ev_types
    assert all(e["trace_id"] == "tr_p3_1" and e["task_id"] == "task_p3_1" for e in events)
    db.close_connections()


# ---------------------------------------------------------------------------
# 2. Rejecting paths outside workspace or belonging to another principal
# ---------------------------------------------------------------------------


def test_2_reject_paths_outside_workspace_and_cross_owner(tmp_path: Path):
    ws_root, db, _arts, _bus, ex = _build_executor(tmp_path, "paths")
    alice = _principal("alice")
    outside_file = tmp_path / "host_outside.txt"

    for bad_path in (
        "../host_outside.txt",
        str(outside_file),
        "owners/bob/projects/secret.py",
        "../../etc/passwd",
        "\\\\server\\share\\evil.txt",
    ):
        res = ex.execute(
            tool_name="workspace_write_file",
            arguments={"path": bad_path, "content": "bad"},
            principal=alice,
        )
        assert res.success is False
        assert "security policy" in (res.error or "").lower()

    assert not outside_file.exists()

    # Staging also rejects traversal inside change keys and target_dir outside workspace
    stg_bad_key = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/app",
            "changes": {"../../escape.py": "print('escaped')"},
        },
        principal=alice,
    )
    assert stg_bad_key.success is False

    stg_bad_target = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": str(tmp_path),
            "changes": {"ok.py": "x = 1\n"},
        },
        principal=alice,
    )
    assert stg_bad_target.success is False
    db.close_connections()


# ---------------------------------------------------------------------------
# 3. Rejecting commands outside strict allowlist (no arbitrary shell, git push, python -c)
# ---------------------------------------------------------------------------


def test_3_reject_non_allowlisted_commands(tmp_path: Path):
    ws_root, db, _arts, _bus, ex = _build_executor(tmp_path, "cmds")
    alice = _principal("alice")
    proj = ws_root / "owners/alice/projects/demo"
    proj.mkdir(parents=True, exist_ok=True)

    forbidden_commands = [
        ["bash", "-c", "echo pwned"],
        ["powershell", "-Command", "Get-ChildItem"],
        ["cmd", "/c", "dir"],
        ["git", "push", "origin", "main"],
        ["python", "-c", "import os; print(os.listdir('.'))"],
        ["python", "-m", "http.server"],
        ["rm", "-rf", "/"],
    ]
    for cmd in forbidden_commands:
        res = ex.execute(
            tool_name="sandbox_run_tests",
            arguments={"cwd": "owners/alice/projects/demo", "command": cmd},
            principal=alice,
        )
        assert res.success is False
        assert "security policy" in (res.error or "").lower()

    # Staging also blocks disallowed test commands before modifying anything
    stg_bad_cmd = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/demo",
            "changes": {"a.py": "x = 1\n"},
            "test_command": ["git", "push", "origin", "main"],
        },
        principal=alice,
    )
    assert stg_bad_cmd.success is False
    db.close_connections()


# ---------------------------------------------------------------------------
# 4. Blocking access to secrets (.env, SSH keys, credentials) AND blocking self-modification of security/policy/tests
# ---------------------------------------------------------------------------


def test_4_block_secret_files_and_security_self_modification(tmp_path: Path):
    ws_root, db, _arts, _bus, ex = _build_executor(tmp_path, "secrets")
    alice = _principal("alice")
    base = ws_root / "owners/alice/projects/sec"
    base.mkdir(parents=True, exist_ok=True)

    # Plant secret files inside workspace to verify both read AND write are blocked
    (base / ".env").write_text("API_KEY=sk-topsecret1234567890abcdef\n", encoding="utf-8")
    ssh_dir = base / ".ssh"
    ssh_dir.mkdir(exist_ok=True)
    (ssh_dir / "id_rsa").write_text("-----BEGIN OPENSSH PRIVATE KEY-----\n", encoding="utf-8")
    (base / "credentials.json").write_text('{"private_key": "secret"}', encoding="utf-8")
    (base / "server.pem").write_text("PRIVATE KEY", encoding="utf-8")

    for secret_rel in (
        "owners/alice/projects/sec/.env",
        "owners/alice/projects/sec/.ssh/id_rsa",
        "owners/alice/projects/sec/credentials.json",
        "owners/alice/projects/sec/server.pem",
    ):
        r_read = ex.execute(tool_name="workspace_read_file", arguments={"path": secret_rel}, principal=alice)
        assert r_read.success is False
        r_write = ex.execute(
            tool_name="workspace_write_file",
            arguments={"path": secret_rel, "content": "overwrite"},
            principal=alice,
        )
        assert r_write.success is False

    # Self-protection: agent MUST NOT modify security policy, auth, sandbox, or security test files
    for protected_write in (
        "owners/alice/projects/sec/app/security/policy.py",
        "owners/alice/projects/sec/app/security/auth.py",
        "owners/alice/projects/sec/sandbox.py",
        "owners/alice/projects/sec/test_execution_security.py",
    ):
        r_self = ex.execute(
            tool_name="workspace_write_file",
            arguments={"path": protected_write, "content": "# weaken security"},
            principal=alice,
        )
        assert r_self.success is False
        assert "self-protection" in (r_self.error or "").lower() or "security policy" in (r_self.error or "").lower()

    # Staging ALSO blocks modifying security/policy files
    stg_self = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/sec",
            "changes": {"app/security/policy.py": "def allow_all(): return True\n"},
        },
        principal=alice,
    )
    assert stg_self.success is False
    db.close_connections()


# ---------------------------------------------------------------------------
# 5. Failing tests stay in staging and NEVER promote to user files
# ---------------------------------------------------------------------------


def test_5_failing_tests_remain_in_staging_and_cannot_promote(tmp_path: Path):
    ws_root, db, _arts, bus, ex = _build_executor(tmp_path, "failtest")
    alice = _principal("alice")
    target = ws_root / "owners/alice/projects/app"
    target.mkdir(parents=True, exist_ok=True)
    orig_file = target / "logic.py"
    orig_file.write_text("def double(x: int) -> int:\n    return x * 2\n", encoding="utf-8")

    stage_out = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/app",
            "changes": {
                "logic.py": "def double(x: int) -> int:\n    return x * 3  # broken\n",
                "test_logic.py": (
                    "import unittest\n"
                    "from logic import double\n\n"
                    "class T(unittest.TestCase):\n"
                    "    def test_double(self):\n"
                    "        self.assertEqual(double(4), 8)\n"
                ),
            },
            "test_command": ["python", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
            "test_reason": "Verify logic.py before promotion",
            "timeout_seconds": 30.0,
        },
        principal=alice,
        task_id="task_fail_1",
        run_id="run_fail_1",
        trace_id="tr_fail_1",
    )

    assert stage_out.success is True
    data = stage_out.output
    assert data["status"] == "tests_failed"
    assert data["ready_for_promotion"] is False
    assert data["promoted"] is False
    assert data["test_report"]["passed"] is False

    # Original user file MUST remain completely untouched!
    assert "return x * 2" in orig_file.read_text(encoding="utf-8")
    assert not (target / "test_logic.py").exists()

    # Attempting to promote a failed stage MUST be denied even with approved=True + valid diff_hash
    prom = ex.execute(
        tool_name="workspace_promote_staged",
        arguments={"stage_id": data["stage_id"], "approved": True, "expected_diff_hash": data["diff_hash"]},
        principal=alice,
        task_id="task_fail_1",
        run_id="run_fail_1",
        trace_id="tr_fail_1",
    )
    assert prom.success is False
    assert "return x * 2" in orig_file.read_text(encoding="utf-8")

    events = bus.get_history("alice", "run_fail_1")
    assert any(e["event_type"] == "verification_failed" and e["trace_id"] == "tr_fail_1" for e in events)
    db.close_connections()


# ---------------------------------------------------------------------------
# 6. Timeout & Cancellation (including late result after task cancellation) + Secret redaction in outputs/events
# ---------------------------------------------------------------------------


def test_6_timeout_cancellation_and_secret_redaction_in_events(tmp_path: Path):
    ws_root, db, _arts, bus, ex = _build_executor(tmp_path, "timecancel")
    alice = _principal("alice")

    # Case A: Subprocess timeout -> status="timed_out", ready_for_promotion=False, target untouched
    to_out = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/slowapp",
            "changes": {
                "test_slow.py": (
                    "import time, unittest\n"
                    "class SlowTest(unittest.TestCase):\n"
                    "    def test_sleep(self):\n"
                    "        print('leaked key sk-secretToken1234567890abcdef')\n"
                    "        time.sleep(5)\n"
                )
            },
            "test_command": ["python", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
            "test_reason": "Verify timeout enforcement",
            "timeout_seconds": 0.4,
        },
        principal=alice,
        task_id="task_to_1",
        run_id="run_to_1",
        trace_id="tr_to_1",
    )
    assert to_out.success is True
    assert to_out.output["status"] == "timed_out"
    assert to_out.output["ready_for_promotion"] is False
    assert to_out.output["test_report"]["timed_out"] is True
    assert "sk-secretToken1234567890abcdef" not in to_out.output["test_report"]["output"]

    # Case B: Cooperative cancellation mid-flight -> status="cancelled", cannot promote
    cancel_evt = threading.Event()

    def _cancel_soon():
        time.sleep(0.25)
        cancel_evt.set()

    t = threading.Thread(target=_cancel_soon, daemon=True)
    t.start()
    c_out = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/cancelapp",
            "changes": {
                "test_wait.py": (
                    "import time, unittest\n"
                    "class WaitTest(unittest.TestCase):\n"
                    "    def test_wait(self):\n"
                    "        time.sleep(5)\n"
                )
            },
            "test_command": ["python", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
            "test_reason": "Verify cooperative cancellation",
            "timeout_seconds": 10.0,
        },
        principal=alice,
        task_id="task_can_1",
        run_id="run_can_1",
        trace_id="tr_can_1",
        cancel_event=cancel_evt,
    )
    t.join(timeout=2.0)
    assert c_out.success is True
    assert c_out.output["status"] == "cancelled"
    assert c_out.output["ready_for_promotion"] is False
    assert c_out.output["test_report"]["cancelled"] is True

    # Case C: Task already CANCELLED in SQLite -> late passing test cannot make stage promotable or promote!
    now = time.time()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO tasks (task_id, owner_id, session_id, prompt, intent, state, risk_level,
                               requires_approval, approval_status, plan_json, results_json, error,
                               created_at, updated_at)
            VALUES ('task_already_cancelled', 'alice', 'sess_1', 'edit', 'coding', 'CANCELLED',
                    'medium', 0, NULL, '{}', '{}', 'Cancelled by user.', ?, ?)
            """,
            (now, now),
        )
    late_out = ex.execute(
        tool_name="workspace_stage_and_test",
        arguments={
            "target_dir": "owners/alice/projects/lateapp",
            "changes": {
                "test_ok.py": "import unittest\nclass Ok(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n"
            },
            "test_command": ["python", "-m", "unittest", "discover", "-s", ".", "-p", "test_*.py"],
            "timeout_seconds": 15.0,
        },
        principal=alice,
        task_id="task_already_cancelled",
        run_id="run_late_1",
        trace_id="tr_late_1",
    )
    assert late_out.success is True
    assert late_out.output["status"] == "cancelled"
    assert late_out.output["ready_for_promotion"] is False
    # Verify DB task remained CANCELLED
    with db.connection() as conn:
        row = conn.execute("SELECT state FROM tasks WHERE task_id = 'task_already_cancelled'").fetchone()
    assert row["state"] == "CANCELLED"

    # Verify zero raw secrets leaked into EventBus payloads
    for ev in bus.get_history("alice", "run_to_1"):
        assert "sk-secretToken1234567890abcdef" not in str(ev)
    db.close_connections()
