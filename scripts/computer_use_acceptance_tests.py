"""Phase 10 Real-World Acceptance Test Runner (Tests A, B, C, D, E).

Executes real workflows with live Chrome (Playwright + CDP), real RapidOCR + OpenCV perception,
real Excel (.xlsx) generation & independent verification, real .eml draft creation, and real
recovery & unknown-interface handling. Saves screenshots, execution logs, and honest pass/fail JSON.

Usage:
    uv run --project gateway --frozen --extra dev --extra computer-use --no-sync python scripts/computer_use_acceptance_tests.py
"""

from __future__ import annotations

import datetime as dt
import http.server
import json
import random
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = REPO_ROOT / "gateway"
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter
from app.computer_use.adapters.os_windows import WindowsOSAdapter
from app.computer_use.documents.email_draft import LocalEmailDraftBuilder
from app.computer_use.documents.spreadsheet import SpreadsheetBuilder
from app.computer_use.loop.checkpoints import CheckpointStore
from app.computer_use.loop.runner import ClosedLoopComputerUseRunner, ComputerUseStep
from app.computer_use.models.resource_manager import resource_manager
from app.computer_use.perception.engine import ComputerPerceptionEngine
from app.computer_use.research.extractor import ContactRecord, InternetIntelligenceExtractor
from app.computer_use.strategy.engine import InteractionStrategyEngine
from app.intelligence.verifier import VerificationEngine
from app.storage.database import Database

# 20 real recruitment companies operating in Canada (official public websites)
CANADIAN_RECRUITERS: list[tuple[str, str]] = [
    ("Randstad Canada", "https://www.randstad.ca/"),
    ("Robert Half Canada", "https://www.roberthalf.com/ca/en"),
    ("Hays Canada", "https://www.hays.ca/"),
    ("Michael Page Canada", "https://www.michaelpage.ca/"),
    ("Adecco Canada", "https://www.adecco.ca/"),
    ("Manpower Canada", "https://www.manpower.ca/"),
    ("Kelly Services Canada", "https://www.kellyservices.ca/"),
    ("Express Employment Professionals Canada", "https://www.expresspros.com/ca/"),
    ("Aerotek Canada", "https://www.aerotek.com/en-ca"),
    ("TEKsystems Canada", "https://www.teksystems.com/en-ca"),
    ("Robert Walters Canada", "https://www.robertwalters.ca/"),
    ("Drake International Canada", "https://ca.drakeintl.com/"),
    ("Altis Recruitment", "https://www.altisrecruitment.com/"),
    ("Procom", "https://www.procomservices.com/"),
    ("S.i. Systems", "https://www.sisystems.com/"),
    ("LRO Staffing", "https://www.lrostaffing.com/"),
    ("Angus One", "https://www.angusone.com/"),
    ("Swim Recruiting", "https://www.swimrecruiting.com/"),
    ("TalentWorld", "https://www.talentworld.com/"),
    ("Bilingual Source", "https://www.bilingualsource.com/"),
]


def _save_png(evidence_dir: Path, name: str, data: bytes) -> str:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    p = evidence_dir / name
    p.write_bytes(data)
    return str(p)


def run_test_a_browser_research(work_root: Path, evidence_dir: Path) -> dict[str, Any]:
    """TEST A: Visit 20 Canadian recruitment companies' official websites in Chrome, verify contacts, save Excel."""
    t0 = time.perf_counter()
    extractor = InternetIntelligenceExtractor()
    sb = SpreadsheetBuilder(workspace_root=work_root)
    browser = PlaywrightBrowserAdapter(
        browser_kind="chrome",
        headless=True,
        workspace_root=work_root,
        allow_local_fixture=False,
    )
    records: list[ContactRecord] = []
    screenshots: list[str] = []
    logs: list[str] = []

    try:
        browser.start()
        for idx, (company, url) in enumerate(CANADIAN_RECRUITERS, start=1):
            pages: list[dict[str, Any]] = []
            challenge: str | None = None
            err: str | None = None
            try:
                nav = browser.navigate(url, timeout_ms=14_000)
                challenge = nav.get("challenge_detected")
                if not challenge:
                    page_data = browser.extract_page_content(max_chars=20_000)
                    challenge = page_data.get("challenge_detected")
                    if not challenge:
                        pages.append(page_data)
                        # Save evidence screenshot for first 3 visited official sites
                        if idx <= 3:
                            vp = browser.capture_viewport()
                            screenshots.append(_save_png(evidence_dir, f"test_a_company_{idx}.png", vp.image_bytes))
                        # Follow company's own Contact page if found and no email/phone yet
                        contact_url = extractor.find_contact_page_url(page_data["url"], page_data.get("links"))
                        if contact_url and contact_url != page_data["url"]:
                            try:
                                nav_c = browser.navigate(contact_url, timeout_ms=12_000)
                                if not nav_c.get("challenge_detected"):
                                    c_data = browser.extract_page_content(max_chars=20_000)
                                    if not c_data.get("challenge_detected"):
                                        pages.append(c_data)
                            except Exception as c_exc:
                                logs.append(f"[{idx}] {company}: contact page skipped ({type(c_exc).__name__})")
            except Exception as exc:
                err = f"{type(exc).__name__}: {str(exc)[:140]}"

            rec = extractor.extract_contact_record(
                company_name=company,
                official_website=url,
                pages=pages,
                challenge_detected=challenge,
                error=err,
            )
            records.append(rec)
            logs.append(
                f"[{idx:02d}/20] {company}: status={rec.verification_status}, "
                f"emails={len(rec.emails)}({rec.email_status}), phones={len(rec.phones)}({rec.phone_status}), "
                f"locs={len(rec.locations)}"
            )
    finally:
        browser.close()

    xl = sb.create_workbook(
        "canadian_recruitment_companies.xlsx",
        sheet_name="Canada Recruiters",
        headers=ContactRecord.spreadsheet_headers(),
        rows=[r.to_row() for r in records],
    )
    verified_sites = sum(1 for r in records if r.verification_status in {"verified_official_site", "partial_verified"})
    blocked_sites = sum(1 for r in records if r.verification_status == "blocked_challenge")
    unreachable_sites = sum(1 for r in records if r.verification_status == "unreachable")
    passed = xl["verified"] and len(records) == 20 and verified_sites >= 10

    return {
        "test_id": "TEST_A",
        "name": "Browser Research — 20 Canadian Recruitment Companies to Verified Excel",
        "passed": passed,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "expected": "20 Canadian recruiters visited via live Chrome, honest provenance recorded, verified .xlsx saved.",
        "actual": {
            "total_companies": len(records),
            "verified_or_partial_sites": verified_sites,
            "blocked_challenge_sites": blocked_sites,
            "unreachable_sites": unreachable_sites,
            "companies_with_found_email": sum(1 for r in records if r.email_status == "found"),
            "companies_with_found_phone": sum(1 for r in records if r.phone_status == "found"),
            "spreadsheet_path": xl["path"],
            "spreadsheet_verified": xl["verified"],
        },
        "screenshots": screenshots,
        "logs": logs,
        "records": [r.to_dict() for r in records],
    }


def run_test_b_desktop_workflow(work_root: Path, db: Database) -> dict[str, Any]:
    """TEST B: Open document, extract structured info, create verified spreadsheet in target dir."""
    t0 = time.perf_counter()
    os_ad = WindowsOSAdapter(workspace_root=work_root)
    sb = SpreadsheetBuilder(workspace_root=work_root)

    source_doc = (
        "Q4 Regional Operations Summary\n"
        "Region: Ontario | Headcount: 145 | Quarterly Revenue CAD: 1280000 | Lead: Sarah Chen\n"
        "Region: British Columbia | Headcount: 92 | Quarterly Revenue CAD: 890000 | Lead: David Patel\n"
        "Region: Quebec | Headcount: 110 | Quarterly Revenue CAD: 1040000 | Lead: Claire Tremblay\n"
        "Region: Alberta | Headcount: 68 | Quarterly Revenue CAD: 715000 | Lead: Marcus Reid\n"
    )
    os_ad.write_text_file("inbox/q4_operations_brief.txt", source_doc)
    raw_text = os_ad.read_text_file("inbox/q4_operations_brief.txt")

    extracted_rows: list[list[Any]] = []
    for line in raw_text.splitlines():
        if line.startswith("Region:"):
            parts = [p.split(":", 1)[1].strip() for p in line.split("|")]
            if len(parts) == 4:
                extracted_rows.append([parts[0], int(parts[1]), int(parts[2]), parts[3]])

    runner = ClosedLoopComputerUseRunner(
        perception=ComputerPerceptionEngine(),
        strategy=InteractionStrategyEngine(database=db),
        checkpoints=CheckpointStore(database=db),
        os_adapter=os_ad,
        spreadsheet_builder=sb,
    )
    res = runner.run_plan(
        owner_id="acceptance",
        objective="Extract Q4 document table and save verified Excel spreadsheet",
        steps=[
            ComputerUseStep(
                step_id="b1",
                action="create_spreadsheet",
                target="exports/q4_operations_summary.xlsx",
                params={
                    "path": "exports/q4_operations_summary.xlsx",
                    "sheet_name": "Q4 Operations",
                    "headers": ["Region", "Headcount", "Quarterly Revenue CAD", "Lead"],
                    "rows": extracted_rows,
                },
            )
        ],
    )
    xl_path = work_root / "exports" / "q4_operations_summary.xlsx"
    ver = VerificationEngine.verify_spreadsheet_artifact(
        xl_path,
        expected_sheet="Q4 Operations",
        min_data_rows=4,
        required_columns=["Region", "Headcount", "Quarterly Revenue CAD", "Lead"],
    )
    passed = res["state"] == "COMPLETED" and ver.independently_verified
    return {
        "test_id": "TEST_B",
        "name": "Desktop Workflow — Document Extraction to Verified Spreadsheet",
        "passed": passed,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "expected": "Read source document, extract 4 structured rows, write & verify exports/q4_operations_summary.xlsx.",
        "actual": {
            "runner_state": res["state"],
            "rows_extracted": len(extracted_rows),
            "spreadsheet_path": str(xl_path),
            "independent_verification": ver.to_dict(),
        },
        "screenshots": [],
        "logs": [f"Read inbox/q4_operations_brief.txt ({len(raw_text)} chars)", f"Created & verified {xl_path.name} ({len(extracted_rows)} rows)"],
    }


def run_test_c_multi_app_workflow(work_root: Path, evidence_dir: Path, db: Database) -> dict[str, Any]:
    """TEST C: Live browser research -> organized Markdown report -> reviewable .eml email draft (not sent)."""
    t0 = time.perf_counter()
    browser = PlaywrightBrowserAdapter(browser_kind="chrome", headless=True, workspace_root=work_root, allow_local_fixture=False)
    sources: list[dict[str, str]] = []
    screenshots: list[str] = []
    logs: list[str] = []

    target_urls = [
        ("Playwright Python Docs", "https://playwright.dev/python/docs/intro"),
        ("FastAPI Official Docs", "https://fastapi.tiangolo.com/"),
    ]
    try:
        browser.start()
        for idx, (label, url) in enumerate(target_urls, start=1):
            nav = browser.navigate(url, timeout_ms=15_000)
            page = browser.extract_page_content(max_chars=4000)
            if idx == 1:
                vp = browser.capture_viewport()
                screenshots.append(_save_png(evidence_dir, "test_c_research_page.png", vp.image_bytes))
            snippet = " ".join(page["text"].split())[:320]
            sources.append({"label": label, "title": page["title"], "url": page["url"], "excerpt": snippet})
            logs.append(f"Visited {page['url']} (title='{page['title']}', status={nav.get('status_code')})")
    finally:
        browser.close()

    report_lines = [
        "# Browser Automation & Local API Research Brief",
        "",
        "## Verified Public Sources",
    ]
    for s in sources:
        report_lines.append(f"- **{s['label']}** — {s['title']} ({s['url']})")
        report_lines.append(f"  - Excerpt: {s['excerpt']}")
    report_md = "\n".join(report_lines) + "\n"

    runner = ClosedLoopComputerUseRunner(
        perception=ComputerPerceptionEngine(),
        strategy=InteractionStrategyEngine(database=db),
        checkpoints=CheckpointStore(database=db),
        os_adapter=WindowsOSAdapter(workspace_root=work_root),
        email_draft_builder=LocalEmailDraftBuilder(workspace_root=work_root),
    )
    res = runner.run_plan(
        owner_id="acceptance",
        objective="Save research report and prepare email draft without sending",
        steps=[
            ComputerUseStep(step_id="c1", action="write_workspace_file", target="reports/tech_brief.md", text=report_md),
            ComputerUseStep(
                step_id="c2",
                action="create_email_draft",
                target="reports/tech_brief_draft.eml",
                params={
                    "path": "reports/tech_brief_draft.eml",
                    "to": "engineering-lead@example.org",
                    "subject": "Research Brief: Playwright & FastAPI Architecture",
                    "body": "Please review the attached research brief compiled from verified official documentation.\n\n" + report_md[:800],
                    "attachments": ["reports/tech_brief.md"],
                },
            ),
        ],
    )
    rep_ok = (work_root / "reports" / "tech_brief.md").is_file()
    eml_ok = (work_root / "reports" / "tech_brief_draft.eml").is_file()
    not_sent = res["outcomes"][-1]["details"].get("sent") is False if res["outcomes"] else False
    passed = res["state"] == "COMPLETED" and len(sources) == 2 and rep_ok and eml_ok and not_sent
    return {
        "test_id": "TEST_C",
        "name": "Multi-Application Workflow — Live Research -> Report -> Email Draft",
        "passed": passed,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "expected": "Live browser research on 2 official docs, organized report saved, .eml draft prepared without sending.",
        "actual": {
            "sources_collected": len(sources),
            "report_exists": rep_ok,
            "email_draft_exists": eml_ok,
            "email_sent": not not_sent,
            "runner_state": res["state"],
        },
        "screenshots": screenshots,
        "logs": logs,
    }


def run_test_d_visual_recovery(work_root: Path, evidence_dir: Path, db: Database) -> dict[str, Any]:
    """TEST D: Live Chrome app with an unexpected blocking modal popup + recovery to complete original task."""
    t0 = time.perf_counter()
    html = """<!doctype html>
<html>
<head><title>Desktop-Style Task App</title>
<style>
  body { font-family: Arial, sans-serif; background: #f1f5f9; padding: 30px; }
  #exportBtn { background: #1d4ed8; color: white; font-size: 22px; padding: 14px 28px; border: 2px solid #1e3a8a; cursor: pointer; }
  #modalOverlay { position: fixed; inset: 0; background: rgba(15,23,42,0.55); display: flex; align-items: center; justify-content: center; }
  #modalBox { background: white; border: 3px solid #111827; padding: 28px 36px; width: 420px; text-align: center; }
  #okBtn { background: #16a34a; color: white; font-size: 20px; padding: 10px 26px; border: 2px solid #14532d; cursor: pointer; }
  #resultBanner { margin-top: 30px; font-size: 24px; color: #166534; font-weight: bold; }
</style>
</head>
<body>
  <h1>Operations Console</h1>
  <button id="exportBtn" type="button" onclick="document.getElementById('resultBanner').innerText='EXPORT COMPLETED: 42 RECORDS';">Export Ledger</button>
  <div id="resultBanner">Ready</div>
  <div id="modalOverlay">
    <div id="modalBox">
      <h2 style="color:#b91c1c;">Warning</h2>
      <p>Unexpected Session Notice — Confirm to continue.</p>
      <button id="okBtn" type="button" onclick="document.getElementById('modalOverlay').style.display='none';">OK</button>
    </div>
  </div>
</body></html>"""

    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), _H)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    browser = PlaywrightBrowserAdapter(browser_kind="chrome", headless=True, workspace_root=work_root, allow_local_fixture=True)
    screenshots: list[str] = []
    try:
        browser.start()
        browser.navigate(f"http://127.0.0.1:{port}/")
        screenshots.append(_save_png(evidence_dir, "test_d_before_popup.png", browser.capture_viewport().image_bytes))

        perc = ComputerPerceptionEngine()
        runner = ClosedLoopComputerUseRunner(
            perception=perc,
            strategy=InteractionStrategyEngine(perception=perc, database=db),
            checkpoints=CheckpointStore(database=db),
            browser_adapter=browser,
        )
        res = runner.run_plan(
            owner_id="acceptance",
            objective="Dismiss unexpected popup and click Export Ledger",
            use_browser=True,
            steps=[ComputerUseStep(step_id="d1", action="click", target="Export Ledger", max_retries=4)],
        )
        screenshots.append(_save_png(evidence_dir, "test_d_after_recovery.png", browser.capture_viewport().image_bytes))
        final_text = browser.extract_page_content()["text"]
    finally:
        browser.close()
        srv.shutdown()
        srv.server_close()

    popup_recovered = any(r["strategy"] == "dismiss_modal" for r in res["recovery_history"])
    goal_met = "EXPORT COMPLETED: 42 RECORDS" in final_text
    passed = res["state"] == "COMPLETED" and popup_recovered and goal_met
    return {
        "test_id": "TEST_D",
        "name": "Visual Recovery — Unexpected Modal Dismissal & Task Completion",
        "passed": passed,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "expected": "Detect blocking popup visually, dismiss via RecoveryAgent, then click Export Ledger.",
        "actual": {
            "runner_state": res["state"],
            "popup_recovered": popup_recovered,
            "goal_text_verified": goal_met,
            "recovery_history": res["recovery_history"],
        },
        "screenshots": screenshots,
        "logs": [f"Recovery events: {len(res['recovery_history'])}", f"Final banner verified={goal_met}"],
    }


def run_test_e_unknown_interface(work_root: Path, evidence_dir: Path, db: Database) -> dict[str, Any]:
    """TEST E: Unfamiliar randomized UI (randomized IDs & layout; ZERO hardcoded coords or selectors)."""
    t0 = time.perf_counter()
    rng = random.Random(int(time.time()))
    rand_input_id = f"fld_{rng.randint(10000, 99999)}"
    rand_btn_id = f"act_{rng.randint(10000, 99999)}"
    pad_left = rng.randint(40, 320)
    pad_top = rng.randint(30, 180)

    html = f"""<!doctype html>
<html>
<head><title>Unfamiliar Inventory Portal</title>
<style>
  body {{ font-family: Arial, sans-serif; background: #fafaf9; padding-left: {pad_left}px; padding-top: {pad_top}px; }}
  .card {{ background: white; border: 2px solid #cbd5e1; padding: 24px; width: 460px; }}
  input {{ font-size: 18px; padding: 8px 12px; width: 320px; margin-bottom: 16px; display: block; }}
  button {{ font-size: 18px; padding: 10px 22px; background: #0f766e; color: white; border: none; cursor: pointer; }}
  #out {{ margin-top: 20px; font-size: 20px; color: #0f766e; }}
</style>
</head>
<body>
  <div class="card">
    <h2>Batch Allocation Desk</h2>
    <input id="{rand_input_id}" type="text" aria-label="Client Reference Code" placeholder="Client Reference Code" />
    <button id="{rand_btn_id}" type="button" onclick="document.getElementById('out').innerText='ALLOCATED:' + document.getElementById('{rand_input_id}').value;">Generate Summary</button>
    <div id="out">Pending</div>
  </div>
</body></html>"""

    class _H(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(html.encode("utf-8"))

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), _H)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()

    browser = PlaywrightBrowserAdapter(browser_kind="chrome", headless=True, workspace_root=work_root, allow_local_fixture=True)
    screenshots: list[str] = []
    try:
        browser.start()
        browser.navigate(f"http://127.0.0.1:{port}/")
        screenshots.append(_save_png(evidence_dir, "test_e_unknown_before.png", browser.capture_viewport().image_bytes))

        perc = ComputerPerceptionEngine()
        runner = ClosedLoopComputerUseRunner(
            perception=perc,
            strategy=InteractionStrategyEngine(perception=perc, database=db),
            checkpoints=CheckpointStore(database=db),
            browser_adapter=browser,
        )
        # Note: ONLY natural-language labels are given — zero selectors, zero coordinates!
        res = runner.run_plan(
            owner_id="acceptance",
            objective="Operate unfamiliar interface using dynamic grounding only",
            use_browser=True,
            steps=[
                ComputerUseStep(step_id="e1", action="type_text", target="Client Reference Code", text="CA-2026-991", expect_visual_change=True),
                ComputerUseStep(step_id="e2", action="click", target="Generate Summary", expect_visual_change=True),
            ],
        )
        screenshots.append(_save_png(evidence_dir, "test_e_unknown_after.png", browser.capture_viewport().image_bytes))
        final_text = browser.extract_page_content()["text"]
    finally:
        browser.close()
        srv.shutdown()
        srv.server_close()

    passed = res["state"] == "COMPLETED" and "ALLOCATED:CA-2026-991" in final_text
    return {
        "test_id": "TEST_E",
        "name": "Unknown Interface — Dynamic Discovery Without Hardcoded Coordinates or Selectors",
        "passed": passed,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "expected": "Ground randomized input and button by semantic/visual label alone and produce ALLOCATED:CA-2026-991.",
        "actual": {
            "randomized_ids": [rand_input_id, rand_btn_id],
            "randomized_offset_px": [pad_left, pad_top],
            "runner_state": res["state"],
            "result_verified": "ALLOCATED:CA-2026-991" in final_text,
            "methods_used": [o["method_used"] for o in res["outcomes"]],
        },
        "screenshots": screenshots,
        "logs": [f"Randomized IDs: {rand_input_id}, {rand_btn_id} at ({pad_left}, {pad_top})", f"Verified output={passed}"],
    }


def main() -> int:
    work_root = (REPO_ROOT / "runtime_data" / "acceptance_workspace").resolve()
    evidence_dir = (REPO_ROOT / "runtime_data" / "acceptance_evidence").resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    db = Database(db_path=work_root / "acceptance.db")

    hw = resource_manager.snapshot(refresh_gpu=True)
    tests = [
        run_test_a_browser_research(work_root, evidence_dir),
        run_test_b_desktop_workflow(work_root, db),
        run_test_c_multi_app_workflow(work_root, evidence_dir, db),
        run_test_d_visual_recovery(work_root, evidence_dir, db),
        run_test_e_unknown_interface(work_root, evidence_dir, db),
    ]
    passed_count = sum(1 for t in tests if t["passed"])
    report = {
        "timestamp_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "hardware": hw.to_dict(),
        "passed_count": passed_count,
        "total_tests": len(tests),
        "tests": tests,
    }
    out_path = REPO_ROOT / "docs" / "computer_use_acceptance_results.json"
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Saved Real-World Acceptance Report -> {out_path}")
    for t in tests:
        print(f"  {t['test_id']}: {'PASSED' if t['passed'] else 'FAILED'} ({t['duration_ms']} ms) - {t['name']}")
    print(f"Overall Acceptance: {passed_count}/{len(tests)} PASSED")
    return 0 if passed_count == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
