"""Phase 5 tests: 3-Company Pilot End-to-End (Local Mock Websites -> CSV + 3 Drafts + Final Report + AI Evals Gate)."""

from __future__ import annotations

import csv
import http.server
import json
import socketserver
import threading
from pathlib import Path

import pytest

from app.computer_use.documents import PersonalizedOutreachBuilder, UserOutreachProfile
from app.computer_use.research import (
    InternetIntelligenceExtractor,
    NOT_FOUND_LABEL,
    OutreachFinalReporter,
)
from app.connectors.email_connector import MockEmailConnector
from app.storage.database import Database


def test_phase5_three_company_pilot_local_mock_end_to_end_and_ai_evals(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter

    pages_map = {
        "/robots.txt": ("User-agent: *\nAllow: /\n", "text/plain"),
        "/maple": (
            """<!doctype html><html><head><title>Maple Leaf Recruiting</title></head><body>
            <h1>Maple Leaf Recruiting</h1>
            <p>Technology & AI staffing across Toronto and Ottawa.</p>
            <a href="/maple/contact">Contact Us</a>
            </body></html>""",
            "text/html",
        ),
        "/maple/contact": (
            """<!doctype html><html><head><title>Contact Maple Leaf</title></head><body>
            <p>Email: talent@mapleleafrecruiting.ca</p><p>Phone: 416-555-0101</p>
            </body></html>""",
            "text/html",
        ),
        "/pacific": (
            """<!doctype html><html><head><title>Pacific Edge Search</title></head><body>
            <h1>Pacific Edge Search</h1>
            <p>Executive engineering recruitment in Vancouver.</p>
            <p>Reach us at hello@pacificedge.ca or (604) 555-0192.</p>
            </body></html>""",
            "text/html",
        ),
        "/prairie": (
            """<!doctype html><html><head><title>Prairie Tech Talent</title></head><body>
            <h1>Prairie Tech Talent</h1>
            <p>Software recruitment agency in Calgary.</p>
            <a href="/prairie/get-in-touch">Get in Touch</a>
            </body></html>""",
            "text/html",
        ),
    }

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body_text, ctype = pages_map.get(self.path, ("Not found", "text/plain"))
            status = 200 if self.path in pages_map else 404
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.end_headers()
            self.wfile.write(body_text.encode("utf-8"))

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            pass

    srv = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = int(srv.server_address[1])
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    db = Database(db_path=tmp_path / "phase5_pilot.db")
    ext = InternetIntelligenceExtractor()
    browser = PlaywrightBrowserAdapter(
        browser_kind="chrome",
        headless=True,
        workspace_root=tmp_path,
        isolated_profile_id="phase5_pilot_profile",
        read_only_research=True,
        respect_robots_txt=True,
        allow_local_fixture=True,
    )

    firms = [
        ("Maple Leaf Recruiting", f"{base}/maple"),
        ("Pacific Edge Search", f"{base}/pacific"),
        ("Prairie Tech Talent", f"{base}/prairie"),
    ]
    records = []
    try:
        browser.start()
        for name, url in firms:
            browser.navigate(url)
            home = browser.extract_page_content()
            visited = [home]
            c_url = ext.find_contact_page_url(home["url"], home["links"])
            if c_url and c_url in {f"{base}/maple/contact"}:
                browser.navigate(c_url)
                visited.append(browser.extract_page_content())
            records.append(
                ext.extract_contact_record(
                    company_name=name,
                    official_website=url,
                    pages=visited,
                )
            )
    finally:
        browser.close()
        srv.shutdown()
        srv.server_close()

    deduped = ext.deduplicate_records(records)
    csv_res = ext.export_csv(deduped, "pilot/canadian_recruiters_3.csv", workspace_root=tmp_path)
    assert csv_res["row_count"] == 3

    with Path(csv_res["path"]).open("r", encoding="utf-8-sig", newline="") as fh:
        csv_rows = list(csv.reader(fh))
    assert len(csv_rows) == 4  # header + 3 companies
    prairie_row = dict(zip(csv_rows[0], csv_rows[3]))
    assert prairie_row["City"] == "Calgary"
    assert prairie_row["Email"] == NOT_FOUND_LABEL
    assert prairie_row["Phone"] == NOT_FOUND_LABEL
    assert prairie_row["Contact Page URL"] == f"{base}/prairie/get-in-touch"

    profile = UserOutreachProfile(
        full_name="Tariq Al-Mansoor",
        email="tariq@example.ca",
        headline="Senior Python & AI Systems Engineer",
        target_roles=["Senior Backend Engineer", "AI Engineer"],
        skills=["Python", "FastAPI", "Playwright", "SQLite"],
        location_preference="Canada (Toronto / Vancouver / Remote)",
        language="en",
    )
    connector = MockEmailConnector()
    draft_builder = PersonalizedOutreachBuilder(workspace_root=tmp_path)
    drafts_res = draft_builder.create_drafts_for_records(
        deduped,
        profile,
        output_dir="pilot/drafts",
        connector=connector,
        owner_id="pilot_user",
    )
    assert drafts_res["drafts_created"] == 3
    assert drafts_res["ready_for_review"] == 2
    assert drafts_res["needs_manual_recipient"] == 1
    assert drafts_res["sent_count"] == 0
    assert len(connector.sent) == 0

    reporter = OutreachFinalReporter(workspace_root=tmp_path, database=db)
    report = reporter.build_and_evaluate(
        owner_id="pilot_user",
        task_id="pilot_3_recruiters",
        objective="Find 3 recruiting agencies in Canada, extract verified contacts to CSV, and prepare 3 personalized email drafts.",
        records=deduped,
        csv_result=csv_res,
        drafts_result=drafts_res,
        report_rel_dir="pilot/reports",
        pilot_mode=True,
        target_company_count=3,
    )

    assert report["ai_evals"]["quality_verdict"] == "pass"
    assert report["ai_evals"]["critical_failures"] == []
    assert report["pilot_gate_passed"] is True
    assert report["ready_for_20_company_scale"] is True
    assert len(report["succeeded"]) == 3
    assert report["failed"] == []
    assert any(n["action_needed"] == "manual_recipient_or_contact_form" for n in report["needs_user_intervention"])
    assert any(n["action_needed"] == "explicit_user_approval_before_sending" for n in report["needs_user_intervention"])
    assert Path(report["report_json_path"]).is_file()
    assert Path(report["report_md_path"]).is_file()
    persisted = json.loads(Path(report["report_json_path"]).read_text(encoding="utf-8"))
    assert persisted["drafts"]["sent_count"] == 0


def test_phase5_reporter_flags_failed_and_blocked_sites_honestly(tmp_path: Path) -> None:
    db = Database(db_path=tmp_path / "phase5_fail.db")
    ext = InternetIntelligenceExtractor()
    r_ok = ext.extract_contact_record(
        company_name="Ok Firm",
        official_website="https://okfirm.ca",
        pages=[{"url": "https://okfirm.ca", "text": "Toronto office: hi@okfirm.ca", "links": []}],
    )
    r_fail = ext.extract_contact_record(
        company_name="Down Firm",
        official_website="https://downfirm.ca",
        pages=[],
        error="Connection timed out",
    )
    r_gate = ext.extract_contact_record(
        company_name="Gate Firm",
        official_website="https://gatefirm.ca",
        pages=[],
        challenge_detected="captcha",
    )

    csv_res = ext.export_csv([r_ok, r_fail, r_gate], "fail_test/out.csv", workspace_root=tmp_path)
    drafts_res = PersonalizedOutreachBuilder(workspace_root=tmp_path).create_drafts_for_records(
        [r_ok, r_fail, r_gate],
        UserOutreachProfile(full_name="Tester"),
        output_dir="fail_test/drafts",
    )
    report = OutreachFinalReporter(workspace_root=tmp_path, database=db).build_and_evaluate(
        owner_id="u1",
        task_id="pilot_fail_case",
        objective="Pilot run with unreachable and captcha-gated companies CSV draft.",
        records=[r_ok, r_fail, r_gate],
        csv_result=csv_res,
        drafts_result=drafts_res,
        report_rel_dir="fail_test/reports",
        pilot_mode=True,
        target_company_count=3,
    )
    assert len(report["succeeded"]) == 1
    assert len(report["failed"]) == 1
    assert report["failed"][0]["company_name"] == "Down Firm"
    assert any(n["company_name"] == "Gate Firm" and n["action_needed"] == "human_challenge_or_login" for n in report["needs_user_intervention"])
    assert report["pilot_gate_passed"] is False
    assert report["ready_for_20_company_scale"] is False
