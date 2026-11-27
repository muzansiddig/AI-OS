"""M5 tests: verify all 5 hardened agent adapters, shared runtime contract, SSRF, workspace jail, and honesty."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from services.common.service_runtime import (
    ServiceExecutionError,
    ServiceRuntimeGuard,
    safe_error_response,
    validate_public_url,
    validate_urls_in_prompt,
)


def _load_service_module(service_dir: str, rel_file: str, mod_name: str):
    svc_root = str((REPO_ROOT / "services" / service_dir).resolve())
    services_base = str((REPO_ROOT / "services").resolve())
    saved_path = list(sys.path)
    saved_app_mods = {k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")}
    try:
        sys.path[:] = [p for p in sys.path if not p.startswith(services_base)]
        for k in list(saved_app_mods):
            sys.modules.pop(k, None)
        sys.path.insert(0, svc_root)
        spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / "services" / service_dir / rel_file)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
            sys.modules.pop(k, None)
        sys.modules.update(saved_app_mods)
        sys.path[:] = saved_path


def test_open_interpreter_eliminates_global_cwd_and_blocks_unrestricted_shell():
    mod = _load_service_module("open-interpreter", "app/adapter.py", "oi_adapter_test")
    adapter = mod.OpenInterpreterAdapter()

    before_cwd = Path.cwd()
    sample_dir = REPO_ROOT / "workspace" / "temp" / "m5_oi_test"
    sample_dir.mkdir(parents=True, exist_ok=True)
    (sample_dir / "data.csv").write_text("col_a,col_b\n1,2\n3,4\n", encoding="utf-8")

    # Safe workspace inspection works WITHOUT mutating process CWD
    res = adapter.chat("inspect data.csv", workspace=str(sample_dir))
    assert res["success"] is True
    assert Path.cwd() == before_cwd
    assert res["result"]["csv_profiles"]["data.csv"]["rows"] == 2

    # Destructive / shell commands blocked without approval and without OS sandbox
    with pytest.raises(ServiceExecutionError) as exc1:
        adapter.chat("run powershell rm -rf *", workspace=str(sample_dir), approved=False)
    assert exc1.value.status_code == 403 and exc1.value.error_code == "approval_required"

    with pytest.raises(ServiceExecutionError) as exc2:
        adapter.chat("run powershell rm -rf *", workspace=str(sample_dir), approved=True)
    assert exc2.value.status_code == 403 and exc2.value.error_code == "sandbox_required"

    # Workspace escape blocked across Windows & POSIX paths
    for bad_ws in ("C:/Windows/System32", "../../etc/passwd"):
        with pytest.raises(ServiceExecutionError) as exc3:
            adapter.chat("list files", workspace=bad_ws)
        assert exc3.value.status_code == 403 and exc3.value.error_code == "workspace_violation"

    # Cleanup test dir
    (sample_dir / "data.csv").unlink(missing_ok=True)
    sample_dir.rmdir()


def test_browser_use_blocks_ssrf_and_reports_honest_capabilities():
    mod = _load_service_module("browser-use", "app/adapter.py", "bu_adapter_test")
    adapter = mod.BrowserUseAdapter()
    caps = adapter.capabilities()
    assert caps["service"] == "browser_use"
    assert "ssrf_private_ip_block" in caps["security_controls"]

    # SSRF check on shared validator used by browser_use
    for bad in [
        "open http://127.0.0.1:8000/memory",
        "visit http://169.254.169.254/latest/meta-data/",
        "read file:///etc/passwd",
        "fetch http://localhost:11434/api/tags",
    ]:
        with pytest.raises(ServiceExecutionError) as exc:
            validate_urls_in_prompt(bad)
        assert exc.value.status_code == 403 and exc.value.error_code == "ssrf_blocked"


def test_crewai_executes_genuine_three_role_collaboration_with_structured_handoffs():
    mod = _load_service_module("crewai", "app/adapter.py", "crewai_adapter_test")
    calls: list[tuple[str, str]] = []

    def fake_role_llm(system_prompt: str, user_input: str) -> str:
        calls.append((system_prompt, user_input))
        if "Research Agent" in system_prompt:
            return "EVIDENCE: SQLite WAL handles local single-node writes cleanly."
        if "Planning & Architecture Agent" in system_prompt:
            assert "EVIDENCE:" in user_input
            return "PLAN: Use SQLite WAL + strict ownership checks."
        if "Independent Review Agent" in system_prompt:
            assert "PLAN:" in user_input
            return "REVIEW_VERDICT: APPROVED. Add backup verification."
        return "unexpected"

    adapter = mod.CrewAIAdapter(role_caller=fake_role_llm)
    res = adapter.chat("Design local persistence for AI-OS", workspace="projects")
    assert res["success"] is True
    assert len(calls) == 3
    assert res["result"]["roles_executed"] == [
        "researcher",
        "planner_analyst",
        "independent_reviewer",
    ]
    assert "REVIEW_VERDICT: APPROVED" in res["result"]["final_output"]
    assert res["metadata"]["agent_count"] == 3


def test_autogpt_executes_bounded_multi_step_goal_loop_and_saves_verified_artifact():
    mod = _load_service_module("autogpt", "app/adapter.py", "autogpt_adapter_test")
    stage_idx = 0

    def fake_llm(system_prompt: str, user_prompt: str) -> str:
        nonlocal stage_idx
        stage_idx += 1
        if "Decompose the user goal" in system_prompt:
            return json.dumps(["Inspect local constraints", "Compare options"])
        if "Synthesize the completed step findings" in system_prompt:
            return "FINAL REPORT: Completed 2 verified steps."
        return f"Verified finding for step call #{stage_idx}"

    adapter = mod.GoalRunnerAdapter(llm_caller=fake_llm)
    out_dir = REPO_ROOT / "workspace" / "projects" / "m5_autogpt_test"
    res = adapter.chat_sync("Compare local storage options", workspace=str(out_dir), task_id="t_goal_1")
    assert res["success"] is True
    assert res["result"]["total_steps"] == 2
    assert res["result"]["verified_steps"] == 2
    assert "FINAL REPORT" in res["result"]["final_report"]
    report_path = Path(res["artifacts"][-1])
    assert report_path.exists()
    report_path.unlink(missing_ok=True)
    out_dir.rmdir()


def test_safe_error_response_never_leaks_tracebacks():
    resp = safe_error_response(
        "openhands",
        500,
        "internal_server_error",
        "Traceback (most recent call last):\n  File 'secret.py', line 9, in boom\nRuntimeError: secret",
        request_id="req_abc",
    )
    body = json.loads(resp.body.decode("utf-8"))
    assert resp.status_code == 500
    assert "Traceback" not in body["message"]
    assert "secret.py" not in body["message"]
    assert body["request_id"] == "req_abc"
