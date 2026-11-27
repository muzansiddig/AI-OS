"""FastAPI entrypoint for the hardened Open Interpreter service."""

from __future__ import annotations

import sys
from pathlib import Path

from fastapi import Depends, FastAPI, Request

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app import config
from app.adapter import adapter
from services.common.service_runtime import (
    AgentTaskRequest,
    ServiceExecutionError,
    safe_error_response,
)

app = FastAPI(title="AI-OS Isolated Workspace Execution Service", version="2.0.0")


@app.exception_handler(ServiceExecutionError)
async def service_error_handler(request: Request, exc: ServiceExecutionError):
    return safe_error_response(
        "open_interpreter",
        exc.status_code,
        exc.error_code,
        exc.message,
        request.headers.get("x-request-id", "-"),
    )


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    return safe_error_response(
        "open_interpreter",
        500,
        "internal_server_error",
        "Internal service execution error.",
        request.headers.get("x-request-id", "-"),
    )


@app.get("/")
def root():
    return {"service": "open_interpreter", "status": "running", "version": "2.0.0"}


@app.get("/health")
def health():
    return {
        "status": "healthy",
        "service": "open_interpreter",
        "model": config.MODEL_NAME,
        "ollama_base_url": config.OLLAMA_BASE_URL,
        "sdk_available": adapter.sdk_available,
        "sandbox_mode": config.SANDBOX_MODE,
        "concurrency": {
            "active": adapter.guard.active_count(),
            "max": adapter.guard.max_concurrency,
        },
    }


@app.get("/capabilities")
def capabilities():
    return adapter.capabilities()


@app.post("/chat")
def chat(
    request: AgentTaskRequest,
    _req_id: str = Depends(adapter.guard.verify_internal_request),
):
    return adapter.chat(
        prompt=request.prompt,
        context=request.context,
        artifacts=request.artifacts,
        workspace=request.workspace,
        previous_results=request.previous_results,
        task_id=request.task_id,
        approved=request.approved,
    )


@app.post("/cancel/{task_id}")
def cancel(
    task_id: str,
    _req_id: str = Depends(adapter.guard.verify_internal_request),
):
    cancelled = adapter.guard.cancel_task(task_id)
    return {"service": "open_interpreter", "task_id": task_id, "cancelled": cancelled}
