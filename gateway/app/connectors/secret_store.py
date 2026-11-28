"""Abstract Secret Store for external connector credentials (never persists secrets to prompts, SQLite, events, or logs)."""

from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod


class SecretNotFoundError(KeyError):
    """Raised when a referenced secret key is not configured in the secret store."""


class SecretStore(ABC):
    """Abstract interface for retrieving connector credentials strictly by opaque reference name."""

    @abstractmethod
    def get_secret(self, ref_name: str) -> str:
        """Return secret value for `ref_name`, raising SecretNotFoundError if missing."""

    @abstractmethod
    def has_secret(self, ref_name: str) -> bool:
        """Return True if `ref_name` is configured without revealing its value."""


class EnvSecretStore(SecretStore):
    """Environment-backed secret store reading only explicitly prefixed or allowlisted env refs."""

    def __init__(self, prefix: str = "AI_OS_SECRET_") -> None:
        self._prefix = prefix

    def _env_key(self, ref_name: str) -> str:
        clean = (ref_name or "").strip()
        if not clean:
            raise SecretNotFoundError("Secret reference name cannot be empty.")
        if clean.startswith("env:"):
            return clean[4:].strip()
        if clean.startswith(self._prefix):
            return clean
        return f"{self._prefix}{clean}"

    def get_secret(self, ref_name: str) -> str:
        key = self._env_key(ref_name)
        val = os.getenv(key, "").strip()
        if not val:
            raise SecretNotFoundError(f"Secret reference '{ref_name}' is not configured.")
        return val

    def has_secret(self, ref_name: str) -> bool:
        try:
            key = self._env_key(ref_name)
            return bool(os.getenv(key, "").strip())
        except SecretNotFoundError:
            return False

    def __repr__(self) -> str:
        return f"EnvSecretStore(prefix={self._prefix!r})"


class InMemorySecretStore(SecretStore):
    """Thread-safe in-memory secret store for isolated unit tests; redacts all values in repr/str."""

    def __init__(self, initial: dict[str, str] | None = None) -> None:
        self._lock = threading.Lock()
        self._secrets: dict[str, str] = dict(initial or {})

    def set_secret(self, ref_name: str, value: str) -> None:
        with self._lock:
            self._secrets[ref_name.strip()] = str(value)

    def get_secret(self, ref_name: str) -> str:
        with self._lock:
            val = self._secrets.get((ref_name or "").strip())
        if not val:
            raise SecretNotFoundError(f"Secret reference '{ref_name}' is not configured.")
        return val

    def has_secret(self, ref_name: str) -> bool:
        with self._lock:
            return bool(self._secrets.get((ref_name or "").strip()))

    def __repr__(self) -> str:
        with self._lock:
            keys = sorted(self._secrets.keys())
        return f"InMemorySecretStore(keys={keys!r}, values=[REDACTED])"

    __str__ = __repr__
