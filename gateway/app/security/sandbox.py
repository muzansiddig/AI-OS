"""Execution sandboxing status and strictly allowlisted subprocess runner.

IMPORTANT SECURITY HONESTY:
- An application-level command allowlist + scrubbed environment + workspace jail is a
  defense-in-depth control, NOT operating-system-level container sandboxing.
- Unrestricted host shell or arbitrary Python execution is DISABLED by default unless an
  enforceable OS sandbox (e.g., verified Docker isolation) is active.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from app.config import settings
from app.core.logger import logger
from app.memory.sanitizer import sanitize_memory_text
from app.security.sandbox_runner import (
    DockerSandboxRunner,
    SandboxExecutionSpec,
    SandboxRunner,
    SandboxUnavailableError,
    get_sandbox_runner,
    set_sandbox_runner,
)
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation, is_protected_relative_path

MAX_OUTPUT_CHARS = 20_000
DEFAULT_TIMEOUT_SECONDS = 120.0

# Strictly allowlisted Python modules permitted for automated test/validation execution
ALLOWED_PYTHON_MODULES = frozenset({"unittest", "pytest", "compileall", "py_compile"})

ALLOWED_ENV_KEYS = frozenset(
    {
        "COMSPEC",
        "HOME",
        "LANG",
        "LOCALAPPDATA",
        "NUMBER_OF_PROCESSORS",
        "OS",
        "PATH",
        "PATHEXT",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "SYSTEMDRIVE",
        "SYSTEMROOT",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "WINDIR",
    }
)


@dataclass(frozen=True)
class SandboxStatus:
    """Honest declaration of active execution isolation capabilities."""

    mode: str
    os_sandbox_enforced: bool
    unrestricted_execution_enabled: bool
    backend: str
    notes: str


@dataclass(frozen=True)
class SubprocessResult:
    command: str
    returncode: int
    stdout: str
    stderr: str
    output: str
    timed_out: bool = False
    cancelled: bool = False
    resource_limits_applied: bool = False

    @property
    def passed(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled


def _attach_windows_job_limits(pid: int, *, max_memory_mb: int = 512, max_processes: int = 16) -> int | None:
    """Apply Windows JobObject memory & process-tree caps (resource DoS cap ONLY — NOT filesystem/network sandbox).

    Gracefully returns None if OS/nested-job policy denies assignment.
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
        JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
        JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
        JobObjectExtendedLimitInformation = 9
        PROCESS_SET_QUOTA = 0x0100
        PROCESS_TERMINATE = 0x0001

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [(f, ctypes.c_uint64) for f in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("PerProcessUserTimeLimit", ctypes.c_int64),
                ("PerJobUserTimeLimit", ctypes.c_int64),
                ("LimitFlags", wintypes.DWORD),
                ("MinimumWorkingSetSize", ctypes.c_size_t),
                ("MaximumWorkingSetSize", ctypes.c_size_t),
                ("ActiveProcessLimit", wintypes.DWORD),
                ("Affinity", ctypes.c_size_t),
                ("PriorityClass", wintypes.DWORD),
                ("SchedulingClass", wintypes.DWORD),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", IO_COUNTERS),
                ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t),
                ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t),
            ]

        hjob = kernel32.CreateJobObjectW(None, None)
        if not hjob:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = (
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            | JOB_OBJECT_LIMIT_PROCESS_MEMORY
            | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
        )
        info.BasicLimitInformation.ActiveProcessLimit = max(2, max_processes)
        info.ProcessMemoryLimit = max(64, max_memory_mb) * 1024 * 1024
        ok_set = kernel32.SetInformationJobObject(
            hjob, JobObjectExtendedLimitInformation, ctypes.byref(info), ctypes.sizeof(info)
        )
        if not ok_set:
            kernel32.CloseHandle(hjob)
            return None
        hproc = kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, False, int(pid))
        if not hproc:
            kernel32.CloseHandle(hjob)
            return None
        try:
            ok_assign = kernel32.AssignProcessToJobObject(hjob, hproc)
        finally:
            kernel32.CloseHandle(hproc)
        if not ok_assign:
            kernel32.CloseHandle(hjob)
            return None
        return int(hjob)
    except Exception:
        return None


def _close_windows_job(hjob: int | None) -> None:
    if hjob and os.name == "nt":
        try:
            import ctypes
            ctypes.windll.kernel32.CloseHandle(hjob)  # type: ignore[attr-defined]
        except Exception as exc:
            logger.debug(f"Failed to close Windows Job Object handle: {exc}")


class CommandPolicyError(PermissionError):
    """Raised when a command violates the allowlisted execution policy."""


class ProcessTracker:
    """Tracks active child processes spawned by AI-OS so timeouts/cancellations leave zero orphan daemons."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[int, subprocess.Popen[str]] = {}

    def register(self, proc: subprocess.Popen[str]) -> None:
        with self._lock:
            self._active[int(proc.pid)] = proc

    def unregister(self, pid: int) -> None:
        with self._lock:
            self._active.pop(int(pid), None)

    def active_pids(self) -> list[int]:
        with self._lock:
            return sorted(self._active.keys())

    def terminate_all(self) -> int:
        with self._lock:
            procs = list(self._active.values())
        killed = 0
        for p in procs:
            try:
                if p.poll() is None:
                    p.kill()
                    killed += 1
            except Exception as exc:
                logger.debug(f"Failed to terminate tracked process {getattr(p, 'pid', '?')}: {exc}")
        return killed


process_tracker = ProcessTracker()


def detect_process_privilege_posture() -> dict[str, object]:
    """Honestly detect whether the Gateway process runs as a limited user vs elevated admin/root."""
    elevated = False
    if os.name == "nt":
        try:
            import ctypes

            elevated = bool(ctypes.windll.shell32.IsUserAnAdmin())  # type: ignore[attr-defined]
        except Exception:
            elevated = False
    else:
        try:
            elevated = os.geteuid() == 0  # type: ignore[attr-defined]
        except AttributeError:
            elevated = False
    return {
        "elevated_admin_or_root": elevated,
        "recommended_posture": "limited_user_process",
        "warning": (
            "Process is running with elevated admin/root privileges; run AI-OS under a limited user account."
            if elevated
            else None
        ),
    }


def detect_sandbox_status() -> SandboxStatus:
    """Report honestly whether OS-level container sandboxing is enforceable in this environment."""
    return get_sandbox_runner().status()


def scrubbed_environment(workspace: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return a minimal environment stripping credentials, API keys, and tokens."""
    env = {k: v for k, v in os.environ.items() if k.upper() in ALLOWED_ENV_KEYS}
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["AI_OS_SANDBOX_MODE"] = "restricted"
    env["AI_OS_WORKSPACE"] = str(workspace)
    if extra:
        for k, v in extra.items():
            env[k] = v
    return env


def validate_allowlisted_test_command(command: list[str], workspace_root: Path) -> list[str]:
    """Validate that a test/validation command conforms strictly to the safe allowlist.

    Permitted forms:
      - [python_exe, "-m", <unittest|pytest|compileall|py_compile>, <safe args...>]
      - ["pytest", <safe args...>]

    Explicitly rejects:
      - `python -c ...` or arbitrary `.py` script execution
      - Shell interpreters (cmd, powershell, bash, sh, pwsh)
      - Git, curl, wget, ssh, network or destructive OS tools
      - Path traversal (`..`) or protected paths (`.git`, `.env`, `.ssh`, `.aws`)
    """
    if not command or any(not isinstance(part, str) or not part.strip() for part in command):
        raise CommandPolicyError("Command must be a non-empty list of non-empty argument strings.")

    jail = WorkspaceJail(workspace_root)
    raw_exe = command[0].strip()
    exe_name = Path(raw_exe).name.lower()
    if exe_name.endswith(".exe"):
        exe_name = exe_name[:-4]

    args = command[1:]

    if exe_name in {"python", "python3", "py"}:
        if len(args) < 2 or args[0] != "-m":
            raise CommandPolicyError(
                f"Only 'python -m <allowed_module>' is permitted; rejected: {command[0]} {' '.join(args[:2])}"
            )
        module_name = args[1].strip()
        if module_name not in ALLOWED_PYTHON_MODULES:
            raise CommandPolicyError(
                f"Python module '{module_name}' is not in allowlist {sorted(ALLOWED_PYTHON_MODULES)}."
            )
        remaining_args = args[2:]
        resolved_exe = sys.executable if raw_exe.lower() in {"python", "python3"} else raw_exe
        normalized_cmd = [resolved_exe, "-m", module_name, *remaining_args]
    elif exe_name == "pytest":
        remaining_args = args
        normalized_cmd = [sys.executable, "-m", "pytest", *remaining_args]
    else:
        raise CommandPolicyError(
            f"Executable '{command[0]}' is not permitted by the strict test-runner allowlist."
        )

    # Validate every remaining argument against traversal, code-injection flags, and protected paths
    forbidden_flags = {"-c", "--eval", "-o", "--import-mode=importlib"}
    for arg in remaining_args:
        if "\x00" in arg:
            raise CommandPolicyError("Null byte in command argument.")
        low = arg.replace("\\", "/").lower()
        if low in forbidden_flags or low.startswith("-c"):
            raise CommandPolicyError(f"Forbidden argument flag: '{arg}'.")
        if ".." in low.split("/") or low.startswith("../") or "/../" in low:
            raise CommandPolicyError(f"Path traversal not permitted in argument: '{arg}'.")
        if is_protected_relative_path(low):
            raise CommandPolicyError(f"Argument references a protected path: '{arg}'.")
        # If argument looks like an absolute path, verify it is inside workspace_root
        if not arg.startswith("-") and (Path(arg).is_absolute() or ":" in arg):
            try:
                jail.resolve_path(arg)
            except WorkspaceViolation as exc:
                raise CommandPolicyError(str(exc)) from exc

    return normalized_cmd


def validate_allowlisted_js_check_command(target_file: Path, workspace_root: Path) -> list[str]:
    """Validate a read-only `node --check <file>` command strictly inside workspace_root."""
    jail = WorkspaceJail(workspace_root)
    try:
        resolved = jail.resolve_path(str(target_file))
    except WorkspaceViolation as exc:
        raise CommandPolicyError(str(exc)) from exc
    if not resolved.is_file():
        raise FileNotFoundError(f"JavaScript file not found: {target_file}")
    rel_posix = resolved.relative_to(Path(workspace_root).resolve()).as_posix()
    if is_protected_relative_path(rel_posix):
        raise CommandPolicyError(f"Protected path not permitted for JS syntax check: '{rel_posix}'.")
    return ["node", "--check", rel_posix]


def run_js_syntax_check(
    target_file: Path,
    workspace_root: Path,
    timeout: float = 15.0,
    cancel_event: threading.Event | None = None,
) -> SubprocessResult:
    """Validate JavaScript syntax inside the isolated Docker container sandbox (read-only mount)."""
    resolved_ws = Path(workspace_root).resolve()
    cmd = validate_allowlisted_js_check_command(target_file, resolved_ws)
    return get_sandbox_runner().run(
        SandboxExecutionSpec(
            command=cmd,
            workspace_dir=resolved_ws,
            timeout=timeout,
            max_memory_mb=256,
            read_only_workspace=True,
            cancel_event=cancel_event,
        )
    )


def run_allowlisted_subprocess(
    command: list[str],
    cwd: Path,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    extra_env: dict[str, str] | None = None,
    *,
    allow_internal_git: bool = False,
    max_memory_mb: int = 512,
    cancel_event: threading.Event | None = None,
) -> SubprocessResult:
    """Execute a validated command: generated/user code ALWAYS runs inside the fail-closed SandboxRunner (Docker).

    Only internal repository git inspection (`allow_internal_git=True` with `command[0] == 'git'`)
    runs directly on the host repository. All allowlisted test/compile commands execute strictly
    inside the isolated container via `get_sandbox_runner()`, refusing execution if Docker is unavailable.
    """
    resolved_cwd = Path(cwd).resolve()
    if not allow_internal_git:
        exec_cmd = validate_allowlisted_test_command(command, resolved_cwd)
        return get_sandbox_runner().run(
            SandboxExecutionSpec(
                command=exec_cmd,
                workspace_dir=resolved_cwd,
                timeout=timeout,
                max_memory_mb=max_memory_mb,
                extra_env=dict(extra_env or {}),
                cancel_event=cancel_event,
            )
        )

    if not command or command[0] != "git":
        raise CommandPolicyError("allow_internal_git only permits internal git inspection.")
    exec_cmd = list(command)

    display = subprocess.list2cmdline(exec_cmd)
    if cancel_event is not None and cancel_event.is_set():
        return SubprocessResult(
            command=display,
            returncode=130,
            stdout="",
            stderr="Cancelled before execution.",
            output="Cancelled before execution.",
            timed_out=False,
            cancelled=True,
            resource_limits_applied=False,
        )

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    hjob: int | None = None

    proc = subprocess.Popen(
        exec_cmd,
        cwd=resolved_cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        shell=False,
        env=scrubbed_environment(resolved_cwd, extra=extra_env),
        creationflags=creationflags,
    )
    process_tracker.register(proc)
    hjob = _attach_windows_job_limits(proc.pid, max_memory_mb=max_memory_mb)
    deadline = time.monotonic() + max(0.1, float(timeout))
    timed_out = False
    cancelled = False
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.kill()
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                proc.kill()
                break
            slice_wait = min(0.05, rem) if cancel_event is not None else rem
            try:
                out_raw, err_raw = proc.communicate(timeout=slice_wait)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is None:
                    timed_out = True
                    proc.kill()
                    break
                continue
        else:
            out_raw, err_raw = "", ""

        if timed_out or cancelled:
            out_raw, err_raw = proc.communicate()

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
            resource_limits_applied=(hjob is not None),
        )
    finally:
        process_tracker.unregister(proc.pid)
        _close_windows_job(hjob)
