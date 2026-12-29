"""Computer Perception Engine — Multi-monitor capture, RapidOCR, OpenCV analysis, and tiered grounding."""

from __future__ import annotations

from app.computer_use.perception.capture import ScreenCaptureEngine
from app.computer_use.perception.engine import ComputerPerceptionEngine
from app.computer_use.perception.grounding import VisualGrounder
from app.computer_use.perception.ocr import OCREngine
from app.computer_use.perception.vision import VisionAnalyzer
from app.computer_use.perception.vision_fallback import VisionAccessibilityFallback

__all__ = [
    "ComputerPerceptionEngine",
    "OCREngine",
    "ScreenCaptureEngine",
    "VisionAccessibilityFallback",
    "VisionAnalyzer",
    "VisualGrounder",
]
