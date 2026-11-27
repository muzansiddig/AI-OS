"""Shared security, contract, concurrency, and error-handling primitives for agent services.

Every AI-OS agent service enforces:
- Internal token verification (X-AI-OS-Internal-Token)
- Workspace jail containment (no arbitrary host directory creation/escape)
- Per-service concurrency lock & cooperative task cancellation
- Consistent /health, /capabilities, /chat, /cancel/{task_id} contract
- Zero stack-trace leakage & proper HTTP status codes
"""

from __future__ import annotations

import hmac
import ipaddress
import os
import re
import socket
import threading
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[2]
_custom_ws = os.getenv("AI_OS_WORKSPACE_DIR", "").strip()
if _custom_ws:
    ALLOWED_WORKSPACE_ROOT = Path(_custom_ws).resolve()
elif os.getenv("VERCEL"):
    ALLOWED_WORKSPACE_ROOT = Path("/tmp/ai_os_workspace").resolve()
else:
    ALLOWED_WORKSPACE_ROOT = (REPO_ROOT / "workspace").resolve()

PROTECTED_PARTS = {".git", ".env", ".ssh", ".aws", ".gnupg", ".kube"}
_URL_RE = re.compile(r"(?:[a-zA-Z][a-zA-Z0-9+.-]*://[^\s\"'<>)\]]+)")
_BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "metadata.goog",
    "host.docker.internal",
}


class AgentTaskRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=16_000)
    task_id: str | None = Field(default=None, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    context: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[Any] = Field(default_factory=list)
    workspace: str | None = Field(default=None, max_length=512)
    previous_results: dict[str, Any] = Field(default_factory=dict)
    approved: bool = False


class ServiceExecutionError(Exception):
    """Structured non-leaking service error mapped to an explicit HTTP status code."""

    def __init__(self, error_code: str, message: str, status_code: int = 500) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.status_code = status_code


class ServiceRuntimeGuard:
    """Manages internal auth, concurrency slot, workspace jailing, and cooperative cancellation."""

    def __init__(self, service_name: str, default_workspace: Path, max_concurrency: int = 1) -> None:
        self.service_name = service_name
        resolved_ws = default_workspace.resolve()
        if os.getenv("VERCEL") and not str(resolved_ws).startswith("/tmp"):
            resolved_ws = (ALLOWED_WORKSPACE_ROOT / service_name).resolve()
        self.default_workspace = resolved_ws
        self.default_workspace.mkdir(parents=True, exist_ok=True)
        self.max_concurrency = max(1, max_concurrency)
        self._lock = threading.Lock()
        self._active_tasks: dict[str, threading.Event] = {}

    def verify_internal_request(self, request: Request) -> str:
        """Verify X-AI-OS-Internal-Token and return correlation request_id."""
        req_id = request.headers.get("x-request-id") or f"req_{uuid.uuid4().hex[:12]}"
        expected = os.getenv("AI_OS_INTERNAL_TOKEN", "").strip()
        provided = (request.headers.get("x-ai-os-internal-token") or "").strip()

        if expected:
            if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or missing internal service authentication token.",
                )
        else:
            # Fail closed unless explicit standalone local testing opt-in is set
            if os.getenv("AI_OS_ALLOW_UNAUTHENTICATED_LOCAL", "").strip().lower() not in {"1", "true"}:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="AI_OS_INTERNAL_TOKEN is not configured; refusing unauthenticated execution.",
                )
        return req_id

    def resolve_jailed_workspace(
        self,
        requested: str | None,
        *,
        allow_repo_root: bool = False,
    ) -> Path:
        """Ensure workspace stays strictly inside workspace/ (or repo root if assisted)."""
        if not requested or not str(requested).strip():
            self.default_workspace.mkdir(parents=True, exist_ok=True)
            return self.default_workspace

        raw = str(requested).strip()
        if "\x00" in raw:
            raise ServiceExecutionError("workspace_violation", "Invalid workspace path.", 403)
        if raw.startswith(("\\\\", "//")) or (os.name != "nt" and re.match(r"^[A-Za-z]:[/\\]", raw)):
            raise ServiceExecutionError(
                "workspace_violation",
                "Requested workspace escapes permitted AI-OS workspace boundaries.",
                403,
            )

        candidate = Path(raw)
        if not candidate.is_absolute():
            resolved = (ALLOWED_WORKSPACE_ROOT / candidate).resolve()
        else:
            resolved = candidate.resolve()

        allowed_bases = [ALLOWED_WORKSPACE_ROOT, self.default_workspace]
        if allow_repo_root:
            allowed_bases.append(REPO_ROOT.resolve())

        if not any(resolved.is_relative_to(base) for base in allowed_bases):
            raise ServiceExecutionError(
                "workspace_violation",
                "Requested workspace escapes permitted AI-OS workspace boundaries.",
                403,
            )

        for part in resolved.parts:
            low = part.lower()
            if low in PROTECTED_PARTS or (low.startswith(".env.") and low != ".env.example"):
                raise ServiceExecutionError(
                    "workspace_violation",
                    "Workspace path references a protected directory or secret file.",
                    403,
                )

        resolved.mkdir(parents=True, exist_ok=True)
        return resolved

    def acquire_task(self, task_id: str | None = None) -> tuple[str, threading.Event]:
        tid = task_id or f"task_{uuid.uuid4().hex[:12]}"
        with self._lock:
            if len(self._active_tasks) >= self.max_concurrency:
                raise ServiceExecutionError(
                    "service_busy",
                    f"Service '{self.service_name}' is at concurrency capacity ({self.max_concurrency}).",
                    429,
                )
            cancel_event = threading.Event()
            self._active_tasks[tid] = cancel_event
            return tid, cancel_event

    def release_task(self, task_id: str) -> None:
        with self._lock:
            self._active_tasks.pop(task_id, None)

    def cancel_task(self, task_id: str) -> bool:
        with self._lock:
            evt = self._active_tasks.get(task_id)
            if evt is None:
                return False
            evt.set()
            return True

    def active_count(self) -> int:
        with self._lock:
            return len(self._active_tasks)


def validate_public_url(url: str) -> str:
    """Validate URLs inside browser/web services against SSRF, private IPs, and metadata endpoints."""
    parsed = urlparse((url or "").strip())
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ServiceExecutionError("ssrf_blocked", f"Blocked URL scheme '{scheme}'.", 403)
    if parsed.username or parsed.password:
        raise ServiceExecutionError("ssrf_blocked", "Credentials in URLs are not allowed.", 403)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or host in _BLOCKED_HOSTS or host.endswith((".localhost", ".local", ".internal")):
        raise ServiceExecutionError("ssrf_blocked", f"Blocked internal host '{host}'.", 403)

    def _bad_ip(ip_text: str) -> bool:
        ip = ipaddress.ip_address(ip_text)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )

    try:
        if _bad_ip(host):
            raise ServiceExecutionError("ssrf_blocked", f"Blocked non-public IP '{host}'.", 403)
        return url
    except ValueError:
        pass

    if re.fullmatch(r"(?:0x[0-9a-f]+|\d+)", host):
        raise ServiceExecutionError("ssrf_blocked", f"Blocked obfuscated numeric host '{host}'.", 403)

    try:
        for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP):
            addr = info[4][0]
            if _bad_ip(addr):
                raise ServiceExecutionError(
                    "ssrf_blocked",
                    f"Hostname '{host}' resolved to blocked non-public IP.",
                    403,
                )
    except OSError:
        pass
    return url


def validate_urls_in_prompt(prompt: str) -> list[str]:
    urls: list[str] = []
    for raw in _URL_RE.findall(prompt or ""):
        urls.append(validate_public_url(raw.rstrip(".,;:!?")))
    return urls


def safe_error_response(
    service: str,
    status_code: int,
    error_code: str,
    message: str,
    request_id: str = "-",
) -> JSONResponse:
    """Return a clean structured error without stack traces."""
    clean_msg = (message or "Execution failed.").splitlines()[0][:300]
    if "Traceback (most recent call last):" in message:
        clean_msg = "Internal service error."
    return JSONResponse(
        status_code=status_code,
        content={
            "success": False,
            "service": service,
            "status": "failed",
            "error": error_code,
            "message": clean_msg,
            "request_id": request_id,
        },
    )
