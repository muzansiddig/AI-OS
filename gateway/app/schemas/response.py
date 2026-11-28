"""Consistent response schemas for Gateway chat and orchestration endpoints."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ServiceResult(BaseModel):
    success: bool
    status_code: int | None = None
    data: Any | None = None
    error: str | None = None
    message: str | None = None
    url: str | None = None
    duration_ms: float | None = None


class StepSummary(BaseModel):
    step_id: str
    objective: str
    agent_or_tool: str
    dependencies: list[str] = Field(default_factory=list)
    risk_level: str = "low"
    state: str = "PENDING"
    verified: bool = False
    summary: str = ""
    error: str | None = None
    duration_ms: float | None = None
    attempts: int = 1


class ChatResponse(BaseModel):
    request_id: str
    task_id: str
    run_id: str | None = None
    trace_id: str | None = None
    session_id: str
    state: str
    prompt: str
    intent: str
    action: str
    confidence: float
    risk_level: str = "low"
    requires_approval: bool = False
    approval_id: str | None = None
    approval_expires_at: float | None = None
    plan: list[str] = Field(default_factory=list)
    steps: list[StepSummary] = Field(default_factory=list)
    results: dict[str, ServiceResult] = Field(default_factory=dict)
    response: str = ""
    clarification_question: str | None = None
    security_flags: list[str] = Field(default_factory=list)
    sources: list[dict[str, Any]] = Field(default_factory=list)
    context: dict[str, Any] = Field(default_factory=dict)
    artifacts: list[dict[str, Any]] = Field(default_factory=list)
