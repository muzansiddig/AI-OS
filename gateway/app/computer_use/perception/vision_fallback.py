"""Phase 6: Vision & OCR Fallback ONLY when Accessibility Tree / DOM is insufficient."""

from __future__ import annotations

from typing import Any

from app.computer_use.perception.grounding import VisualGrounder
from app.computer_use.perception.ocr import OCREngine
from app.computer_use.perception.vision import VisionAnalyzer


class VisionAccessibilityFallback:
    """Runs OCR (and optional local VLM) strictly as a fallback when AX tree / DOM lacks target data."""

    def __init__(
        self,
        *,
        ocr_engine: OCREngine | None = None,
        grounder: VisualGrounder | None = None,
        vision_analyzer: VisionAnalyzer | None = None,
    ) -> None:
        self._ocr = ocr_engine or OCREngine()
        self._grounder = grounder or VisualGrounder(ocr_engine=self._ocr)
        self._vision = vision_analyzer or VisionAnalyzer()

    def extract_page_with_vision_fallback(
        self,
        browser: Any,
        *,
        tab_id: str | None = None,
        target_query: str = "",
        min_text_chars: int = 40,
        min_ax_nodes: int = 2,
        allow_vlm: bool = False,
    ) -> dict[str, Any]:
        """Try DOM + Accessibility Tree first; fall back to screenshot + OCR (+ optional VLM) only if insufficient."""
        content = browser.extract_page_content(tab_id=tab_id)
        ax = browser.read_accessibility_tree(tab_id=tab_id)
        dom_text = str(content.get("text") or "").strip()
        ax_nodes = list(ax.get("nodes") or [])

        ax_text_blob = " ".join(
            str(n.get("name") or "") for n in ax_nodes if isinstance(n, dict)
        ).lower()
        target_in_ax_or_dom = True
        if target_query.strip():
            q = target_query.strip().lower()
            target_in_ax_or_dom = (q in dom_text.lower()) or (q in ax_text_blob)

        ax_sufficient = (
            len(dom_text) >= min_text_chars
            and len(ax_nodes) >= min_ax_nodes
            and target_in_ax_or_dom
        )
        if ax_sufficient:
            return {
                "url": content.get("url", ""),
                "title": content.get("title", ""),
                "text": dom_text,
                "links": list(content.get("links") or []),
                "ax_node_count": len(ax_nodes),
                "fallback_used": False,
                "mode": "accessibility_and_dom",
                "ocr_text": "",
                "ocr_box_count": 0,
                "grounding_candidates": [],
                "trusted": False,
            }

        # Fallback: capture screenshot -> local RapidOCR -> optional local VLM
        frame = browser.capture_viewport(tab_id=tab_id)
        ocr_boxes = self._ocr.extract_text_boxes(frame)
        ocr_lines = [b.text.strip() for b in ocr_boxes if b.text.strip()]
        ocr_text = "\n".join(ocr_lines)
        contours = self._vision.detect_ui_contours(frame)

        candidates = []
        mode = "ocr_fallback"
        if target_query.strip():
            cands = self._grounder.ground_target(
                target_query=target_query,
                frame=frame,
                ocr_boxes=ocr_boxes,
                contours=contours,
                allow_vlm=allow_vlm,
            )
            candidates = [c.to_dict() for c in cands]
            if any(c.method.value == "visual_vlm" for c in cands):
                mode = "vlm_fallback"

        combined_text = "\n".join(part for part in (dom_text, ocr_text) if part).strip()
        return {
            "url": content.get("url", ""),
            "title": content.get("title", ""),
            "text": combined_text,
            "links": list(content.get("links") or []),
            "ax_node_count": len(ax_nodes),
            "fallback_used": True,
            "mode": mode,
            "ocr_text": ocr_text,
            "ocr_box_count": len(ocr_boxes),
            "grounding_candidates": candidates,
            "trusted": False,
        }
