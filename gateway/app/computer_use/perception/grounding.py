"""Tiered Visual & Semantic Grounding Engine (UIA/DOM -> OCR+CV -> Optional Local VLM)."""

from __future__ import annotations

import base64
import difflib
import json
import re
from typing import Any

from app.computer_use.models.resource_manager import ResourceManager, resource_manager
from app.computer_use.perception.ocr import OCREngine
from app.computer_use.schemas import (
    BoundingBox,
    CaptureFrame,
    DetectedElement,
    GroundingCandidate,
    InteractionMethod,
    OCRBox,
    OperatingMode,
)
from app.orchestration.model_scheduler import ModelScheduler, model_scheduler


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def _match_score(query: str, candidate: str) -> float:
    q = _normalize(query)
    c = _normalize(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0
    if q in c:
        return 0.90 + 0.08 * (len(q) / max(len(c), 1))
    if c in q and len(c) >= 3:
        return 0.78 * (len(c) / max(len(q), 1))
    qt, ct = set(q.split()), set(c.split())
    overlap = len(qt & ct) / max(len(qt), 1) if qt else 0.0
    fuzzy = difflib.SequenceMatcher(None, q, c).ratio()
    return max(overlap * 0.88, fuzzy)


class VisualGrounder:
    """Locates a requested UI target using tiered semantic -> OCR/CV -> on-demand local VLM grounding."""

    def __init__(
        self,
        *,
        ocr_engine: OCREngine | None = None,
        scheduler: ModelScheduler | None = None,
        res_manager: ResourceManager | None = None,
    ) -> None:
        self._ocr = ocr_engine or OCREngine()
        self._scheduler = scheduler or model_scheduler
        self._rm = res_manager or resource_manager

    def ground_target(
        self,
        target_query: str,
        *,
        semantic_elements: list[DetectedElement] | None = None,
        frame: CaptureFrame | None = None,
        ocr_boxes: list[OCRBox] | None = None,
        contours: list[DetectedElement] | None = None,
        allow_vlm: bool = True,
        min_confidence: float = 0.62,
    ) -> list[GroundingCandidate]:
        """Return ranked GroundingCandidates across UIA/DOM, OCR+CV, and optional local VLM."""
        candidates: list[GroundingCandidate] = []

        # Tier 1: Semantic UIA / Browser DOM elements (highest reliability, 0 VRAM)
        for el in semantic_elements or []:
            if el.is_sensitive:
                continue
            label_score = _match_score(target_query, el.label)
            id_score = _match_score(target_query, el.automation_id or "") * 0.95
            role_label_score = _match_score(target_query, f"{el.role} {el.label}")
            score = max(label_score, id_score, role_label_score) * el.confidence
            if score >= min_confidence:
                method = (
                    InteractionMethod.BROWSER_DOM
                    if el.source == "dom"
                    else InteractionMethod.UIA_ACCESSIBILITY
                )
                candidates.append(
                    GroundingCandidate(
                        target_query=target_query,
                        method=method,
                        confidence=round(min(1.0, score), 4),
                        coords=el.bounds.center,
                        bounds=el.bounds,
                        element=el,
                        reason=f"Matched {el.source} {el.role} '{el.label[:60]}'",
                    )
                )

        # Tier 2: OCR text boxes (+ enclosing/adjacent CV contour snapping for better click targets)
        boxes = list(ocr_boxes) if ocr_boxes is not None else (
            self._ocr.extract_text_boxes(frame) if frame is not None else []
        )
        for box, score in self._ocr.find_text(boxes, target_query, min_similarity=min_confidence):
            snapped_bounds = self._snap_to_enclosing_contour(box.bounds, contours or [])
            ocr_el = DetectedElement(
                element_id=f"ocr_{box.bounds.x}_{box.bounds.y}",
                source="ocr",
                role="text_target",
                label=box.text,
                bounds=snapped_bounds,
                confidence=score,
            )
            candidates.append(
                GroundingCandidate(
                    target_query=target_query,
                    method=InteractionMethod.VISUAL_OCR,
                    confidence=round(min(0.96, score), 4),
                    coords=snapped_bounds.center,
                    bounds=snapped_bounds,
                    element=ocr_el,
                    reason=f"Matched OCR text '{box.text[:60]}' ({box.engine})",
                )
            )

        # Tier 3: Optional on-demand local VLM (ONLY when semantic + OCR didn't produce a strong match)
        best_so_far = max((c.confidence for c in candidates), default=0.0)
        if allow_vlm and frame is not None and best_so_far < 0.78:
            vlm_cand = self._ground_with_local_vlm(target_query, frame)
            if vlm_cand is not None and vlm_cand.confidence >= min_confidence:
                candidates.append(vlm_cand)

        # Sort by method priority bonus + confidence
        method_bonus = {
            InteractionMethod.UIA_ACCESSIBILITY: 0.08,
            InteractionMethod.BROWSER_DOM: 0.08,
            InteractionMethod.BROWSER_CDP: 0.06,
            InteractionMethod.VISUAL_OCR: 0.02,
            InteractionMethod.VISUAL_VLM: 0.0,
            InteractionMethod.COORDINATE_FALLBACK: -0.05,
        }
        candidates.sort(key=lambda c: -(c.confidence + method_bonus.get(c.method, 0.0)))
        return candidates

    @staticmethod
    def _snap_to_enclosing_contour(box: BoundingBox, contours: list[DetectedElement]) -> BoundingBox:
        """If an OCR text label lies inside a small clickable contour (e.g. button), snap bounds to that button."""
        bx, by = box.center
        best: BoundingBox | None = None
        for el in contours:
            b = el.bounds
            if b.x <= bx <= b.x + b.width and b.y <= by <= b.y + b.height:
                if b.area >= box.area and b.area <= max(box.area * 12, 40_000):
                    if best is None or b.area < best.area:
                        best = b
        return best or box

    def _ground_with_local_vlm(self, target_query: str, frame: CaptureFrame) -> GroundingCandidate | None:
        """Invoke a locally installed Ollama VLM only when operating mode & memory allow."""
        mode, _reason = self._rm.determine_operating_mode()
        if mode != OperatingMode.FULL:
            return None

        vision_model = self._scheduler.resolve_model_for_tier("vision")
        fits, _msg, _entry = self._rm.can_fit_model(vision_model)
        if not fits:
            return None

        self._rm.prepare_model_switch(vision_model, scheduler=self._scheduler)
        b64 = base64.b64encode(frame.image_bytes).decode("ascii")
        res = self._scheduler.generate(
            agent_id="visual_grounder",
            system_prompt=(
                "You are a UI visual grounding assistant. Given a screenshot of size "
                f"{frame.width}x{frame.height}, locate the requested UI element and reply strictly in JSON: "
                '{"found": true|false, "x": int, "y": int, "width": int, "height": int, "confidence": float, "reason": str}.'
            ),
            user_prompt=f"Locate the UI element matching: {target_query[:240]}",
            model_tier="vision",
            images=[b64],
            json_mode=True,
            max_tokens=160,
            temperature=0.0,
            timeout=25.0,
            keep_alive="1m",
        )
        if not res.success or not res.content:
            return None
        try:
            data = json.loads(res.content)
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", res.content, re.DOTALL)
            if not m:
                return None
            try:
                data = json.loads(m.group(0))
            except json.JSONDecodeError:
                return None

        if not isinstance(data, dict) or not data.get("found", True):
            return None
        try:
            fx = max(0, min(frame.width - 1, int(data["x"])))
            fy = max(0, min(frame.height - 1, int(data["y"])))
            fw = max(12, int(data.get("width") or 40))
            fh = max(12, int(data.get("height") or 24))
            conf = max(0.0, min(1.0, float(data.get("confidence", 0.7))))
        except (KeyError, TypeError, ValueError):
            return None

        px, py = frame.to_physical_coords(fx, fy)
        pw = max(12, int(round(fw * frame.scale_x)))
        ph = max(12, int(round(fh * frame.scale_y)))
        bounds = BoundingBox(x=max(0, px - pw // 2), y=max(0, py - ph // 2), width=pw, height=ph)
        el = DetectedElement(
            element_id=f"vlm_{px}_{py}",
            source="vlm",
            role="visual_target",
            label=target_query[:120],
            bounds=bounds,
            confidence=conf,
        )
        return GroundingCandidate(
            target_query=target_query,
            method=InteractionMethod.VISUAL_VLM,
            confidence=round(conf, 4),
            coords=(px, py),
            bounds=bounds,
            element=el,
            reason=str(data.get("reason") or f"Grounded via local VLM ({res.model})")[:200],
        )
