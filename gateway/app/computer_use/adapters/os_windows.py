"""Least-privilege Windows Operating System Control Adapter.

Provides bounded file/directory operations, process inspection, system info, clipboard,
file search, and strictly allowlisted read-only PowerShell inspection.
Elevated privileges and destructive operations fail closed unless explicitly authorized.
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import psutil

from app.security.desktop_permissions import is_forbidden_app, redact_desktop_text
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation
from app.workspace import WORKSPACE

# Read-only PowerShell cmdlets allowed without elevated approval
_ALLOWLISTED_PS_PREFIXES: tuple[str, ...] = (
    "get-date",
    "get-location",
    "get-childitem",
    "get-process",
    "get-service",
    "get-item",
    "test-path",
    "select-string",
    "measure-object",
    "get-content",
    "get-computerinfo",
    "get-psdrive",
)

# Patterns that ALWAYS require explicit elevated/destructive approval (never auto-executed)
_DESTRUCTIVE_OR_ELEVATED_RE = re.compile(
    r"(?:\b(?:remove-item|del|erase|rmdir|rm|format-volume|clear-disk|stop-computer|restart-computer|"
    r"stop-process|kill|taskkill|set-executionpolicy|invoke-expression|iex|invoke-webrequest|iwr|curl|"
    r"wget|reg\s+add|reg\s+delete|netsh|bcdedit|diskpart|sc\.exe|schtasks|icacls|takeown|"
    r"runas|start-process[^\n]*-verb\s+runas|set-itemproperty|new-service|remove-service)\b|"
    r"[;&|`]|\$\(|>>)",
    re.IGNORECASE,
)

# Host paths that OS file operations must never modify or expose
_FORBIDDEN_PATH_FRAGMENTS = (
    "/windows/",
    "/program files/",
    "/program files (x86)/",
    "/programdata/",
    "/.ssh/",
    "/.aws/",
    "/.gnupg/",
    "/.env",
)


class OSAuthorizationError(PermissionError):
    """Raised when an OS operation requires explicit elevated or destructive authorization."""


class WindowsOSAdapter:
    """Secure, least-privilege Windows OS adapter bounded to authorized workspace roots."""

    def __init__(
        self,
        *,
        workspace_root: Path | None = None,
        extra_allowed_roots: list[Path] | None = None,
    ) -> None:
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)
        self._extra_roots: list[Path] = [Path(p).resolve() for p in (extra_allowed_roots or [])]

    def _resolve_authorized_path(self, raw_path: str) -> Path:
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            return self._jail.resolve_path(raw_path)
        resolved = candidate.resolve()
        posix_low = resolved.as_posix().lower()
        if any(bad in posix_low for bad in _FORBIDDEN_PATH_FRAGMENTS):
            raise OSAuthorizationError(f"Access denied to protected system/credential path: '{raw_path}'.")
        allowed = [self._workspace_root, *self._extra_roots]
        for root in allowed:
            try:
                resolved.relative_to(root)
                return resolved
            except ValueError:
                continue
        raise WorkspaceViolation(f"Path '{raw_path}' is outside authorized OS workspace roots.")

    def system_info(self) -> dict[str, Any]:
        vm = psutil.virtual_memory()
        disk = psutil.disk_usage(str(self._workspace_root))
        return {
            "os": platform.platform(),
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python_version": platform.python_version(),
            "cpu_cores_physical": psutil.cpu_count(logical=False) or 1,
            "cpu_cores_logical": psutil.cpu_count(logical=True) or 1,
            "ram_total_gb": round(vm.total / (1024**3), 2),
            "ram_available_gb": round(vm.available / (1024**3), 2),
            "disk_free_gb": round(disk.free / (1024**3), 2),
            "uptime_seconds": round(max(0.0, time.time() - psutil.boot_time()), 1),
        }

    def list_processes(self, *, name_filter: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        filt = (name_filter or "").strip().lower()
        out: list[dict[str, Any]] = []
        for proc in psutil.process_iter(["pid", "name", "status", "memory_info"]):
            try:
                info = proc.info
                pname = str(info.get("name") or "")
                if filt and filt not in pname.lower():
                    continue
                mem_mb = round((info["memory_info"].rss / (1024**2)), 1) if info.get("memory_info") else 0.0
                out.append(
                    {
                        "pid": int(info["pid"]),
                        "name": pname,
                        "status": str(info.get("status") or ""),
                        "memory_mb": mem_mb,
                    }
                )
            except Exception:
                continue
            if len(out) >= max(1, min(int(limit), 200)):
                break
        return out

    def list_directory(self, path: str = ".") -> list[dict[str, Any]]:
        target = self._resolve_authorized_path(path)
        if not target.is_dir():
            raise FileNotFoundError(f"Directory not found: {path}")
        entries: list[dict[str, Any]] = []
        for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
            if item.name.startswith(".env") or item.name == ".git":
                continue
            st = item.stat()
            entries.append(
                {
                    "name": item.name,
                    "path": str(item),
                    "type": "dir" if item.is_dir() else "file",
                    "size_bytes": st.st_size,
                }
            )
        return entries

    def search_files(self, pattern: str, *, root: str = ".", max_results: int = 50) -> list[str]:
        base = self._resolve_authorized_path(root)
        if not base.is_dir():
            raise FileNotFoundError(f"Directory not found: {root}")
        matches: list[str] = []
        for p in base.rglob(pattern):
            if ".git" in p.parts or ".venv" in p.parts or p.name.startswith(".env"):
                continue
            matches.append(str(p))
            if len(matches) >= max(1, min(int(max_results), 200)):
                break
        return matches

    def read_text_file(self, path: str, *, max_chars: int = 32_000) -> str:
        target = self._resolve_authorized_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        return target.read_text(encoding="utf-8", errors="replace")[: max(64, int(max_chars))]

    def write_text_file(self, path: str, content: str) -> dict[str, Any]:
        target = self._resolve_authorized_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return {"path": str(target), "bytes_written": target.stat().st_size}

    def copy_file(self, src: str, dst: str) -> dict[str, Any]:
        src_p = self._resolve_authorized_path(src)
        dst_p = self._resolve_authorized_path(dst)
        if not src_p.is_file():
            raise FileNotFoundError(f"Source file not found: {src}")
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_p, dst_p)
        return {"src": str(src_p), "dst": str(dst_p), "bytes": dst_p.stat().st_size}

    def delete_file(self, path: str, *, explicit_approval: bool = False) -> dict[str, Any]:
        """Irreversible file deletion strictly requires explicit_approval=True."""
        if not explicit_approval:
            raise OSAuthorizationError(
                f"Deleting '{path}' is an irreversible action and requires explicit human approval."
            )
        target = self._resolve_authorized_path(path)
        if not target.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        target.unlink()
        return {"deleted": str(target)}

    def run_powershell(
        self,
        command: str,
        *,
        cwd: str = ".",
        timeout_seconds: float = 15.0,
        explicit_approval: bool = False,
    ) -> dict[str, Any]:
        """Run allowlisted read-only PowerShell commands; fail closed on destructive/elevated commands."""
        cmd = (command or "").strip()
        if not cmd:
            raise ValueError("PowerShell command must be non-empty.")

        if _DESTRUCTIVE_OR_ELEVATED_RE.search(cmd):
            raise OSAuthorizationError(
                "Blocked potentially destructive, chained, or elevated PowerShell command. "
                "Only single-command read-only inspection is allowed without elevated OS authorization."
            )

        low = cmd.lower()
        is_read_only_allowlisted = any(low == p or low.startswith(p + " ") for p in _ALLOWLISTED_PS_PREFIXES)
        if not is_read_only_allowlisted and not explicit_approval:
            raise OSAuthorizationError(
                f"PowerShell command '{cmd[:60]}' is outside the read-only allowlist and requires explicit human approval."
            )

        work_dir = self._resolve_authorized_path(cwd)
        if not work_dir.is_dir():
            raise FileNotFoundError(f"Working directory not found: {cwd}")

        ps_exe = shutil.which("powershell.exe") or shutil.which("pwsh")
        if not ps_exe:
            raise RuntimeError("PowerShell executable not found on PATH.")

        t0 = time.perf_counter()
        proc = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", cmd],
            cwd=str(work_dir),
            capture_output=True,
            text=True,
            timeout=max(1.0, min(float(timeout_seconds), 60.0)),
            shell=False,
            env={k: v for k, v in os.environ.items() if not any(s in k.upper() for s in ("KEY", "TOKEN", "SECRET", "PASSWORD"))},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "returncode": proc.returncode,
            "stdout": redact_desktop_text(proc.stdout)[:16_000],
            "stderr": redact_desktop_text(proc.stderr)[:8_000],
            "duration_ms": dur_ms,
            "command": cmd[:200],
        }

    def launch_application(self, executable_or_name: str, *, args: list[str] | None = None) -> dict[str, Any]:
        if is_forbidden_app(executable_or_name, executable_path=executable_or_name):
            raise OSAuthorizationError(f"Application '{executable_or_name}' is forbidden by security policy.")
        exe = shutil.which(executable_or_name) or (executable_or_name if Path(executable_or_name).is_file() else None)
        if not exe:
            raise FileNotFoundError(f"Executable not found: '{executable_or_name}'.")
        proc = subprocess.Popen([exe, *(str(a) for a in (args or [])[:10])], shell=False)
        return {"pid": proc.pid, "executable": exe}
