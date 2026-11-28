"""Lightweight in-process metrics, failure classification, & OpenTelemetry-compatible span hooks (JSON + Prometheus)."""

from __future__ import annotations

import hashlib
import re
import threading
import time
import uuid
from collections import defaultdict
from typing import Any, Callable

try:
    import psutil
except Exception:
    psutil = None  # type: ignore[assignment]

SpanExporterFn = Callable[[dict[str, Any]], None]

_TRACEPARENT_RE = re.compile(
    r"^\s*([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})\s*$"
)
_HEX_RE = re.compile(r"^[0-9a-f]+$")


def new_trace_id() -> str:
    return f"tr_{uuid.uuid4().hex[:16]}"


def new_span_id() -> str:
    return f"sp_{uuid.uuid4().hex[:12]}"


def new_run_id() -> str:
    return f"run_{uuid.uuid4().hex[:14]}"


def parse_traceparent(header_value: str | None) -> tuple[str, str] | None:
    """Parse a W3C traceparent header and return (trace_id, parent_span_id) or None if invalid."""
    if not header_value or not isinstance(header_value, str):
        return None
    match = _TRACEPARENT_RE.match(header_value.lower())
    if not match:
        return None
    version, trace_hex, parent_hex, _flags = match.groups()
    if version == "ff":
        return None
    if trace_hex == "0" * 32 or parent_hex == "0" * 16:
        return None
    return trace_hex, parent_hex


def _to_w3c_hex(raw: str, length: int) -> str:
    cleaned = (raw or "").strip().lower()
    if len(cleaned) == length and _HEX_RE.match(cleaned) and set(cleaned) != {"0"}:
        return cleaned
    digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:length]
    if set(digest) == {"0"}:
        return "0" * (length - 1) + "1"
    return digest


def format_traceparent(trace_id: str, span_id: str, *, sampled: bool = True) -> str:
    """Format a valid W3C traceparent header (00-<32hex>-<16hex>-<flags>) from internal or hex IDs."""
    trace_hex = _to_w3c_hex(trace_id, 32)
    span_hex = _to_w3c_hex(span_id, 16)
    flags = "01" if sampled else "00"
    return f"00-{trace_hex}-{span_hex}-{flags}"


class MetricsRegistry:
    """Thread-safe observability metrics for HTTP, services, jobs, retries, cancellations, failure classes, and spans."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._http_counts: dict[tuple[str, str, int], int] = defaultdict(int)
        self._http_latency_sum_ms: float = 0.0
        self._http_latency_count: int = 0
        self._http_latency_max_ms: float = 0.0
        self._service_calls: dict[str, dict[str, Any]] = {}
        self._job_retries_total: int = 0
        self._job_cancellations_total: int = 0
        self._failure_classes: dict[str, int] = defaultdict(int)
        self._span_exporters: list[SpanExporterFn] = []
        self._spans_recorded: int = 0
        # Desktop visual control metrics (STRICTLY zero task_id/owner_id Prometheus labels!)
        self._desktop_active_sessions: int = 0
        self._desktop_actions_succeeded: int = 0
        self._desktop_actions_failed: int = 0
        self._desktop_stop_latency_sum_ms: float = 0.0
        self._desktop_stop_latency_count: int = 0
        self._desktop_stop_latency_max_ms: float = 0.0
        self._desktop_window_mismatch_total: int = 0
        self._desktop_permission_denied_total: int = 0
        self._desktop_session_duration_sum_s: float = 0.0
        self._desktop_session_duration_count: int = 0

    def register_span_exporter(self, exporter: SpanExporterFn) -> None:
        """Attach an optional OpenTelemetry or custom span exporter callback."""
        with self._lock:
            if exporter not in self._span_exporters:
                self._span_exporters.append(exporter)

    def clear_span_exporters(self) -> None:
        with self._lock:
            self._span_exporters.clear()

    def record_span(
        self,
        *,
        name: str,
        trace_id: str,
        span_id: str,
        duration_ms: float,
        status: str = "ok",
        parent_span_id: str | None = None,
        task_id: str | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
        error: str | None = None,
        attributes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        attrs = dict(attributes or {})
        if task_id is not None and "task_id" not in attrs:
            attrs["task_id"] = task_id
        if run_id is not None and "run_id" not in attrs:
            attrs["run_id"] = run_id
        if step_id is not None and "step_id" not in attrs:
            attrs["step_id"] = step_id
        span = {
            "name": name,
            "trace_id": trace_id,
            "span_id": span_id,
            "parent_span_id": parent_span_id,
            "task_id": task_id,
            "run_id": run_id,
            "step_id": step_id,
            "duration_ms": round(float(duration_ms), 2),
            "status": status,
            "error": error,
            "timestamp": round(time.time(), 3),
            "attributes": attrs,
        }
        with self._lock:
            self._spans_recorded += 1
            exporters = list(self._span_exporters)
        for exp in exporters:
            try:
                exp(span)
            except Exception:
                pass
        return span

    def record_http(self, method: str, path: str, status_code: int, duration_ms: float) -> None:
        with self._lock:
            self._http_counts[(method.upper(), path, int(status_code))] += 1
            self._http_latency_sum_ms += duration_ms
            self._http_latency_count += 1
            if duration_ms > self._http_latency_max_ms:
                self._http_latency_max_ms = duration_ms

    def record_service_call(
        self,
        service: str,
        success: bool,
        duration_ms: float,
        *,
        error_class: str | None = None,
    ) -> None:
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
                self._failure_classes[(error_class or "service_error").strip().lower()] += 1
            entry["latency_sum_ms"] += duration_ms
            entry["max_ms"] = max(entry["max_ms"], duration_ms)

    def record_job_retry(self, error_class: str = "retryable") -> None:
        with self._lock:
            self._job_retries_total += 1
            self._failure_classes[error_class.strip().lower() or "retryable"] += 1

    def record_job_cancellation(self) -> None:
        with self._lock:
            self._job_cancellations_total += 1

    def record_failure(self, error_class: str) -> None:
        with self._lock:
            self._failure_classes[error_class.strip().lower() or "unknown"] += 1

    # --- Desktop Visual Control Metrics (zero high-cardinality labels) ---

    def set_desktop_active_sessions(self, count: int) -> None:
        with self._lock:
            self._desktop_active_sessions = max(0, int(count))

    def record_desktop_action(self, *, succeeded: bool) -> None:
        with self._lock:
            if succeeded:
                self._desktop_actions_succeeded += 1
            else:
                self._desktop_actions_failed += 1

    def record_desktop_stop_latency(self, latency_ms: float) -> None:
        val = max(0.0, float(latency_ms))
        with self._lock:
            self._desktop_stop_latency_sum_ms += val
            self._desktop_stop_latency_count += 1
            if val > self._desktop_stop_latency_max_ms:
                self._desktop_stop_latency_max_ms = val

    def record_desktop_window_mismatch(self) -> None:
        with self._lock:
            self._desktop_window_mismatch_total += 1

    def record_desktop_permission_denied(self) -> None:
        with self._lock:
            self._desktop_permission_denied_total += 1

    def record_desktop_session_duration(self, duration_seconds: float) -> None:
        val = max(0.0, float(duration_seconds))
        with self._lock:
            self._desktop_session_duration_sum_s += val
            self._desktop_session_duration_count += 1

    def snapshot(
        self,
        *,
        job_stats: dict[str, int] | None = None,
        breaker_stats: dict[str, dict[str, Any]] | None = None,
        model_stats: dict[str, Any] | None = None,
        event_bus_stats: dict[str, int] | None = None,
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
            retries_total = self._job_retries_total
            cancels_total = self._job_cancellations_total
            failure_classes = dict(self._failure_classes)
            spans_total = self._spans_recorded
            desktop_view = {
                "active_sessions": self._desktop_active_sessions,
                "actions_succeeded": self._desktop_actions_succeeded,
                "actions_failed": self._desktop_actions_failed,
                "stop_latency_avg_ms": (
                    round(self._desktop_stop_latency_sum_ms / self._desktop_stop_latency_count, 3)
                    if self._desktop_stop_latency_count
                    else 0.0
                ),
                "stop_latency_max_ms": round(self._desktop_stop_latency_max_ms, 3),
                "stop_count": self._desktop_stop_latency_count,
                "window_mismatch_total": self._desktop_window_mismatch_total,
                "permission_denied_total": self._desktop_permission_denied_total,
                "session_duration_avg_seconds": (
                    round(self._desktop_session_duration_sum_s / self._desktop_session_duration_count, 3)
                    if self._desktop_session_duration_count
                    else 0.0
                ),
            }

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
            "job_retries_total": retries_total,
            "job_cancellations_total": cancels_total,
            "failure_classes": failure_classes,
            "circuit_breakers": breaker_stats or {},
            "model_scheduler": model_stats or {},
            "event_bus": event_bus_stats or {},
            "spans_recorded": spans_total,
            "desktop": desktop_view,
        }

    def to_prometheus(
        self,
        *,
        job_stats: dict[str, int] | None = None,
        breaker_stats: dict[str, dict[str, Any]] | None = None,
        model_stats: dict[str, Any] | None = None,
        event_bus_stats: dict[str, int] | None = None,
    ) -> str:
        snap = self.snapshot(
            job_stats=job_stats,
            breaker_stats=breaker_stats,
            model_stats=model_stats,
            event_bus_stats=event_bus_stats,
        )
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
            "# HELP ai_os_job_retries_total Total job retries scheduled",
            "# TYPE ai_os_job_retries_total counter",
            f"ai_os_job_retries_total {snap['job_retries_total']}",
            "# HELP ai_os_job_cancellations_total Total jobs cancelled",
            "# TYPE ai_os_job_cancellations_total counter",
            f"ai_os_job_cancellations_total {snap['job_cancellations_total']}",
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
        for fcls, cnt in snap["failure_classes"].items():
            safe_cls = str(fcls).replace('"', "")
            lines.append(f'ai_os_failures_total{{error_class="{safe_cls}"}} {cnt}')
        for svc, info in (breaker_stats or {}).items():
            is_open = 1 if info.get("state") == "OPEN" else 0
            lines.append(f'ai_os_circuit_breaker_open{{service="{svc}"}} {is_open}')
        if model_stats:
            lines.append(f"ai_os_model_calls_total {int(model_stats.get('total_calls', 0))}")
            lines.append(f"ai_os_model_prompt_tokens_total {int(model_stats.get('total_prompt_tokens', 0))}")
            lines.append(f"ai_os_model_completion_tokens_total {int(model_stats.get('total_completion_tokens', 0))}")
        desk = snap.get("desktop") or {}
        lines.extend(
            [
                "# HELP ai_os_desktop_active_sessions Currently active desktop control sessions",
                "# TYPE ai_os_desktop_active_sessions gauge",
                f"ai_os_desktop_active_sessions {int(desk.get('active_sessions', 0))}",
                "# HELP ai_os_desktop_actions_total Desktop automation actions by outcome",
                "# TYPE ai_os_desktop_actions_total counter",
                f'ai_os_desktop_actions_total{{outcome="succeeded"}} {int(desk.get("actions_succeeded", 0))}',
                f'ai_os_desktop_actions_total{{outcome="failed"}} {int(desk.get("actions_failed", 0))}',
                "# HELP ai_os_desktop_stop_latency_ms_avg Average E-Stop latency in milliseconds",
                "# TYPE ai_os_desktop_stop_latency_ms_avg gauge",
                f"ai_os_desktop_stop_latency_ms_avg {float(desk.get('stop_latency_avg_ms', 0.0))}",
                "# HELP ai_os_desktop_stop_latency_ms_max Max E-Stop latency in milliseconds",
                "# TYPE ai_os_desktop_stop_latency_ms_max gauge",
                f"ai_os_desktop_stop_latency_ms_max {float(desk.get('stop_latency_max_ms', 0.0))}",
                "# HELP ai_os_desktop_window_mismatch_total Unexpected window mismatch events",
                "# TYPE ai_os_desktop_window_mismatch_total counter",
                f"ai_os_desktop_window_mismatch_total {int(desk.get('window_mismatch_total', 0))}",
                "# HELP ai_os_desktop_permission_denied_total Desktop permission denied events",
                "# TYPE ai_os_desktop_permission_denied_total counter",
                f"ai_os_desktop_permission_denied_total {int(desk.get('permission_denied_total', 0))}",
                "# HELP ai_os_desktop_session_duration_seconds_avg Average desktop session duration in seconds",
                "# TYPE ai_os_desktop_session_duration_seconds_avg gauge",
                f"ai_os_desktop_session_duration_seconds_avg {float(desk.get('session_duration_avg_seconds', 0.0))}",
            ]
        )
        return "\n".join(lines) + "\n"


metrics = MetricsRegistry()
