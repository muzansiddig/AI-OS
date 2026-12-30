"""Phase 1 Architecture Tests: ModelScheduler CircuitBreaker, LRU/TTL Cache, and Cost/Budget Ledger."""

from __future__ import annotations

import time

from app.observability.circuit_breaker import CircuitBreakerRegistry
from app.orchestration.model_scheduler import ModelScheduler


def test_model_scheduler_circuit_breaker_opens_and_fails_fast() -> None:
    cb = CircuitBreakerRegistry(failure_threshold=2, recovery_timeout_seconds=30.0)
    sched = ModelScheduler(
        ollama_base_url="http://127.0.0.1:9",
        default_timeout=0.5,
        circuit_breaker=cb,
    )

    r1 = sched.generate(agent_id="a1", system_prompt="s", user_prompt="u1", use_cache=False)
    r2 = sched.generate(agent_id="a1", system_prompt="s", user_prompt="u2", use_cache=False)
    assert r1.success is False
    assert r2.success is False
    assert cb.state("ollama") == "OPEN"

    # 3rd call must fail fast via circuit breaker without touching network
    r3 = sched.generate(agent_id="a1", system_prompt="s", user_prompt="u3", use_cache=False)
    assert r3.success is False
    assert r3.error == "ollama_circuit_open"
    assert r3.error_class == "circuit_open"
    assert r3.duration_ms == 0.0
    assert sched.stats()["circuit_breaker"] == "OPEN"


def test_model_scheduler_lru_ttl_cache_and_temperature_guard() -> None:
    calls: list[str] = []

    def _backend(agent_id: str, sys_p: str, usr_p: str) -> str:
        calls.append(f"{agent_id}:{usr_p}")
        return f"answer:{usr_p}"

    sched = ModelScheduler(
        test_backend=_backend,
        cache_max_entries=2,
        cache_ttl_seconds=0.25,
    )

    # Deterministic temperature=0.0 populates cache; second identical call hits cache
    r1 = sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p1", temperature=0.0)
    r2 = sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p1", temperature=0.0)
    assert r1.success is True and r1.cached is False
    assert r2.success is True and r2.cached is True
    assert r2.content == r1.content
    assert r2.prompt_tokens == 0 and r2.cost_usd == 0.0
    assert len(calls) == 1

    # Non-zero temperature must NOT use cache
    r3 = sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p1", temperature=0.3)
    assert r3.cached is False
    assert len(calls) == 2

    # LRU eviction: max_entries=2 -> adding p2, p3 evicts p1
    sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p2", temperature=0.0)
    sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p3", temperature=0.0)
    r_evicted = sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p1", temperature=0.0)
    assert r_evicted.cached is False

    # TTL expiration
    time.sleep(0.3)
    r_expired = sched.generate(agent_id="planner", system_prompt="sys", user_prompt="p3", temperature=0.0)
    assert r_expired.cached is False


def test_model_scheduler_cost_per_agent_per_run_and_budget_enforcement() -> None:
    backend_calls = 0

    def _backend(agent_id: str, sys_p: str, usr_p: str) -> str:
        nonlocal backend_calls
        backend_calls += 1
        return "word " * 40

    sched = ModelScheduler(
        test_backend=_backend,
        cost_per_1k_prompt_tokens=0.01,
        cost_per_1k_completion_tokens=0.03,
    )

    ra = sched.generate(
        agent_id="researcher",
        system_prompt="sys",
        user_prompt="x" * 200,
        temperature=0.0,
        run_id="run_budget_1",
        max_tokens_budget=500,
    )
    rb = sched.generate(
        agent_id="writer",
        system_prompt="sys",
        user_prompt="y" * 200,
        temperature=0.0,
        run_id="run_budget_1",
        max_tokens_budget=500,
    )
    assert ra.success is True and ra.cost_usd > 0
    assert rb.success is True and rb.cost_usd > 0

    rep = sched.cost_report(run_id="run_budget_1")
    assert "researcher" in rep["cost_per_agent"]
    assert "writer" in rep["cost_per_agent"]
    assert rep["run_usage"]["calls"] == 2
    assert rep["run_usage"]["total_tokens"] == ra.prompt_tokens + ra.completion_tokens + rb.prompt_tokens + rb.completion_tokens

    # Force budget exceeded on next non-cached prompt
    rc = sched.generate(
        agent_id="writer",
        system_prompt="sys",
        user_prompt="z" * 200,
        temperature=0.0,
        run_id="run_budget_1",
        max_tokens_budget=10,
    )
    assert rc.success is False
    assert rc.error_class == "budget_exceeded"
    assert backend_calls == 2


def test_model_scheduler_cloud_mode_uses_openai_compatible_endpoint(monkeypatch) -> None:
    from unittest.mock import MagicMock
    from app.config import settings

    monkeypatch.setattr(settings, "llm_api_key", "test-key-not-real")
    monkeypatch.setattr(settings, "llm_base_url", "https://example.invalid/v1beta/openai")
    monkeypatch.setattr(settings, "llm_model", "gemini-3.5-flash-lite")

    captured: dict[str, object] = {}

    def _fake_post(url: str, *, headers: dict, json: dict, timeout: float):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 5},
        }
        return resp

    monkeypatch.setattr("app.orchestration.model_scheduler.httpx.post", _fake_post)

    sched = ModelScheduler(max_concurrency=1, use_cloud=True)
    pf = sched.preflight_check(run_inference_probe=False)
    assert pf.ready_for_llm is True
    assert pf.source == "cloud_openai_compatible"
    assert pf.model_requested == "gemini-3.5-flash-lite"

    res = sched.generate(
        agent_id="backend_developer_agent",
        system_prompt="sys",
        user_prompt="usr",
        max_tokens=2048,
        temperature=0.0,
        json_mode=True,
        allow_network=True,
    )
    assert res.success is True
    assert res.source == "cloud_openai_compatible"
    assert res.model == "gemini-3.5-flash-lite"
    assert res.content == '{"ok": true}'
    assert captured["url"] == "https://example.invalid/v1beta/openai/chat/completions"
    assert captured["json"]["max_tokens"] == 2048  # type: ignore[index]
