"""Validated request schemas for Gateway endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class ChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=16_000)
    session_id: str | None = Field(default=None, max_length=128)
    context: dict[str, Any] = Field(default_factory=dict)
    use_persistent_memory: bool = Field(default=False)

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("prompt cannot be blank")
        return cleaned


class JobCreateRequest(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=16_000)
    session_id: str | None = Field(default=None, max_length=128)
    context: dict[str, Any] = Field(default_factory=dict)
    max_attempts: int = Field(default=3, ge=1, le=5)
    idempotency_key: str | None = Field(default=None, max_length=128)
    idempotent: bool = Field(default=True)
    use_persistent_memory: bool = Field(default=False)

    @field_validator("prompt")
    @classmethod
    def strip_prompt(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("prompt cannot be blank")
        return cleaned


class AgencyRunRequest(BaseModel):
    objective: str = Field(..., min_length=3, max_length=8_000)
    agency_type: Literal["auto", "research", "software_engineering", "data_analysis"] = "auto"
    session_id: str | None = Field(default=None, max_length=128)
    options: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=128)


class LocalToolExecuteRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)
    session_id: str | None = Field(default=None, max_length=128)


class MemoryWriteRequest(BaseModel):
    key: str = Field(..., min_length=1, max_length=100)
    value: str = Field(..., min_length=1, max_length=2000)
    ttl_seconds: int | None = Field(default=None, ge=60, le=31_536_000)


class ScopedMemoryWriteRequest(BaseModel):
    namespace: Literal["project", "preference", "task", "long_term"]
    key: str = Field(..., min_length=1, max_length=120)
    content: str = Field(..., min_length=1, max_length=4000)
    scope_id: str = Field(default="default", max_length=120)
    tags: list[str] = Field(default_factory=list)
    ttl_seconds: int | None = Field(default=None, ge=60, le=31_536_000)


class ApprovalDecisionRequest(BaseModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=500)
