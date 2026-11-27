"""Structured JSON logger with correlation ID propagation and key + value secret redaction."""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import time
from typing import Any

from app.memory.sanitizer import sanitize_memory_text

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

_REDACTED_KEYS = {
    "authorization",
    "x-api-key",
    "x-ai-os-internal-token",
    "api_key",
    "apikey",
    "token",
    "secret",
    "password",
    "passwd",
    "private_key",
}


def redact_value(value: Any) -> Any:
    """Recursively scrub secrets from dicts, lists, and free-text strings."""
    if isinstance(value, dict):
        return redact_dict(value)
    if isinstance(value, list):
        return [redact_value(v) for v in value]
    if isinstance(value, tuple):
        return [redact_value(v) for v in value]
    if isinstance(value, str):
        cleaned, _ = sanitize_memory_text(value)
        return cleaned
    return value


def redact_dict(data: dict[str, Any]) -> dict[str, Any]:
    sanitized: dict[str, Any] = {}
    for k, v in data.items():
        kl = str(k).lower()
        if kl in _REDACTED_KEYS or any(s in kl for s in ("secret", "password", "api_key", "token")):
            sanitized[k] = "[REDACTED]"
        else:
            sanitized[k] = redact_value(v)
    return sanitized


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        clean_msg, _ = sanitize_memory_text(record.getMessage())
        payload: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "level": record.levelname,
            "logger": record.name,
            "request_id": getattr(record, "request_id", None) or request_id_var.get(),
            "message": clean_msg,
        }
        extra_fields = getattr(record, "fields", None)
        if isinstance(extra_fields, dict):
            payload["fields"] = redact_dict(extra_fields)
        return json.dumps(payload, ensure_ascii=False, default=str)


def get_logger(name: str = "ai_os.gateway") -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


logger = get_logger()
