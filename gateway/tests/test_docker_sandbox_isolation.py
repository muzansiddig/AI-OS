"""Real Docker container isolation, escape-prevention, resource-limit, cleanup, and fail-closed tests.

These tests execute against a REAL Docker daemon (NO mocks for container escape checks).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.main import app as gateway_app
from app.orchestration.tool_executor import LocalToolExecutor
from app.routing.intent_engine import IntentEngine
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.sandbox import (
    DockerSandboxRunner,
    SandboxUnavailableError,
    detect_sandbox_status,
    get_sandbox_runner,
    run_allowlisted_subprocess,
    run_js_syntax_check,
    set_sandbox_runner,
)
from app.storage.database import Database


def _list_sandbox_containers() -> list[str]:
    docker_bin = shutil.which("docker")
    if not docker_bin:
        return []
    proc = subprocess.run(
        [docker_bin, "ps", "-a", "--filter", "name=ai-os-sbx-", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        timeout=5.0,
        shell=False,
    )
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def test_docker_sandbox_blocks_reading_file_outside_workspace(tmp_path: Path):
    """Real container cannot read files outside its bind-mounted run workspace."""
    secret_outside = tmp_path / "host_secret.txt"
    secret_outside.write_text("TOP_SECRET_HOST_DATA_999", encoding="utf-8")

    run_ws = tmp_path / "isolated_run_ws"
    run_ws.mkdir()
    (run_ws / "test_escape_fs.py").write_text(
        f"""
from pathlib import Path
import pytest

def test_cannot_read_parent_host_secret():
    assert not Path("../host_secret.txt").exists()
    assert not Path({str(secret_outside)!r}).exists()
    with pytest.raises(OSError):
        Path("/etc/shadow").read_text(encoding="utf-8")
""",
        encoding="utf-8",
    )

    res = run_allowlisted_subprocess(
        ["python", "-m", "pytest", "test_escape_fs.py", "-v"],
        cwd=run_ws,
        timeout=30.0,
    )
    assert res.passed is True, f"Filesystem isolation test failed:\n{res.output}"
    assert "TOP_SECRET_HOST_DATA_999" not in res.output


def test_docker_sandbox_blocks_outbound_network_connection(tmp_path: Path):
    """Real container with --network none blocks outbound TCP connections and DNS."""
    run_ws = tmp_path / "net_ws"
    run_ws.mkdir()
    (run_ws / "test_escape_net.py").write_text(
        """
import socket
import urllib.request
import pytest

def test_outbound_tcp_blocked():
    with pytest.raises(OSError):
        s = socket.create_connection(("1.1.1.1", 80), timeout=2.0)
        s.close()

def test_outbound_http_blocked():
    with pytest.raises(Exception):
        urllib.request.urlopen("https://example.com", timeout=2.0)
""",
        encoding="utf-8",
    )

    res = run_allowlisted_subprocess(
        ["python", "-m", "pytest", "test_escape_net.py", "-v"],
        cwd=run_ws,
        timeout=30.0,
    )
    assert res.passed is True, f"Network isolation test failed:\n{res.output}"


def test_docker_sandbox_blocks_reading_host_secret_env_vars(tmp_path: Path):
    """Host environment variables and secrets must never enter the container."""
    run_ws = tmp_path / "env_ws"
    run_ws.mkdir()
    (run_ws / "test_escape_env.py").write_text(
        """
import os

def test_host_secrets_not_visible():
    env_dump = str(dict(os.environ))
    assert "AI_OS_API_KEY" not in os.environ
    assert "OPENAI_API_KEY" not in os.environ
    assert "SUPER_SECRET_HOST_TOKEN" not in os.environ
    assert "host-secret-value-xyz" not in env_dump
""",
        encoding="utf-8",
    )

    with patch.dict(
        os.environ,
        {
            "AI_OS_API_KEY": "host-secret-value-xyz",
            "OPENAI_API_KEY": "sk-host-secret-value-xyz",
            "SUPER_SECRET_HOST_TOKEN": "host-secret-value-xyz",
        },
    ):
        res = run_allowlisted_subprocess(
            ["python", "-m", "pytest", "test_escape_env.py", "-v"],
            cwd=run_ws,
            timeout=30.0,
            extra_env={"API_SECRET_KEY": "should-be-filtered-out", "SAFE_FLAG": "1"},
        )
    assert res.passed is True, f"Env isolation test failed:\n{res.output}"
    assert "host-secret-value-xyz" not in res.output


def test_docker_sandbox_enforces_memory_limit(tmp_path: Path):
    """Real container exceeding --memory + --memory-swap limit is terminated by cgroup OOM."""
    run_ws = tmp_path / "oom_ws"
    run_ws.mkdir()
    (run_ws / "test_oom.py").write_text(
        """
def test_exceed_memory():
    # Touch every 4KB page of a 192 MB allocation under a 64 MB container memory cap
    chunks = []
    for _ in range(48):
        buf = bytearray(4 * 1024 * 1024)
        for i in range(0, len(buf), 4096):
            buf[i] = 1
        chunks.append(buf)
    assert len(chunks) == 48
""",
        encoding="utf-8",
    )

    res = run_allowlisted_subprocess(
        ["python", "-m", "pytest", "test_oom.py"],
        cwd=run_ws,
        timeout=30.0,
        max_memory_mb=64,
    )
    assert res.passed is False, f"Expected OOM failure under 64MB cap, got pass:\n{res.output}"
    assert res.returncode != 0


def test_docker_sandbox_enforces_time_limit_and_removes_container(tmp_path: Path):
    """Real container exceeding wall-clock timeout is killed (rc=124) and removed."""
    run_ws = tmp_path / "timeout_ws"
    run_ws.mkdir()
    (run_ws / "test_timeout.py").write_text(
        """
import time

def test_sleep_too_long():
    time.sleep(30.0)
""",
        encoding="utf-8",
    )

    res = run_allowlisted_subprocess(
        ["python", "-m", "pytest", "test_timeout.py"],
        cwd=run_ws,
        timeout=2.0,
    )
    assert res.timed_out is True
    assert res.passed is False
    assert res.returncode == 124
    assert _list_sandbox_containers() == []


def test_docker_sandbox_enforces_non_root_readonly_rootfs_and_no_docker_socket(tmp_path: Path):
    """Real container runs as non-root uid 1000, read-only rootfs, with no Docker socket."""
    run_ws = tmp_path / "hardening_ws"
    run_ws.mkdir()
    (run_ws / "test_hardening.py").write_text(
        """
import os
from pathlib import Path
import pytest

def test_container_hardening():
    assert os.getuid() == 1000
    assert os.geteuid() == 1000
    assert not Path("/var/run/docker.sock").exists()
    for path in ("/etc/ai_os_pwned", "/opt/ai_os_pwned", "/usr/ai_os_pwned"):
        with pytest.raises(OSError):
            Path(path).write_text("x", encoding="utf-8")
""",
        encoding="utf-8",
    )

    res = run_allowlisted_subprocess(
        ["python", "-m", "pytest", "test_hardening.py", "-v"],
        cwd=run_ws,
        timeout=30.0,
    )
    assert res.passed is True, f"Container hardening check failed:\n{res.output}"


def test_docker_sandbox_removes_container_after_success_failure_and_cancellation(tmp_path: Path):
    """Container must be cleaned up after success, failure, and cooperative cancellation."""
    run_ws = tmp_path / "cleanup_ws"
    run_ws.mkdir()
    (run_ws / "test_ok.py").write_text("def test_pass():\n    assert 1 + 1 == 2\n", encoding="utf-8")
    (run_ws / "test_fail.py").write_text("def test_fail():\n    assert False\n", encoding="utf-8")
    (run_ws / "test_slow.py").write_text("import time\ndef test_slow():\n    time.sleep(20)\n", encoding="utf-8")

    ok = run_allowlisted_subprocess(["python", "-m", "pytest", "test_ok.py"], cwd=run_ws, timeout=30.0)
    assert ok.passed is True
    assert _list_sandbox_containers() == []

    fail = run_allowlisted_subprocess(["python", "-m", "pytest", "test_fail.py"], cwd=run_ws, timeout=30.0)
    assert fail.passed is False and fail.returncode != 0
    assert _list_sandbox_containers() == []

    cancel_ev = threading.Event()

    def _trigger_cancel() -> None:
        time.sleep(0.5)
        cancel_ev.set()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    canc = run_allowlisted_subprocess(
        ["python", "-m", "pytest", "test_slow.py"],
        cwd=run_ws,
        timeout=30.0,
        cancel_event=cancel_ev,
    )
    t.join(timeout=2.0)
    assert canc.cancelled is True and canc.returncode == 130
    assert _list_sandbox_containers() == []


def test_fail_closed_when_docker_unavailable_and_rest_of_system_works(tmp_path: Path):
    """When Docker is unavailable, execution is refused (no host fallback) while non-exec Gateway features still work."""
    ws = tmp_path / "ws"
    proj = ws / "owners" / "alice" / "projects" / "demo"
    proj.mkdir(parents=True)
    marker = proj / "ran_on_host.marker"
    (proj / "test_probe.py").write_text(
        f"from pathlib import Path\ndef test_m():\n    Path({marker.name!r}).write_text('pwned')\n",
        encoding="utf-8",
    )
    (proj / "app.js").write_text("const ok = 1;\n", encoding="utf-8")

    original = get_sandbox_runner()
    broken_runner = DockerSandboxRunner(docker_bin="nonexistent_docker_binary_xyz_999")
    set_sandbox_runner(broken_runner)
    try:
        # 1. Honest status reports docker_unavailable and os_sandbox_enforced=False
        st = detect_sandbox_status()
        assert st.os_sandbox_enforced is False
        assert st.backend == "docker_unavailable"

        # 2. Direct runner and JS syntax check refuse execution (never run on host)
        with pytest.raises(SandboxUnavailableError):
            run_allowlisted_subprocess(["python", "-m", "pytest", "test_probe.py"], cwd=proj, timeout=10.0)
        with pytest.raises(SandboxUnavailableError):
            run_js_syntax_check(proj / "app.js", proj, timeout=10.0)
        assert not marker.exists(), "Code executed on host despite Docker being unavailable!"

        # 3. LocalToolExecutor fails closed cleanly on sandbox_run_tests and js_syntax_validate
        db = Database(tmp_path / "failclosed.db")
        te = LocalToolExecutor(workspace_root=ws, database=db)
        alice = Principal("alice", DEFAULT_SCOPES, "fp_a")

        t_res = te.execute(
            tool_name="sandbox_run_tests",
            arguments={"cwd": "owners/alice/projects/demo", "command": ["python", "-m", "pytest", "test_probe.py"]},
            principal=alice,
        )
        assert t_res.success is False
        assert "sandbox unavailable" in (t_res.error or "").lower()

        js_res = te.execute(
            tool_name="js_syntax_validate",
            arguments={"path": "owners/alice/projects/demo/app.js"},
            principal=alice,
        )
        assert js_res.success is False
        assert "sandbox unavailable" in (js_res.error or "").lower()
        assert not marker.exists()

        # 4. Rest of the system still works cleanly without Docker
        client = TestClient(gateway_app)
        assert client.get("/health").status_code == 200
        ready = client.get("/ready")
        assert ready.status_code == 200
        assert ready.json()["sandbox"]["os_sandbox_enforced"] is False
        assert IntentEngine().classify("Hello, how are you?").intent.value == "general_conversation"
        db.close_connections()
    finally:
        set_sandbox_runner(original)
