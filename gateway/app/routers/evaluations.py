"""Owner-scoped AI & Agent quality evaluation and execution history API routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.security.auth import Principal, require_principal
from app.storage.database import db

router = APIRouter(tags=["evaluations"])


@router.get("/evaluations")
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


@router.get("/executions")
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
