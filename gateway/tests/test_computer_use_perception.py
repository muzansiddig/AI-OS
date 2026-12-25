"""Milestone 2 tests: ScreenCaptureEngine, RapidOCR OCREngine, OpenCV VisionAnalyzer, and VisualGrounder."""

from __future__ import annotations

import hashlib
import io
import json
import time

import pytest

PIL = pytest.importorskip("PIL")
pytest.importorskip("cv2")
pytest.importorskip("rapidocr_onnxruntime")
from PIL import Image, ImageDraw, ImageFont

from app.computer_use.models.registry import ModelCapabilityRegistry
from app.computer_use.models.resource_manager import ResourceManager
from app.computer_use.perception.capture import ScreenCaptureEngine, ScreenCaptureUnavailableError
from app.computer_use.perception.engine import ComputerPerceptionEngine
from app.computer_use.perception.grounding import VisualGrounder
from app.computer_use.perception.ocr import OCREngine
from app.computer_use.perception.vision import VisionAnalyzer
from app.computer_use.schemas import (
    BoundingBox,
    CaptureFrame,
    DetectedElement,
    HardwareSnapshot,
    InteractionMethod,
    ModelCapabilityEntry,
)
from app.orchestration.model_scheduler import ModelScheduler


def _render_ui_image(*, show_modal: bool = False, extra_banner: str = "") -> bytes:
    """Render a deterministic synthetic desktop UI screenshot with crisp legible labels."""
    img = Image.new("RGB", (800, 500), color=(245, 247, 250))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 22)
    except Exception:
        font = ImageFont.load_default()

    # Top toolbar
    draw.rectangle([20, 20, 780, 75], fill=(225, 232, 240), outline=(60, 75, 95), width=2)
    draw.text((40, 36), "Document Workspace", fill=(15, 23, 42), font=font)

    # Action buttons
    draw.rectangle([50, 120, 250, 175], fill=(37, 99, 235), outline=(20, 50, 140), width=2)
    draw.text((75, 136), "Save Report", fill=(255, 255, 255), font=font)

    draw.rectangle([290, 120, 470, 175], fill=(220, 225, 232), outline=(80, 90, 105), width=2)
    draw.text((335, 136), "Cancel", fill=(15, 23, 42), font=font)

    if extra_banner:
        draw.rectangle([50, 210, 720, 265], fill=(254, 243, 199), outline=(180, 83, 9), width=2)
        draw.text((70, 226), extra_banner, fill=(120, 53, 15), font=font)

    if show_modal:
        draw.rectangle([200, 140, 600, 360], fill=(255, 255, 255), outline=(20, 20, 20), width=3)
        draw.text((230, 170), "Warning", fill=(185, 28, 28), font=font)
        draw.text((230, 215), "Confirm Close Window", fill=(15, 23, 42), font=font)
        draw.rectangle([240, 285, 350, 330], fill=(22, 163, 74), outline=(15, 90, 40), width=2)
        draw.text((275, 296), "OK", fill=(255, 255, 255), font=font)
        draw.rectangle([410, 285, 540, 330], fill=(229, 231, 235), outline=(75, 85, 99), width=2)
        draw.text((440, 296), "Close", fill=(15, 23, 42), font=font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_frame(png_bytes: bytes, *, width: int = 800, height: int = 500, scale: float = 1.0) -> CaptureFrame:
    return CaptureFrame(
        image_bytes=png_bytes,
        media_type="image/png",
        width=width,
        height=height,
        original_width=int(width * scale),
        original_height=int(height * scale),
        scale_x=scale,
        scale_y=scale,
        monitor_id=1,
        dpi_scale=1.0,
        sha256=hashlib.sha256(png_bytes).hexdigest(),
        region=BoundingBox(0, 0, int(width * scale), int(height * scale)),
    )


def test_real_screen_capture_monitors_and_physical_coord_mapping() -> None:
    # Deterministic coordinate scaling check (always runs, even on locked/headless hosts)
    scaled_frame = _make_frame(_render_ui_image(), width=640, height=400, scale=2.0)
    assert scaled_frame.to_physical_coords(320, 200) == (640, 400)

    cap = ScreenCaptureEngine()
    try:
        monitors = cap.list_monitors()
        assert len(monitors) >= 1
        primary = monitors[0]
        assert primary.width >= 320 and primary.height >= 240
        assert primary.dpi_scale >= 0.5

        frame = cap.capture(monitor_id=1, max_width=640, image_format="PNG")
    except ScreenCaptureUnavailableError as exc:
        pytest.skip(f"Live screen capture unavailable (locked/headless display): {exc}")
    assert frame.image_bytes.startswith(b"\x89PNG")
    assert frame.width <= 640
    assert frame.original_width == primary.width
    px, py = frame.to_physical_coords(frame.width // 2, frame.height // 2)
    assert abs(px - (primary.left + primary.width // 2)) <= 4
    assert abs(py - (primary.top + primary.height // 2)) <= 4


def test_real_rapidocr_extraction_caching_and_modal_detection() -> None:
    ocr = OCREngine(cache_size=16, min_confidence=0.4)
    vision = VisionAnalyzer()

    base_png = _render_ui_image(show_modal=False)
    frame_base = _make_frame(base_png)

    boxes = ocr.extract_text_boxes(frame_base)
    assert len(boxes) >= 2
    save_matches = ocr.find_text(boxes, "Save Report")
    assert len(save_matches) >= 1
    top_box, top_score = save_matches[0]
    assert top_score >= 0.70
    cx, cy = top_box.bounds.center
    # Must localize inside the drawn "Save Report" button [50..250, 120..175]
    assert 40 <= cx <= 260
    assert 110 <= cy <= 185

    # Second identical frame hits LRU cache without re-running ONNX
    boxes_cached = ocr.extract_text_boxes(frame_base)
    assert len(boxes_cached) == len(boxes)
    assert ocr.stats()["cache_hits"] == 1

    # Modal dialog detection on popup frame
    modal_png = _render_ui_image(show_modal=True)
    frame_modal = _make_frame(modal_png)
    modal_boxes = ocr.extract_text_boxes(frame_modal)
    contours = vision.detect_ui_contours(frame_modal)
    assert len(contours) >= 2
    has_modal, cues = vision.detect_modal_dialog(frame_modal, modal_boxes, contours=contours)
    assert has_modal is True
    assert len(cues) >= 1

    # Visual state diffing: identical vs changed
    diff_same = vision.compare_frames(frame_base, frame_base, expect_change=False)
    assert diff_same.changed is False
    assert diff_same.structural_similarity > 0.999
    assert diff_same.expected_met is True

    diff_popup = vision.compare_frames(frame_base, frame_modal, new_modal_detected=True, expect_change=True)
    assert diff_popup.changed is True
    assert diff_popup.pixel_diff_ratio > 0.05
    assert diff_popup.new_modal_detected is True
    assert diff_popup.expected_met is False  # Unexpected modal flags failed expectation!


def test_security_challenge_detection_and_tiered_grounding() -> None:
    ocr = OCREngine()
    vision = VisionAnalyzer()

    # CAPTCHA cue detected without bypassing
    captcha_png = _render_ui_image(extra_banner="Please Verify you are human CAPTCHA")
    captcha_frame = _make_frame(captcha_png)
    captcha_boxes = ocr.extract_text_boxes(captcha_frame)
    ch = vision.detect_security_challenge(captcha_boxes)
    assert ch is not None
    assert any(k in ch for k in ("captcha", "verify you are human"))

    # Tiered grounding: UIA semantic beats OCR; VLM triggers only when semantic & OCR miss
    reg = ModelCapabilityRegistry()
    reg.register(
        ModelCapabilityEntry(
            model_name="moondream",
            model_type="vision",
            runtime="ollama",
            required_ram_gb=2.0,
            required_vram_gb=1.6,
            supported_tasks=("visual_grounding",),
            vision_support=True,
            installed=True,
        )
    )
    rm = ResourceManager(registry=reg, gpu_probe=lambda: ("MX450", 2048.0, 1600.0), display_probe=lambda: True)
    # Stub snapshot to ensure FULL mode for VLM test
    rm.snapshot = lambda refresh_gpu=True: HardwareSnapshot(  # type: ignore[method-assign]
        timestamp=time.time(),
        cpu_cores_physical=4,
        cpu_cores_logical=8,
        cpu_percent=10.0,
        ram_total_gb=16.0,
        ram_available_gb=6.0,
        ram_used_percent=62.5,
        gpu_name="MX450",
        vram_total_mb=2048.0,
        vram_free_mb=1600.0,
        has_display=True,
    )
    vlm_calls: list[str] = []

    def _fake_vlm(agent_id: str, sys_p: str, usr_p: str) -> str:
        vlm_calls.append(usr_p)
        return json.dumps({"found": True, "x": 640, "y": 320, "width": 80, "height": 40, "confidence": 0.88, "reason": "icon match"})

    sched = ModelScheduler(test_backend=_fake_vlm, default_model="moondream")
    grounder = VisualGrounder(ocr_engine=ocr, scheduler=sched, res_manager=rm)

    base_frame = _make_frame(_render_ui_image())
    uia_el = DetectedElement(
        element_id="uia_save",
        source="uia",
        role="button",
        label="Save Report",
        bounds=BoundingBox(50, 120, 200, 55),
    )

    # 1. Semantic UIA wins over OCR and never invokes VLM
    cands = grounder.ground_target("Save Report", semantic_elements=[uia_el], frame=base_frame)
    assert cands[0].method == InteractionMethod.UIA_ACCESSIBILITY
    assert vlm_calls == []

    # 2. Target with no UIA element falls back to RapidOCR without calling VLM
    cands_ocr = grounder.ground_target("Cancel", semantic_elements=[], frame=base_frame)
    assert cands_ocr[0].method == InteractionMethod.VISUAL_OCR
    assert vlm_calls == []

    # 3. Unlabeled icon missing from UIA and OCR invokes local VLM on demand
    cands_vlm = grounder.ground_target("Blue Gear Settings Icon", semantic_elements=[], frame=base_frame)
    assert len(cands_vlm) == 1
    assert cands_vlm[0].method == InteractionMethod.VISUAL_VLM
    assert cands_vlm[0].coords == (640, 320)
    assert len(vlm_calls) == 1


def test_computer_perception_engine_end_to_end() -> None:
    png_a = _render_ui_image(show_modal=False)
    png_b = _render_ui_image(show_modal=True)
    frames = [png_a, png_b]
    idx = {"n": 0}

    def _grab(_reg, _mon):
        b = frames[min(idx["n"], len(frames) - 1)]
        idx["n"] += 1
        return b, 800, 500, 800, 500, 1.0

    engine = ComputerPerceptionEngine(capture_engine=ScreenCaptureEngine(raw_grabber=_grab))
    snap1, f1 = engine.perceive(active_app="notepad", window_id="w1", window_title="Draft - Notepad", run_contours=True)
    assert snap1.trusted is False
    assert snap1.modal_detected is False
    assert len(snap1.ocr_boxes) >= 2

    snap2, f2 = engine.perceive(active_app="notepad", window_id="w1", window_title="Draft - Notepad", run_contours=True)
    assert snap2.modal_detected is True
    diff = engine.verify_transition(f1, f2, before_snapshot=snap1, after_snapshot=snap2, expect_change=True)
    assert diff.changed is True
    assert diff.new_modal_detected is True
    assert diff.expected_met is False
