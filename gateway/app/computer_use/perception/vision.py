"""OpenCV-based visual state comparison, modal/popup detection, loading detection, and UI contour extraction."""

from __future__ import annotations

import io
import re
from typing import Any

from app.computer_use.schemas import BoundingBox, CaptureFrame, DetectedElement, OCRBox, VerificationDiff

_MODAL_KEYWORDS_RE = re.compile(
    r"\b(?:ok|cancel|close|allow|deny|save|don'?t save|discard|confirm|accept|decline|"
    r"cookies|privacy|error|warning|alert|continue|dismiss|not now|yes|no|retry)\b",
    re.IGNORECASE,
)

_CHALLENGE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("captcha", re.compile(r"(?:captcha|recaptcha|hcaptcha|turnstile|i\s*am\s*not\s*a\s*robot|verify\s*you\s*are\s*human)", re.IGNORECASE)),
    ("anti_bot", re.compile(r"(?:cloudflare|checking\s*your\s*browser)", re.IGNORECASE)),
    ("mfa", re.compile(r"(?:two[\s-]*factor|multi[\s-]*factor|enter\s*verification\s*code|one[\s-]*time\s*passcode)", re.IGNORECASE)),
    ("uac_or_security", re.compile(r"(?:user\s*account\s*control|windows\s*security)", re.IGNORECASE)),
    ("login_wall", re.compile(r"(?:sign\s*in\s*to\s*continue|log\s*in\s*to\s*continue)", re.IGNORECASE)),
    ("paywall", re.compile(r"(?:subscribe\s*to\s*read|paywall)", re.IGNORECASE)),
)


def _decode_bgr(frame: CaptureFrame) -> Any:
    import cv2
    import numpy as np

    arr = np.frombuffer(frame.image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        from PIL import Image

        pil = Image.open(io.BytesIO(frame.image_bytes)).convert("RGB")
        img = cv2.cvtColor(np.array(pil), cv2.COLOR_RGB2BGR)
    return img


class VisionAnalyzer:
    """Fast CPU visual perception using OpenCV (zero VRAM, deterministic visual diffing & UI contour analysis)."""

    def compare_frames(
        self,
        before: CaptureFrame,
        after: CaptureFrame,
        *,
        window_changed: bool = False,
        url_changed: bool = False,
        new_modal_detected: bool = False,
        loading_active: bool = False,
        change_threshold: float = 0.004,
        expect_change: bool = True,
    ) -> VerificationDiff:
        """Compare before/after CaptureFrames and compute pixel diff ratio & structural similarity."""
        import cv2
        import numpy as np

        img_a = _decode_bgr(before)
        img_b = _decode_bgr(after)
        if img_a.shape != img_b.shape:
            img_b = cv2.resize(img_b, (img_a.shape[1], img_a.shape[0]), interpolation=cv2.INTER_AREA)

        gray_a = cv2.cvtColor(img_a, cv2.COLOR_BGR2GRAY)
        gray_b = cv2.cvtColor(img_b, cv2.COLOR_BGR2GRAY)

        abs_diff = cv2.absdiff(gray_a, gray_b)
        changed_pixels = int(np.count_nonzero(abs_diff > 8))
        total_pixels = max(1, gray_a.size)
        diff_ratio = changed_pixels / float(total_pixels)

        # Lightweight normalized correlation similarity (fast SSIM proxy without scikit-image)
        fa = gray_a.astype(np.float32)
        fb = gray_b.astype(np.float32)
        mu_a, mu_b = float(fa.mean()), float(fb.mean())
        va, vb = float(fa.var()), float(fb.var())
        cov = float(((fa - mu_a) * (fb - mu_b)).mean())
        c1, c2 = 6.5025, 58.5225
        ssim = ((2 * mu_a * mu_b + c1) * (2 * cov + c2)) / ((mu_a**2 + mu_b**2 + c1) * (va + vb + c2))
        ssim = max(0.0, min(1.0, float(ssim)))

        visually_changed = diff_ratio >= change_threshold or ssim < 0.992
        changed = visually_changed or window_changed or url_changed
        expected_met = (changed if expect_change else not changed) and not new_modal_detected

        summary = (
            f"diff_ratio={diff_ratio:.4f}, ssim={ssim:.4f}, changed={changed}, "
            f"window_changed={window_changed}, url_changed={url_changed}, modal={new_modal_detected}"
        )
        return VerificationDiff(
            changed=changed,
            pixel_diff_ratio=diff_ratio,
            structural_similarity=ssim,
            window_changed=window_changed,
            url_changed=url_changed,
            new_modal_detected=new_modal_detected,
            loading_active=loading_active,
            expected_met=expected_met,
            summary=summary,
        )

    def detect_ui_contours(self, frame: CaptureFrame, *, max_elements: int = 80) -> list[DetectedElement]:
        """Detect rectangular UI widgets (buttons, inputs, cards, dialogs) via Canny + contour filtering."""
        import cv2

        img = _decode_bgr(frame)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        blurred = cv2.GaussianBlur(gray, (3, 3), 0)
        edges = cv2.Canny(blurred, 40, 130)
        contours, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        frame_area = max(1, frame.width * frame.height)
        elements: list[DetectedElement] = []
        seen_boxes: list[tuple[int, int, int, int]] = []

        for cnt in contours:
            x, y, w, h = cv2.boundingRect(cnt)
            area = w * h
            if w < 18 or h < 14 or area > frame_area * 0.85:
                continue
            aspect = w / float(max(1, h))
            if aspect > 22.0 or aspect < 0.08:
                continue
            # Deduplicate nearly identical overlapping boxes
            if any(abs(x - sx) < 6 and abs(y - sy) < 6 and abs(w - sw) < 10 and abs(h - sh) < 10 for sx, sy, sw, sh in seen_boxes):
                continue
            seen_boxes.append((x, y, w, h))

            px1, py1 = frame.to_physical_coords(x, y)
            px2, py2 = frame.to_physical_coords(x + w, y + h)
            pw, ph = max(1, px2 - px1), max(1, py2 - py1)
            role = "dialog" if (area > frame_area * 0.08 and 0.6 <= aspect <= 2.5) else (
                "textbox" if (w >= 110 and 18 <= h <= 55) else "control"
            )
            elements.append(
                DetectedElement(
                    element_id=f"cv_{len(elements) + 1}",
                    source="cv_contour",
                    role=role,
                    label=f"{role}@{px1},{py1}",
                    bounds=BoundingBox(px1, py1, pw, ph),
                    confidence=0.65,
                )
            )
            if len(elements) >= max_elements:
                break
        return elements

    def detect_modal_dialog(
        self,
        frame: CaptureFrame,
        ocr_boxes: list[OCRBox],
        *,
        contours: list[DetectedElement] | None = None,
    ) -> tuple[bool, list[str]]:
        """Detect unexpected modal popups / dialogs using visual centered overlays + action-button OCR cues."""
        cues: list[str] = []
        cx_min = frame.original_width * 0.15
        cx_max = frame.original_width * 0.85
        cy_min = frame.original_height * 0.12
        cy_max = frame.original_height * 0.88

        ox = frame.region.x if frame.region else 0
        oy = frame.region.y if frame.region else 0

        dialog_hits: list[str] = []
        for box in ocr_boxes:
            bx, by = box.bounds.center
            rel_x, rel_y = bx - ox, by - oy
            if cx_min <= rel_x <= cx_max and cy_min <= rel_y <= cy_max:
                if _MODAL_KEYWORDS_RE.search(box.text):
                    dialog_hits.append(box.text.strip())

        has_dialog_contour = False
        for el in contours if contours is not None else self.detect_ui_contours(frame, max_elements=40):
            if el.role == "dialog":
                ex, ey = el.bounds.center
                if cx_min <= (ex - ox) <= cx_max and cy_min <= (ey - oy) <= cy_max:
                    has_dialog_contour = True
                    break

        if len(dialog_hits) >= 2 and has_dialog_contour:
            cues.extend(dialog_hits[:6])
            return True, cues
        if any(w.lower() in {"error", "warning", "alert", "confirm", "don't save", "accept all"} for w in dialog_hits):
            cues.extend(dialog_hits[:6])
            return True, cues
        return False, cues

    def detect_loading_state(self, frame_a: CaptureFrame, frame_b: CaptureFrame, ocr_boxes: list[OCRBox]) -> bool:
        """Detect active loading spinners/progress indicators via OCR text or small localized animation."""
        for box in ocr_boxes:
            low = box.text.strip().lower()
            if any(tok in low for tok in ("loading", "please wait", "connecting", "fetching", "signing in")):
                return True
        diff = self.compare_frames(frame_a, frame_b, expect_change=True)
        # Small localized flicker (0.1% - 3% of pixels changing without window switch) often indicates a spinner
        return 0.001 <= diff.pixel_diff_ratio <= 0.035

    @staticmethod
    def detect_security_challenge(
        ocr_boxes: list[OCRBox],
        *,
        window_title: str = "",
        url: str | None = None,
    ) -> str | None:
        """Detect CAPTCHA, MFA, login wall, paywall, or UAC prompts (NEVER bypass — trigger human handoff)."""
        combined = " ".join([window_title or "", url or "", *(b.text for b in ocr_boxes[:120])])
        for code, pat in _CHALLENGE_PATTERNS:
            if pat.search(combined):
                return code
        return None
