"""Concurrency-limited service dispatcher with circuit breakers, execution recording, and capability fallback."""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
import uuid
from typing import Any

from app.config import settings
from app.core.logger import logger, request_id_var, trace_id_var
from app.observability.circuit_breaker import CircuitBreakerRegistry, CircuitState, circuit_breakers
from app.observability.metrics import format_traceparent, metrics, new_span_id, new_trace_id
from app.services.client import client
from app.services.registry import ServiceRegistry, service_registry
from app.storage.database import Database, db as default_db


def _fn_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD or param.name == kwarg:
            return True
    return False

# Safe read/reasoning fallback pairings (NEVER falls back into higher-risk execution agents)
SAFE_CAPABILITY_FALLBACKS: dict[str, list[str]] = {
    "autogpt": ["crewai"],
    "crewai": ["autogpt"],
}


class ConcurrencyLimiter:
    """Thread-safe & async-safe per-service concurrency controller with backpressure."""

    def __init__(self, max_per_service: int | None = None) -> None:
        self.max_per_service = max(1, max_per_service or settings.max_agent_concurrency)
        self._lock = threading.Lock()
        self._active: dict[str, int] = {}
        self._async_semaphores: dict[str, asyncio.Semaphore] = {}

    def try_acquire_sync(self, service_name: str) -> bool:
        with self._lock:
            current = self._active.get(service_name, 0)
            if current >= self.max_per_service:
                return False
            self._active[service_name] = current + 1
            return True

    def release_sync(self, service_name: str) -> None:
        with self._lock:
            current = self._active.get(service_name, 0)
            self._active[service_name] = max(0, current - 1)

    def active_count(self, service_name: str) -> int:
        with self._lock:
            return self._active.get(service_name, 0)

    def get_async_semaphore(self, service_name: str) -> asyncio.Semaphore:
        sem = self._async_semaphores.get(service_name)
        if sem is None:
            sem = asyncio.Semaphore(self.max_per_service)
            self._async_semaphores[service_name] = sem
        return sem


class Dispatcher:
    """Routes validated payloads to registered agent services under concurrency, circuit-breaker, and fallback controls."""

    def __init__(
        self,
        max_per_service: int | None = None,
        breakers: CircuitBreakerRegistry | None = None,
        database: Database | None = None,
        registry: ServiceRegistry | None = None,
    ) -> None:
        self.limiter = ConcurrencyLimiter(max_per_service=max_per_service)
        self.breakers = breakers or circuit_breakers
        self._db = database or default_db
        self._registry = registry or service_registry

    def get_service(self, name: str) -> dict[str, Any] | None:
        config = self._registry.get_service(name)
        if not config:
            return None
        return {
            "name": config.name,
            "url": config.url,
            "port": config.port,
            "workspace": config.workspace,
            "capabilities": config.capabilities,
            "description": config.description,
            "enabled": config.enabled,
            "risk_level": getattr(config, "risk_level", "medium"),
            "active_jobs": self.limiter.active_count(config.name),
            "max_concurrency": self.limiter.max_per_service,
            "circuit_state": self.breakers.state(config.name).value,
        }

    def has_service(self, name: str) -> bool:
        return self._registry.has_service(name)

    def list_services(self) -> list[str]:
        return self._registry.list_services()

    def select_service_with_fallback(
        self,
        primary_service: str,
        *,
        allow_fallback: bool = True,
        now: float | None = None,
    ) -> tuple[str, bool]:
        """Return (selected_service, used_fallback). Only falls back to same-or-lower-risk capable peers."""
        allowed = self.breakers.state(primary_service, now=now) != CircuitState.OPEN
        if allowed and self._registry.has_service(primary_service):
            return primary_service, False
        if not allow_fallback:
            return primary_service, False
        for candidate in SAFE_CAPABILITY_FALLBACKS.get(primary_service, []):
            if self.breakers.state(candidate, now=now) != CircuitState.OPEN and self._registry.has_service(candidate):
                return candidate, True
        return primary_service, False

    async def dispatch(
        self,
        service_name: str,
        payload: dict[str, Any],
        timeout: float | None = None,
        request_id: str | None = None,
        *,
        owner_id: str | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
        job_id: str | None = None,
        trace_id: str | None = None,
        parent_span_id: str | None = None,
        attempt: int = 1,
        allow_fallback: bool = True,
    ) -> dict[str, Any]:
        effective_owner = (
            (owner_id or "").strip()
            or str(payload.get("owner_id") or "").strip()
            or "system_internal"
        )
        # Fast-fail guard: never dispatch when bound to a stopped/revoked/expired desktop session
        desktop_sid = str(payload.get("desktop_session_id") or "").strip()
        if desktop_sid:
            try:
                with self._db.connection() as conn:
                    drow = conn.execute(
                        "SELECT state FROM desktop_sessions WHERE session_id = ?",
                        (desktop_sid,),
                    ).fetchone()
                if drow is None or str(drow["state"]) != "ACTIVE":
                    return {
                        "success": False,
                        "status_code": 409,
                        "error": "desktop_session_not_active",
                        "message": f"Dispatch blocked: desktop session '{desktop_sid}' is not ACTIVE.",
                    }
            except Exception:
                return {
                    "success": False,
                    "status_code": 409,
                    "error": "desktop_session_not_active",
                    "message": f"Dispatch blocked: unable to verify active desktop session '{desktop_sid}'.",
                }
        selected, used_fallback = self.select_service_with_fallback(
            service_name, allow_fallback=allow_fallback
        )
        config = self._registry.get_service(selected)
        if not config:
            return {
                "success": False,
                "status_code": 404,
                "error": "service_not_found",
                "message": f"Service '{selected}' is not registered or enabled.",
            }

        allowed, cb_state = self.breakers.allow_request(selected)
        if not allowed:
            return {
                "success": False,
                "status_code": 503,
                "error": "circuit_open",
                "message": f"Circuit breaker for '{selected}' is {cb_state.value}; failing fast.",
            }

        if not self.limiter.try_acquire_sync(selected):
            return {
                "success": False,
                "status_code": 429,
                "error": "service_busy",
                "message": (
                    f"Service '{selected}' reached its concurrency limit "
                    f"({self.limiter.max_per_service}). Retry shortly."
                ),
            }

        t0 = time.monotonic()
        started_at = time.time()
        span_id = new_span_id()
        ctx_trace = trace_id_var.get()
        tr_id = (
            (trace_id or "").strip()
            or (ctx_trace if ctx_trace and ctx_trace != "-" else "")
            or new_trace_id()
        )
        ctx_req = request_id_var.get()
        req_id = (
            (request_id or "").strip()
            or (ctx_req if ctx_req and ctx_req != "-" else "")
            or f"req_{uuid.uuid4().hex[:12]}"
        )
        trace_headers: dict[str, str] = {
            "X-Trace-ID": tr_id,
            "traceparent": format_traceparent(tr_id, span_id),
        }
        if task_id:
            trace_headers["X-AI-OS-Task-ID"] = task_id
        if run_id:
            trace_headers["X-AI-OS-Run-ID"] = run_id
        if step_id:
            trace_headers["X-AI-OS-Step-ID"] = step_id

        try:
            chat_kwargs: dict[str, Any] = {
                "timeout": timeout or settings.default_http_timeout,
                "request_id": req_id,
            }
            if _fn_accepts_kwarg(client.chat, "trace_headers"):
                chat_kwargs["trace_headers"] = trace_headers
            res = await client.chat(config.url, payload, **chat_kwargs)
            ended_at = time.time()
            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
            ok = bool(res.get("success"))
            if ok:
                self.breakers.record_success(selected)
            else:
                self.breakers.record_failure(selected, str(res.get("error") or res.get("message") or "failed"))
            err_cls = None if ok else str(res.get("error") or f"http_{res.get('status_code') or 'unknown'}")
            metrics.record_service_call(selected, ok, dur_ms, error_class=err_cls)

            span_attrs = {
                "service": selected,
                "status": "completed" if ok else "failed",
                "status_code": res.get("status_code"),
                "duration_ms": dur_ms,
                "task_id": task_id,
                "run_id": run_id,
                "step_id": step_id,
                "attempt": int(attempt),
                "owner_id": effective_owner,
                "used_fallback": used_fallback,
            }
            try:
                metrics.record_span(
                    name=f"dispatch.{selected}",
                    trace_id=tr_id,
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                    task_id=task_id,
                    run_id=run_id,
                    step_id=step_id,
                    duration_ms=dur_ms,
                    status="ok" if ok else "error",
                    error=err_cls,
                    attributes=span_attrs,
                )
            except Exception as exc:
                logger.debug(f"Failed to record dispatcher metrics span: {exc}")
            try:
                self._db.record_execution_span(
                    span_id=span_id,
                    trace_id=tr_id,
                    parent_span_id=parent_span_id,
                    owner_id=effective_owner,
                    task_id=task_id,
                    run_id=run_id,
                    step_id=step_id,
                    name=f"dispatch.{selected}",
                    stage="agent_dispatch",
                    status="ok" if ok else "error",
                    duration_ms=dur_ms,
                    error=err_cls,
                    attributes=span_attrs,
                    started_at=started_at,
                    ended_at=ended_at,
                )
            except Exception as exc:
                logger.debug(f"Failed to persist dispatcher execution span: {exc}")

            self._registry.update_health(
                selected,
                healthy=ok,
                latency_ms=dur_ms,
                error=err_cls,
            )
            self._db.record_agent_execution(
                execution_id=f"exec_{uuid.uuid4().hex[:14]}",
                trace_id=tr_id,
                span_id=span_id,
                parent_span_id=parent_span_id,
                owner_id=effective_owner,
                task_id=task_id,
                run_id=run_id,
                step_id=step_id,
                job_id=job_id,
                service_name=selected,
                attempt=int(attempt),
                status="completed" if ok else "failed",
                status_code=res.get("status_code"),
                duration_ms=dur_ms,
                error_code=None if ok else str(res.get("error") or "failed"),
            )
            logger.info(
                "agent_dispatch",
                extra={
                    "request_id": req_id,
                    "trace_id": tr_id,
                    "task_id": task_id,
                    "run_id": run_id,
                    "fields": {
                        "service": selected,
                        "step_id": step_id,
                        "span_id": span_id,
                        "parent_span_id": parent_span_id,
                        "attempt": int(attempt),
                        "status": "completed" if ok else "failed",
                        "status_code": res.get("status_code"),
                        "duration_ms": dur_ms,
                    },
                },
            )
            if used_fallback:
                res["fallback_from"] = service_name
                res["fallback_to"] = selected
            return res
        finally:
            self.limiter.release_sync(selected)


dispatcher = Dispatcher()
