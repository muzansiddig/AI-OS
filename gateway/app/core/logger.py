"""Structured JSON logger with separated request/trace/task/run correlation IDs and key + value secret redaction."""

from __future__ import annotations

import contextvars
import json
import logging
import sys
import time
from contextlib import contextmanager
from typing import Any, Iterator

from app.memory.sanitizer import sanitize_memory_text

request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
trace_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("trace_id", default="-")
task_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("task_id", default=None)
run_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("run_id", default=None)

_UNSET = object()


@contextmanager
def bind_log_context(
    *,
    request_id: Any = _UNSET,
    trace_id: Any = _UNSET,
    task_id: Any = _UNSET,
    run_id: Any = _UNSET,
) -> Iterator[None]:
    """Bind correlation identifiers to contextvars and cleanly restore prior values on exit."""
    tokens: list[tuple[contextvars.ContextVar[Any], contextvars.Token[Any]]] = []
    if request_id is not _UNSET and request_id is not None:
        tokens.append((request_id_var, request_id_var.set(str(request_id))))
    if trace_id is not _UNSET and trace_id is not None:
        tokens.append((trace_id_var, trace_id_var.set(str(trace_id))))
    if task_id is not _UNSET:
        tokens.append((task_id_var, task_id_var.set(str(task_id) if task_id else None)))
    if run_id is not _UNSET:
        tokens.append((run_id_var, run_id_var.set(str(run_id) if run_id else None)))
    try:
        yield
    finally:
        for var, tok in reversed(tokens):
            var.reset(tok)


_REDACTED_KEYS = {
    "authorization",
    "cookie",
    "set-cookie",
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
        req_id = getattr(record, "request_id", None) or request_id_var.get()
        tr_id = getattr(record, "trace_id", None) or trace_id_var.get()
        t_id = getattr(record, "task_id", None) or task_id_var.get()
        r_id = getattr(record, "run_id", None) or run_id_var.get()
        payload: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "level": record.levelname,
            "logger": record.name,
            "request_id": req_id,
            "trace_id": tr_id,
            "message": clean_msg,
        }
        if t_id:
            payload["task_id"] = t_id
        if r_id:
            payload["run_id"] = r_id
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
