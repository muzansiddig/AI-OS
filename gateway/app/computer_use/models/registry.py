"""Local Model Capability Registry — tracks memory, tasks, vision/tool support, speed, and benchmarks.

Separates OCR, reasoning, fast classification, and visual grounding models instead of assuming
one general-purpose LLM is suitable for visual computer control.
"""

from __future__ import annotations

import importlib.util
import threading
import time
from typing import Any

import httpx

from app.computer_use.schemas import ModelCapabilityEntry
from app.config import settings

# Curated baseline profiles for common local Ollama & ONNX models on consumer hardware.
# Installed status and measured speed/benchmarks are populated dynamically at runtime.
_KNOWN_LOCAL_PROFILES: dict[str, dict[str, Any]] = {
    "rapidocr-onnxruntime": {
        "model_type": "ocr",
        "runtime": "onnx",
        "required_ram_gb": 0.25,
        "required_vram_gb": 0.0,
        "supported_tasks": ("ocr", "text_localization", "table_text_extraction"),
        "context_capacity": 0,
        "tool_calling_support": False,
        "vision_support": True,
        "quantization": "fp32/onnx",
    },
    "qwen2.5:1.5b": {
        "model_type": "fast",
        "runtime": "ollama",
        "required_ram_gb": 1.6,
        "required_vram_gb": 1.2,
        "supported_tasks": ("classification", "extraction", "short_summary", "json_formatting"),
        "context_capacity": 32768,
        "tool_calling_support": True,
        "vision_support": False,
        "quantization": "Q4_K_M",
    },
    "qwen2.5:3b": {
        "model_type": "fast",
        "runtime": "ollama",
        "required_ram_gb": 2.8,
        "required_vram_gb": 2.0,
        "supported_tasks": ("planning", "extraction", "tool_calling", "web_synthesis", "recovery"),
        "context_capacity": 32768,
        "tool_calling_support": True,
        "vision_support": False,
        "quantization": "Q4_K_M",
    },
    "llama3.2:latest": {
        "model_type": "fast",
        "runtime": "ollama",
        "required_ram_gb": 2.8,
        "required_vram_gb": 2.1,
        "supported_tasks": ("planning", "extraction", "tool_calling", "summarization"),
        "context_capacity": 131072,
        "tool_calling_support": True,
        "vision_support": False,
        "quantization": "Q4_K_M",
    },
    "qwen3:8b": {
        "model_type": "reasoning",
        "runtime": "ollama",
        "required_ram_gb": 6.5,
        "required_vram_gb": 5.5,
        "supported_tasks": ("reasoning", "planning", "coding", "tool_calling", "recovery", "web_synthesis"),
        "context_capacity": 32768,
        "tool_calling_support": True,
        "vision_support": False,
        "quantization": "Q4_K_M",
    },
    "moondream": {
        "model_type": "vision",
        "runtime": "ollama",
        "required_ram_gb": 2.2,
        "required_vram_gb": 1.7,
        "supported_tasks": ("visual_grounding", "screen_understanding", "dialog_interpretation"),
        "context_capacity": 2048,
        "tool_calling_support": False,
        "vision_support": True,
        "quantization": "Q4_K_M",
    },
    "qwen2.5vl:3b": {
        "model_type": "vision",
        "runtime": "ollama",
        "required_ram_gb": 4.2,
        "required_vram_gb": 3.2,
        "supported_tasks": ("visual_grounding", "ui_element_localization", "screen_understanding", "dialog_interpretation"),
        "context_capacity": 32768,
        "tool_calling_support": False,
        "vision_support": True,
        "quantization": "Q4_K_M",
    },
    "qwen2.5vl:7b": {
        "model_type": "vision",
        "runtime": "ollama",
        "required_ram_gb": 7.5,
        "required_vram_gb": 6.0,
        "supported_tasks": ("visual_grounding", "ui_element_localization", "screen_understanding", "computer_use"),
        "context_capacity": 32768,
        "tool_calling_support": False,
        "vision_support": True,
        "quantization": "Q4_K_M",
    },
}


def _infer_ollama_profile(name: str, size_bytes: int, details: dict[str, Any]) -> dict[str, Any]:
    """Infer conservative capability profile for any locally installed Ollama model not in presets."""
    low = name.strip().lower()
    base = low.split(":")[0]
    for preset_name, preset in _KNOWN_LOCAL_PROFILES.items():
        if low == preset_name or (":" not in preset_name and base == preset_name):
            out = dict(preset)
            if size_bytes > 0:
                size_gb = round(size_bytes / (1024**3), 2)
                out["required_ram_gb"] = max(out["required_ram_gb"], round(size_gb * 1.25, 2))
                out["required_vram_gb"] = max(0.5, size_gb)
            if details.get("quantization_level"):
                out["quantization"] = str(details["quantization_level"])
            return out

    size_gb = round(size_bytes / (1024**3), 2) if size_bytes > 0 else 2.5
    families = [str(f).lower() for f in (details.get("families") or [])]
    is_vision = any(tok in low for tok in ("vl", "vision", "llava", "moondream", "minicpm-v", "bakllava")) or any(
        tok in fam for fam in families for tok in ("clip", "vision", "mllama", "qwen2vl")
    )
    if is_vision:
        mtype = "vision"
        tasks: tuple[str, ...] = ("visual_grounding", "screen_understanding", "dialog_interpretation")
    elif size_gb >= 4.0:
        mtype = "reasoning"
        tasks = ("reasoning", "planning", "coding", "tool_calling", "recovery")
    else:
        mtype = "fast"
        tasks = ("classification", "extraction", "planning", "summarization")

    return {
        "model_type": mtype,
        "runtime": "ollama",
        "required_ram_gb": round(max(1.0, size_gb * 1.3), 2),
        "required_vram_gb": round(max(0.8, size_gb * 1.05), 2),
        "supported_tasks": tasks,
        "context_capacity": 8192,
        "tool_calling_support": not is_vision and any(k in base for k in ("qwen", "llama3", "mistral", "granite")),
        "vision_support": is_vision,
        "quantization": str(details.get("quantization_level") or "unknown"),
    }


class ModelCapabilityRegistry:
    """Thread-safe registry of local reasoning, vision, and OCR models with measured telemetry."""

    def __init__(self, *, ollama_base_url: str | None = None) -> None:
        self._lock = threading.RLock()
        self._ollama_base_url = ollama_base_url.rstrip("/") if ollama_base_url else None
        self._entries: dict[str, ModelCapabilityEntry] = {}
        self._last_refresh: float = 0.0
        self._seed_defaults()

    @property
    def ollama_base_url(self) -> str:
        return self._ollama_base_url or settings.ollama_base_url

    def _seed_defaults(self) -> None:
        rapid_installed = bool(importlib.util.find_spec("rapidocr_onnxruntime"))
        for name, cfg in _KNOWN_LOCAL_PROFILES.items():
            self._entries[name] = ModelCapabilityEntry(
                model_name=name,
                model_type=cfg["model_type"],
                runtime=cfg["runtime"],
                required_ram_gb=float(cfg["required_ram_gb"]),
                required_vram_gb=float(cfg["required_vram_gb"]),
                supported_tasks=tuple(cfg["supported_tasks"]),
                context_capacity=int(cfg["context_capacity"]),
                tool_calling_support=bool(cfg["tool_calling_support"]),
                vision_support=bool(cfg["vision_support"]),
                quantization=str(cfg["quantization"]),
                installed=(rapid_installed if name == "rapidocr-onnxruntime" else False),
            )

    def register(self, entry: ModelCapabilityEntry) -> None:
        with self._lock:
            self._entries[entry.model_name] = entry

    def get(self, model_name: str) -> ModelCapabilityEntry | None:
        clean = model_name.removeprefix("ollama/").strip()
        with self._lock:
            if clean in self._entries:
                return self._entries[clean]
            base = clean.split(":")[0]
            for name, entry in self._entries.items():
                if name == clean or name.split(":")[0] == base:
                    return entry
            return None

    def refresh_from_ollama(self, *, timeout: float = 3.0) -> list[str]:
        """Discover actually installed Ollama models and update installed flags + memory estimates."""
        discovered: list[str] = []
        rapid_installed = bool(importlib.util.find_spec("rapidocr_onnxruntime"))
        with self._lock:
            if "rapidocr-onnxruntime" in self._entries:
                self._entries["rapidocr-onnxruntime"].installed = rapid_installed
        try:
            resp = httpx.get(f"{self.ollama_base_url}/api/tags", timeout=timeout)
            if resp.status_code != 200:
                return discovered
            models_raw = resp.json().get("models", [])
        except Exception:
            return discovered

        with self._lock:
            for entry in self._entries.values():
                if entry.runtime == "ollama":
                    entry.installed = False
            for m in models_raw:
                if not isinstance(m, dict):
                    continue
                name = str(m.get("name") or "").strip()
                if not name:
                    continue
                discovered.append(name)
                size_bytes = int(m.get("size") or 0)
                details = m.get("details") if isinstance(m.get("details"), dict) else {}
                prof = _infer_ollama_profile(name, size_bytes, details)
                existing = self._entries.get(name)
                if existing is not None:
                    existing.installed = True
                    existing.required_ram_gb = float(prof["required_ram_gb"])
                    existing.required_vram_gb = float(prof["required_vram_gb"])
                    existing.quantization = str(prof["quantization"])
                else:
                    self._entries[name] = ModelCapabilityEntry(
                        model_name=name,
                        model_type=str(prof["model_type"]),
                        runtime="ollama",
                        required_ram_gb=float(prof["required_ram_gb"]),
                        required_vram_gb=float(prof["required_vram_gb"]),
                        supported_tasks=tuple(prof["supported_tasks"]),
                        context_capacity=int(prof["context_capacity"]),
                        tool_calling_support=bool(prof["tool_calling_support"]),
                        vision_support=bool(prof["vision_support"]),
                        quantization=str(prof["quantization"]),
                        installed=True,
                    )
            self._last_refresh = time.time()
        return discovered

    def record_measurement(
        self,
        model_name: str,
        *,
        tokens_per_sec: float | None = None,
        latency_ms: float | None = None,
        benchmark_key: str | None = None,
        benchmark_value: Any = None,
    ) -> None:
        """Record real measured inference speed or benchmark outcome (never fabricated)."""
        clean = model_name.removeprefix("ollama/").strip()
        with self._lock:
            entry = self._entries.get(clean)
            if entry is None:
                return
            if tokens_per_sec is not None:
                entry.measured_tokens_per_sec = round(float(tokens_per_sec), 2)
            if latency_ms is not None:
                entry.measured_latency_ms = round(float(latency_ms), 2)
            if benchmark_key is not None:
                entry.benchmark_results[benchmark_key] = benchmark_value

    def list_models(
        self,
        *,
        installed_only: bool = False,
        task: str | None = None,
        vision_only: bool = False,
        max_ram_gb: float | None = None,
    ) -> list[dict[str, Any]]:
        task_low = task.strip().lower() if task else None
        with self._lock:
            out: list[ModelCapabilityEntry] = []
            for entry in self._entries.values():
                if installed_only and not entry.installed:
                    continue
                if vision_only and not entry.vision_support:
                    continue
                if max_ram_gb is not None and entry.required_ram_gb > max_ram_gb:
                    continue
                if task_low and task_low not in {t.lower() for t in entry.supported_tasks}:
                    continue
                out.append(entry)
            out.sort(key=lambda e: (not e.installed, e.required_ram_gb, e.model_name))
            return [e.to_dict() for e in out]

    def select_best_model(
        self,
        *,
        task: str,
        available_ram_gb: float,
        available_vram_gb: float | None = None,
        require_vision: bool = False,
        require_tool_calling: bool = False,
        installed_only: bool = True,
    ) -> ModelCapabilityEntry | None:
        """Select the most capable local model that fits available memory for a given task."""
        task_low = task.strip().lower()
        with self._lock:
            candidates: list[ModelCapabilityEntry] = []
            for entry in self._entries.values():
                if installed_only and not entry.installed:
                    continue
                if require_vision and not entry.vision_support:
                    continue
                if require_tool_calling and not entry.tool_calling_support:
                    continue
                if task_low not in {t.lower() for t in entry.supported_tasks}:
                    continue
                # Must fit in system RAM headroom (allow small 0.35 GB slack for already-loaded Ollama weights)
                if entry.required_ram_gb > max(1.0, available_ram_gb + 0.35):
                    continue
                candidates.append(entry)

            if not candidates:
                return None

            def _score(e: ModelCapabilityEntry) -> tuple[int, float, float]:
                fits_vram = 1 if (available_vram_gb is not None and e.required_vram_gb <= available_vram_gb + 0.25) else 0
                # Prefer VRAM-resident models first, then richer models within RAM budget, then faster measured models
                speed = e.measured_tokens_per_sec or 0.0
                return (fits_vram, e.required_ram_gb, speed)

            candidates.sort(key=_score, reverse=True)
            return candidates[0]


model_capability_registry = ModelCapabilityRegistry()
