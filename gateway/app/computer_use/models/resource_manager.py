"""Hardware-Aware Local Resource Manager (CPU, RAM, GPU VRAM, Ollama Load/Unload & Degraded Modes).

Never assumes a model or library fits: probes real host RAM/CPU via psutil and GPU VRAM via nvidia-smi,
selects FULL / LIGHTWEIGHT_LOCAL / HEADLESS_SAFE operating modes, and unloads conflicting Ollama models
before loading a different model tier on constrained hardware (e.g. 16 GB RAM / 2 GB VRAM).
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import threading
import time
from typing import Any, Callable

import psutil

from app.computer_use.models.registry import ModelCapabilityRegistry, model_capability_registry
from app.computer_use.schemas import HardwareSnapshot, ModelCapabilityEntry, OperatingMode
from app.config import settings

GPUProbeFn = Callable[[], tuple[str | None, float | None, float | None]]


def probe_nvidia_gpu() -> tuple[str | None, float | None, float | None]:
    """Return (gpu_name, vram_total_mb, vram_free_mb) via nvidia-smi, or (None, None, None) if absent."""
    smi = shutil.which("nvidia-smi")
    if not smi:
        return None, None, None
    try:
        proc = subprocess.run(
            [smi, "--query-gpu=name,memory.total,memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3.0,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None, None, None
        first_line = proc.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) >= 3:
            return parts[0], float(parts[1]), float(parts[2])
    except Exception:
        pass
    return None, None, None


def detect_has_display() -> bool:
    """Truthfully detect whether a local GUI display session is available."""
    if os.getenv("AI_OS_HEADLESS", "").strip().lower() in {"1", "true", "yes"}:
        return False
    if platform.system().lower() == "windows":
        return True
    return bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY"))


class ResourceManager:
    """Monitors hardware headroom, determines operating mode, and coordinates model load/unload."""

    def __init__(
        self,
        *,
        registry: ModelCapabilityRegistry | None = None,
        gpu_probe: GPUProbeFn | None = None,
        display_probe: Callable[[], bool] | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._registry = registry or model_capability_registry
        self._gpu_probe = gpu_probe or probe_nvidia_gpu
        self._display_probe = display_probe or detect_has_display
        self._active_ollama_model: str | None = None
        self._last_snapshot: HardwareSnapshot | None = None

    def snapshot(self, *, refresh_gpu: bool = True) -> HardwareSnapshot:
        """Capture real measured CPU, RAM, GPU VRAM, and display status."""
        vm = psutil.virtual_memory()
        cpu_pct = float(psutil.cpu_percent(interval=None))
        gpu_name: str | None = None
        vram_total: float | None = None
        vram_free: float | None = None
        if refresh_gpu:
            gpu_name, vram_total, vram_free = self._gpu_probe()
        elif self._last_snapshot is not None:
            gpu_name = self._last_snapshot.gpu_name
            vram_total = self._last_snapshot.vram_total_mb
            vram_free = self._last_snapshot.vram_free_mb

        snap = HardwareSnapshot(
            timestamp=time.time(),
            cpu_cores_physical=int(psutil.cpu_count(logical=False) or 1),
            cpu_cores_logical=int(psutil.cpu_count(logical=True) or 1),
            cpu_percent=cpu_pct,
            ram_total_gb=round(vm.total / (1024**3), 2),
            ram_available_gb=round(vm.available / (1024**3), 2),
            ram_used_percent=float(vm.percent),
            gpu_name=gpu_name,
            vram_total_mb=vram_total,
            vram_free_mb=vram_free,
            has_display=self._display_probe(),
        )
        with self._lock:
            self._last_snapshot = snap
        return snap

    def determine_operating_mode(
        self,
        *,
        snap: HardwareSnapshot | None = None,
        explicit_mode: str | None = None,
    ) -> tuple[OperatingMode, str]:
        """Select FULL, LIGHTWEIGHT_LOCAL, or HEADLESS_SAFE based on measured hardware & installed models."""
        hw = snap or self.snapshot()
        forced = (explicit_mode or settings.computer_use_mode or "auto").strip().lower()
        if forced == OperatingMode.HEADLESS_SAFE.value:
            return OperatingMode.HEADLESS_SAFE, "Explicitly configured headless_safe mode."
        if forced == OperatingMode.LIGHTWEIGHT_LOCAL.value:
            return OperatingMode.LIGHTWEIGHT_LOCAL, "Explicitly configured lightweight_local mode."

        if not hw.has_display:
            return OperatingMode.HEADLESS_SAFE, "No GUI display detected; operating in headless_safe mode."

        installed_vlms = self._registry.list_models(installed_only=True, vision_only=True)
        has_ollama_vlm = any(m["runtime"] == "ollama" for m in installed_vlms)

        if forced == OperatingMode.FULL.value:
            if has_ollama_vlm and hw.ram_available_gb >= max(1.5, settings.computer_use_min_free_ram_gb):
                return OperatingMode.FULL, "Explicit full mode with installed local VLM and sufficient RAM."
            return (
                OperatingMode.LIGHTWEIGHT_LOCAL,
                "Requested full mode downgraded to lightweight_local due to missing VLM or low free RAM.",
            )

        # Auto mode: require both an installed local VLM and healthy RAM headroom (>= 3.5 GB) for FULL mode
        if has_ollama_vlm and hw.ram_available_gb >= 3.5:
            return (
                OperatingMode.FULL,
                f"Full mode enabled (free RAM={hw.ram_available_gb:.2f} GB, local VLM installed).",
            )
        reason_parts = [f"free RAM={hw.ram_available_gb:.2f} GB"]
        if not has_ollama_vlm:
            reason_parts.append("no Ollama VLM installed")
        if hw.vram_total_mb is not None:
            reason_parts.append(f"VRAM={hw.vram_free_mb or 0:.0f}/{hw.vram_total_mb:.0f} MiB")
        return (
            OperatingMode.LIGHTWEIGHT_LOCAL,
            "Degraded to lightweight_local mode (" + ", ".join(reason_parts) + "); using UIA + DOM + RapidOCR + OpenCV.",
        )

    def can_fit_model(
        self,
        model_name: str,
        *,
        snap: HardwareSnapshot | None = None,
    ) -> tuple[bool, str, ModelCapabilityEntry | None]:
        """Check whether a local model can safely load given measured free RAM/VRAM."""
        hw = snap or self.snapshot()
        entry = self._registry.get(model_name)
        if entry is None:
            return False, f"Model '{model_name}' is not registered in ModelCapabilityRegistry.", None
        if entry.runtime == "onnx":
            fits = hw.ram_available_gb >= entry.required_ram_gb
            return (
                fits,
                f"ONNX model '{entry.model_name}' requires {entry.required_ram_gb:.2f} GB RAM (free={hw.ram_available_gb:.2f} GB).",
                entry,
            )

        # If this exact model is already active in Ollama, it is already resident in memory
        with self._lock:
            already_active = self._active_ollama_model == entry.model_name
        if already_active:
            return True, f"Model '{entry.model_name}' is already loaded in Ollama.", entry

        if hw.ram_available_gb + 0.5 < entry.required_ram_gb:
            return (
                False,
                (
                    f"Insufficient RAM for '{entry.model_name}': needs ~{entry.required_ram_gb:.2f} GB, "
                    f"only {hw.ram_available_gb:.2f} GB free."
                ),
                entry,
            )
        if hw.vram_total_mb is not None and entry.required_vram_gb * 1024 > hw.vram_total_mb:
            return (
                True,
                (
                    f"Model '{entry.model_name}' fits in RAM ({hw.ram_available_gb:.2f} GB free) "
                    f"but exceeds {hw.vram_total_mb:.0f} MiB VRAM; will run hybrid GPU/CPU."
                ),
                entry,
            )
        return True, f"Model '{entry.model_name}' fits within current RAM/VRAM headroom.", entry

    def prepare_model_switch(
        self,
        target_model: str,
        *,
        scheduler: Any,
        snap: HardwareSnapshot | None = None,
    ) -> dict[str, Any]:
        """Unload any previously active Ollama model when switching tiers on constrained memory hosts."""
        clean = target_model.removeprefix("ollama/").strip()
        hw = snap or self.snapshot()
        unloaded: str | None = None

        with self._lock:
            prev = self._active_ollama_model
        # On <= 16 GB RAM or <= 4 GB VRAM systems, unload previous model before switching to prevent OOM
        constrained = hw.ram_total_gb <= 20.0 or (hw.vram_total_mb is not None and hw.vram_total_mb <= 4096.0)
        if prev and prev != clean and constrained and hasattr(scheduler, "unload_model"):
            try:
                if scheduler.unload_model(prev):
                    unloaded = prev
            except Exception:
                pass
        with self._lock:
            self._active_ollama_model = clean
        return {
            "target_model": clean,
            "previous_model_unloaded": unloaded,
            "constrained_host": constrained,
            "ram_available_gb": hw.ram_available_gb,
            "vram_free_mb": hw.vram_free_mb,
        }

    def recommended_image_width(self, snap: HardwareSnapshot | None = None) -> int:
        """Adaptive screenshot resize width to minimize OCR/VLM latency and memory footprint."""
        hw = snap or self.snapshot(refresh_gpu=False)
        configured = settings.computer_use_max_image_width
        if hw.ram_available_gb < 1.5:
            return min(configured, 960)
        if hw.ram_available_gb < 3.0:
            return min(configured, 1280)
        return configured

    def status_report(self) -> dict[str, Any]:
        snap = self.snapshot()
        mode, reason = self.determine_operating_mode(snap=snap)
        with self._lock:
            active_model = self._active_ollama_model
        return {
            "hardware": snap.to_dict(),
            "operating_mode": mode.value,
            "mode_reason": reason,
            "active_ollama_model": active_model,
            "recommended_image_width": self.recommended_image_width(snap),
            "installed_models": self._registry.list_models(installed_only=True),
        }


resource_manager = ResourceManager()
