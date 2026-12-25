"""Milestone 5 tests: Closed-loop execution, modal recovery, checkpoints, Excel/EML docs, provenance, and API."""

from __future__ import annotations

import io
import threading
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

pytest.importorskip("PIL")
pytest.importorskip("cv2")
pytest.importorskip("rapidocr_onnxruntime")
pytest.importorskip("openpyxl")
from PIL import Image, ImageDraw, ImageFont

from app.computer_use.adapters.os_windows import WindowsOSAdapter
from app.computer_use.documents.email_draft import LocalEmailDraftBuilder
from app.computer_use.documents.spreadsheet import SpreadsheetBuilder
from app.computer_use.loop.checkpoints import CheckpointStore
from app.computer_use.loop.runner import ClosedLoopComputerUseRunner, ComputerUseStep
from app.computer_use.perception.capture import ScreenCaptureEngine
from app.computer_use.perception.engine import ComputerPerceptionEngine
from app.computer_use.research.extractor import ContactRecord, InternetIntelligenceExtractor
from app.computer_use.strategy.engine import InteractionStrategyEngine
from app.desktop.backend import MockDesktopBackend
from app.main import app
from app.security.auth import DEFAULT_SCOPES, auth_manager
from app.storage.database import Database


def _render_screen(state: str) -> bytes:
    img = Image.new("RGB", (800, 500), color=(245, 247, 250))
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 22)
    except Exception:
        font = ImageFont.load_default()

    draw.rectangle([40, 100, 260, 160], fill=(37, 99, 235), outline=(20, 50, 140), width=2)
    draw.text((70, 118), "Export Data", fill=(255, 255, 255), font=font)

    if state == "modal":
        draw.rectangle([200, 130, 600, 360], fill=(255, 255, 255), outline=(20, 20, 20), width=3)
        draw.text((230, 165), "Warning", fill=(185, 28, 28), font=font)
        draw.text((230, 210), "Unexpected Popup Notice", fill=(15, 23, 42), font=font)
        draw.rectangle([250, 280, 360, 325], fill=(22, 163, 74), outline=(15, 90, 40), width=2)
        draw.text((285, 290), "OK", fill=(255, 255, 255), font=font)
    elif state == "exported":
        draw.rectangle([40, 220, 740, 380], fill=(220, 252, 231), outline=(22, 163, 74), width=3)
        draw.text((70, 275), "Export Complete Successfully", fill=(20, 83, 45), font=font)
    elif state == "captcha":
        draw.rectangle([60, 180, 720, 280], fill=(254, 243, 199), outline=(180, 83, 9), width=3)
        draw.text((90, 215), "Please verify you are human reCAPTCHA", fill=(120, 53, 15), font=font)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_closed_loop_unexpected_modal_recovery_and_visual_verification(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "loop.db")
    screen_state = {"mode": "modal"}

    class _InteractiveMockBackend(MockDesktopBackend):
        def click(self, element_id: str | None = None, coords: tuple[int, int] | None = None) -> dict[str, Any]:
            res = super().click(element_id=element_id, coords=coords)
            if coords is not None:
                x, y = coords
                if screen_state["mode"] == "modal" and 230 <= x <= 380 and 260 <= y <= 340:
                    screen_state["mode"] = "clean"
                elif screen_state["mode"] == "clean" and 30 <= x <= 280 and 90 <= y <= 175:
                    screen_state["mode"] = "exported"
            return res

    backend = _InteractiveMockBackend()
    cap = ScreenCaptureEngine(raw_grabber=lambda _r, _m: (_render_screen(screen_state["mode"]), 800, 500, 800, 500, 1.0))
    perception = ComputerPerceptionEngine(capture_engine=cap)
    runner = ClosedLoopComputerUseRunner(
        perception=perception,
        strategy=InteractionStrategyEngine(perception=perception, database=db),
        checkpoints=CheckpointStore(database=db),
        desktop_backend=backend,
        os_adapter=WindowsOSAdapter(workspace_root=tmp_path),
        spreadsheet_builder=SpreadsheetBuilder(workspace_root=tmp_path),
        email_draft_builder=LocalEmailDraftBuilder(workspace_root=tmp_path),
    )

    result = runner.run_plan(
        owner_id="owner_test",
        objective="Click Export Data even if a popup appears",
        steps=[
            ComputerUseStep(step_id="s1", action="click", target="Export Data", max_retries=4),
        ],
    )
    assert result["state"] == "COMPLETED"
    assert screen_state["mode"] == "exported"
    assert any(r["strategy"] == "dismiss_modal" for r in result["recovery_history"])
    assert result["outcomes"][0]["verified"] is True


def test_closed_loop_checkpoint_interruption_resumption_and_confirmation_gate(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "chk.db")
    cap = ScreenCaptureEngine(raw_grabber=lambda _r, _m: (_render_screen("clean"), 800, 500, 800, 500, 1.0))
    perception = ComputerPerceptionEngine(capture_engine=cap)
    store = CheckpointStore(database=db)
    runner = ClosedLoopComputerUseRunner(
        perception=perception,
        strategy=InteractionStrategyEngine(perception=perception, database=db),
        checkpoints=store,
        desktop_backend=MockDesktopBackend(),
        os_adapter=WindowsOSAdapter(workspace_root=tmp_path),
        spreadsheet_builder=SpreadsheetBuilder(workspace_root=tmp_path),
        email_draft_builder=LocalEmailDraftBuilder(workspace_root=tmp_path),
    )

    steps = [
        ComputerUseStep(step_id="s1", action="write_workspace_file", target="report.txt", text="Quarterly findings"),
        ComputerUseStep(
            step_id="s2",
            action="create_spreadsheet",
            target="output/data.xlsx",
            params={"path": "output/data.xlsx", "headers": ["Metric", "Value"], "rows": [["Revenue", 42000]]},
        ),
        ComputerUseStep(
            step_id="s3",
            action="create_email_draft",
            target="output/report_draft.eml",
            params={"path": "output/report_draft.eml", "to": "team@example.org", "subject": "Report", "body": "See attached.", "attachments": ["output/data.xlsx"]},
        ),
    ]

    # Cancel before running step 1 -> checkpoint saved as CANCELLED at index 0
    cancel_ev = threading.Event()
    cancel_ev.set()
    r_cancel = runner.run_plan(owner_id="u1", objective="Docs pipeline", steps=steps, task_id="task_resume_1", cancel_event=cancel_ev)
    assert r_cancel["state"] == "CANCELLED"
    chk = store.load("u1", "task_resume_1")
    assert chk is not None and chk.current_step_index == 0

    # Resume cleanly from checkpoint -> completes all 3 steps and verifies .xlsx + .eml!
    r_done = runner.run_plan(owner_id="u1", objective="Docs pipeline", steps=steps, task_id="task_resume_1", start_from_checkpoint=True)
    assert r_done["state"] == "COMPLETED"
    assert r_done["completed_count"] == 3
    assert (tmp_path / "output" / "data.xlsx").is_file()
    assert (tmp_path / "output" / "report_draft.eml").is_file()
    assert r_done["outcomes"][1]["details"]["verified"] is True
    assert r_done["outcomes"][2]["details"]["sent"] is False

    # Tier-4 irreversible action pauses in WAITING_CONFIRMATION
    r_gate = runner.run_plan(
        owner_id="u1",
        objective="Attempt send without confirmation",
        steps=[ComputerUseStep(step_id="s_send", action="send_email", target="Send Email")],
    )
    assert r_gate["state"] == "WAITING_CONFIRMATION"

    # Security challenge (CAPTCHA) pauses in WAITING_HUMAN_CHALLENGE without bypassing
    cap_ch = ScreenCaptureEngine(raw_grabber=lambda _r, _m: (_render_screen("captcha"), 800, 500, 800, 500, 1.0))
    runner_ch = ClosedLoopComputerUseRunner(
        perception=ComputerPerceptionEngine(capture_engine=cap_ch),
        checkpoints=store,
        desktop_backend=MockDesktopBackend(),
    )
    r_ch = runner_ch.run_plan(
        owner_id="u1",
        objective="Handle challenge honestly",
        steps=[ComputerUseStep(step_id="s_ch", action="click", target="Export Data")],
    )
    assert r_ch["state"] == "WAITING_HUMAN_CHALLENGE"


def test_internet_intelligence_extractor_honest_provenance_no_fabrication(tmp_path: Path) -> None:
    ext = InternetIntelligenceExtractor()
    rec_found = ext.extract_contact_record(
        company_name="Northern Talent Group",
        official_website="https://northerntalent.ca",
        pages=[
            {
                "url": "https://northerntalent.ca/contact",
                "text": "Reach our Toronto and Vancouver offices at careers@northerntalent.ca or call (416) 555-0199.",
                "links": [{"text": "Contact Us", "href": "https://northerntalent.ca/contact"}],
            }
        ],
    )
    assert rec_found.email_status == "found"
    assert "careers@northerntalent.ca" in rec_found.emails
    assert rec_found.phone_status == "found"
    assert "+1-416-555-0199" in rec_found.phones
    assert rec_found.location_status == "found"
    assert "Toronto" in rec_found.locations
    assert rec_found.verification_status == "verified_official_site"

    # Missing contact details MUST stay empty and be marked not_verified (never fabricated!)
    rec_missing = ext.extract_contact_record(
        company_name="Silent Recruiting Co",
        official_website="https://silentrecruiting.ca",
        pages=[{"url": "https://silentrecruiting.ca", "text": "We hire engineers across Canada.", "links": []}],
    )
    assert rec_missing.emails == []
    assert rec_missing.email_status == "not_verified"
    assert rec_missing.phones == []
    assert rec_missing.phone_status == "not_verified"

    # Build and verify real Excel workbook from ContactRecords
    sb = SpreadsheetBuilder(workspace_root=tmp_path)
    out = sb.create_workbook(
        "canadian_recruiters.xlsx",
        sheet_name="Recruiters",
        headers=ContactRecord.spreadsheet_headers(),
        rows=[rec_found.to_row(), rec_missing.to_row()],
    )
    assert out["verified"] is True
    read_back = sb.read_workbook("canadian_recruiters.xlsx")
    assert read_back["row_count"] == 2
    assert read_back["rows"][0][0] == "Northern Talent Group"


def test_gateway_computer_use_api_routes() -> None:
    auth_manager.configure(api_key="test-cu-key-12345")
    client = TestClient(app)
    headers = {"Authorization": "Bearer test-cu-key-12345"}

    r_status = client.get("/computer-use/status", headers=headers)
    assert r_status.status_code == 200
    body = r_status.json()
    assert "hardware" in body and "operating_mode" in body

    r_models = client.get("/computer-use/models", headers=headers)
    assert r_models.status_code == 200
    assert isinstance(r_models.json().get("models"), list)

    r_chk = client.get("/computer-use/checkpoints", headers=headers)
    assert r_chk.status_code == 200
    assert isinstance(r_chk.json().get("checkpoints"), list)
