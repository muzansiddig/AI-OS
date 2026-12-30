"""Validated Pydantic request schemas for Desktop Control endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class DesktopSessionCreateRequest(BaseModel):
    task_id: str = Field(..., min_length=2, max_length=128)
    run_id: str | None = Field(default=None, max_length=128)
    trace_id: str | None = Field(default=None, max_length=128)
    step_id: str | None = Field(default=None, max_length=128)
    allowed_apps: list[str] = Field(..., min_length=1, max_length=16)
    allowed_domains: list[str] = Field(default_factory=list, max_length=32)
    allowed_actions: list[str] = Field(..., min_length=1, max_length=18)
    plan_steps: list[dict[str, Any]] = Field(default_factory=list, max_length=30)
    ttl_seconds: float = Field(default=300.0, ge=5.0, le=3600.0)
    max_actions: int = Field(default=30, ge=1, le=200)
    session_mode: Literal["strict_scoped", "read_only_research"] = "strict_scoped"


class DesktopSessionApproveRequest(BaseModel):
    plan_digest: str = Field(..., min_length=16, max_length=128)
    allow_full_screenshot: bool = False
    approval_source: str = Field(default="ui_authenticated", min_length=2, max_length=64)
    approval_location: str = Field(default="local_console", max_length=128)


class DesktopActionRequest(BaseModel):
    action: str = Field(..., min_length=2, max_length=64)
    step_id: str | None = Field(default=None, max_length=128)
    window_id: str | None = Field(default=None, max_length=128)
    expected_window_id: str | None = Field(default=None, max_length=128)
    app_name: str | None = Field(default=None, max_length=128)
    element_id: str | None = Field(default=None, max_length=128)
    coords: list[int] | None = Field(default=None, min_length=2, max_length=2)
    text: str | None = Field(default=None, max_length=4000)
    keys: list[str] | None = Field(default=None, max_length=8)
    direction: str | None = Field(default=None, max_length=16)
    amount: int = Field(default=1, ge=1, le=50)
    url: str | None = Field(default=None, max_length=2048)
    region: dict[str, int] | None = None
    workspace_path: str | None = Field(default=None, max_length=512)
    sensitive_action_kind: str | None = Field(default=None, max_length=64)
    sensitive_approval_id: str | None = Field(default=None, max_length=128)


class SensitiveActionApprovalRequest(BaseModel):
    action_kind: str = Field(..., min_length=2, max_length=64)
    target_resource: str = Field(..., min_length=1, max_length=512)
    content_summary: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: float = Field(default=180.0, ge=5.0, le=900.0)


class SensitiveActionDecisionRequest(BaseModel):
    decision: str = Field(..., pattern="^(approve|reject)$")


class DesktopStopRequest(BaseModel):
    reason: str = Field(default="emergency_stop_by_owner", min_length=1, max_length=256)
