"""Phase 4 tests: Personalized Grounded Email Drafts (Drafts Only, Never Sent)."""

from __future__ import annotations

from email import message_from_bytes, policy
from pathlib import Path

from app.computer_use.documents import PersonalizedOutreachBuilder, UserOutreachProfile
from app.computer_use.research import InternetIntelligenceExtractor, NOT_FOUND_LABEL
from app.connectors.email_connector import MockEmailConnector


def test_phase4_personalized_drafts_grounded_in_site_and_profile_never_sent(tmp_path: Path) -> None:
    ext = InternetIntelligenceExtractor()
    rec_verified = ext.extract_contact_record(
        company_name="Maple Hire Canada",
        official_website="https://maplehire.ca",
        pages=[
            {
                "url": "https://maplehire.ca",
                "text": "Maple Hire Canada recruits engineers in Toronto and Vancouver.",
                "links": [{"text": "Contact Us", "href": "https://maplehire.ca/contact"}],
            },
            {
                "url": "https://maplehire.ca/contact",
                "text": "Contact careers@maplehire.ca",
                "links": [],
            },
        ],
    )
    rec_no_email = ext.extract_contact_record(
        company_name="Prairie Talent",
        official_website="https://prairietalent.ca",
        pages=[
            {
                "url": "https://prairietalent.ca",
                "text": "Prairie Talent serves Calgary tech firms.",
                "links": [{"text": "Contact Form", "href": "https://prairietalent.ca/get-in-touch"}],
            }
        ],
    )
    rec_blocked = ext.extract_contact_record(
        company_name="Gated Recruiters",
        official_website="https://gated.example.ca",
        pages=[],
        challenge_detected="captcha",
    )

    profile = UserOutreachProfile(
        full_name="Tariq Al-Mansoor",
        email="tariq@example.ca",
        headline="Senior Python & AI Systems Engineer",
        target_roles=["Senior Backend Engineer", "AI Engineer"],
        skills=["Python", "FastAPI", "Playwright", "SQLite"],
        location_preference="Toronto / Remote Canada",
        summary="6+ years building reliable backend services and local AI tooling.",
        linkedin_url="https://linkedin.com/in/tariq-example",
        language="en",
    )

    connector = MockEmailConnector()
    builder = PersonalizedOutreachBuilder(workspace_root=tmp_path)
    res = builder.create_drafts_for_records(
        [rec_verified, rec_no_email, rec_blocked],
        profile,
        output_dir="outreach_drafts",
        site_notes_by_company={"Maple Hire Canada": "Specialized in engineering placements."},
        connector=connector,
        owner_id="user_1",
    )

    assert res["total_companies"] == 3
    assert res["drafts_created"] == 2
    assert res["ready_for_review"] == 1
    assert res["needs_manual_recipient"] == 1
    assert len(res["skipped"]) == 1
    assert res["skipped"][0]["reason"] == "blocked_challenge"

    # Strict drafts-only invariant: NEVER send any email
    assert res["sent_count"] == 0
    assert len(connector.sent) == 0
    assert len(connector.drafts) == 1

    d1, d2 = res["drafts"]
    assert d1["recipient"] == "careers@maplehire.ca"
    assert d1["recipient_status"] == "ready_for_review"
    assert d1["sent"] is False
    assert "https://maplehire.ca/contact" in d1["grounded_sources"]

    msg1 = message_from_bytes(Path(d1["path"]).read_bytes(), policy=policy.default)
    assert msg1["X-Unsent"] == "1"
    assert msg1["X-AI-OS-Draft-Status"] == "draft_not_sent_requires_human_confirmation"
    assert msg1["To"] == "careers@maplehire.ca"
    body1 = msg1.get_content()
    assert "Toronto" in body1
    assert "Maple Hire Canada" in body1
    assert "Senior Python & AI Systems Engineer" in body1
    assert "FastAPI" in body1
    assert "Specialized in engineering placements." in body1

    # Company without public email must NOT fabricate an email address
    assert d2["recipient"] == NOT_FOUND_LABEL
    assert d2["recipient_status"] == "needs_manual_recipient"
    assert d2["contact_page_url"] == "https://prairietalent.ca/get-in-touch"
    msg2 = message_from_bytes(Path(d2["path"]).read_bytes(), policy=policy.default)
    assert msg2["To"] == ""


def test_phase4_arabic_draft_generation(tmp_path: Path) -> None:
    ext = InternetIntelligenceExtractor()
    rec = ext.extract_contact_record(
        company_name="Northern Talent Group",
        official_website="https://northerntalent.ca",
        pages=[
            {
                "url": "https://northerntalent.ca/contact",
                "text": "Montreal tech recruiting. Email: hr@northerntalent.ca",
                "links": [],
            }
        ],
    )
    profile = UserOutreachProfile(
        full_name="طارق المنصور",
        email="tariq@example.ca",
        headline="مهندس برمجيات وأنظمة ذكاء اصطناعي",
        target_roles=["مهندس برمجيات أول"],
        skills=["Python", "FastAPI"],
        language="ar",
    )
    builder = PersonalizedOutreachBuilder(workspace_root=tmp_path)
    res = builder.create_drafts_for_records([rec], profile)
    assert res["drafts_created"] == 1
    assert res["sent_count"] == 0
    body = message_from_bytes(Path(res["drafts"][0]["path"]).read_bytes(), policy=policy.default).get_content()
    assert "Northern Talent Group" in body
    assert "Montreal" in body
    assert "طارق المنصور" in body
