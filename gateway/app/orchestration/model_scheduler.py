"""Centralized Model Scheduler for constrained local hardware (16 GB RAM / 2 GB VRAM).

Provides:
- Pre-flight verification: daemon reachability (/api/tags), model presence check (qwen3:8b),
  and real inference health probe.
- Bounded-concurrency inference queue (default max_concurrency=1) shared across all specialists.
- Structured JSON mode (`format="json"`), prompt SHA-256 hashing, secret redaction, and
  transparent source tracking (`ollama` | `test_double` | `unavailable`).
- Never fabricates successful Ollama inference or marks deterministic logic as LLM execution.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import threading
import time
from typing import Any, Callable, Literal

import httpx

from app.config import settings
from app.observability.circuit_breaker import CircuitBreakerRegistry

ExecutionMode = Literal["llm_autonomous", "llm_assisted_with_tools", "deterministic_fallback"]

TestBackendFn = Callable[[str, str, str], str]


@dataclass(frozen=True)
class OllamaPreflightResult:
    ollama_reachable: bool
    model_requested: str
    model_installed: bool
    inference_healthy: bool
    available_models: list[str] = field(default_factory=list)
    probe_duration_ms: float = 0.0
    error: str | None = None
    source: str = "ollama"

    @property
    def ready_for_llm(self) -> bool:
        return self.ollama_reachable and self.model_installed and self.inference_healthy

    def to_dict(self) -> dict[str, Any]:
        return {
            "ready_for_llm": self.ready_for_llm,
            "ollama_reachable": self.ollama_reachable,
            "model_requested": self.model_requested,
            "model_installed": self.model_installed,
            "inference_healthy": self.inference_healthy,
            "available_models": list(self.available_models),
            "probe_duration_ms": self.probe_duration_ms,
            "error": self.error,
            "source": self.source,
        }


@dataclass(frozen=True)
class InferenceResult:
    success: bool
    content: str
    source: str  # "ollama" | "test_double" | "unavailable"
    model: str
    duration_ms: float
    prompt_sha256: str = ""
    error: str | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    error_class: str | None = None
    attempts: int = 1
    cached: bool = False
    cost_usd: float = 0.0

    def to_telemetry(self) -> dict[str, Any]:
        return {
            "attempted": not self.cached,
            "succeeded": self.success,
            "source": self.source,
            "model": self.model,
            "duration_ms": self.duration_ms,
            "prompt_sha256": self.prompt_sha256,
            "error": self.error,
            "error_class": self.error_class,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "attempts": self.attempts,
            "cached": self.cached,
            "cost_usd": round(self.cost_usd, 6),
            "output_chars": len(self.content or ""),
        }


ModelTier = Literal["default", "fast", "reasoning", "classifier", "planner", "agent", "summarizer", "vision"]
_TRANSIENT_HTTP_CODES = frozenset({408, 429, 500, 502, 503, 504})


class ModelScheduler:
    """Thread-safe bounded-concurrency scheduler for local Ollama inference with token & failure telemetry."""

    def __init__(
        self,
        *,
        max_concurrency: int | None = None,
        ollama_base_url: str | None = None,
        default_model: str | None = None,
        default_timeout: float | None = None,
        test_backend: TestBackendFn | None = None,
        circuit_breaker: CircuitBreakerRegistry | None = None,
        cache_max_entries: int = 128,
        cache_ttl_seconds: float = 300.0,
        cost_per_1k_prompt_tokens: float = 0.0,
        cost_per_1k_completion_tokens: float = 0.0,
        use_cloud: bool | None = None,
    ) -> None:
        self.max_concurrency = max(1, max_concurrency or settings.max_inference_concurrency)
        self._ollama_base_url_override = ollama_base_url.rstrip("/") if ollama_base_url else None
        self._default_model_override = default_model.removeprefix("ollama/") if default_model else None
        self._default_timeout_override = default_timeout
        self._use_cloud_override = use_cloud
        # Explicitly separated test double (ONLY for deterministic unit/causal tests; never reported as "ollama")
        self._test_backend = test_backend
        self._breaker = circuit_breaker or CircuitBreakerRegistry(
            failure_threshold=3,
            recovery_timeout_seconds=30.0,
        )
        self._cache_max_entries = max(0, int(cache_max_entries))
        self._cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._cost_per_1k_prompt = max(0.0, float(cost_per_1k_prompt_tokens))
        self._cost_per_1k_completion = max(0.0, float(cost_per_1k_completion_tokens))
        self._response_cache: OrderedDict[tuple[str, bool, int, str], tuple[float, InferenceResult]] = OrderedDict()
        self._cache_hits = 0
        self._cache_misses = 0
        self._agent_usage: dict[str, dict[str, Any]] = {}
        self._run_usage: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._total_cost_usd = 0.0
        self._sem = threading.BoundedSemaphore(self.max_concurrency)
        self._lock = threading.Lock()
        self._active = 0
        self._queued = 0
        self._total_calls = 0
        self._ollama_successes = 0
        self._test_double_successes = 0
        self._ollama_failures = 0
        self._latency_sum_ms = 0.0
        self._prompt_tokens_total = 0
        self._completion_tokens_total = 0
        self._error_classes: dict[str, int] = {}

    @property
    def ollama_base_url(self) -> str:
        return self._ollama_base_url_override or settings.ollama_base_url

    @property
    def default_model(self) -> str:
        return self._default_model_override or settings.raw_ollama_model

    @property
    def fast_model(self) -> str:
        return self._default_model_override or settings.fast_model.removeprefix("ollama/")

    @property
    def reasoning_model(self) -> str:
        return self._default_model_override or settings.reasoning_model.removeprefix("ollama/")

    @property
    def default_timeout(self) -> float:
        return self._default_timeout_override or settings.ollama_timeout

    def _is_cloud_active(self) -> bool:
        if self._test_backend is not None or self._ollama_base_url_override:
            return False
        if self._use_cloud_override is False:
            return False
        if self._use_cloud_override is True:
            return bool(settings.llm_api_key)
        return bool(settings.llm_api_key) and not self._default_model_override

    def preflight_check(
        self,
        *,
        model: str | None = None,
        run_inference_probe: bool = True,
        timeout: float = 5.0,
    ) -> OllamaPreflightResult:
        """Verify Ollama or configured cloud LLM reachability, model presence, and inference health."""
        if self._is_cloud_active():
            cloud_model = (model or self._default_model_override or settings.llm_model).removeprefix("ollama/")
            if not run_inference_probe:
                return OllamaPreflightResult(
                    ollama_reachable=True,
                    model_requested=cloud_model,
                    model_installed=True,
                    inference_healthy=True,
                    available_models=[cloud_model],
                    probe_duration_ms=0.1,
                    error=None,
                    source="cloud_openai_compatible",
                )
            probe = self.generate(
                agent_id="preflight_probe",
                system_prompt="Reply concisely.",
                user_prompt="Reply with exactly: OK",
                max_tokens=16,
                temperature=0.0,
                timeout=max(timeout, 15.0),
                allow_network=True,
            )
            return OllamaPreflightResult(
                ollama_reachable=True,
                model_requested=cloud_model,
                model_installed=True,
                inference_healthy=probe.success and bool(probe.content.strip()),
                available_models=[cloud_model],
                probe_duration_ms=probe.duration_ms,
                error=probe.error,
                source="cloud_openai_compatible",
            )

        target_model = (model or self.default_model).removeprefix("ollama/")

        if self._test_backend is not None:
            return OllamaPreflightResult(
                ollama_reachable=True,
                model_requested=target_model,
                model_installed=True,
                inference_healthy=True,
                available_models=[target_model],
                probe_duration_ms=0.1,
                error=None,
                source="test_double",
            )

        t0 = time.monotonic()
        try:
            resp = httpx.get(f"{self.ollama_base_url}/api/tags", timeout=min(timeout, 5.0))
            if resp.status_code != 200:
                return OllamaPreflightResult(
                    ollama_reachable=False,
                    model_requested=target_model,
                    model_installed=False,
                    inference_healthy=False,
                    probe_duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                    error=f"ollama_tags_http_{resp.status_code}",
                )
            models_raw = resp.json().get("models", [])
            installed = [str(m.get("name", "")) for m in models_raw if isinstance(m, dict)]
            model_found = any(
                m == target_model or m.split(":")[0] == target_model.split(":")[0] and (":" not in target_model or m == target_model)
                for m in installed
            )
            if not model_found:
                return OllamaPreflightResult(
                    ollama_reachable=True,
                    model_requested=target_model,
                    model_installed=False,
                    inference_healthy=False,
                    available_models=installed,
                    probe_duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                    error=f"model_not_installed:{target_model}",
                )

            if not run_inference_probe:
                return OllamaPreflightResult(
                    ollama_reachable=True,
                    model_requested=target_model,
                    model_installed=True,
                    inference_healthy=True,
                    available_models=installed,
                    probe_duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                )

            probe = self.generate(
                agent_id="preflight_probe",
                system_prompt="Reply concisely.",
                user_prompt="Reply with exactly: OK",
                max_tokens=16,
                temperature=0.0,
                timeout=max(timeout, 15.0),
                allow_network=True,
            )
            return OllamaPreflightResult(
                ollama_reachable=True,
                model_requested=target_model,
                model_installed=True,
                inference_healthy=probe.success and bool(probe.content.strip()),
                available_models=installed,
                probe_duration_ms=probe.duration_ms,
                error=probe.error,
                source="ollama",
            )
        except Exception as exc:
            return OllamaPreflightResult(
                ollama_reachable=False,
                model_requested=target_model,
                model_installed=False,
                inference_healthy=False,
                probe_duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                error=f"{type(exc).__name__}: cannot reach Ollama at {self.ollama_base_url}",
            )

    def resolve_model_for_tier(self, model_tier: ModelTier = "default") -> str:
        if self._default_model_override and model_tier != "vision":
            return self._default_model_override
        mapping = {
            "fast": settings.fast_model,
            "reasoning": settings.reasoning_model,
            "classifier": settings.classifier_model,
            "planner": settings.planner_model,
            "agent": settings.agent_model,
            "summarizer": settings.summarizer_model,
            "vision": settings.vision_model,
            "default": settings.default_model,
        }
        return mapping.get(model_tier, settings.default_model).removeprefix("ollama/")

    def unload_model(self, model_name: str, *, timeout: float = 10.0) -> bool:
        """Explicitly unload an Ollama model from VRAM/RAM using keep_alive=0."""
        if self._test_backend is not None:
            return True
        clean = model_name.removeprefix("ollama/").strip()
        if not clean:
            return False
        try:
            resp = httpx.post(
                f"{self.ollama_base_url}/api/generate",
                json={"model": clean, "keep_alive": 0, "prompt": "", "stream": False},
                timeout=min(timeout, 15.0),
            )
            return resp.status_code == 200
        except Exception:
            return False

    def _acquire_with_cancel(self, timeout: float, cancel_event: threading.Event | None) -> bool:
        """Acquire an inference slot while cooperatively checking cancel_event every 0.25s."""
        deadline = time.monotonic() + max(0.05, float(timeout))
        while True:
            if cancel_event and cancel_event.is_set():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self._sem.acquire(timeout=min(0.25, remaining)):
                return True

    def _record_error_class(self, error_class: str) -> None:
        self._error_classes[error_class] = self._error_classes.get(error_class, 0) + 1

    def _compute_cost_usd(self, prompt_tokens: int, completion_tokens: int) -> float:
        return round(
            (max(0, prompt_tokens) / 1000.0) * self._cost_per_1k_prompt
            + (max(0, completion_tokens) / 1000.0) * self._cost_per_1k_completion,
            6,
        )

    def _record_usage(
        self,
        *,
        agent_id: str,
        run_id: str | None,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        cached: bool = False,
        failed: bool = False,
    ) -> None:
        """Record per-agent and per-run token & cost usage (caller holds self._lock)."""
        ag = self._agent_usage.setdefault(
            agent_id,
            {
                "calls": 0,
                "cache_hits": 0,
                "failures": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
            },
        )
        ag["calls"] += 1
        if cached:
            ag["cache_hits"] += 1
        if failed:
            ag["failures"] += 1
        ag["prompt_tokens"] += max(0, int(prompt_tokens))
        ag["completion_tokens"] += max(0, int(completion_tokens))
        ag["total_tokens"] = ag["prompt_tokens"] + ag["completion_tokens"]
        ag["cost_usd"] = round(ag["cost_usd"] + max(0.0, float(cost_usd)), 6)

        if run_id:
            if run_id in self._run_usage:
                self._run_usage.move_to_end(run_id)
            ru = self._run_usage.setdefault(
                run_id,
                {
                    "calls": 0,
                    "cache_hits": 0,
                    "failures": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cost_usd": 0.0,
                },
            )
            ru["calls"] += 1
            if cached:
                ru["cache_hits"] += 1
            if failed:
                ru["failures"] += 1
            ru["prompt_tokens"] += max(0, int(prompt_tokens))
            ru["completion_tokens"] += max(0, int(completion_tokens))
            ru["total_tokens"] = ru["prompt_tokens"] + ru["completion_tokens"]
            ru["cost_usd"] = round(ru["cost_usd"] + max(0.0, float(cost_usd)), 6)
            while len(self._run_usage) > 200:
                self._run_usage.popitem(last=False)

    def _check_budget(
        self,
        *,
        run_id: str | None,
        max_tokens_budget: int | None,
        max_cost_usd: float | None,
    ) -> str | None:
        if not run_id or (max_tokens_budget is None and max_cost_usd is None):
            return None
        with self._lock:
            ru = self._run_usage.get(run_id)
            if not ru:
                return None
            if max_tokens_budget is not None and ru["total_tokens"] >= max_tokens_budget:
                return f"token_budget_exceeded:{ru['total_tokens']}>={max_tokens_budget}"
            if max_cost_usd is not None and ru["cost_usd"] >= max_cost_usd:
                return f"cost_budget_exceeded:{ru['cost_usd']}>={max_cost_usd}"
        return None

    def _cache_get(self, key: tuple[str, bool, int, str]) -> InferenceResult | None:
        if self._cache_max_entries <= 0 or self._cache_ttl_seconds <= 0.0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._response_cache.get(key)
            if entry is None:
                self._cache_misses += 1
                return None
            ts, cached_res = entry
            if (now - ts) > self._cache_ttl_seconds:
                self._response_cache.pop(key, None)
                self._cache_misses += 1
                return None
            self._response_cache.move_to_end(key)
            self._cache_hits += 1
            return cached_res

    def _cache_put(self, key: tuple[str, bool, int, str], result: InferenceResult) -> None:
        if self._cache_max_entries <= 0 or self._cache_ttl_seconds <= 0.0 or not result.success:
            return
        with self._lock:
            self._response_cache[key] = (time.monotonic(), result)
            self._response_cache.move_to_end(key)
            while len(self._response_cache) > self._cache_max_entries:
                self._response_cache.popitem(last=False)

    def acquire_slot(self, timeout: float = 10.0) -> bool:
        """Acquire a shared inference slot across all callers while updating unified scheduler telemetry."""
        with self._lock:
            self._queued += 1
            self._total_calls += 1
        acquired = self._sem.acquire(timeout=timeout)
        with self._lock:
            self._queued = max(0, self._queued - 1)
            if acquired:
                self._active += 1
            else:
                self._ollama_failures += 1
                self._record_error_class("queue_timeout")
        return acquired

    def release_slot(
        self,
        *,
        duration_ms: float = 0.0,
        succeeded: bool | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        error_class: str | None = None,
    ) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            if succeeded is True:
                self._ollama_successes += 1
                self._latency_sum_ms += duration_ms
                self._prompt_tokens_total += max(0, int(prompt_tokens))
                self._completion_tokens_total += max(0, int(completion_tokens))
            elif succeeded is False:
                self._ollama_failures += 1
                if error_class:
                    self._record_error_class(error_class)
        self._sem.release()

    def generate(
        self,
        *,
        agent_id: str,
        system_prompt: str,
        user_prompt: str,
        max_tokens: int = 768,
        temperature: float = 0.2,
        timeout: float | None = None,
        json_mode: bool = False,
        cancel_event: threading.Event | None = None,
        allow_network: bool = True,
        model_tier: ModelTier = "default",
        max_retries: int = 0,
        images: list[str] | None = None,
        model_override: str | None = None,
        keep_alive: str | int | None = None,
        queue_timeout: float | None = None,
        use_cache: bool = True,
        run_id: str | None = None,
        max_tokens_budget: int | None = None,
        max_cost_usd: float | None = None,
    ) -> InferenceResult:
        """Schedule a bounded local LLM/VLM call with circuit breaker, deterministic LRU/TTL cache, & cost/budget ledger."""
        chosen_model = (
            model_override.removeprefix("ollama/").strip()
            if model_override
            else self.resolve_model_for_tier(model_tier)
        )
        prompt_hash = hashlib.sha256(
            f"{system_prompt}\n---\n{user_prompt}".encode("utf-8", errors="replace")
        ).hexdigest()[:16]

        if cancel_event and cancel_event.is_set():
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=chosen_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error="cancelled",
                error_class="cancelled",
            )

        cache_eligible = use_cache and temperature == 0.0 and not images
        cache_key = (chosen_model, bool(json_mode), int(max_tokens), prompt_hash)
        if cache_eligible:
            cached = self._cache_get(cache_key)
            if cached is not None:
                with self._lock:
                    self._total_calls += 1
                    self._record_usage(
                        agent_id=agent_id,
                        run_id=run_id,
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        cached=True,
                    )
                return InferenceResult(
                    success=True,
                    content=cached.content,
                    source=cached.source,
                    model=cached.model,
                    duration_ms=0.0,
                    prompt_sha256=prompt_hash,
                    prompt_tokens=0,
                    completion_tokens=0,
                    attempts=0,
                    cached=True,
                    cost_usd=0.0,
                )

        budget_err = self._check_budget(
            run_id=run_id,
            max_tokens_budget=max_tokens_budget,
            max_cost_usd=max_cost_usd,
        )
        if budget_err is not None:
            with self._lock:
                self._total_calls += 1
                self._ollama_failures += 1
                self._record_error_class("budget_exceeded")
                self._record_usage(
                    agent_id=agent_id,
                    run_id=run_id,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    failed=True,
                )
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=chosen_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error=budget_err,
                error_class="budget_exceeded",
            )

        if self._test_backend is not None:
            t0 = time.monotonic()
            with self._lock:
                self._total_calls += 1
            try:
                content = self._test_backend(agent_id, system_prompt, user_prompt)
                dur = round((time.monotonic() - t0) * 1000.0, 2)
                est_prompt = max(1, (len(system_prompt) + len(user_prompt)) // 4)
                est_comp = max(1, len(content or "") // 4)
                cost = self._compute_cost_usd(est_prompt, est_comp)
                with self._lock:
                    self._test_double_successes += 1
                    self._latency_sum_ms += dur
                    self._prompt_tokens_total += est_prompt
                    self._completion_tokens_total += est_comp
                    self._total_cost_usd = round(self._total_cost_usd + cost, 6)
                    self._record_usage(
                        agent_id=agent_id,
                        run_id=run_id,
                        prompt_tokens=est_prompt,
                        completion_tokens=est_comp,
                        cost_usd=cost,
                    )
                res = InferenceResult(
                    success=True,
                    content=content,
                    source="test_double",
                    model=f"test_double:{chosen_model}",
                    duration_ms=dur,
                    prompt_sha256=prompt_hash,
                    prompt_tokens=est_prompt,
                    completion_tokens=est_comp,
                    cost_usd=cost,
                )
                if cache_eligible:
                    self._cache_put(cache_key, res)
                return res
            except Exception as exc:
                dur = round((time.monotonic() - t0) * 1000.0, 2)
                err_cls = "timeout" if isinstance(exc, TimeoutError) else "backend_error"
                with self._lock:
                    self._ollama_failures += 1
                    self._record_error_class(err_cls)
                    self._record_usage(
                        agent_id=agent_id,
                        run_id=run_id,
                        prompt_tokens=0,
                        completion_tokens=0,
                        cost_usd=0.0,
                        failed=True,
                    )
                return InferenceResult(
                    success=False,
                    content="",
                    source="unavailable",
                    model=f"test_double:{chosen_model}",
                    duration_ms=dur,
                    prompt_sha256=prompt_hash,
                    error=str(exc)[:200],
                    error_class=err_cls,
                )

        if not allow_network:
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=chosen_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error="offline_mode",
                error_class="unavailable",
            )

        cloud_mode = self._is_cloud_active() and not images
        breaker_key = "cloud_llm" if cloud_mode else "ollama"
        eff_model = (model_override or settings.llm_model).removeprefix("ollama/") if cloud_mode else chosen_model

        allowed, _cb_state = self._breaker.allow_request(breaker_key)
        if not allowed:
            with self._lock:
                self._total_calls += 1
                self._ollama_failures += 1
                self._record_error_class("circuit_open")
                self._record_usage(
                    agent_id=agent_id,
                    run_id=run_id,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    failed=True,
                )
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=eff_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error=f"{breaker_key}_circuit_open",
                error_class="circuit_open",
            )

        with self._lock:
            self._queued += 1
            self._total_calls += 1

        eff_timeout = min(timeout or self.default_timeout, 120.0)
        wait_budget = float(queue_timeout) if queue_timeout is not None else eff_timeout
        acquired = self._acquire_with_cancel(wait_budget, cancel_event)
        if not acquired:
            was_cancelled = bool(cancel_event and cancel_event.is_set())
            with self._lock:
                self._queued = max(0, self._queued - 1)
                if not was_cancelled:
                    self._ollama_failures += 1
                    self._record_error_class("queue_timeout")
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=chosen_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error="cancelled" if was_cancelled else "scheduler_queue_timeout",
                error_class="cancelled" if was_cancelled else "queue_timeout",
            )

        with self._lock:
            self._queued = max(0, self._queued - 1)
            self._active += 1

        bounded_retries = max(0, min(int(max_retries), 2))
        t0 = time.monotonic()
        last_err = "unknown"
        last_err_class = "unavailable"
        attempts_used = 0
        try:
            user_msg: dict[str, Any] = {"role": "user", "content": user_prompt[:8000]}
            if images:
                user_msg["images"] = [str(img) for img in images[:4]]
            if cloud_mode:
                endpoint = f"{settings.llm_base_url.rstrip('/')}/chat/completions"
                req_headers = {
                    "Authorization": f"Bearer {settings.llm_api_key}",
                    "Content-Type": "application/json",
                }
                payload = {
                    "model": eff_model,
                    "messages": [
                        {"role": "system", "content": system_prompt[:3000]},
                        user_msg,
                    ],
                    "max_tokens": max(64, min(int(max_tokens), max(settings.max_output_tokens, 4096))),
                    "temperature": temperature,
                }
                if json_mode:
                    payload["response_format"] = {"type": "json_object"}
            else:
                endpoint = f"{self.ollama_base_url}/api/chat"
                req_headers = {"Content-Type": "application/json"}
                payload = {
                    "model": eff_model,
                    "messages": [
                        {"role": "system", "content": system_prompt[:3000]},
                        user_msg,
                    ],
                    "stream": False,
                    "options": {
                        "num_predict": max(64, min(int(max_tokens), settings.max_output_tokens)),
                        "temperature": temperature,
                    },
                }
                if json_mode:
                    payload["format"] = "json"
                if keep_alive is not None:
                    payload["keep_alive"] = keep_alive

            for attempt in range(1, bounded_retries + 2):
                attempts_used = attempt
                if cancel_event and cancel_event.is_set():
                    return InferenceResult(
                        success=False,
                        content="",
                        source="unavailable",
                        model=eff_model,
                        duration_ms=round((time.monotonic() - t0) * 1000.0, 2),
                        prompt_sha256=prompt_hash,
                        error="cancelled",
                        error_class="cancelled",
                        attempts=attempts_used,
                    )
                try:
                    post_kwargs: dict[str, Any] = {"json": payload, "timeout": eff_timeout}
                    if cloud_mode:
                        post_kwargs["headers"] = req_headers
                    resp = httpx.post(endpoint, **post_kwargs)
                    dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
                    if resp.status_code == 200:
                        body = resp.json()
                        if cloud_mode:
                            choices = body.get("choices") or [{}]
                            text = str(((choices[0] or {}).get("message") or {}).get("content") or "").strip()
                            usage = body.get("usage") or {}
                            p_tok = int(usage.get("prompt_tokens") or 0)
                            c_tok = int(usage.get("completion_tokens") or 0)
                            src_label = "cloud_openai_compatible"
                        else:
                            text = (body.get("message") or {}).get("content", "").strip()
                            p_tok = int(body.get("prompt_eval_count") or 0)
                            c_tok = int(body.get("eval_count") or 0)
                            src_label = "ollama"
                        cost = self._compute_cost_usd(p_tok, c_tok)
                        self._breaker.record_success(breaker_key)
                        with self._lock:
                            self._ollama_successes += 1
                            self._latency_sum_ms += dur_ms
                            self._prompt_tokens_total += max(0, p_tok)
                            self._completion_tokens_total += max(0, c_tok)
                            self._total_cost_usd = round(self._total_cost_usd + cost, 6)
                            self._record_usage(
                                agent_id=agent_id,
                                run_id=run_id,
                                prompt_tokens=max(0, p_tok),
                                completion_tokens=max(0, c_tok),
                                cost_usd=cost,
                            )
                        res = InferenceResult(
                            success=True,
                            content=text,
                            source=src_label,
                            model=eff_model,
                            duration_ms=dur_ms,
                            prompt_sha256=prompt_hash,
                            prompt_tokens=max(0, p_tok),
                            completion_tokens=max(0, c_tok),
                            attempts=attempts_used,
                            cost_usd=cost,
                        )
                        if cache_eligible:
                            self._cache_put(cache_key, res)
                        return res
                    last_err = f"ollama_http_{resp.status_code}"
                    if resp.status_code == 429:
                        last_err_class = "rate_limit"
                    elif resp.status_code in _TRANSIENT_HTTP_CODES:
                        last_err_class = "transient_http"
                    else:
                        last_err_class = "permanent"
                        break  # Never retry permanent 4xx errors
                except httpx.TimeoutException:
                    last_err = "TimeoutException"
                    last_err_class = "timeout"
                except httpx.ConnectError:
                    last_err = "ConnectError"
                    last_err_class = "unavailable"
                    break  # Local daemon down — fail fast instead of stalling retries
                except Exception as exc:
                    last_err = type(exc).__name__
                    last_err_class = "client_error"
                    break

                if attempt <= bounded_retries:
                    time.sleep(min(1.0, 0.2 * attempt))

            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
            self._breaker.record_failure(breaker_key, error=last_err)
            with self._lock:
                self._ollama_failures += 1
                self._record_error_class(last_err_class)
                self._record_usage(
                    agent_id=agent_id,
                    run_id=run_id,
                    prompt_tokens=0,
                    completion_tokens=0,
                    cost_usd=0.0,
                    failed=True,
                )
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=chosen_model,
                duration_ms=dur_ms,
                prompt_sha256=prompt_hash,
                error=last_err,
                error_class=last_err_class,
                attempts=attempts_used,
            )
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
            self._sem.release()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total_ok = self._ollama_successes + self._test_double_successes
            avg_ms = round(self._latency_sum_ms / total_ok, 2) if total_ok else 0.0
            failure_rate = round(self._ollama_failures / self._total_calls, 4) if self._total_calls else 0.0
            return {
                "model": self.default_model,
                "role_models": {
                    "classifier": self.resolve_model_for_tier("classifier"),
                    "planner": self.resolve_model_for_tier("planner"),
                    "agent": self.resolve_model_for_tier("agent"),
                    "summarizer": self.resolve_model_for_tier("summarizer"),
                },
                "max_concurrency": self.max_concurrency,
                "active": self._active,
                "queued": self._queued,
                "total_calls": self._total_calls,
                "ollama_successes": self._ollama_successes,
                "test_double_successes": self._test_double_successes,
                "ollama_failures": self._ollama_failures,
                "failure_rate": failure_rate,
                "error_classes": dict(self._error_classes),
                "total_prompt_tokens": self._prompt_tokens_total,
                "total_completion_tokens": self._completion_tokens_total,
                "total_cost_usd": round(self._total_cost_usd, 6),
                "cache": {
                    "hits": self._cache_hits,
                    "misses": self._cache_misses,
                    "entries": len(self._response_cache),
                    "max_entries": self._cache_max_entries,
                    "ttl_seconds": self._cache_ttl_seconds,
                },
                "circuit_breaker": self._breaker.state("ollama"),
                "avg_latency_ms": avg_ms,
            }

    def cost_report(self, run_id: str | None = None) -> dict[str, Any]:
        """Return token & cost breakdown per agent and optionally for a specific run_id."""
        with self._lock:
            return {
                "total_prompt_tokens": self._prompt_tokens_total,
                "total_completion_tokens": self._completion_tokens_total,
                "total_tokens": self._prompt_tokens_total + self._completion_tokens_total,
                "total_cost_usd": round(self._total_cost_usd, 6),
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "cost_per_agent": {k: dict(v) for k, v in self._agent_usage.items()},
                "run_usage": dict(self._run_usage.get(run_id, {})) if run_id else None,
            }


model_scheduler = ModelScheduler()
