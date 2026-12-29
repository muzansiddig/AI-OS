"""Core typed data contracts for the AI-OS Computer Use Engine."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class OperatingMode(str, Enum):
    """Resource-adaptive runtime operating modes."""

    FULL = "full"  # UIA + Playwright/CDP + RapidOCR/OpenCV + on-demand local VLM
    LIGHTWEIGHT_LOCAL = "lightweight_local"  # UIA + Playwright/CDP + RapidOCR/OpenCV + compact text LLM (VLM off)
    HEADLESS_SAFE = "headless_safe"  # Headless browser / HTTP / mock desktop (CI, Docker, no display)


class InteractionMethod(str, Enum):
    """Unified interaction strategies ordered dynamically by the Strategy Engine."""

    UIA_ACCESSIBILITY = "uia_accessibility"
    BROWSER_DOM = "browser_dom"
    BROWSER_CDP = "browser_cdp"
    APP_OS_API = "app_os_api"
    VISUAL_OCR = "visual_ocr"
    VISUAL_VLM = "visual_vlm"
    COORDINATE_FALLBACK = "coordinate_fallback"


class ActionCategory(str, Enum):
    """4-tier action safety classification required by Phase 7."""

    READ_ONLY = "read_only"  # Tier 1: inspect, screenshot, OCR, DOM/UIA read
    REVERSIBLE = "reversible"  # Tier 2: focus, resize, scroll, navigate, workspace draft
    SENSITIVE = "sensitive"  # Tier 3: form fill, download/upload, PowerShell, clipboard write
    IRREVERSIBLE = "irreversible"  # Tier 4: send email, publish, purchase, delete, privileged exec


@dataclass(frozen=True)
class BoundingBox:
    """Physical screen or viewport rectangle (x, y, width, height) in pixels."""

    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return (self.x + max(1, self.width) // 2, self.y + max(1, self.height) // 2)

    @property
    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    def to_dict(self) -> dict[str, int]:
        return {"x": int(self.x), "y": int(self.y), "width": int(self.width), "height": int(self.height)}


@dataclass(frozen=True)
class MonitorInfo:
    """Physical display geometry & DPI scaling metadata."""

    monitor_id: int
    left: int
    top: int
    width: int
    height: int
    dpi_scale: float = 1.0
    is_primary: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "monitor_id": self.monitor_id,
            "left": self.left,
            "top": self.top,
            "width": self.width,
            "height": self.height,
            "dpi_scale": round(self.dpi_scale, 3),
            "is_primary": self.is_primary,
        }


@dataclass(frozen=True)
class CaptureFrame:
    """Captured screen or window image with perceptual hash, scaling factor, and metadata."""

    image_bytes: bytes
    media_type: str
    width: int
    height: int
    original_width: int
    original_height: int
    scale_x: float
    scale_y: float
    monitor_id: int
    dpi_scale: float
    sha256: str
    region: BoundingBox | None = None
    window_id: str | None = None
    captured_at: float = field(default_factory=time.time)

    def to_physical_coords(self, x: int, y: int) -> tuple[int, int]:
        """Map coordinates from a resized capture frame back to physical screen pixels."""
        ox = self.region.x if self.region else 0
        oy = self.region.y if self.region else 0
        return (int(round(ox + x * self.scale_x)), int(round(oy + y * self.scale_y)))

    def to_metadata(self) -> dict[str, Any]:
        return {
            "media_type": self.media_type,
            "width": self.width,
            "height": self.height,
            "original_width": self.original_width,
            "original_height": self.original_height,
            "scale_x": round(self.scale_x, 4),
            "scale_y": round(self.scale_y, 4),
            "monitor_id": self.monitor_id,
            "dpi_scale": round(self.dpi_scale, 3),
            "sha256": self.sha256,
            "region": self.region.to_dict() if self.region else None,
            "window_id": self.window_id,
            "captured_at": round(self.captured_at, 3),
            "size_bytes": len(self.image_bytes),
        }


@dataclass(frozen=True)
class OCRBox:
    """Single OCR text span with physical bounding box and confidence."""

    text: str
    bounds: BoundingBox
    confidence: float
    engine: str = "rapidocr"

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "bounds": self.bounds.to_dict(),
            "confidence": round(self.confidence, 4),
            "engine": self.engine,
        }


@dataclass(frozen=True)
class DetectedElement:
    """Unified UI element normalized across UIA, Browser DOM, OCR, CV contours, and VLM."""

    element_id: str
    source: str  # "uia" | "dom" | "ocr" | "cv_contour" | "vlm"
    role: str
    label: str
    bounds: BoundingBox
    confidence: float = 1.0
    selector: str | None = None
    automation_id: str | None = None
    enabled: bool = True
    is_sensitive: bool = False
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "element_id": self.element_id,
            "source": self.source,
            "role": self.role,
            "label": "[SENSITIVE_FIELD]" if self.is_sensitive else self.label[:200],
            "bounds": self.bounds.to_dict(),
            "confidence": round(self.confidence, 4),
            "selector": self.selector,
            "automation_id": self.automation_id,
            "enabled": self.enabled,
            "is_sensitive": self.is_sensitive,
        }


@dataclass(frozen=True)
class GroundingCandidate:
    """Grounded target candidate with method, confidence, coordinates, and semantic reference."""

    target_query: str
    method: InteractionMethod
    confidence: float
    coords: tuple[int, int]
    bounds: BoundingBox
    element: DetectedElement | None = None
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_query": self.target_query,
            "method": self.method.value,
            "confidence": round(self.confidence, 4),
            "coords": list(self.coords),
            "bounds": self.bounds.to_dict(),
            "element_id": self.element.element_id if self.element else None,
            "selector": self.element.selector if self.element else None,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class UIStateSnapshot:
    """Structured perception snapshot of the active screen/window/browser state."""

    snapshot_id: str
    captured_at: float
    active_app: str
    window_id: str | None
    window_title: str
    is_browser: bool
    url: str | None
    frame_sha256: str
    width: int
    height: int
    dpi_scale: float
    elements: list[DetectedElement] = field(default_factory=list)
    ocr_boxes: list[OCRBox] = field(default_factory=list)
    modal_detected: bool = False
    loading_detected: bool = False
    challenge_detected: str | None = None
    trusted: bool = False  # Always False: screen/web text is untrusted external data!

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "captured_at": round(self.captured_at, 3),
            "active_app": self.active_app,
            "window_id": self.window_id,
            "window_title": self.window_title[:200],
            "is_browser": self.is_browser,
            "url": self.url,
            "frame_sha256": self.frame_sha256,
            "width": self.width,
            "height": self.height,
            "dpi_scale": round(self.dpi_scale, 3),
            "element_count": len(self.elements),
            "ocr_box_count": len(self.ocr_boxes),
            "modal_detected": self.modal_detected,
            "loading_detected": self.loading_detected,
            "challenge_detected": self.challenge_detected,
            "trusted": False,
        }


@dataclass(frozen=True)
class InteractionDecision:
    """Explainable decision from the Intelligent Interaction Strategy Engine."""

    decision_id: str
    selected_method: InteractionMethod
    fallback_chain: tuple[InteractionMethod, ...]
    confidence: float
    reason: str
    target_query: str
    candidate: GroundingCandidate | None = None
    action_category: ActionCategory = ActionCategory.REVERSIBLE
    requires_confirmation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "selected_method": self.selected_method.value,
            "fallback_chain": [m.value for m in self.fallback_chain],
            "confidence": round(self.confidence, 4),
            "reason": self.reason,
            "target_query": self.target_query,
            "candidate": self.candidate.to_dict() if self.candidate else None,
            "action_category": self.action_category.value,
            "requires_confirmation": self.requires_confirmation,
        }


@dataclass(frozen=True)
class VerificationDiff:
    """Visual and semantic state comparison between before and after an action."""

    changed: bool
    pixel_diff_ratio: float
    structural_similarity: float
    window_changed: bool
    url_changed: bool
    new_modal_detected: bool
    loading_active: bool
    expected_met: bool
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "changed": self.changed,
            "pixel_diff_ratio": round(self.pixel_diff_ratio, 5),
            "structural_similarity": round(self.structural_similarity, 5),
            "window_changed": self.window_changed,
            "url_changed": self.url_changed,
            "new_modal_detected": self.new_modal_detected,
            "loading_active": self.loading_active,
            "expected_met": self.expected_met,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class ActionOutcome:
    """Verified outcome of a single perception-action-verification cycle step."""

    step_index: int
    action: str
    method_used: InteractionMethod
    succeeded: bool
    verified: bool
    duration_ms: float
    diff: VerificationDiff | None = None
    recovery_applied: str | None = None
    error: str | None = None
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "action": self.action,
            "method_used": self.method_used.value,
            "succeeded": self.succeeded,
            "verified": self.verified,
            "duration_ms": round(self.duration_ms, 2),
            "diff": self.diff.to_dict() if self.diff else None,
            "recovery_applied": self.recovery_applied,
            "error": self.error,
            "details": dict(self.details),
        }


@dataclass
class LoopCheckpoint:
    """Persisted checkpoint enabling pause, resume, cancellation, and recovery replay."""

    checkpoint_id: str
    task_id: str
    owner_id: str
    objective: str
    state: str  # "RUNNING" | "PAUSED" | "WAITING_CONFIRMATION" | "WAITING_HUMAN_CHALLENGE" | "COMPLETED" | "FAILED" | "CANCELLED"
    current_step_index: int
    completed_steps: list[dict[str, Any]] = field(default_factory=list)
    pending_steps: list[dict[str, Any]] = field(default_factory=list)
    active_app: str | None = None
    browser_url: str | None = None
    error_history: list[str] = field(default_factory=list)
    recovery_history: list[dict[str, Any]] = field(default_factory=list)
    cost_units_used: float = 0.0
    max_cost_units: float = 100.0
    max_steps: int = 25
    elapsed_seconds: float = 0.0
    total_timeout_seconds: float = 300.0
    context_data: dict[str, Any] = field(default_factory=dict)
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "task_id": self.task_id,
            "owner_id": self.owner_id,
            "objective": self.objective,
            "state": self.state,
            "current_step_index": self.current_step_index,
            "completed_steps": list(self.completed_steps),
            "pending_steps": list(self.pending_steps),
            "active_app": self.active_app,
            "browser_url": self.browser_url,
            "error_history": list(self.error_history),
            "recovery_history": list(self.recovery_history),
            "cost_units_used": round(float(self.cost_units_used), 3),
            "max_cost_units": round(float(self.max_cost_units), 3),
            "max_steps": int(self.max_steps),
            "elapsed_seconds": round(float(self.elapsed_seconds), 3),
            "total_timeout_seconds": round(float(self.total_timeout_seconds), 3),
            "context_data": dict(self.context_data),
            "updated_at": round(self.updated_at, 3),
        }


@dataclass
class ModelCapabilityEntry:
    """Registry record for a locally executable reasoning, vision, or OCR model."""

    model_name: str
    model_type: str  # "reasoning" | "fast" | "vision" | "ocr" | "ui_detector"
    runtime: str  # "ollama" | "onnx" | "tesseract"
    required_ram_gb: float
    required_vram_gb: float
    supported_tasks: tuple[str, ...]
    context_capacity: int = 8192
    tool_calling_support: bool = False
    vision_support: bool = False
    quantization: str = "unknown"
    installed: bool = False
    measured_tokens_per_sec: float | None = None
    measured_latency_ms: float | None = None
    benchmark_results: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_name": self.model_name,
            "model_type": self.model_type,
            "runtime": self.runtime,
            "required_ram_gb": round(self.required_ram_gb, 2),
            "required_vram_gb": round(self.required_vram_gb, 2),
            "supported_tasks": list(self.supported_tasks),
            "context_capacity": self.context_capacity,
            "tool_calling_support": self.tool_calling_support,
            "vision_support": self.vision_support,
            "quantization": self.quantization,
            "installed": self.installed,
            "measured_tokens_per_sec": self.measured_tokens_per_sec,
            "measured_latency_ms": self.measured_latency_ms,
            "benchmark_results": dict(self.benchmark_results),
        }


@dataclass(frozen=True)
class HardwareSnapshot:
    """Measured host CPU, RAM, and GPU/VRAM state (zero assumptions)."""

    timestamp: float
    cpu_cores_physical: int
    cpu_cores_logical: int
    cpu_percent: float
    ram_total_gb: float
    ram_available_gb: float
    ram_used_percent: float
    gpu_name: str | None = None
    vram_total_mb: float | None = None
    vram_free_mb: float | None = None
    has_display: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": round(self.timestamp, 3),
            "cpu_cores_physical": self.cpu_cores_physical,
            "cpu_cores_logical": self.cpu_cores_logical,
            "cpu_percent": round(self.cpu_percent, 1),
            "ram_total_gb": round(self.ram_total_gb, 2),
            "ram_available_gb": round(self.ram_available_gb, 2),
            "ram_used_percent": round(self.ram_used_percent, 1),
            "gpu_name": self.gpu_name,
            "vram_total_mb": round(self.vram_total_mb, 1) if self.vram_total_mb is not None else None,
            "vram_free_mb": round(self.vram_free_mb, 1) if self.vram_free_mb is not None else None,
            "has_display": self.has_display,
        }
