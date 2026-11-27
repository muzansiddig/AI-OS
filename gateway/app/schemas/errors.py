"""Standardized client-safe error response schema (never exposes tracebacks)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ErrorResponse(BaseModel):
    success: bool = False
    error: str = Field(..., description="Machine-readable error code")
    message: str = Field(..., description="Human-readable safe error summary")
    status_code: int = Field(..., description="HTTP status code")
    request_id: str = Field(..., description="Correlation ID for diagnostics")
    details: dict[str, Any] | None = Field(default=None, description="Safe non-sensitive error metadata")


def sanitize_error_message(message: str, max_len: int = 300) -> str:
    """Strip stack trace fragments and overly verbose internal paths from client errors."""
    text = (message or "An unexpected error occurred.").strip()
    if "Traceback (most recent call last):" in text:
        return "Internal execution error. Check server logs using the request_id."
    first_line = text.splitlines()[0].strip() if text else "Internal execution error."
    return first_line[:max_len]
