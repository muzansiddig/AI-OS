"""Per-service Circuit Breaker preventing cascading timeouts when downstream agents fail."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class _BreakerRecord:
    state: CircuitState = CircuitState.CLOSED
    consecutive_failures: int = 0
    total_failures: int = 0
    total_successes: int = 0
    opened_at: float | None = None
    last_error: str | None = None
    half_open_in_flight: bool = False
    half_open_started_at: float | None = None


class CircuitBreakerRegistry:
    """Thread-safe per-service circuit breaker with read-only state() and lease-bounded single-flight HALF_OPEN probe."""

    def __init__(self, failure_threshold: int = 3, recovery_timeout_seconds: float = 30.0) -> None:
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_timeout_seconds = max(1.0, recovery_timeout_seconds)
        self._lock = threading.Lock()
        self._breakers: dict[str, _BreakerRecord] = {}

    def _get(self, service: str) -> _BreakerRecord:
        rec = self._breakers.get(service)
        if rec is None:
            rec = _BreakerRecord()
            self._breakers[service] = rec
        return rec

    def allow_request(self, service: str, now: float | None = None) -> tuple[bool, CircuitState]:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            rec = self._get(service)
            if rec.state == CircuitState.CLOSED:
                return True, rec.state
            if rec.state == CircuitState.OPEN:
                if rec.opened_at is not None and (ts - rec.opened_at) >= self.recovery_timeout_seconds:
                    rec.state = CircuitState.HALF_OPEN
                    rec.half_open_in_flight = True
                    rec.half_open_started_at = ts
                    return True, rec.state
                return False, rec.state
            # Single-flight probe guard in HALF_OPEN with stale-lease expiry (prevents wedging on caller crash)
            if rec.half_open_in_flight:
                if rec.half_open_started_at is not None and (ts - rec.half_open_started_at) >= self.recovery_timeout_seconds:
                    rec.half_open_started_at = ts
                    return True, rec.state
                return False, rec.state
            rec.half_open_in_flight = True
            rec.half_open_started_at = ts
            return True, rec.state

    def record_success(self, service: str) -> None:
        with self._lock:
            rec = self._get(service)
            rec.total_successes += 1
            rec.consecutive_failures = 0
            rec.state = CircuitState.CLOSED
            rec.opened_at = None
            rec.last_error = None
            rec.half_open_in_flight = False
            rec.half_open_started_at = None

    def record_failure(self, service: str, error: str = "", now: float | None = None) -> CircuitState:
        ts = now if now is not None else time.monotonic()
        with self._lock:
            rec = self._get(service)
            rec.total_failures += 1
            rec.consecutive_failures += 1
            rec.last_error = error[:200]
            rec.half_open_in_flight = False
            rec.half_open_started_at = None
            if rec.state == CircuitState.HALF_OPEN or rec.consecutive_failures >= self.failure_threshold:
                rec.state = CircuitState.OPEN
                rec.opened_at = ts
            return rec.state

    def state(self, service: str, now: float | None = None) -> CircuitState:
        """Pure read-only state inspection (NEVER mutates OPEN -> HALF_OPEN)."""
        ts = now if now is not None else time.monotonic()
        with self._lock:
            rec = self._get(service)
            if rec.state == CircuitState.OPEN and rec.opened_at is not None:
                if (ts - rec.opened_at) >= self.recovery_timeout_seconds:
                    return CircuitState.HALF_OPEN
            return rec.state

    def snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {
                name: {
                    "state": rec.state.value,
                    "consecutive_failures": rec.consecutive_failures,
                    "total_failures": rec.total_failures,
                    "total_successes": rec.total_successes,
                    "last_error": rec.last_error,
                }
                for name, rec in self._breakers.items()
            }

    def reset(self, service: str | None = None) -> None:
        with self._lock:
            if service:
                self._breakers.pop(service, None)
            else:
                self._breakers.clear()


circuit_breakers = CircuitBreakerRegistry()
