"""FastAPI entrypoint for the SSRF-hardened Browser Use service."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import Depends, FastAPI, Request

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.adapter import adapter
from services.common.service_runtime import (
    AgentTaskRequest,
    ServiceExecutionError,
    safe_error_response,
)

app = FastAPI(title="AI-OS Browser Automation Service", version="2.0.0")


@app.exception_handler(ServiceExecutionError)
async def service_error_handler(request: Request, exc: ServiceExecutionError):
    return safe_error_response(
        "browser_use",
        exc.status_code,
        exc.error_code,
        exc.message,
        request.headers.get("x-request-id", "-"),
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    return safe_error_response(
        "browser_use",
        500,
        "internal_server_error",
        "Internal browser service error.",
        request.headers.get("x-request-id", "-"),
    )


@app.get("/")
def root():
    return {"status": "running", "service": "browser_use", "version": "2.0.0"}


@app.get("/health")
def health():
    return {
        "status": "healthy" if (adapter.safe_web_research_available or adapter.sdk_available) else "degraded",
        "service": "browser_use",
        "model": adapter.model,
        "ollama_base_url": adapter.ollama_base_url,
        "sdk_available": adapter.sdk_available,
        "safe_web_research_available": adapter.safe_web_research_available,
        "concurrency": {
            "active": adapter.guard.active_count(),
            "max": adapter.guard.max_concurrency,
        },
    }


@app.get("/capabilities")
def capabilities():
    return adapter.capabilities()


@app.post("/chat")
async def chat(
    request: AgentTaskRequest,
    http_request: Request,
    _req_id: str = Depends(adapter.guard.verify_internal_request),
):
    trace_ctx = {
        k: v
        for k, v in {
            "trace_id": http_request.headers.get("x-trace-id", ""),
            "traceparent": http_request.headers.get("traceparent", ""),
            "task_id": http_request.headers.get("x-ai-os-task-id", ""),
            "run_id": http_request.headers.get("x-ai-os-run-id", ""),
            "step_id": http_request.headers.get("x-ai-os-step-id", ""),
        }.items()
        if v
    }
    return await adapter.chat(
        prompt=request.prompt,
        context=request.context,
        artifacts=request.artifacts,
        workspace=request.workspace,
        previous_results=request.previous_results,
        task_id=request.task_id,
        trace_context=trace_ctx,
    )


@app.post("/cancel/{task_id}")
def cancel(
    task_id: str,
    _req_id: str = Depends(adapter.guard.verify_internal_request),
):
    return {"service": "browser_use", "task_id": task_id, "cancelled": adapter.guard.cancel_task(task_id)}
