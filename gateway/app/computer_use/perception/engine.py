"""High-level Computer Perception Engine unifying capture, OCR, CV analysis, and grounding."""

from __future__ import annotations

import uuid
from typing import Any

from app.computer_use.perception.capture import ScreenCaptureEngine
from app.computer_use.perception.grounding import VisualGrounder
from app.computer_use.perception.ocr import OCREngine
from app.computer_use.perception.vision import VisionAnalyzer
from app.computer_use.schemas import (
    BoundingBox,
    CaptureFrame,
    DetectedElement,
    GroundingCandidate,
    UIStateSnapshot,
    VerificationDiff,
)


class ComputerPerceptionEngine:
    """Produces unified, untrusted-framed UIStateSnapshots and visual verification diffs."""

    def __init__(
        self,
        *,
        capture_engine: ScreenCaptureEngine | None = None,
        ocr_engine: OCREngine | None = None,
        vision_analyzer: VisionAnalyzer | None = None,
        grounder: VisualGrounder | None = None,
    ) -> None:
        self.capture = capture_engine or ScreenCaptureEngine()
        self.ocr = ocr_engine or OCREngine()
        self.vision = vision_analyzer or VisionAnalyzer()
        self.grounder = grounder or VisualGrounder(ocr_engine=self.ocr)
        self._last_frame: CaptureFrame | None = None

    def perceive(
        self,
        *,
        active_app: str = "unknown",
        window_id: str | None = None,
        window_title: str = "",
        is_browser: bool = False,
        url: str | None = None,
        semantic_elements: list[DetectedElement] | None = None,
        region: BoundingBox | None = None,
        monitor_id: int = 1,
        run_ocr: bool = True,
        run_contours: bool = False,
    ) -> tuple[UIStateSnapshot, CaptureFrame]:
        """Capture screen, extract OCR/CV cues, detect modals/challenges, and return a UIStateSnapshot."""
        frame = self.capture.capture(monitor_id=monitor_id, region=region, window_id=window_id)
        ocr_boxes = self.ocr.extract_text_boxes(frame) if run_ocr else []
        contours = self.vision.detect_ui_contours(frame) if run_contours else []
        modal_detected, _modal_cues = self.vision.detect_modal_dialog(
            frame, ocr_boxes, contours=contours if run_contours else None
        )
        loading_detected = (
            self.vision.detect_loading_state(self._last_frame, frame, ocr_boxes)
            if self._last_frame is not None
            else any("loading" in b.text.lower() for b in ocr_boxes)
        )
        challenge = self.vision.detect_security_challenge(ocr_boxes, window_title=window_title, url=url)
        self._last_frame = frame

        merged_elements = list(semantic_elements or [])
        if run_contours:
            merged_elements.extend(contours)

        snap = UIStateSnapshot(
            snapshot_id=f"snap_{uuid.uuid4().hex[:10]}",
            captured_at=frame.captured_at,
            active_app=active_app,
            window_id=window_id,
            window_title=window_title,
            is_browser=is_browser,
            url=url,
            frame_sha256=frame.sha256,
            width=frame.original_width,
            height=frame.original_height,
            dpi_scale=frame.dpi_scale,
            elements=merged_elements,
            ocr_boxes=ocr_boxes,
            modal_detected=modal_detected,
            loading_detected=loading_detected,
            challenge_detected=challenge,
            trusted=False,
        )
        return snap, frame

    def ground(
        self,
        target_query: str,
        *,
        snapshot: UIStateSnapshot,
        frame: CaptureFrame | None = None,
        allow_vlm: bool = True,
    ) -> list[GroundingCandidate]:
        semantic = [e for e in snapshot.elements if e.source in {"uia", "dom"}]
        contours = [e for e in snapshot.elements if e.source == "cv_contour"]
        return self.grounder.ground_target(
            target_query,
            semantic_elements=semantic,
            frame=frame,
            ocr_boxes=snapshot.ocr_boxes,
            contours=contours,
            allow_vlm=allow_vlm,
        )

    def verify_transition(
        self,
        before_frame: CaptureFrame,
        after_frame: CaptureFrame,
        *,
        before_snapshot: UIStateSnapshot | None = None,
        after_snapshot: UIStateSnapshot | None = None,
        expect_change: bool = True,
    ) -> VerificationDiff:
        win_changed = bool(
            before_snapshot and after_snapshot and before_snapshot.window_id != after_snapshot.window_id
        )
        url_changed = bool(
            before_snapshot and after_snapshot and before_snapshot.url != after_snapshot.url
        )
        new_modal = bool(
            after_snapshot and after_snapshot.modal_detected and not (before_snapshot and before_snapshot.modal_detected)
        )
        loading = bool(after_snapshot and after_snapshot.loading_detected)
        return self.vision.compare_frames(
            before_frame,
            after_frame,
            window_changed=win_changed,
            url_changed=url_changed,
            new_modal_detected=new_modal,
            loading_active=loading,
            expect_change=expect_change,
        )

    def stats(self) -> dict[str, Any]:
        return {"ocr": self.ocr.stats()}
