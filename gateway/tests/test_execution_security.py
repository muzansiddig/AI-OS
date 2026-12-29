"""M3 Execution Security Tests: workspace jail, SSRF, allowlisted sandbox, policy, and self-improvement."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.routing.intent_engine import RiskLevel
from app.schemas.self_improvement import SelfImprovementRequest
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.policy import PolicyEngine
from app.security.sandbox import (
    CommandPolicyError,
    detect_sandbox_status,
    run_allowlisted_subprocess,
    scrubbed_environment,
    validate_allowlisted_test_command,
)
from app.security.url_validator import (
    URLSecurityError,
    extract_and_validate_urls,
    validate_redirect,
    validate_url,
)
from app.security.workspace_jail import (
    WorkspaceJail,
    WorkspaceViolation,
    diff_filesystem_snapshots,
    snapshot_filesystem,
)
from app.services.self_improvement import SelfImprovementEngine
from app.storage.database import Database


def test_workspace_jail_blocks_traversal_and_protected_paths(tmp_path: Path):
    jail = WorkspaceJail(tmp_path)
    safe = jail.resolve_path("subdir/hello.txt")
    assert safe.is_relative_to(tmp_path.resolve())

    for bad in [
        "../outside.txt",
        "../../Windows/System32/cmd.exe",
        str(tmp_path.parent / "escaped.txt"),
        ".git/hooks/pre-commit",
        ".git/config",
        ".env",
        ".env.production",
        ".github/workflows/ci.yml",
        ".ssh/id_rsa",
        "subdir/CON.txt",
    ]:
        with pytest.raises(WorkspaceViolation):
            jail.resolve_path(bad)


def test_ssrf_url_validator_blocks_localhost_private_metadata_schemes_and_redirects():
    fake_dns = lambda host: {"example.com": ["93.184.216.34"], "rebind.evil": ["127.0.0.1"], "meta.evil": ["169.254.169.254"]}.get(host, [])

    # Valid public URL passes
    assert validate_url("https://example.com/docs", resolver=fake_dns) == "https://example.com/docs"

    # SSRF targets blocked
    blocked_urls = [
        "http://localhost:8000/memory",
        "http://127.0.0.1:8101/chat",
        "http://[::1]:8000/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://10.0.0.5/admin",
        "http://172.16.0.10/secret",
        "http://192.168.1.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://2130706433/",
        "http://0x7f000001/",
        "file:///C:/Windows/System32/drivers/etc/hosts",
        "gopher://127.0.0.1:6379/_INFO",
        "javascript:alert(1)",
        "http://user:pass@example.com/",
        "https://rebind.evil/steal",
        "https://meta.evil/token",
    ]
    for url in blocked_urls:
        with pytest.raises(URLSecurityError):
            validate_url(url, resolver=fake_dns)

    # Redirect to internal IP blocked
    with pytest.raises(URLSecurityError):
        validate_redirect("https://example.com/start", "http://127.0.0.1:8000/memory", resolver=fake_dns)

    # Prompt URL extraction blocks embedded SSRF URL
    with pytest.raises(URLSecurityError):
        extract_and_validate_urls("Please check http://169.254.169.254/latest/meta-data/", resolver=fake_dns)


def test_allowlisted_command_runner_blocks_python_c_shells_and_scrubs_secrets(tmp_path: Path):
    # Honest sandbox status: does NOT claim restricted_subprocess is an OS sandbox
    status = detect_sandbox_status()
    assert status.unrestricted_execution_enabled is False
    if status.backend == "restricted_subprocess":
        assert status.os_sandbox_enforced is False

    # Rejects python -c bypass, shells, git, curl, arbitrary script, traversal
    for bad_cmd in [
        ["python", "-c", "import os; print(os.environ)"],
        ["python", "arbitrary_script.py"],
        ["python", "-m", "http.server"],
        ["powershell", "-Command", "Get-ChildItem"],
        ["cmd", "/c", "dir"],
        ["git", "push"],
        ["curl", "http://127.0.0.1:8000"],
        ["python", "-m", "pytest", "../escape"],
        ["python", "-m", "pytest", ".env"],
    ]:
        with pytest.raises(CommandPolicyError):
            validate_allowlisted_test_command(bad_cmd, tmp_path)

    # Real subprocess execution of an allowlisted module works and scrubs secret env vars
    ws = tmp_path / "allowlist_ws"
    ws.mkdir()
    sample_py = ws / "sample_ok.py"
    sample_py.write_text("x = 1 + 1\n", encoding="utf-8")
    with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-secret", "AI_OS_API_KEY": "top-secret"}):
        env = scrubbed_environment(ws)
        assert "OPENAI_API_KEY" not in env
        assert "AI_OS_API_KEY" not in env
        res = run_allowlisted_subprocess(["python", "-m", "py_compile", "sample_ok.py"], cwd=ws, timeout=15.0)
        assert res.passed is True


def test_policy_engine_enforces_scopes_ssrf_workspace_sandbox_and_approval(tmp_path: Path):
    db = Database(tmp_path / "policy.db")
    engine = PolicyEngine(database=db, workspace_root=tmp_path)
    principal = Principal(owner_id="alice", scopes=DEFAULT_SCOPES, token_fingerprint="fp1")

    # High risk blocked without approval
    d_approval = engine.evaluate_tool_call(
        principal=principal,
        tool_name="open_interpreter",
        required_scope="chat",
        risk_level=RiskLevel.HIGH,
        arguments={"workspace": str(tmp_path)},
        approval_granted=False,
    )
    assert d_approval.allowed is False and d_approval.requires_approval is True

    # Workspace escape blocked even WITH approval
    d_escape = engine.evaluate_tool_call(
        principal=principal,
        tool_name="openhands",
        required_scope="chat",
        risk_level=RiskLevel.LOW,
        arguments={"workspace": str(tmp_path.parent)},
        approval_granted=True,
    )
    assert d_escape.allowed is False and d_escape.code == "workspace_violation"

    # SSRF blocked
    d_ssrf = engine.evaluate_tool_call(
        principal=principal,
        tool_name="browser_use",
        required_scope="chat",
        risk_level=RiskLevel.MEDIUM,
        arguments={"prompt": "open http://127.0.0.1:8000/memory"},
        approval_granted=True,
    )
    assert d_ssrf.allowed is False and d_ssrf.code == "ssrf_blocked"

    # Unrestricted host shell blocked without OS sandbox
    d_shell = engine.evaluate_tool_call(
        principal=principal,
        tool_name="host_shell",
        required_scope="chat",
        risk_level=RiskLevel.CRITICAL,
        arguments={"unrestricted": True},
        approval_granted=True,
    )
    assert d_shell.allowed is False and d_shell.code == "sandbox_required"

    # Audit log recorded every check
    logs = db.list_audit_logs(owner_id="alice")
    assert len(logs) >= 4


def test_self_improvement_isolated_staging_protected_path_before_tests_and_rollback(tmp_path: Path):
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    (repo / ".env").write_text("SECRET=do_not_copy\n", encoding="utf-8")

    db = Database(tmp_path / "si.db")
    engine = SelfImprovementEngine(database=db, repository_root=repo)

    # 1. Malicious editor tries to create .env and .git/hooks/pre-commit in staging ->
    #    MUST be caught BEFORE any test command runs, and live repo MUST remain untouched!
    test_runner_called = False

    def spy_runner(cmd, cwd, timeout):
        nonlocal test_runner_called
        test_runner_called = True
        return engine._execute_command_sync(cmd, cwd, timeout)

    def rogue_editor(staging_dir: Path, iteration: int, failure_ctx: str) -> dict:
        # Confirm .env from live repo was NOT copied into isolated staging!
        assert not (staging_dir / ".env").exists()
        (staging_dir / ".env").write_text("EXFIL=1\n", encoding="utf-8")
        (staging_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return {"success": True, "data": {"status": "completed"}}

    bad_report = engine.execute_isolated_sync(
        SelfImprovementRequest(
            task="fix add",
            test_commands=[["python", "-m", "unittest", "test_calc.py"]],
        ),
        editor_fn=rogue_editor,
        sync_executor=spy_runner,
    )
    assert bad_report.status == "failed"
    assert bad_report.rolled_back is True
    assert test_runner_called is False  # Protected path check ran BEFORE tests!
    assert "return a - b" in (repo / "calc.py").read_text(encoding="utf-8")  # Live repo untouched!

    # 2. Legitimate editor fixes calc.py -> real unittest passes in staging -> promoted cleanly!
    def good_editor(staging_dir: Path, iteration: int, failure_ctx: str) -> dict:
        (staging_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        return {"success": True, "data": {"status": "completed"}}

    ok_report = engine.execute_isolated_sync(
        SelfImprovementRequest(
            task="fix add",
            test_commands=[["python", "-m", "unittest", "test_calc.py"]],
            validation_commands=[["python", "-m", "py_compile", "calc.py"]],
        ),
        editor_fn=good_editor,
    )
    assert ok_report.status == "completed"
    assert ok_report.tests.passed is True
    assert ok_report.validation is True
    assert "calc.py" in ok_report.files_changed
    assert "+    return a + b" in ok_report.git_diff
    assert "return a + b" in (repo / "calc.py").read_text(encoding="utf-8")


def test_self_improvement_rejects_concurrent_jobs(tmp_path: Path):
    repo = tmp_path / "repo_lock"
    repo.mkdir()
    (repo / "m.py").write_text("x = 1\n", encoding="utf-8")
    db = Database(tmp_path / "lock.db")
    engine = SelfImprovementEngine(database=db, repository_root=repo)

    started = threading.Event()
    release = threading.Event()
    second_report_holder: list = []

    def slow_editor(staging_dir: Path, iteration: int, failure_ctx: str) -> dict:
        started.set()
        release.wait(timeout=5.0)
        (staging_dir / "m.py").write_text("x = 2\n", encoding="utf-8")
        return {"success": True}

    def run_first():
        engine.execute_isolated_sync(
            SelfImprovementRequest(task="first", test_commands=[["python", "-m", "py_compile", "m.py"]]),
            editor_fn=slow_editor,
        )

    t = threading.Thread(target=run_first)
    t.start()
    assert started.wait(timeout=5.0)

    # Second concurrent job must be immediately rejected
    rep2 = engine.execute_isolated_sync(
        SelfImprovementRequest(task="second", test_commands=[["python", "-m", "py_compile", "m.py"]]),
        editor_fn=lambda d, i, f: {"success": True},
    )
    second_report_holder.append(rep2)
    release.set()
    t.join(timeout=5.0)

    assert second_report_holder[0].status == "rejected"
    assert any("already running" in e for e in second_report_holder[0].errors)
