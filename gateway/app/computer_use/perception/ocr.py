"""Dedicated local OCR engine (RapidOCR ONNX primary + optional Tesseract fallback) with frame-hash caching."""

from __future__ import annotations

import difflib
import io
import threading
import time
from collections import OrderedDict
from typing import Any

from app.computer_use.schemas import BoundingBox, CaptureFrame, OCRBox
from app.config import settings


class OCREngine:
    """Fast CPU-efficient local OCR separated from LLM/VLM reasoning with bounded LRU frame caching."""

    def __init__(self, *, cache_size: int | None = None, min_confidence: float = 0.45) -> None:
        self._lock = threading.RLock()
        self._cache_size = max(4, int(cache_size or settings.computer_use_ocr_cache_size))
        self._min_confidence = float(min_confidence)
        self._cache: OrderedDict[str, list[OCRBox]] = OrderedDict()
        self._rapid_instance: Any | None = None
        self._rapid_failed: bool = False
        self._cache_hits = 0
        self._cache_misses = 0
        self._last_duration_ms = 0.0

    def _get_rapidocr(self) -> Any | None:
        with self._lock:
            if self._rapid_instance is not None:
                return self._rapid_instance
            if self._rapid_failed:
                return None
            try:
                from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-untyped]

                self._rapid_instance = RapidOCR()
                return self._rapid_instance
            except Exception:
                self._rapid_failed = True
                return None

    def extract_text_boxes(self, frame: CaptureFrame, *, use_cache: bool = True) -> list[OCRBox]:
        """Run cached OCR on a CaptureFrame and return physical-coordinate OCRBox items."""
        if use_cache:
            with self._lock:
                cached = self._cache.get(frame.sha256)
                if cached is not None:
                    self._cache.move_to_end(frame.sha256)
                    self._cache_hits += 1
                    return list(cached)

        t0 = time.perf_counter()
        boxes: list[OCRBox] = []
        rapid = self._get_rapidocr()
        if rapid is not None:
            boxes = self._run_rapidocr(rapid, frame)
        else:
            boxes = self._run_tesseract_fallback(frame)

        dur_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        with self._lock:
            self._cache_misses += 1
            self._last_duration_ms = dur_ms
            if use_cache:
                self._cache[frame.sha256] = list(boxes)
                while len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
        return boxes

    def _run_rapidocr(self, rapid: Any, frame: CaptureFrame) -> list[OCRBox]:
        import numpy as np
        from PIL import Image

        img = Image.open(io.BytesIO(frame.image_bytes)).convert("RGB")
        arr = np.array(img)
        result, _elapse = rapid(arr)
        if not result:
            return []

        out: list[OCRBox] = []
        for item in result:
            if not isinstance(item, (list, tuple)) or len(item) < 3:
                continue
            poly, text, score = item[0], str(item[1] or "").strip(), float(item[2] or 0.0)
            if not text or score < self._min_confidence:
                continue
            xs = [float(p[0]) for p in poly]
            ys = [float(p[1]) for p in poly]
            x1, y1 = frame.to_physical_coords(int(min(xs)), int(min(ys)))
            x2, y2 = frame.to_physical_coords(int(max(xs)), int(max(ys)))
            out.append(
                OCRBox(
                    text=text,
                    bounds=BoundingBox(x=x1, y=y1, width=max(1, x2 - x1), height=max(1, y2 - y1)),
                    confidence=score,
                    engine="rapidocr",
                )
            )
        return out

    def _run_tesseract_fallback(self, frame: CaptureFrame) -> list[OCRBox]:
        try:
            import pytesseract  # type: ignore[import-untyped]
            from PIL import Image
        except Exception:
            return []
        try:
            img = Image.open(io.BytesIO(frame.image_bytes)).convert("RGB")
            data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
        except Exception:
            return []

        out: list[OCRBox] = []
        n = len(data.get("text", []))
        for i in range(n):
            txt = str(data["text"][i] or "").strip()
            conf_raw = float(data["conf"][i]) if str(data["conf"][i]).lstrip("-").isdigit() else -1.0
            conf = conf_raw / 100.0 if conf_raw >= 0 else 0.0
            if not txt or conf < self._min_confidence:
                continue
            x1, y1 = frame.to_physical_coords(int(data["left"][i]), int(data["top"][i]))
            x2, y2 = frame.to_physical_coords(
                int(data["left"][i]) + int(data["width"][i]),
                int(data["top"][i]) + int(data["height"][i]),
            )
            out.append(
                OCRBox(
                    text=txt,
                    bounds=BoundingBox(x=x1, y=y1, width=max(1, x2 - x1), height=max(1, y2 - y1)),
                    confidence=conf,
                    engine="tesseract",
                )
            )
        return out

    @staticmethod
    def find_text(boxes: list[OCRBox], query: str, *, min_similarity: float = 0.62) -> list[tuple[OCRBox, float]]:
        """Rank OCR boxes matching `query` via exact, substring, token overlap, and fuzzy similarity."""
        q = (query or "").strip().lower()
        if not q:
            return []
        q_compact = "".join(q.split())
        q_tokens = set(q.split())
        matches: list[tuple[OCRBox, float]] = []
        for box in boxes:
            txt = box.text.strip().lower()
            if not txt:
                continue
            txt_compact = "".join(txt.split())
            if txt == q or (q_compact and txt_compact == q_compact):
                score = 1.0
            elif q in txt or (len(q_compact) >= 4 and q_compact in txt_compact):
                denom = max(len(txt_compact), 1)
                score = 0.90 + 0.08 * (len(q_compact) / denom)
            elif txt in q and len(txt) >= 3:
                score = 0.80 * (len(txt) / max(len(q), 1))
            else:
                b_tokens = set(txt.split())
                overlap = len(q_tokens & b_tokens) / max(len(q_tokens), 1) if q_tokens else 0.0
                fuzzy = max(
                    difflib.SequenceMatcher(None, q, txt).ratio(),
                    difflib.SequenceMatcher(None, q_compact, txt_compact).ratio(),
                )
                score = max(overlap * 0.85, fuzzy)
            combined = score * (0.65 + 0.35 * min(1.0, box.confidence))
            if combined >= min_similarity:
                matches.append((box, round(combined, 4)))
        matches.sort(key=lambda pair: (-pair[1], -pair[0].confidence))
        return matches

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "engine": "rapidocr" if (self._rapid_instance is not None or not self._rapid_failed) else "fallback",
                "cache_entries": len(self._cache),
                "cache_hits": self._cache_hits,
                "cache_misses": self._cache_misses,
                "last_duration_ms": self._last_duration_ms,
            }
