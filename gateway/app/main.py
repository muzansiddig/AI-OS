"""AI-OS V2 Gateway FastAPI Application (Phases 1–8 Complete).

Capabilities:
- Local Bearer/API-key auth, multi-principal scopes, rate limiting, request size cap (413)
- Correlation IDs (X-Request-ID + X-Trace-ID), structured JSON logs, Prometheus/JSON /metrics
- Durable SQLite WAL storage: sessions, messages, tasks, async jobs, DLQ, agent executions,
  artifacts, audit trail, and owner-scoped semantic/BM25 project/preference/task memory
- Background worker pool with exponential backoff retries & dead-letter queue
- Per-service circuit breakers & safe capability-based fallback
- Jailed read-only workspace browser (/workspace/files) and zero-secret /config/safe
- Serves the full local Web Console at / and /ui
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.agency.manager import agency_manager
from app.artifacts.manager import artifacts
from app.config import settings
from app.desktop.backend import DesktopBackendUnavailableError, DesktopInputCancelledError
from app.desktop.controller import (
    DesktopActionRequest,
    DesktopSessionApproveRequest,
    DesktopSessionCreateRequest,
    DesktopStopRequest,
    SensitiveActionApprovalRequest,
    SensitiveActionDecisionRequest,
    desktop_controller,
)
from app.core.logger import logger, request_id_var, trace_id_var
from app.intelligence.capability_registry import capability_registry
from app.memory.semantic_memory import semantic_memory
from app.memory.session import OwnershipError, memory_manager
from app.observability.circuit_breaker import circuit_breakers
from app.observability.event_bus import execution_event_bus
from app.observability.metrics import (
    format_traceparent,
    metrics,
    new_span_id,
    new_trace_id,
    parse_traceparent,
)
from app.orchestration.job_queue import job_queue
from app.orchestration.model_scheduler import model_scheduler
from app.orchestration.orchestrator import orchestrator
from app.orchestration.tool_executor import LocalToolExecutor
from app.orchestration.tool_registry import tool_registry
from app.orchestration.workflow_manager import (
    WorkflowApprovalDecision,
    WorkflowPlanRequest,
    workflow_manager,
)
from app.schemas.errors import ErrorResponse, sanitize_error_message
from app.schemas.request import (
    AgencyRunRequest,
    ApprovalDecisionRequest,
    ChatRequest,
    JobCreateRequest,
    LocalToolExecuteRequest,
    MemoryWriteRequest,
    ScopedMemoryWriteRequest,
)
from app.schemas.response import ChatResponse
from app.schemas.self_improvement import SelfImprovementReport, SelfImprovementRequest
from app.security.auth import DEFAULT_SCOPES, Principal, auth_manager, require_principal
from app.security.sandbox import (
    detect_process_privilege_posture,
    detect_sandbox_status,
    process_tracker,
)
from app.security.url_validator import URLSecurityError
from app.security.workspace_jail import WorkspaceJail, WorkspaceViolation, normalize_owner_id
from app.services.client import client
from app.services.dispatcher import dispatcher
from app.services.registry import service_registry
from app.services.self_improvement import self_improvement_engine
from app.skills.registry import SkillValidationError, skill_registry
from app.skills.evolution import skill_evolution
from app.storage.database import db
from app.workspace import WORKSPACE

STATIC_DIR = Path(__file__).resolve().parent / "static"
_workspace_jail = WorkspaceJail(WORKSPACE)
_ephemeral_key_path: Path | None = None


def _get_kill_switch_state() -> dict[str, object]:
    return db.get_system_state(
        "kill_switch",
        default={"active": False, "reason": "", "updated_by": None},
    )


def _check_kill_switch() -> None:
    ks = _get_kill_switch_state()
    if ks.get("active"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"AI-OS execution paused by emergency kill switch: {ks.get('reason') or 'operator halt'}.",
        )


def _background_job_executor(job: dict) -> dict:
    """Executes queued long-running jobs enforcing enqueue_scopes ∩ live_principal_scopes (Correction 4)."""
    if _get_kill_switch_state().get("active"):
        return {
            "state": "FAILED",
            "success": False,
            "retryable": True,
            "error": "kill_switch_active",
            "response": "Execution paused by emergency kill switch.",
        }
    persisted_scopes = frozenset(job.get("scopes") or ())
    live_scopes = auth_manager.get_current_scopes_for_owner(job["owner_id"])
    if live_scopes is None:
        db.record_audit(
            "job_principal_revoked",
            "revoked",
            owner_id=job["owner_id"],
            request_id=job.get("trace_id"),
            resource=job.get("job_id"),
        )
        return {
            "state": "FAILED",
            "success": False,
            "retryable": False,
            "error": "principal_revoked: Submitting principal is no longer active.",
            "response": "Access denied: submitting principal has been revoked.",
        }
    effective_scopes = (
        persisted_scopes if "*" in live_scopes else (persisted_scopes & live_scopes)
    )
    principal = Principal(
        owner_id=job["owner_id"],
        scopes=effective_scopes,
        token_fingerprint="job_worker",
    )
    ctx_data = dict(job.get("context") or {})
    use_pmem = bool(ctx_data.pop("use_persistent_memory", False))
    return asyncio.run(
        orchestrator.execute_async(
            principal=principal,
            prompt=job["prompt"],
            session_id=job.get("session_id"),
            request_context=ctx_data,
            request_id=f"jobreq_{uuid.uuid4().hex[:10]}",
            trace_id=job.get("trace_id"),
            use_persistent_memory=use_pmem,
            job_id=job.get("job_id"),
        )
    )


def _restrict_file_acl(path: Path) -> None:
    """Restrict file permissions to current user on both POSIX (0600) and Windows (NTFS icacls)."""
    if os.name == "nt":
        username = os.environ.get("USERNAME")
        if username:
            try:
                subprocess.run(
                    ["icacls", str(path), "/inheritance:r", "/grant:r", f"{username}:(R,W)"],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    shell=False,
                )
            except OSError:
                pass
    else:
        try:
            path.chmod(0o600)
        except OSError:
            pass


def _persist_ephemeral_key_safely(ephemeral_key: str, fingerprint: str) -> Path:
    """Store auto-generated local key outside workspace/ with OS ACL restriction and zero stdout secret exposure."""
    settings.runtime_data_dir.mkdir(parents=True, exist_ok=True)
    key_file = settings.runtime_data_dir / ".ephemeral_key"
    key_file.write_text(ephemeral_key + "\n", encoding="utf-8")
    _restrict_file_acl(key_file)
    print(
        f"[AI-OS] No AI_OS_API_KEY configured; generated ephemeral local Bearer token "
        f"(fingerprint={fingerprint}). Secret saved outside workspace at: {key_file}",
        flush=True,
    )
    return key_file


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _ephemeral_key_path
    logger.info(
        "AI-OS V2 Gateway starting",
        extra={
            "fields": {
                "host": settings.gateway_host,
                "port": settings.gateway_port,
                "model": settings.default_model,
                "sandbox_mode": settings.sandbox_mode,
                "ephemeral_key_generated": auth_manager.ephemeral_local_key is not None,
            }
        },
    )
    if auth_manager.ephemeral_local_key:
        fp = auth_manager.authenticate_token(auth_manager.ephemeral_local_key).token_fingerprint
        _ephemeral_key_path = _persist_ephemeral_key_safely(auth_manager.ephemeral_local_key, fp)
    db.purge_expired()
    # Explicit deterministic crash recovery at Gateway startup
    recovered_jobs = job_queue.recover_interrupted_jobs()
    recovered_runs = agency_manager.recover_interrupted_runs()
    if recovered_jobs["requeued"] or recovered_jobs["dead_lettered"] or recovered_jobs.get("needs_review") or recovered_runs:
        logger.info(
            "startup_crash_recovery",
            extra={"fields": {"jobs": recovered_jobs, "agency_runs": recovered_runs}},
        )
    job_queue.start_worker(_background_job_executor)
    try:
        yield
    finally:
        job_queue.stop_worker()
        await client.aclose()
        if _ephemeral_key_path and _ephemeral_key_path.is_file():
            try:
                _ephemeral_key_path.unlink()
            except OSError:
                pass
        db.close_connections()
        logger.info("AI-OS V2 Gateway shut down cleanly")


class _BodyTooLargeError(Exception):
    """Internal signal raised by StreamingBodyLimitMiddleware when streamed bytes exceed limit."""


class StreamingBodyLimitMiddleware:
    """True streaming ASGI body-size cap — aborts chunked payloads incrementally without unbounded RAM buffering."""

    def __init__(self, app, max_bytes: int | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("method", "").upper() not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return

        limit = self.max_bytes if self.max_bytes is not None else settings.max_request_body_bytes
        received = 0
        response_started = False

        async def bounded_receive():
            nonlocal received
            message = await receive()
            if message.get("type") == "http.request":
                chunk = message.get("body", b"") or b""
                received += len(chunk)
                if received > limit:
                    raise _BodyTooLargeError()
            return message

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, tracked_send)
        except _BodyTooLargeError:
            if not response_started:
                req_id = request_id_var.get()
                err = ErrorResponse(
                    error="payload_too_large",
                    message=f"Request body exceeds limit of {limit} bytes.",
                    status_code=413,
                    request_id=req_id,
                )
                resp = JSONResponse(status_code=413, content=err.model_dump(), headers={"X-Request-ID": req_id})
                await resp(scope, receive, send)


app = FastAPI(
    title="AI-OS V2 Gateway",
    version="2.0.0",
    lifespan=lifespan,
)
app.add_middleware(StreamingBodyLimitMiddleware)

if STATIC_DIR.is_dir():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# --- Middleware: Correlation ID, Trace ID, Request Size Cap, Structured Access Log & Metrics ---


@app.middleware("http")
async def request_context_middleware(request: Request, call_next):
    req_id = (request.headers.get("x-request-id") or "").strip() or f"req_{uuid.uuid4().hex[:12]}"
    parsed_tp = parse_traceparent(request.headers.get("traceparent"))
    if parsed_tp is not None:
        trace_id, parent_span_id = parsed_tp
    else:
        trace_id = (request.headers.get("x-trace-id") or "").strip() or new_trace_id()
        parent_span_id = None
    http_span_id = new_span_id()
    resp_traceparent = format_traceparent(trace_id, http_span_id)

    request.state.request_id = req_id
    request.state.trace_id = trace_id
    request.state.parent_span_id = parent_span_id
    request.state.span_id = http_span_id

    req_token = request_id_var.set(req_id)
    tr_token = trace_id_var.set(trace_id)
    start = time.monotonic()

    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit() and int(content_length) > settings.max_request_body_bytes:
        trace_id_var.reset(tr_token)
        request_id_var.reset(req_token)
        err = ErrorResponse(
            error="payload_too_large",
            message=f"Request body exceeds limit of {settings.max_request_body_bytes} bytes.",
            status_code=413,
            request_id=req_id,
        )
        metrics.record_http(request.method, request.url.path, 413, 0.0)
        return JSONResponse(
            status_code=413,
            content=err.model_dump(),
            headers={
                "X-Request-ID": req_id,
                "X-Trace-ID": trace_id,
                "traceparent": resp_traceparent,
            },
        )

    try:
        response = await call_next(request)
        duration_ms = round((time.monotonic() - start) * 1000.0, 2)
        response.headers["X-Request-ID"] = req_id
        response.headers["X-Trace-ID"] = trace_id
        response.headers["traceparent"] = resp_traceparent
        metrics.record_http(request.method, request.url.path, response.status_code, duration_ms)
        logger.info(
            "http_request",
            extra={
                "fields": {
                    "method": request.method,
                    "path": request.url.path,
                    "status": response.status_code,
                    "duration_ms": duration_ms,
                }
            },
        )
        return response
    finally:
        trace_id_var.reset(tr_token)
        request_id_var.reset(req_token)


# --- Exception Handlers (Zero Traceback Leakage) ---


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    req_id = request_id_var.get()
    err = ErrorResponse(
        error=f"http_{exc.status_code}",
        message=sanitize_error_message(str(exc.detail)),
        status_code=exc.status_code,
        request_id=req_id,
    )
    return JSONResponse(
        status_code=exc.status_code,
        content=err.model_dump(),
        headers={**(exc.headers or {}), "X-Request-ID": req_id},
    )


@app.exception_handler(OwnershipError)
async def ownership_exception_handler(request: Request, exc: OwnershipError):
    req_id = request_id_var.get()
    err = ErrorResponse(
        error="forbidden_ownership",
        message=sanitize_error_message(str(exc)),
        status_code=403,
        request_id=req_id,
    )
    return JSONResponse(status_code=403, content=err.model_dump(), headers={"X-Request-ID": req_id})


@app.exception_handler(WorkspaceViolation)
async def workspace_exception_handler(request: Request, exc: WorkspaceViolation):
    req_id = request_id_var.get()
    err = ErrorResponse(
        error="workspace_violation",
        message=sanitize_error_message(str(exc)),
        status_code=403,
        request_id=req_id,
    )
    return JSONResponse(status_code=403, content=err.model_dump(), headers={"X-Request-ID": req_id})


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    req_id = request_id_var.get()
    err = ErrorResponse(
        error="validation_error",
        message="Invalid request payload.",
        status_code=422,
        request_id=req_id,
        details={"error_count": len(exc.errors())},
    )
    return JSONResponse(status_code=422, content=err.model_dump(), headers={"X-Request-ID": req_id})


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    req_id = request_id_var.get()
    logger.error("unhandled_exception", extra={"fields": {"type": type(exc).__name__}})
    err = ErrorResponse(
        error="internal_server_error",
        message="An internal error occurred. Use X-Request-ID to inspect server logs.",
        status_code=500,
        request_id=req_id,
    )
    return JSONResponse(status_code=500, content=err.model_dump(), headers={"X-Request-ID": req_id})


# --- Public Liveness, Readiness & Web Console ---


@app.get("/")
@app.get("/ui")
async def serve_ui():
    index = STATIC_DIR / "index.html"
    if index.is_file():
        return FileResponse(str(index))
    return {"service": "gateway", "version": "2.0.0", "status": "ok"}


@app.get("/health")
async def health():
    return {"status": "ok", "service": "gateway", "version": "2.0.0"}


@app.get("/ready")
async def readiness():
    def _probe_local():
        healthy = db.is_healthy()
        ver = db.schema_version() if healthy else 0
        j_stats = job_queue.stats() if healthy else {}
        sb = detect_sandbox_status()
        return healthy, ver, j_stats, sb

    (db_ok, schema_ver, j_stats, sandbox), ollama_info = await asyncio.gather(
        asyncio.to_thread(_probe_local),
        client.check_ollama_health(),
    )
    payload = {
        "ready": db_ok,
        "service": "gateway",
        "deployment_mode": "vercel_serverless" if os.getenv("VERCEL") else "local",
        "auth_configured": bool(settings.api_key or settings.api_keys_raw),
        "database": {"healthy": db_ok, "schema_version": schema_ver},
        "ollama": ollama_info,
        "jobs": j_stats,
        "sandbox": {
            "mode": sandbox.mode,
            "os_sandbox_enforced": sandbox.os_sandbox_enforced,
            "unrestricted_execution_enabled": sandbox.unrestricted_execution_enabled,
            "backend": sandbox.backend,
            "privilege_posture": detect_process_privilege_posture(),
            "active_child_pids": process_tracker.active_pids(),
        },
    }
    return JSONResponse(status_code=200 if db_ok else 503, content=payload)


# --- Protected Discovery, Observability, Config & Workspace Browser ---


@app.get("/services")
def list_services(_principal: Principal = Depends(require_principal("services"))):
    services_info = {}
    for name, cfg in service_registry.services.items():
        services_info[name] = {
            "name": cfg.name,
            "port": cfg.port,
            "url": cfg.url,
            "workspace": cfg.workspace,
            "capabilities": cfg.capabilities,
            "description": cfg.description,
            "risk_level": cfg.risk_level,
            "supports_cancellation": cfg.supports_cancellation,
            "enabled": cfg.enabled,
            "status": cfg.status,
            "last_check": cfg.last_check,
            "metadata": dict(cfg.metadata),
            "circuit_state": circuit_breakers.state(cfg.name).value,
            "active_jobs": dispatcher.limiter.active_count(cfg.name),
        }
    return {
        "config_version": service_registry.config_version,
        "services": services_info,
    }


@app.get("/services/health")
async def services_health(_principal: Principal = Depends(require_principal("services"))):
    names = list(service_registry.services.keys())
    checks = await asyncio.gather(
        *[client.check_health(service_registry.services[n].url) for n in names]
    )
    results = dict(zip(names, checks))
    for name, info in results.items():
        service_registry.update_health(
            name,
            healthy=bool(info.get("healthy")),
            latency_ms=info.get("latency_ms"),
            error=info.get("error"),
        )
    return {"services_health": results}


@app.post("/services/{service_name}/toggle")
def toggle_service(
    service_name: str,
    enabled: bool,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        cfg = service_registry.set_enabled(service_name, enabled)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    db.record_audit(
        "service_toggled",
        "enabled" if cfg.enabled else "disabled",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource=service_name,
    )
    return {"service": cfg.name, "enabled": cfg.enabled, "status": cfg.status}


@app.post("/services/reload")
def reload_services(
    config_path: str | None = None,
    principal: Principal = Depends(require_principal("approvals")),
):
    target = config_path or os.getenv("AI_OS_SERVICES_CONFIG", "").strip()
    if not target:
        raise HTTPException(
            status_code=400,
            detail="Provide config_path or set AI_OS_SERVICES_CONFIG to reload service registry.",
        )
    try:
        summary = service_registry.reload_from_file(target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.record_audit(
        "service_registry_reloaded",
        "reloaded",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource=target,
        details=summary,
    )
    return summary


@app.get("/tools")
def list_tools(_principal: Principal = Depends(require_principal("services"))):
    return {"tools": tool_registry.list_tools()}


@app.get("/skills")
def list_skills(
    active_only: bool = False,
    _principal: Principal = Depends(require_principal("services")),
):
    return {
        "skills": skill_registry.list_skills(active_only=active_only),
        "load_errors": skill_registry.load_errors(),
    }


@app.get("/skills/{skill_name}")
def get_skill(
    skill_name: str,
    _principal: Principal = Depends(require_principal("services")),
):
    sk = skill_registry.get_skill(skill_name)
    if sk is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found.")
    return sk.to_detail_dict()


@app.post("/skills/{skill_name}/activate")
def activate_skill(
    skill_name: str,
    active: bool = True,
    test_passed: bool = False,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        sk = skill_registry.set_skill_activation(skill_name, active=active, test_passed=test_passed)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SkillValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.record_audit(
        "skill_activation_updated",
        "active" if sk.active else "inactive",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource=f"skill:{skill_name}",
        details={"origin": sk.origin, "test_passed": test_passed},
    )
    return sk.to_summary_dict()


@app.post("/skills/reload")
def reload_skills(principal: Principal = Depends(require_principal("approvals"))):
    summary = skill_registry.reload()
    db.record_audit(
        "skills_reloaded",
        "reloaded",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource="skills",
        details=summary,
    )
    return summary


@app.get("/skills/{skill_name}/versions")
def list_skill_versions(
    skill_name: str,
    _principal: Principal = Depends(require_principal("services")),
):
    return {"skill_name": skill_name, "versions": skill_evolution.list_versions(skill_name)}


@app.post("/skills/{skill_name}/rollback")
def rollback_skill_version(
    skill_name: str,
    target_version: str,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        return skill_evolution.rollback_version(
            skill_name=skill_name,
            target_version=target_version,
            principal_id=principal.owner_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/metrics")
def get_metrics(
    format: str = Query(default="json", pattern="^(json|prometheus)$"),
    _principal: Principal = Depends(require_principal("services")),
):
    job_stats = job_queue.stats()
    breaker_stats = circuit_breakers.snapshot()
    model_stats = model_scheduler.stats()
    bus_stats = execution_event_bus.stats()
    if format == "prometheus":
        return PlainTextResponse(
            metrics.to_prometheus(
                job_stats=job_stats,
                breaker_stats=breaker_stats,
                model_stats=model_stats,
                event_bus_stats=bus_stats,
            ),
            media_type="text/plain; version=0.0.4",
        )
    return metrics.snapshot(
        job_stats=job_stats,
        breaker_stats=breaker_stats,
        model_stats=model_stats,
        event_bus_stats=bus_stats,
    )


@app.get("/config/safe")
def get_safe_config(_principal: Principal = Depends(require_principal("services"))):
    """Read-only non-sensitive runtime configuration (zero secrets or tokens)."""
    sandbox = detect_sandbox_status()
    return {
        "gateway_host": settings.gateway_host,
        "gateway_port": settings.gateway_port,
        "ollama_base_url": settings.ollama_base_url,
        "default_model": settings.default_model,
        "sandbox_mode": sandbox.mode,
        "os_sandbox_enforced": sandbox.os_sandbox_enforced,
        "unrestricted_execution_enabled": sandbox.unrestricted_execution_enabled,
        "persistent_memory_enabled": settings.persistent_memory_enabled,
        "memory_ttl_seconds": settings.memory_ttl_seconds,
        "max_session_messages": settings.max_session_messages,
        "max_context_chars": settings.max_context_chars,
        "max_inference_concurrency": settings.max_inference_concurrency,
        "max_agent_concurrency": settings.max_agent_concurrency,
        "max_output_tokens": settings.max_output_tokens,
        "rate_limit_rpm": settings.rate_limit_rpm,
        "max_request_body_bytes": settings.max_request_body_bytes,
        "db_schema_version": db.schema_version(),
    }


@app.get("/security/status")
def security_status(principal: Principal = Depends(require_principal("services"))):
    sandbox = detect_sandbox_status()
    return {
        "principal": principal.owner_id,
        "scopes": sorted(principal.scopes),
        "sandbox": {
            "mode": sandbox.mode,
            "os_sandbox_enforced": sandbox.os_sandbox_enforced,
            "unrestricted_execution_enabled": sandbox.unrestricted_execution_enabled,
            "backend": sandbox.backend,
            "notes": sandbox.notes,
        },
        "persistent_memory_enabled": settings.persistent_memory_enabled,
        "rate_limit_rpm": settings.rate_limit_rpm,
        "max_inference_concurrency": settings.max_inference_concurrency,
    }


@app.get("/workspace")
def workspace(_principal: Principal = Depends(require_principal("services"))):
    return {"workspace": str(WORKSPACE)}


@app.get("/workspace/files")
def browse_workspace(
    path: str = "",
    principal: Principal = Depends(require_principal("services")),
):
    """Read-only jailed workspace browser enforcing owner isolation and blocking internal DB/logs (P0.2)."""
    target = (
        _workspace_jail.resolve_owner_path(principal.owner_id, path)
        if path.strip()
        else WORKSPACE.resolve()
    )
    if not target.exists():
        raise HTTPException(status_code=404, detail="Workspace path not found.")
    if target.is_file():
        if target.suffix.lower() in {".db", ".db-wal", ".db-shm", ".log"} or target.name == ".ephemeral_key":
            raise HTTPException(status_code=403, detail="Direct reading of internal database/log files is denied.")
        size = target.stat().st_size
        preview = target.read_text(encoding="utf-8", errors="replace")[:4000] if size <= 200_000 else "[Binary or >200KB file]"
        return {
            "type": "file",
            "path": target.relative_to(WORKSPACE.resolve()).as_posix(),
            "size_bytes": size,
            "preview": preview,
        }
    owner_slug = normalize_owner_id(principal.owner_id).lower()
    entries = []
    for item in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:200]:
        if item.name.startswith(".env") or item.name in {".git", "logs", "data", "projects", "runtime_data", ".ephemeral_key"}:
            continue
        if item.suffix.lower() in {".db", ".db-wal", ".db-shm", ".log"}:
            continue
        if target.name.lower() == "owners" and item.name.lower() != owner_slug:
            continue
        stat = item.stat()
        entries.append(
            {
                "name": item.name,
                "path": item.relative_to(WORKSPACE.resolve()).as_posix(),
                "type": "dir" if item.is_dir() else "file",
                "size_bytes": stat.st_size,
                "modified_at": stat.st_mtime,
            }
        )
    rel = "." if target == WORKSPACE.resolve() else target.relative_to(WORKSPACE.resolve()).as_posix()
    return {"type": "dir", "path": rel, "entries": entries}


# --- Protected Chat, Tasks & Async Long-Running Jobs ---


@app.post("/chat", response_model=ChatResponse)
async def chat(
    request: ChatRequest,
    http_request: Request,
    principal: Principal = Depends(require_principal("chat")),
):
    await asyncio.to_thread(_check_kill_switch)
    tr_id = getattr(http_request.state, "trace_id", None) or trace_id_var.get()
    parent_span_id = getattr(http_request.state, "span_id", None)
    return await orchestrator.execute_async(
        principal=principal,
        prompt=request.prompt,
        session_id=request.session_id,
        request_context=request.context,
        request_id=request_id_var.get(),
        trace_id=None if tr_id == "-" else tr_id,
        parent_span_id=parent_span_id,
        use_persistent_memory=request.use_persistent_memory,
    )


@app.post("/chat/async", status_code=status.HTTP_202_ACCEPTED)
def chat_async(
    request: JobCreateRequest,
    principal: Principal = Depends(require_principal("chat")),
):
    """Asynchronous companion to POST /chat — submits a durable job preserving exact caller scopes."""
    _check_kill_switch()
    ctx_payload = dict(request.context or {})
    if request.use_persistent_memory:
        ctx_payload["use_persistent_memory"] = True
    cur_trace = trace_id_var.get()
    return job_queue.enqueue(
        owner_id=principal.owner_id,
        prompt=request.prompt,
        session_id=request.session_id,
        context=ctx_payload,
        max_attempts=request.max_attempts,
        trace_id=None if cur_trace == "-" else cur_trace,
        idempotency_key=request.idempotency_key,
        scopes=principal.scopes,
        idempotent=request.idempotent,
    )


@app.post("/jobs", status_code=status.HTTP_202_ACCEPTED)
def submit_job(
    request: JobCreateRequest,
    principal: Principal = Depends(require_principal("tasks")),
):
    """Enqueue an asynchronous background job preserving the caller's exact scopes (P0.1)."""
    _check_kill_switch()
    ctx_payload = dict(request.context or {})
    if request.use_persistent_memory:
        ctx_payload["use_persistent_memory"] = True
    cur_trace = trace_id_var.get()
    return job_queue.enqueue(
        owner_id=principal.owner_id,
        prompt=request.prompt,
        session_id=request.session_id,
        context=ctx_payload,
        max_attempts=request.max_attempts,
        trace_id=None if cur_trace == "-" else cur_trace,
        idempotency_key=request.idempotency_key,
        scopes=principal.scopes,
        idempotent=request.idempotent,
    )


# --- Protected Multi-Agent Agency, Unified Capabilities, Decisions & Real Local Tools ---


@app.get("/capabilities")
def list_unified_capabilities(
    entity_type: str | None = None,
    _principal: Principal = Depends(require_principal("services")),
):
    items = capability_registry.list_all()
    if entity_type:
        items = [i for i in items if i["entity_type"] == entity_type]
    return {"capabilities": items, "count": len(items)}


@app.get("/decisions")
def list_decision_records(
    decision_type: str | None = None,
    limit: int = 50,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {"decisions": db.list_decisions(principal.owner_id, decision_type=decision_type, limit=limit)}


@app.get("/runs/{run_id}/events/history")
def get_run_event_history(
    run_id: str,
    last_event_id: str | None = Query(default=None),
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return {
            "run_id": run_id,
            "events": execution_event_bus.get_history(
                principal.owner_id, run_id, last_event_id=last_event_id
            ),
        }
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/runs/{run_id}/events")
async def stream_run_events(
    run_id: str,
    request: Request,
    last_event_id: str | None = Query(default=None),
    principal: Principal = Depends(require_principal("tasks")),
):
    cursor = request.headers.get("last-event-id") or last_event_id
    try:
        execution_event_bus.verify_access(principal.owner_id, run_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return StreamingResponse(
        execution_event_bus.stream_sse(principal.owner_id, run_id, last_event_id=cursor),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/jobs/{job_id}/events/history")
def get_job_event_history(
    job_id: str,
    last_event_id: str | None = Query(default=None),
    principal: Principal = Depends(require_principal("tasks")),
):
    job = job_queue.get_job(principal.owner_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    try:
        return {
            "job_id": job_id,
            "events": execution_event_bus.get_history(
                principal.owner_id, job_id, last_event_id=last_event_id
            ),
        }
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@app.get("/jobs/{job_id}/events")
async def stream_job_events(
    job_id: str,
    request: Request,
    last_event_id: str | None = Query(default=None),
    principal: Principal = Depends(require_principal("tasks")),
):
    job = job_queue.get_job(principal.owner_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    cursor = request.headers.get("last-event-id") or last_event_id
    try:
        execution_event_bus.verify_access(principal.owner_id, job_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return StreamingResponse(
        execution_event_bus.stream_sse(principal.owner_id, job_id, last_event_id=cursor),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/admin/kill-switch")
def get_kill_switch(_principal: Principal = Depends(require_principal("services"))):
    return _get_kill_switch_state()


@app.post("/admin/kill-switch")
def set_kill_switch(
    active: bool,
    reason: str = "",
    principal: Principal = Depends(require_principal("approvals")),
):
    state = {"active": bool(active), "reason": reason[:200], "updated_by": principal.owner_id}
    db.set_system_state("kill_switch", state)
    db.record_audit(
        event_type="kill_switch_toggled",
        outcome="active" if active else "inactive",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource="system",
        details={"reason": reason[:200]},
    )
    return state


@app.get("/agency/agents")
def list_agency_specialists(_principal: Principal = Depends(require_principal("services"))):
    return {
        "specialists": agency_manager.list_specialists(),
        "model_scheduler": model_scheduler.stats(),
    }


@app.post("/agency/run")
async def run_agency_workflow(
    request: AgencyRunRequest,
    http_request: Request,
    principal: Principal = Depends(require_principal("chat")),
):
    await asyncio.to_thread(_check_kill_switch)
    idem_key = request.idempotency_key or http_request.headers.get("Idempotency-Key")
    result = await asyncio.to_thread(
        agency_manager.run_agency,
        principal=principal,
        objective=request.objective,
        session_id=request.session_id,
        agency_type=request.agency_type,
        options=request.options,
        idempotency_key=idem_key,
    )
    if result["state"] == "FAILED":
        return JSONResponse(status_code=422, content=result)
    return result


@app.get("/agency/runs")
def list_agency_runs(
    limit: int = 30,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {"runs": agency_manager.list_runs(principal.owner_id, limit=limit)}


@app.get("/agency/runs/{run_id}")
def get_agency_run(
    run_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    run = agency_manager.get_run(principal.owner_id, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Agency run '{run_id}' not found.")
    return run


@app.post("/agency/runs/{run_id}/cancel")
def cancel_agency_run(
    run_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return agency_manager.cancel_run(principal.owner_id, run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/tools/local")
def list_local_tools(_principal: Principal = Depends(require_principal("services"))):
    return {"tools": LocalToolExecutor.list_executable_tools()}


@app.post("/tools/local/{tool_name}/execute")
def execute_local_tool(
    tool_name: str,
    body: LocalToolExecuteRequest,
    principal: Principal = Depends(require_principal("chat")),
):
    _check_kill_switch()
    cur_trace = trace_id_var.get()
    outcome = agency_manager.tool_executor.execute(
        tool_name=tool_name,
        arguments=body.arguments,
        principal=principal,
        session_id=body.session_id,
        request_id=request_id_var.get(),
        trace_id=None if cur_trace == "-" else cur_trace,
        agent_id="api_caller",
    )
    if not outcome.success:
        err = outcome.error or "Tool execution failed."
        code = 403 if "Security policy" in err or "not permitted" in err else 400
        raise HTTPException(status_code=code, detail=err)
    return outcome.to_dict()


@app.get("/model/scheduler")
def get_model_scheduler_status(_principal: Principal = Depends(require_principal("services"))):
    return model_scheduler.stats()


@app.get("/jobs")
def list_jobs(
    limit: int = 50,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {"jobs": job_queue.list_jobs(principal.owner_id, limit=limit), "stats": job_queue.stats()}


@app.get("/jobs/dlq")
def list_dead_letter_jobs(
    limit: int = 50,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {"dead_letters": job_queue.list_dead_letters(principal.owner_id, limit=limit)}


@app.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    job = job_queue.get_job(principal.owner_id, job_id)
    if job is None:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return job


@app.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return job_queue.cancel_job(principal.owner_id, job_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/tasks")
def list_tasks(
    session_id: str | None = None,
    limit: int = 50,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {"tasks": orchestrator.list_tasks(principal.owner_id, session_id=session_id, limit=limit)}


@app.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    task = orchestrator.get_task(principal.owner_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
    return task


@app.post("/tasks/{task_id}/approve")
async def approve_task(
    task_id: str,
    body: ApprovalDecisionRequest,
    http_request: Request,
    principal: Principal = Depends(require_principal("approvals")),
):
    await asyncio.to_thread(_check_kill_switch)
    tr_id = getattr(http_request.state, "trace_id", None) or trace_id_var.get()
    parent_span_id = getattr(http_request.state, "span_id", None)
    try:
        return await orchestrator.decide_approval_async(
            principal=principal,
            task_id=task_id,
            decision=body.decision,
            request_id=request_id_var.get(),
            trace_id=None if tr_id == "-" else tr_id,
            parent_span_id=parent_span_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/tasks/{task_id}/cancel")
def cancel_task(
    task_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return orchestrator.cancel_task(principal.owner_id, task_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/tasks/{task_id}/runs")
def list_runs_for_task(
    task_id: str,
    limit: int = 50,
    principal: Principal = Depends(require_principal("tasks")),
):
    task = orchestrator.get_task(principal.owner_id, task_id)
    if task is None:
        raise HTTPException(status_code=404, detail=f"Task '{task_id}' not found.")
    return {"task_id": task_id, "runs": db.list_task_runs(principal.owner_id, task_id=task_id, limit=limit)}


@app.get("/runs/{run_id}")
def get_task_run(
    run_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        run = db.get_task_run(principal.owner_id, run_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if run is None:
        raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found.")
    trace = db.get_trace(principal.owner_id, run["trace_id"])
    return {
        "run": run,
        "trace": trace,
    }


@app.get("/traces/{trace_id}")
def get_trace_detail(
    trace_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        trace = db.get_trace(principal.owner_id, trace_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    if trace is None:
        raise HTTPException(status_code=404, detail=f"Trace '{trace_id}' not found.")
    return trace


@app.post("/workflows/preview")
def preview_workflow(
    request: WorkflowPlanRequest,
    principal: Principal = Depends(require_principal("tasks")),
):
    """Validate a multi-step DAG workflow and show required permissions & sensitive operations before running."""
    try:
        return workflow_manager.preview_workflow(principal=principal, request=request)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/workflows/run")
def run_workflow(
    request: WorkflowPlanRequest,
    principal: Principal = Depends(require_principal("tasks")),
):
    """Run an approval-gated multi-step workflow using TaskPlanner DAG validation and EventBus tracing."""
    _check_kill_switch()
    cur_trace = trace_id_var.get()
    try:
        return workflow_manager.start_workflow(
            principal=principal,
            request=request,
            request_id=request_id_var.get(),
            trace_id=None if cur_trace == "-" else cur_trace,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/workflows/{task_id}/approvals/{approval_id}")
def decide_workflow_approval(
    task_id: str,
    approval_id: str,
    body: WorkflowApprovalDecision,
    principal: Principal = Depends(require_principal("approvals")),
):
    """Approve or reject an expiring, action-bound workflow approval."""
    _check_kill_switch()
    try:
        return workflow_manager.decide_workflow_approval(
            principal=principal,
            task_id=task_id,
            approval_id=approval_id,
            decision=body.decision,
            request_id=request_id_var.get(),
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/workflows/{task_id}/timeline")
def get_workflow_timeline(
    task_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    """Return grounded workflow timeline, step results, sources, files, approvals, and spans."""
    tl = workflow_manager.get_workflow_timeline(principal.owner_id, task_id)
    if tl is None:
        raise HTTPException(status_code=404, detail=f"Workflow task '{task_id}' not found.")
    return tl


@app.get("/evaluations")
def list_evaluations(
    task_id: str | None = None,
    run_id: str | None = None,
    trace_id: str | None = None,
    limit: int = 50,
    principal: Principal = Depends(require_principal("tasks")),
):
    """Return owner-scoped AI & Agent quality evaluation records linked to task_id/run_id/trace_id."""
    return {
        "evaluations": db.list_evaluations(
            principal.owner_id,
            task_id=task_id,
            run_id=run_id,
            trace_id=trace_id,
            limit=limit,
        )
    }


@app.get("/executions")
def list_executions(
    limit: int = 50,
    run_id: str | None = None,
    trace_id: str | None = None,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {
        "executions": db.list_agent_executions(
            principal.owner_id, limit=limit, run_id=run_id, trace_id=trace_id
        )
    }


# --- Protected Session, User, Project, Preference & Semantic Memory ---


@app.get("/sessions")
def list_sessions(principal: Principal = Depends(require_principal("memory"))):
    return {"sessions": memory_manager.list_sessions(principal.owner_id)}


@app.post("/sessions")
def create_session(
    title: str = "New Session",
    principal: Principal = Depends(require_principal("memory")),
):
    sid = memory_manager.ensure_session(principal.owner_id, title=title)
    return {"session_id": sid, "owner_id": principal.owner_id, "title": title}


@app.get("/sessions/{session_id}/messages")
def get_session_messages(
    session_id: str,
    principal: Principal = Depends(require_principal("memory")),
):
    return {
        "session_id": session_id,
        "messages": memory_manager.get_history(principal.owner_id, session_id),
    }


@app.delete("/sessions/{session_id}")
def delete_session(
    session_id: str,
    principal: Principal = Depends(require_principal("memory")),
):
    deleted = memory_manager.clear_session(principal.owner_id, session_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Session not found.")
    return {"success": True, "session_id": session_id}


@app.get("/memory")
def get_memory(
    session_id: str | None = None,
    principal: Principal = Depends(require_principal("memory")),
):
    if session_id:
        return {
            "session_id": session_id,
            "messages": memory_manager.get_history(principal.owner_id, session_id),
            "user_memory": memory_manager.get_user_memory(principal.owner_id),
            "scoped_memory": semantic_memory.list_items(principal.owner_id, limit=50),
        }
    return {
        "sessions": memory_manager.list_sessions(principal.owner_id),
        "user_memory": memory_manager.get_user_memory(principal.owner_id),
        "scoped_memory": semantic_memory.list_items(principal.owner_id, limit=50),
        "persistent_memory_enabled": settings.persistent_memory_enabled,
    }


@app.post("/memory")
def save_user_memory(
    body: MemoryWriteRequest,
    principal: Principal = Depends(require_principal("memory")),
):
    try:
        saved = memory_manager.save_user_memory(
            owner_id=principal.owner_id,
            key=body.key,
            value=body.value,
            ttl_seconds=body.ttl_seconds,
        )
        return {"success": True, "item": saved}
    except RuntimeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/memory/scoped")
def save_scoped_memory(
    body: ScopedMemoryWriteRequest,
    principal: Principal = Depends(require_principal("memory")),
):
    try:
        saved = semantic_memory.upsert(
            owner_id=principal.owner_id,
            namespace=body.namespace,
            key=body.key,
            content=body.content,
            scope_id=body.scope_id,
            tags=body.tags,
            ttl_seconds=body.ttl_seconds,
        )
        return {"success": True, "item": saved}
    except RuntimeError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/memory/scoped")
def list_scoped_memory(
    namespace: str | None = None,
    scope_id: str | None = None,
    principal: Principal = Depends(require_principal("memory")),
):
    return {
        "items": semantic_memory.list_items(
            principal.owner_id, namespace=namespace, scope_id=scope_id
        )
    }


@app.get("/memory/search")
def search_memory(
    q: str = Query(..., min_length=1, max_length=500),
    namespace: str | None = None,
    scope_id: str | None = None,
    top_k: int = Query(default=5, ge=1, le=25),
    principal: Principal = Depends(require_principal("memory")),
):
    return {
        "query": q,
        "results": semantic_memory.search(
            owner_id=principal.owner_id,
            query=q,
            namespace=namespace,
            scope_id=scope_id,
            top_k=top_k,
        ),
    }


@app.delete("/memory/scoped/{memory_id}")
def delete_scoped_memory(
    memory_id: str,
    principal: Principal = Depends(require_principal("memory")),
):
    if not semantic_memory.delete_item(principal.owner_id, memory_id):
        raise HTTPException(status_code=404, detail="Scoped memory item not found.")
    return {"success": True, "memory_id": memory_id}


@app.delete("/memory")
def clear_memory(
    session_id: str | None = None,
    principal: Principal = Depends(require_principal("memory")),
):
    if session_id:
        memory_manager.clear_session(principal.owner_id, session_id)
        return {"success": True, "message": f"Session '{session_id}' cleared."}
    summary = memory_manager.clear_owner_memory(principal.owner_id)
    return {"success": True, "message": "Owner memory cleared.", **summary}


@app.delete("/memory/{key}")
def delete_user_memory_key(
    key: str,
    principal: Principal = Depends(require_principal("memory")),
):
    deleted = memory_manager.delete_user_memory_key(principal.owner_id, key)
    if not deleted:
        raise HTTPException(status_code=404, detail="Memory key not found.")
    return {"success": True, "key": key}


# --- Protected Artifacts, Audit & Self-Improvement ---


@app.get("/artifacts")
def get_artifacts(
    session_id: str | None = None,
    task_id: str | None = None,
    principal: Principal = Depends(require_principal("artifacts")),
):
    return {
        "artifacts": artifacts.list_for_owner(
            principal.owner_id, session_id=session_id, task_id=task_id
        )
    }


@app.delete("/artifacts/{artifact_id}")
def delete_artifact(
    artifact_id: str,
    principal: Principal = Depends(require_principal("artifacts")),
):
    if not artifacts.delete_for_owner(principal.owner_id, artifact_id):
        raise HTTPException(status_code=404, detail="Artifact not found.")
    return {"success": True, "artifact_id": artifact_id}


@app.get("/audit")
def list_audit_logs(
    limit: int = 50,
    principal: Principal = Depends(require_principal("services")),
):
    return {"events": db.list_audit_logs(owner_id=principal.owner_id, limit=limit)}


@app.post("/self-improvement", response_model=SelfImprovementReport)
async def self_improvement(
    request: SelfImprovementRequest,
    principal: Principal = Depends(require_principal("self_improvement")),
):
    await asyncio.to_thread(_check_kill_switch)
    report = await self_improvement_engine.execute(
        request,
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
    )
    if report.status == "rejected":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="; ".join(report.errors))
    return report


# --- Owner-Delegated Desktop Visual Control & Fast-Path E-Stop ---


@app.get("/desktop/capabilities")
def get_desktop_capabilities(
    _principal: Principal = Depends(require_principal("services")),
):
    return desktop_controller.capabilities()


@app.get("/desktop/sessions")
def list_desktop_sessions(
    limit: int = 25,
    principal: Principal = Depends(require_principal("tasks")),
):
    return {"sessions": desktop_controller.list_sessions(principal=principal, limit=limit)}


@app.post("/desktop/sessions")
def create_desktop_session(
    request: DesktopSessionCreateRequest,
    principal: Principal = Depends(require_principal("tasks")),
):
    _check_kill_switch()
    try:
        return desktop_controller.create_session(principal=principal, request=request)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (ValueError, URLSecurityError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.get("/desktop/sessions/{session_id}")
def get_desktop_session(
    session_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return desktop_controller.get_session(principal=principal, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/approve")
def approve_desktop_session(
    session_id: str,
    request: DesktopSessionApproveRequest,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        return desktop_controller.approve_session(principal=principal, session_id=session_id, request=request)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (OwnershipError, PermissionError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/activate")
def activate_desktop_session(
    session_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    _check_kill_switch()
    try:
        return desktop_controller.activate_session(principal=principal, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (OwnershipError, PermissionError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/pause")
def pause_desktop_session(
    session_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return desktop_controller.pause_session(principal=principal, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/resume")
def resume_desktop_session(
    session_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    _check_kill_switch()
    try:
        return desktop_controller.resume_session(principal=principal, session_id=session_id)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/revoke")
def revoke_desktop_session(
    session_id: str,
    request: DesktopStopRequest | None = None,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        reason = request.reason if request else "approval_revoked_by_owner"
        return desktop_controller.revoke_session(principal=principal, session_id=session_id, reason=reason)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (OwnershipError, PermissionError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/stop")
def emergency_stop_desktop_session(
    session_id: str,
    request: DesktopStopRequest | None = None,
    principal: Principal = Depends(require_principal("tasks")),
):
    """Fastest-path E-Stop: NEVER waits on agents/workers or kill-switch; aborts pending inputs & CAS-locks STOPPED."""
    try:
        reason = request.reason if request else "emergency_stop_by_owner"
        return desktop_controller.emergency_stop(principal=principal, session_id=session_id, reason=reason)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/actions")
def execute_desktop_action(
    session_id: str,
    request: DesktopActionRequest,
    principal: Principal = Depends(require_principal("tasks")),
):
    _check_kill_switch()
    try:
        return desktop_controller.execute_action(principal=principal, session_id=session_id, request=request)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (OwnershipError, PermissionError, URLSecurityError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except DesktopInputCancelledError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except DesktopBackendUnavailableError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/sensitive-approvals")
def request_desktop_sensitive_approval(
    session_id: str,
    request: SensitiveActionApprovalRequest,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return desktop_controller.request_sensitive_action_approval(
            principal=principal, session_id=session_id, request=request
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@app.post("/desktop/sessions/{session_id}/sensitive-approvals/{action_approval_id}/decide")
def decide_desktop_sensitive_approval(
    session_id: str,
    action_approval_id: str,
    request: SensitiveActionDecisionRequest,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        return desktop_controller.decide_sensitive_action_approval(
            principal=principal,
            session_id=session_id,
            action_approval_id=action_approval_id,
            decision=request.decision,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (OwnershipError, PermissionError) as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc


@app.get("/desktop/sessions/{session_id}/events")
def get_desktop_session_events(
    session_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    try:
        return {"events": desktop_controller.get_session_events(principal=principal, session_id=session_id)}
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except OwnershipError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Computer Use Engine Endpoints (Hardware, Model Registry, Checkpoints)
# ---------------------------------------------------------------------------


@app.get("/computer-use/status")
def computer_use_status(principal: Principal = Depends(require_principal("chat"))):
    from app.computer_use.models.registry import model_capability_registry
    from app.computer_use.models.resource_manager import resource_manager

    model_capability_registry.refresh_from_ollama(timeout=1.5)
    report = resource_manager.status_report()
    report["desktop_capabilities"] = desktop_controller.capabilities()
    return report


@app.get("/computer-use/models")
def computer_use_models(
    installed_only: bool = False,
    vision_only: bool = False,
    task: str | None = None,
    principal: Principal = Depends(require_principal("chat")),
):
    from app.computer_use.models.registry import model_capability_registry

    model_capability_registry.refresh_from_ollama(timeout=1.5)
    return {
        "models": model_capability_registry.list_models(
            installed_only=installed_only,
            vision_only=vision_only,
            task=task,
        )
    }


@app.get("/computer-use/checkpoints")
def list_computer_use_checkpoints(
    limit: int = 25,
    principal: Principal = Depends(require_principal("tasks")),
):
    from app.computer_use.loop.checkpoints import CheckpointStore

    store = CheckpointStore(database=db)
    return {"checkpoints": store.list_for_owner(principal.owner_id, limit=limit)}


@app.get("/computer-use/checkpoints/{task_id}")
def get_computer_use_checkpoint(
    task_id: str,
    principal: Principal = Depends(require_principal("tasks")),
):
    from app.computer_use.loop.checkpoints import CheckpointStore

    store = CheckpointStore(database=db)
    chk = store.load(principal.owner_id, task_id)
    if chk is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Checkpoint '{task_id}' not found.")
    return chk.to_dict()
