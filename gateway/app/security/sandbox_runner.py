"""Unified SandboxRunner interface and fail-closed Docker container sandbox runner.

Security guarantees enforced by DockerSandboxRunner:
- Runs generated/user-supplied code and tests strictly inside an ephemeral Docker container.
- Never falls back silently to host execution when Docker or the sandbox image is unavailable.
- Enforces: --network none, non-root user (1000:1000), --read-only rootfs, bounded noexec/nosuid /tmp,
  --cap-drop ALL, --security-opt no-new-privileges:true, CPU/memory/swap/PID/time limits,
  zero host environment variables or secrets, no Docker socket, and only the run's workspace mounted.
- Removes the container unconditionally after success, failure, timeout, or cancellation.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from app.memory.sanitizer import sanitize_memory_text

if TYPE_CHECKING:
    from app.security.sandbox import ProcessTracker, SandboxStatus, SubprocessResult

MAX_OUTPUT_CHARS = 20_000
DEFAULT_SANDBOX_IMAGE = "ai-os-sandbox:latest"
DEFAULT_CPU_LIMIT = 1.0
DEFAULT_MEMORY_MB = 512
DEFAULT_PIDS_LIMIT = 64
DEFAULT_TIMEOUT_SECONDS = 120.0

_SECRET_ENV_KEY_RE = re.compile(
    r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH|COOKIE|PRIVATE|CERT)",
    re.IGNORECASE,
)


class SandboxUnavailableError(RuntimeError):
    """Raised when the required OS container sandbox (Docker) is unavailable (fail closed)."""


@dataclass(frozen=True)
class SandboxExecutionSpec:
    """Normalized execution specification for running a validated command inside the sandbox."""

    command: list[str]
    workspace_dir: Path
    timeout: float = DEFAULT_TIMEOUT_SECONDS
    max_memory_mb: int = DEFAULT_MEMORY_MB
    max_cpus: float = DEFAULT_CPU_LIMIT
    max_pids: int = DEFAULT_PIDS_LIMIT
    read_only_workspace: bool = False
    extra_env: dict[str, str] = field(default_factory=dict)
    cancel_event: threading.Event | None = None


class SandboxRunner(ABC):
    """Single sandbox execution interface used by all generated/user-code execution paths."""

    @abstractmethod
    def status(self) -> SandboxStatus:
        """Return an honest status declaration of container sandbox readiness."""

    @abstractmethod
    def run(self, spec: SandboxExecutionSpec) -> SubprocessResult:
        """Execute a validated command strictly inside the sandbox, failing closed if unavailable."""


def _filter_safe_extra_env(extra_env: dict[str, str] | None) -> dict[str, str]:
    """Allow only explicitly supplied non-secret environment variables into the container."""
    if not extra_env:
        return {}
    safe: dict[str, str] = {}
    for k, v in extra_env.items():
        key = str(k).strip()
        if not key or _SECRET_ENV_KEY_RE.search(key):
            continue
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            continue
        safe[key] = str(v)
    return safe


def _normalize_container_command(command: list[str], workspace_dir: Path) -> list[str]:
    """Translate host-validated allowlisted Python/Node commands to container-internal paths."""
    if not command:
        raise ValueError("Empty command.")
    exe_name = Path(command[0]).name.lower()
    if exe_name.endswith(".exe"):
        exe_name = exe_name[:-4]

    resolved_ws = workspace_dir.resolve()

    def _to_container_arg(arg: str) -> str:
        if arg.startswith("-"):
            return arg
        # Translate host absolute paths inside workspace_dir into /workspace/... POSIX paths
        p = Path(arg)
        if p.is_absolute():
            rel = p.resolve().relative_to(resolved_ws).as_posix()
            return f"/workspace/{rel}" if rel != "." else "/workspace"
        return arg.replace("\\", "/")

    if exe_name in {"python", "python3", "py"} or exe_name.startswith("python3"):
        container_exe = "python3"
    elif exe_name == "node":
        container_exe = "node"
    else:
        container_exe = exe_name

    return [container_exe, *(_to_container_arg(a) for a in command[1:])]


class DockerSandboxRunner(SandboxRunner):
    """Executes validated commands inside hardened, ephemeral, network-disabled Docker containers."""

    def __init__(
        self,
        *,
        image: str | None = None,
        docker_bin: str | None = None,
        tracker: ProcessTracker | None = None,
    ) -> None:
        self._explicit_image = image
        self._explicit_docker_bin = docker_bin
        self._tracker = tracker

    @property
    def image(self) -> str:
        if self._explicit_image:
            return self._explicit_image
        return os.getenv("AI_OS_SANDBOX_IMAGE", DEFAULT_SANDBOX_IMAGE).strip() or DEFAULT_SANDBOX_IMAGE

    def _resolve_docker_bin(self) -> str | None:
        if self._explicit_docker_bin is not None:
            return shutil.which(self._explicit_docker_bin) or (
                self._explicit_docker_bin if Path(self._explicit_docker_bin).is_file() else None
            )
        return shutil.which("docker")

    def _check_docker_ready(self) -> tuple[bool, str | None, str | None]:
        """Return (ready, server_version, error_reason) without falling back to host."""
        docker_bin = self._resolve_docker_bin()
        if not docker_bin:
            return False, None, "Docker CLI binary not found on PATH."
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            info = subprocess.run(
                [docker_bin, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                text=True,
                timeout=4.0,
                shell=False,
                creationflags=creationflags,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, None, f"Docker daemon probe failed: {exc}"
        if info.returncode != 0 or not info.stdout.strip():
            detail = (info.stderr or info.stdout or "daemon unreachable").strip().splitlines()[0][:200]
            return False, None, f"Docker daemon is not reachable: {detail}"

        server_ver = info.stdout.strip()
        try:
            img = subprocess.run(
                [docker_bin, "image", "inspect", self.image, "--format", "{{.Id}}"],
                capture_output=True,
                text=True,
                timeout=4.0,
                shell=False,
                creationflags=creationflags,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, server_ver, f"Docker image inspect failed for '{self.image}': {exc}"
        if img.returncode != 0 or not img.stdout.strip():
            return (
                False,
                server_ver,
                f"Sandbox Docker image '{self.image}' is not built locally. "
                f"Build it with: docker build -f Dockerfile.sandbox -t {self.image} .",
            )
        return True, server_ver, None

    def status(self) -> SandboxStatus:
        from app.security.sandbox import SandboxStatus

        ready, server_ver, err = self._check_docker_ready()
        if ready:
            return SandboxStatus(
                mode="docker",
                os_sandbox_enforced=True,
                unrestricted_execution_enabled=False,
                backend=f"docker:{server_ver} ({self.image})",
                notes=(
                    "Isolated Docker container sandbox verified (--network none, non-root, read-only rootfs, "
                    "CPU/memory/PID/time limits, workspace-only bind mount, fail-closed)."
                ),
            )
        return SandboxStatus(
            mode="docker",
            os_sandbox_enforced=False,
            unrestricted_execution_enabled=False,
            backend="docker_unavailable",
            notes=(
                f"Fail-closed: Docker sandbox is unavailable ({err}). "
                "Generated code/test execution is refused with no fallback to host."
            ),
        )

    def _force_remove_container(self, docker_bin: str, container_name: str) -> None:
        """Best-effort unconditional container removal after success, failure, timeout, or cancel."""
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            subprocess.run(
                [docker_bin, "rm", "-f", container_name],
                capture_output=True,
                text=True,
                timeout=10.0,
                shell=False,
                creationflags=creationflags,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass

    def run(self, spec: SandboxExecutionSpec) -> SubprocessResult:
        from app.security.sandbox import SubprocessResult, process_tracker

        tracker = self._tracker or process_tracker
        resolved_ws = Path(spec.workspace_dir).resolve()
        if not resolved_ws.is_dir():
            raise FileNotFoundError(f"Sandbox workspace directory does not exist: {resolved_ws}")

        ready, _ver, err = self._check_docker_ready()
        docker_bin = self._resolve_docker_bin()
        if not ready or not docker_bin:
            raise SandboxUnavailableError(
                f"Docker container sandbox unavailable (fail-closed; host execution refused): {err}"
            )

        container_cmd = _normalize_container_command(spec.command, resolved_ws)
        display = subprocess.list2cmdline(container_cmd)

        if spec.cancel_event is not None and spec.cancel_event.is_set():
            return SubprocessResult(
                command=display,
                returncode=130,
                stdout="",
                stderr="Cancelled before execution.",
                output="Cancelled before execution.",
                timed_out=False,
                cancelled=True,
                resource_limits_applied=True,
            )

        container_name = f"ai-os-sbx-{uuid.uuid4().hex[:12]}"
        mem_mb = max(32, int(spec.max_memory_mb))
        cpus = max(0.1, float(spec.max_cpus))
        pids = max(16, int(spec.max_pids))

        mount_spec = f"type=bind,src={resolved_ws},dst=/workspace"
        if spec.read_only_workspace:
            mount_spec += ",readonly"

        docker_cmd: list[str] = [
            docker_bin,
            "run",
            "--rm",
            "--name",
            container_name,
            "--network",
            "none",
            "--user",
            "1000:1000",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,size=64m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--cpus",
            f"{cpus:.2f}",
            "--memory",
            f"{mem_mb}m",
            "--memory-swap",
            f"{mem_mb}m",
            "--pids-limit",
            str(pids),
            "--workdir",
            "/workspace",
            "--mount",
            mount_spec,
            # Fixed minimal container env ONLY — zero host env vars or secrets forwarded
            "-e",
            "PYTHONDONTWRITEBYTECODE=1",
            "-e",
            "PYTHONPYCACHEPREFIX=/tmp/pycache",
            "-e",
            "PYTHONNOUSERSITE=1",
            "-e",
            "HOME=/tmp",
            "-e",
            "TMPDIR=/tmp",
            "-e",
            "PYTEST_ADDOPTS=-o cache_dir=/tmp/.pytest_cache",
        ]
        for k, v in _filter_safe_extra_env(spec.extra_env).items():
            docker_cmd.extend(["-e", f"{k}={v}"])

        docker_cmd.append(self.image)
        docker_cmd.extend(container_cmd)

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(
            docker_cmd,
            cwd=resolved_ws,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            shell=False,
            creationflags=creationflags,
        )
        tracker.register(proc)
        deadline = time.monotonic() + max(0.1, float(spec.timeout))
        timed_out = False
        cancelled = False
        try:
            while True:
                if spec.cancel_event is not None and spec.cancel_event.is_set():
                    cancelled = True
                    self._force_remove_container(docker_bin, container_name)
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                rem = deadline - time.monotonic()
                if rem <= 0:
                    timed_out = True
                    self._force_remove_container(docker_bin, container_name)
                    try:
                        proc.kill()
                    except OSError:
                        pass
                    break
                slice_wait = min(0.05, rem) if spec.cancel_event is not None else rem
                try:
                    out_raw, err_raw = proc.communicate(timeout=slice_wait)
                    break
                except subprocess.TimeoutExpired:
                    if spec.cancel_event is None:
                        timed_out = True
                        self._force_remove_container(docker_bin, container_name)
                        try:
                            proc.kill()
                        except OSError:
                            pass
                        break
                    continue
            else:
                out_raw, err_raw = "", ""

            if timed_out or cancelled:
                try:
                    out_raw, err_raw = proc.communicate(timeout=5.0)
                except subprocess.TimeoutExpired:
                    out_raw, err_raw = "", ""

            stdout, _ = sanitize_memory_text((out_raw or "")[-MAX_OUTPUT_CHARS:])
            stderr, _ = sanitize_memory_text((err_raw or "")[-MAX_OUTPUT_CHARS:])
            combined = (stdout + ("\n" if stdout and stderr else "") + stderr)[-MAX_OUTPUT_CHARS:]
            rc = 130 if cancelled else (124 if timed_out else int(proc.returncode or 0))
            return SubprocessResult(
                command=display,
                returncode=rc,
                stdout=stdout,
                stderr=stderr,
                output=combined,
                timed_out=timed_out,
                cancelled=cancelled,
                resource_limits_applied=True,
            )
        finally:
            tracker.unregister(proc.pid)
            self._force_remove_container(docker_bin, container_name)


_runner_lock = threading.Lock()
_default_sandbox_runner: SandboxRunner = DockerSandboxRunner()


def get_sandbox_runner() -> SandboxRunner:
    with _runner_lock:
        return _default_sandbox_runner


def set_sandbox_runner(runner: SandboxRunner) -> None:
    global _default_sandbox_runner
    with _runner_lock:
        _default_sandbox_runner = runner
