"""Batch 5 verification tests: Dynamic validated ServiceRegistry (atomic reload, secret rejection,
enable/disable, live health propagation), value-level log secret scrubbing, rate-limiter
idle-bucket eviction, and expanded JSON/Prometheus metrics + OTel-compatible span hooks.
"""

from __future__ import annotations

import json
import logging
import sys
from pathlib import Path

import pytest

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.core.logger import JsonFormatter
from app.intelligence.capability_registry import capability_registry
from app.observability.metrics import MetricsRegistry, new_span_id, new_trace_id
from app.security.auth import SlidingWindowRateLimiter
from app.services.registry import ServiceRegistry, service_registry


def test_aud010_dynamic_service_registry_atomic_reload_secret_rejection_and_health(tmp_path: Path):
    cfg_v1 = tmp_path / "services_v1.json"
    cfg_v1.write_text(
        json.dumps(
            {
                "version": "2.5.0",
                "services": [
                    {
                        "name": "research_svc",
                        "port": 8201,
                        "workspace": str(tmp_path),
                        "capabilities": ["research", "synthesis"],
                        "description": "Custom research service",
                        "risk_level": "low",
                        "enabled": True,
                        "metadata": {"tier": "fast"},
                    },
                    {
                        "name": "code_svc",
                        "port": 8202,
                        "endpoint_url": "http://127.0.0.1:8202",
                        "workspace": str(tmp_path),
                        "capabilities": ["coding"],
                        "risk_level": "medium",
                        "enabled": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    reg = ServiceRegistry(config_path=cfg_v1)
    assert reg.config_version == "2.5.0"
    assert sorted(reg.list_services()) == ["code_svc", "research_svc"]

    # 1. Invalid reload (bad URL scheme) MUST fail atomically without mutating existing state
    cfg_bad_url = tmp_path / "services_bad_url.json"
    cfg_bad_url.write_text(
        json.dumps(
            {
                "version": "2.6.0-bad",
                "services": [
                    {
                        "name": "broken_svc",
                        "port": 8203,
                        "endpoint_url": "ftp://evil.example.com",
                        "workspace": str(tmp_path),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        reg.reload_from_file(cfg_bad_url)
    assert reg.config_version == "2.5.0"
    assert sorted(reg.list_services()) == ["code_svc", "research_svc"]

    # 2. Config containing secret key OR raw Bearer/API token MUST be rejected atomically
    cfg_secret = tmp_path / "services_secret.json"
    cfg_secret.write_text(
        json.dumps(
            {
                "version": "2.6.0-secret",
                "services": [
                    {
                        "name": "leaky_svc",
                        "port": 8204,
                        "workspace": str(tmp_path),
                        "metadata": {"note": "Bearer super_secret_token_99999"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="secret"):
        reg.reload_from_file(cfg_secret)
    assert reg.config_version == "2.5.0"

    # 3. Enable / disable toggle & live health tracking
    reg.set_enabled("code_svc", False)
    assert reg.has_service("code_svc") is False
    assert reg.get_service("code_svc") is None
    reg.set_enabled("code_svc", True)
    assert reg.has_service("code_svc") is True

    reg.update_health("research_svc", healthy=True, latency_ms=11.5)
    assert reg.services["research_svc"].status == "healthy"
    assert reg.services["research_svc"].metadata["last_latency_ms"] == 11.5

    # 4. Global registry live health propagates into CapabilityRegistry
    prev_status = service_registry.services["autogpt"].status
    try:
        service_registry.update_health("autogpt", healthy=True, latency_ms=8.0)
        caps = {c["entity_id"]: c for c in capability_registry.list_all() if c["entity_type"] == "service_adapter"}
        assert caps["autogpt"]["health_status"] == "available"
    finally:
        service_registry.services["autogpt"].status = prev_status


def test_aud016_logger_scrubs_secrets_in_messages_and_nested_values():
    fmt = JsonFormatter()
    rec = logging.LogRecord(
        name="ai_os.test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Upstream failed with Authorization: Bearer top_secret_bearer_123456 and sk-abcdefghijklmnop123456",
        args=(),
        exc_info=None,
    )
    rec.fields = {
        "api_key": "raw-key-value",
        "nested": {"detail": "password=my_db_password_999", "items": ["ghp_1234567890abcdef1234567890"]},
    }
    formatted = fmt.format(rec)
    assert "top_secret_bearer_123456" not in formatted
    assert "sk-abcdefghijklmnop123456" not in formatted
    assert "raw-key-value" not in formatted
    assert "my_db_password_999" not in formatted
    assert "ghp_1234567890abcdef1234567890" not in formatted
    parsed = json.loads(formatted)
    assert parsed["fields"]["api_key"] == "[REDACTED]"


def test_aud016_rate_limiter_evicts_idle_keys_and_bounds_memory():
    rl = SlidingWindowRateLimiter(max_requests=5, window_seconds=10.0, max_keys=20)
    # Burst 50 unique keys at t=100 -> bounded strictly to max_keys=20
    for i in range(50):
        allowed, _ = rl.check(f"client_{i}", now=100.0)
        assert allowed is True
    assert rl.tracked_keys() <= 20

    # After window elapses (t=120), explicit eviction clears all idle buckets
    removed = rl.evict_expired(now=120.0)
    assert removed >= 1
    assert rl.tracked_keys() == 0


def test_aud016_expanded_metrics_prometheus_and_otel_span_hook():
    m = MetricsRegistry()
    captured_spans: list[dict] = []
    m.register_span_exporter(captured_spans.append)

    m.record_http("POST", "/chat/async", 202, 14.5)
    m.record_service_call("autogpt", False, 102.0, error_class="timeout")
    m.record_job_retry("timeout")
    m.record_job_cancellation()
    span = m.record_span(
        name="dispatch.autogpt",
        trace_id=new_trace_id(),
        span_id=new_span_id(),
        duration_ms=102.0,
        status="error",
        attributes={"service": "autogpt"},
    )

    assert len(captured_spans) == 1
    assert captured_spans[0]["span_id"] == span["span_id"]

    snap = m.snapshot(
        job_stats={"QUEUED": 2, "COMPLETED": 5},
        model_stats={"total_calls": 4, "total_prompt_tokens": 300, "total_completion_tokens": 90},
        event_bus_stats={"tracked_streams": 3, "active_subscribers": 1, "dropped_events": 0},
    )
    assert snap["job_retries_total"] == 1
    assert snap["job_cancellations_total"] == 1
    assert snap["failure_classes"]["timeout"] == 2
    assert snap["spans_recorded"] == 1
    assert snap["model_scheduler"]["total_prompt_tokens"] == 300

    prom = m.to_prometheus(
        job_stats={"QUEUED": 2},
        model_stats={"total_calls": 4, "total_prompt_tokens": 300, "total_completion_tokens": 90},
    )
    assert "ai_os_job_retries_total 1" in prom
    assert "ai_os_job_cancellations_total 1" in prom
    assert 'ai_os_failures_total{error_class="timeout"} 2' in prom
    assert "ai_os_model_prompt_tokens_total 300" in prom


def test_vercel_multi_service_bindings_resolve_dynamically_at_runtime(monkeypatch):
    reg = ServiceRegistry()
    # Local default falls back to 127.0.0.1:<port>
    assert reg.get_service("autogpt").url.startswith("http://127.0.0.1:")
    assert reg.get_service("open_interpreter").url.startswith("http://127.0.0.1:")

    # Injecting Vercel runtime binding env vars resolves dynamically without recreating ServiceRegistry
    monkeypatch.setenv("AUTOGPT_URL", "https://autogpt-internal.vercel.internal/")
    monkeypatch.setenv("OPEN_INTERPRETER_URL", "https://oi-internal.vercel.internal")
    monkeypatch.setenv("BROWSER_USE_URL", "https://bu-internal.vercel.internal")
    monkeypatch.setenv("OPENHANDS_URL", "https://oh-internal.vercel.internal")
    monkeypatch.setenv("CREWAI_URL", "https://crew-internal.vercel.internal")

    assert reg.get_service("autogpt").url == "https://autogpt-internal.vercel.internal"
    assert reg.get_service("open_interpreter").url == "https://oi-internal.vercel.internal"
    assert reg.get_service("browser_use").url == "https://bu-internal.vercel.internal"
    assert reg.get_service("openhands").url == "https://oh-internal.vercel.internal"
    assert reg.get_service("crewai").url == "https://crew-internal.vercel.internal"

    # Verify vercel.json multi-services contract
    vj = json.loads((GATEWAY_DIR.parent / "vercel.json").read_text(encoding="utf-8"))
    assert "services" in vj and "functions" not in vj
    assert set(vj["services"].keys()) == {
        "gateway",
        "autogpt",
        "browser-use",
        "crewai",
        "open-interpreter",
        "openhands",
    }
    bindings = {b["service"]: b for b in vj["services"]["gateway"]["bindings"]}
    assert bindings["open-interpreter"]["env"] == "OPEN_INTERPRETER_URL"
    assert bindings["browser-use"]["env"] == "BROWSER_USE_URL"
    assert bindings["openhands"]["env"] == "OPENHANDS_URL"
    assert bindings["crewai"]["env"] == "CREWAI_URL"
    assert bindings["autogpt"]["env"] == "AUTOGPT_URL"
    assert vj["rewrites"] == [{"source": "/(.*)", "destination": {"service": "gateway"}}]
