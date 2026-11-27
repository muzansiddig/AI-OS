"""Lightweight in-process metrics & trace-span helpers (JSON + Prometheus text format)."""

from __future__ import annotations

import threading
import time
import uuid
from collections import defaultdict
from typing import Any

try:
    import psutil
except Exception:
    psutil = None  # type: ignore[assignment]


def new_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex[:16]}"


def new_span_id() -> str:
    return f"sp_{uuid.uuid4().hex[:12]}"


class MetricsRegistry:
    """Thread-safe observability metrics for HTTP requests, agent dispatches, jobs, and RAM."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._http_counts: dict[tuple[str, str, int], int] = defaultdict(int)
        self._http_latency_sum_ms: float = 0.0
        self._http_latency_count: int = 0
        self._http_latency_max_ms: float = 0.0
        self._service_calls: dict[str, dict[str, Any]] = {}

    def record_http(self, method: str, path: str, status_code: int, duration_ms: float) -> None:
        with self._lock:
            self._http_counts[(method.upper(), path, int(status_code))] += 1
            self._http_latency_sum_ms += duration_ms
            self._http_latency_count += 1
            if duration_ms > self._http_latency_max_ms:
                self._http_latency_max_ms = duration_ms

    def record_service_call(self, service: str, success: bool, duration_ms: float) -> None:
        with self._lock:
            entry = self._service_calls.setdefault(
                service,
                {"calls": 0, "successes": 0, "failures": 0, "latency_sum_ms": 0.0, "max_ms": 0.0},
            )
            entry["calls"] += 1
            if success:
                entry["successes"] += 1
            else:
                entry["failures"] += 1
            entry["latency_sum_ms"] += duration_ms
            entry["max_ms"] = max(entry["max_ms"], duration_ms)

    def snapshot(
        self,
        *,
        job_stats: dict[str, int] | None = None,
        breaker_stats: dict[str, dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            avg_ms = (
                round(self._http_latency_sum_ms / self._http_latency_count, 2)
                if self._http_latency_count
                else 0.0
            )
            services_view = {}
            for svc, e in self._service_calls.items():
                services_view[svc] = {
                    "calls": e["calls"],
                    "successes": e["successes"],
                    "failures": e["failures"],
                    "avg_ms": round(e["latency_sum_ms"] / e["calls"], 2) if e["calls"] else 0.0,
                    "max_ms": round(e["max_ms"], 2),
                }
            total_requests = sum(self._http_counts.values())
            error_requests = sum(cnt for (_, _, code), cnt in self._http_counts.items() if code >= 400)

        rss_mb = None
        if psutil is not None:
            try:
                rss_mb = round(psutil.Process().memory_info().rss / (1024 * 1024), 2)
            except Exception:
                pass

        return {
            "uptime_seconds": round(time.time() - self._started_at, 1),
            "process_rss_mb": rss_mb,
            "http": {
                "total_requests": total_requests,
                "error_requests": error_requests,
                "avg_latency_ms": avg_ms,
                "max_latency_ms": round(self._http_latency_max_ms, 2),
            },
            "services": services_view,
            "jobs": job_stats or {},
            "circuit_breakers": breaker_stats or {},
        }

    def to_prometheus(
        self,
        *,
        job_stats: dict[str, int] | None = None,
        breaker_stats: dict[str, dict[str, Any]] | None = None,
    ) -> str:
        snap = self.snapshot(job_stats=job_stats, breaker_stats=breaker_stats)
        lines = [
            "# HELP ai_os_uptime_seconds Gateway uptime in seconds",
            "# TYPE ai_os_uptime_seconds gauge",
            f"ai_os_uptime_seconds {snap['uptime_seconds']}",
            "# HELP ai_os_http_requests_total Total HTTP requests handled",
            "# TYPE ai_os_http_requests_total counter",
            f"ai_os_http_requests_total {snap['http']['total_requests']}",
            "# HELP ai_os_http_errors_total Total HTTP 4xx/5xx responses",
            "# TYPE ai_os_http_errors_total counter",
            f"ai_os_http_errors_total {snap['http']['error_requests']}",
            "# HELP ai_os_http_avg_latency_ms Average HTTP latency in milliseconds",
            "# TYPE ai_os_http_avg_latency_ms gauge",
            f"ai_os_http_avg_latency_ms {snap['http']['avg_latency_ms']}",
        ]
        if snap["process_rss_mb"] is not None:
            lines.extend(
                [
                    "# HELP ai_os_process_rss_mb Process resident set size in MB",
                    "# TYPE ai_os_process_rss_mb gauge",
                    f"ai_os_process_rss_mb {snap['process_rss_mb']}",
                ]
            )
        for state, cnt in (job_stats or {}).items():
            lines.append(f'ai_os_jobs_count{{state="{state}"}} {cnt}')
        for svc, info in (breaker_stats or {}).items():
            is_open = 1 if info.get("state") == "OPEN" else 0
            lines.append(f'ai_os_circuit_breaker_open{{service="{svc}"}} {is_open}')
        return "\n".join(lines) + "\n"


metrics = MetricsRegistry()
