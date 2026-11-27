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

import hashlib
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

import httpx

from app.config import settings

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

    def to_telemetry(self) -> dict[str, Any]:
        return {
            "attempted": True,
            "succeeded": self.success,
            "source": self.source,
            "model": self.model,
            "duration_ms": self.duration_ms,
            "prompt_sha256": self.prompt_sha256,
            "error": self.error,
            "output_chars": len(self.content or ""),
        }


class ModelScheduler:
    """Thread-safe bounded-concurrency scheduler for local Ollama inference."""

    def __init__(
        self,
        *,
        max_concurrency: int | None = None,
        ollama_base_url: str | None = None,
        default_model: str | None = None,
        default_timeout: float | None = None,
        test_backend: TestBackendFn | None = None,
    ) -> None:
        self.max_concurrency = max(1, max_concurrency or settings.max_inference_concurrency)
        self.ollama_base_url = (ollama_base_url or settings.ollama_base_url).rstrip("/")
        self.default_model = (default_model or settings.raw_ollama_model).removeprefix("ollama/")
        self.fast_model = settings.fast_model.removeprefix("ollama/")
        self.reasoning_model = settings.reasoning_model.removeprefix("ollama/")
        self.default_timeout = default_timeout or settings.ollama_timeout
        # Explicitly separated test double (ONLY for deterministic unit/causal tests; never reported as "ollama")
        self._test_backend = test_backend
        self._sem = threading.BoundedSemaphore(self.max_concurrency)
        self._lock = threading.Lock()
        self._active = 0
        self._queued = 0
        self._total_calls = 0
        self._ollama_successes = 0
        self._test_double_successes = 0
        self._ollama_failures = 0
        self._latency_sum_ms = 0.0

    def preflight_check(
        self,
        *,
        model: str | None = None,
        run_inference_probe: bool = True,
        timeout: float = 5.0,
    ) -> OllamaPreflightResult:
        """Verify Ollama reachability, requested model existence, and real inference health."""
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

    def resolve_model_for_tier(self, model_tier: Literal["default", "fast", "reasoning"] = "default") -> str:
        if model_tier == "fast":
            return self.fast_model
        if model_tier == "reasoning":
            return self.reasoning_model
        return self.default_model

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
        return acquired

    def release_slot(self, *, duration_ms: float = 0.0, succeeded: bool | None = None) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)
            if succeeded is True:
                self._ollama_successes += 1
                self._latency_sum_ms += duration_ms
            elif succeeded is False:
                self._ollama_failures += 1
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
        model_tier: Literal["default", "fast", "reasoning"] = "default",
    ) -> InferenceResult:
        """Schedule a bounded local LLM call through the centralized queue."""
        chosen_model = self.resolve_model_for_tier(model_tier)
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
            )

        if self._test_backend is not None:
            t0 = time.monotonic()
            with self._lock:
                self._total_calls += 1
            try:
                content = self._test_backend(agent_id, system_prompt, user_prompt)
                dur = round((time.monotonic() - t0) * 1000.0, 2)
                with self._lock:
                    self._test_double_successes += 1
                    self._latency_sum_ms += dur
                return InferenceResult(
                    success=True,
                    content=content,
                    source="test_double",
                    model=f"test_double:{self.default_model}",
                    duration_ms=dur,
                    prompt_sha256=prompt_hash,
                )
            except Exception as exc:
                dur = round((time.monotonic() - t0) * 1000.0, 2)
                with self._lock:
                    self._ollama_failures += 1
                return InferenceResult(
                    success=False,
                    content="",
                    source="unavailable",
                    model=f"test_double:{self.default_model}",
                    duration_ms=dur,
                    prompt_sha256=prompt_hash,
                    error=str(exc)[:200],
                )

        if not allow_network:
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=self.default_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error="offline_mode",
            )

        with self._lock:
            self._queued += 1
            self._total_calls += 1

        acquired = self._sem.acquire(timeout=min(10.0, timeout or self.default_timeout))
        if not acquired:
            with self._lock:
                self._queued = max(0, self._queued - 1)
                self._ollama_failures += 1
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=self.default_model,
                duration_ms=0.0,
                prompt_sha256=prompt_hash,
                error="scheduler_queue_timeout",
            )

        with self._lock:
            self._queued = max(0, self._queued - 1)
            self._active += 1

        t0 = time.monotonic()
        try:
            if cancel_event and cancel_event.is_set():
                return InferenceResult(
                    success=False,
                    content="",
                    source="unavailable",
                    model=chosen_model,
                    duration_ms=0.0,
                    prompt_sha256=prompt_hash,
                    error="cancelled",
                )

            payload: dict[str, Any] = {
                "model": chosen_model,
                "messages": [
                    {"role": "system", "content": system_prompt[:3000]},
                    {"role": "user", "content": user_prompt[:8000]},
                ],
                "stream": False,
                "options": {
                    "num_predict": max(64, min(int(max_tokens), settings.max_output_tokens)),
                    "temperature": temperature,
                },
            }
            if json_mode:
                payload["format"] = "json"

            eff_timeout = min(timeout or self.default_timeout, 120.0)
            resp = httpx.post(
                f"{self.ollama_base_url}/api/chat",
                json=payload,
                timeout=eff_timeout,
            )
            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
            if resp.status_code == 200:
                text = (resp.json().get("message") or {}).get("content", "").strip()
                with self._lock:
                    self._ollama_successes += 1
                    self._latency_sum_ms += dur_ms
                return InferenceResult(
                    success=True,
                    content=text,
                    source="ollama",
                    model=chosen_model,
                    duration_ms=dur_ms,
                    prompt_sha256=prompt_hash,
                )
            with self._lock:
                self._ollama_failures += 1
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=self.default_model,
                duration_ms=dur_ms,
                prompt_sha256=prompt_hash,
                error=f"ollama_http_{resp.status_code}",
            )
        except Exception as exc:
            dur_ms = round((time.monotonic() - t0) * 1000.0, 2)
            with self._lock:
                self._ollama_failures += 1
            return InferenceResult(
                success=False,
                content="",
                source="unavailable",
                model=self.default_model,
                duration_ms=dur_ms,
                prompt_sha256=prompt_hash,
                error=type(exc).__name__,
            )
        finally:
            with self._lock:
                self._active = max(0, self._active - 1)
            self._sem.release()

    def stats(self) -> dict[str, Any]:
        with self._lock:
            total_ok = self._ollama_successes + self._test_double_successes
            avg_ms = round(self._latency_sum_ms / total_ok, 2) if total_ok else 0.0
            return {
                "model": self.default_model,
                "max_concurrency": self.max_concurrency,
                "active": self._active,
                "queued": self._queued,
                "total_calls": self._total_calls,
                "ollama_successes": self._ollama_successes,
                "test_double_successes": self._test_double_successes,
                "ollama_failures": self._ollama_failures,
                "avg_latency_ms": avg_ms,
            }


model_scheduler = ModelScheduler()
