"""Phase 3 tests: Evidence-grounded Contact Extraction, Per-Field Sources, 'غير موجود', Deduplication, and CSV Export."""

from __future__ import annotations

import csv
import http.server
import re
import socketserver
import threading
from pathlib import Path

import pytest

from app.computer_use.research import ContactRecord, InternetIntelligenceExtractor, NOT_FOUND_LABEL


def test_phase3_per_field_sources_missing_label_and_collection_date() -> None:
    ext = InternetIntelligenceExtractor()
    rec_a = ext.extract_contact_record(
        company_name="Maple Hire Canada",
        official_website="https://maplehire.ca",
        pages=[
            {
                "url": "https://maplehire.ca/",
                "text": "Welcome to Maple Hire in Toronto. Explore our open roles.",
                "links": [{"text": "Contact Us", "href": "https://maplehire.ca/contact"}],
            },
            {
                "url": "https://maplehire.ca/contact",
                "text": "Email careers@maplehire.ca or call (416) 555-0188.",
                "links": [],
            },
        ],
    )
    assert rec_a.field_sources["city"] == "https://maplehire.ca/"
    assert rec_a.field_sources["email"] == "https://maplehire.ca/contact"
    assert rec_a.field_sources["phone"] == "https://maplehire.ca/contact"
    assert rec_a.field_sources["contact_page_url"] == "https://maplehire.ca/"
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", rec_a.collected_date)

    row_a = rec_a.to_verified_dict()
    assert row_a["Company Name"] == "Maple Hire Canada"
    assert row_a["City"] == "Toronto"
    assert row_a["City Source URL"] == "https://maplehire.ca/"
    assert row_a["Email"] == "careers@maplehire.ca"
    assert row_a["Email Source URL"] == "https://maplehire.ca/contact"
    assert row_a["Phone"] == "+1-416-555-0188"
    assert row_a["Phone Source URL"] == "https://maplehire.ca/contact"
    assert row_a["Contact Page URL"] == "https://maplehire.ca/contact"

    # Missing fields must NEVER be guessed; they must be exported as 'غير موجود'
    rec_b = ext.extract_contact_record(
        company_name="Prairie Talent",
        official_website="https://prairietalent.ca",
        pages=[
            {
                "url": "https://prairietalent.ca/",
                "text": "Serving employers in Calgary across engineering and finance.",
                "links": [],
            }
        ],
    )
    row_b = rec_b.to_verified_dict()
    assert row_b["City"] == "Calgary"
    assert row_b["Email"] == NOT_FOUND_LABEL
    assert row_b["Email Source URL"] == NOT_FOUND_LABEL
    assert row_b["Phone"] == NOT_FOUND_LABEL
    assert row_b["Phone Source URL"] == NOT_FOUND_LABEL
    assert row_b["Contact Page URL"] == NOT_FOUND_LABEL
    assert row_b["Contact Page Source URL"] == NOT_FOUND_LABEL


def test_phase3_deduplication_and_csv_export(tmp_path: Path) -> None:
    ext = InternetIntelligenceExtractor()
    rec1 = ext.extract_contact_record(
        company_name="NorthStar Staffing",
        official_website="https://www.northstarstaffing.ca",
        pages=[
            {
                "url": "https://www.northstarstaffing.ca",
                "text": "NorthStar Staffing operates in Ottawa.",
                "links": [{"text": "Contact", "href": "https://www.northstarstaffing.ca/contact"}],
            }
        ],
    )
    rec2 = ext.extract_contact_record(
        company_name="NorthStar Staffing Inc.",
        official_website="https://northstarstaffing.ca/",
        pages=[
            {
                "url": "https://northstarstaffing.ca/contact",
                "text": "Reach us at hello@northstarstaffing.ca or 613-555-0123.",
                "links": [],
            }
        ],
    )
    rec3 = ext.extract_contact_record(
        company_name="Pacific Recruiters",
        official_website="https://pacificrecruiters.ca",
        pages=[
            {
                "url": "https://pacificrecruiters.ca",
                "text": "Vancouver executive search firm.",
                "links": [],
            }
        ],
    )

    deduped = ext.deduplicate_records([rec1, rec2, rec3])
    assert len(deduped) == 2
    assert deduped[0].emails == ["hello@northstarstaffing.ca"]
    assert deduped[0].phones == ["+1-613-555-0123"]
    assert deduped[0].locations == ["Ottawa"]
    assert "https://northstarstaffing.ca/contact" in deduped[0].field_sources["email"]

    export_res = ext.export_csv(
        [rec1, rec2, rec3],
        "exports/canadian_recruiters.csv",
        workspace_root=tmp_path,
    )
    assert export_res["verified"] is True
    assert export_res["input_count"] == 3
    assert export_res["row_count"] == 2
    assert export_res["deduplicated_count"] == 1

    csv_path = Path(export_res["path"])
    assert csv_path.is_file()
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ContactRecord.csv_headers()
    assert len(rows) == 3  # header + 2 deduplicated companies
    pacific_dict = dict(zip(rows[0], rows[2]))
    assert pacific_dict["City"] == "Vancouver"
    assert pacific_dict["Email"] == NOT_FOUND_LABEL
    assert pacific_dict["Phone"] == NOT_FOUND_LABEL

    with pytest.raises(PermissionError):
        ext.export_csv([rec1], "../outside.csv", workspace_root=tmp_path)


def test_phase3_live_local_mock_sites_with_isolated_browser(tmp_path: Path) -> None:
    pytest.importorskip("playwright")
    from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter

    pages_map = {
        "/robots.txt": ("User-agent: *\nAllow: /\n", "text/plain"),
        "/firm1": (
            """<!doctype html><html><head><title>TrueNorth Talent</title></head><body>
            <h1>TrueNorth Talent</h1>
            <p>Specialized tech recruiting in Montreal.</p>
            <a href="/firm1/contact">Contact Us</a>
            </body></html>""",
            "text/html",
        ),
        "/firm1/contact": (
            """<!doctype html><html><head><title>Contact TrueNorth</title></head><body>
            <p>Email: jobs@truenorthtalent.ca</p>
            <p>Phone: (514) 555-0171</p>
            </body></html>""",
            "text/html",
        ),
        "/firm2": (
            """<!doctype html><html><head><title>Boreal Search</title></head><body>
            <h1>Boreal Search</h1>
            <p>Executive recruitment in Edmonton. Please use our future portal.</p>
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

    ext = InternetIntelligenceExtractor()
    browser = PlaywrightBrowserAdapter(
        browser_kind="chrome",
        headless=True,
        workspace_root=tmp_path,
        isolated_profile_id="phase3_local_mock",
        read_only_research=True,
        respect_robots_txt=True,
        allow_local_fixture=True,
    )
    try:
        browser.start()
        browser.navigate(f"{base}/firm1")
        f1_home = browser.extract_page_content()
        contact_url = ext.find_contact_page_url(f1_home["url"], f1_home["links"])
        assert contact_url.endswith("/firm1/contact")
        browser.navigate(contact_url)
        f1_contact = browser.extract_page_content()
        rec_f1 = ext.extract_contact_record(
            company_name="TrueNorth Talent",
            official_website=f"{base}/firm1",
            pages=[f1_home, f1_contact],
        )

        browser.navigate(f"{base}/firm2")
        f2_home = browser.extract_page_content()
        rec_f2 = ext.extract_contact_record(
            company_name="Boreal Search",
            official_website=f"{base}/firm2",
            pages=[f2_home],
        )

        # Export with an intentional duplicate of TrueNorth Talent
        res = ext.export_csv(
            [rec_f1, rec_f1, rec_f2],
            "phase3_local_mock_recruiters.csv",
            workspace_root=tmp_path,
        )
        assert res["row_count"] == 2
        assert res["deduplicated_count"] == 1
        with Path(res["path"]).open("r", encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.reader(fh))
        r1 = dict(zip(rows[0], rows[1]))
        r2 = dict(zip(rows[0], rows[2]))
        assert r1["Email"] == "jobs@truenorthtalent.ca"
        assert r1["Email Source URL"] == f"{base}/firm1/contact"
        assert r1["Phone"] == "+1-514-555-0171"
        assert r1["City"] == "Montreal"
        assert r2["City"] == "Edmonton"
        assert r2["Email"] == NOT_FOUND_LABEL
        assert r2["Phone"] == NOT_FOUND_LABEL
    finally:
        browser.close()
        srv.shutdown()
        srv.server_close()
