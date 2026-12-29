"""Local standards-compliant Email Draft (.eml) creator (NEVER sends mail automatically)."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import mimetypes
import re
import time
import uuid
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from app.computer_use.research.extractor import (
    ContactRecord,
    InternetIntelligenceExtractor,
    NOT_FOUND_LABEL,
)
from app.security.workspace_jail import WorkspaceJail
from app.workspace import WORKSPACE


@dataclass
class UserOutreachProfile:
    """User's verified personal profile used to personalize outreach drafts (never fabricated)."""

    full_name: str
    email: str = ""
    headline: str = ""
    target_roles: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    location_preference: str = ""
    summary: str = ""
    portfolio_url: str = ""
    linkedin_url: str = ""
    phone: str = ""
    language: str = "en"


class LocalEmailDraftBuilder:
    """Creates reviewable .eml email drafts inside the workspace without sending them."""

    def __init__(self, *, workspace_root: Path | None = None) -> None:
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)

    def create_draft(
        self,
        *,
        rel_path: str,
        to_address: str,
        subject: str,
        body: str,
        from_address: str = "operator@localhost",
        attachments: list[str] | None = None,
    ) -> dict[str, Any]:
        target = self._jail.resolve_path(rel_path)
        if target.suffix.lower() != ".eml":
            target = target.with_suffix(".eml")
        target.parent.mkdir(parents=True, exist_ok=True)

        msg = EmailMessage()
        msg["From"] = from_address.strip()
        msg["To"] = to_address.strip()
        msg["Subject"] = subject.strip()[:300]
        msg["X-Unsent"] = "1"
        msg["X-AI-OS-Draft-Status"] = "draft_not_sent_requires_human_confirmation"
        msg.set_content(body)

        attached_names: list[str] = []
        for att_rel in attachments or []:
            att_path = self._jail.resolve_path(att_rel)
            if not att_path.is_file():
                raise FileNotFoundError(f"Attachment not found in workspace: {att_rel}")
            ctype, _ = mimetypes.guess_type(str(att_path))
            maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
            msg.add_attachment(att_path.read_bytes(), maintype=maintype, subtype=subtype, filename=att_path.name)
            attached_names.append(att_path.name)

        target.write_bytes(msg.as_bytes())
        draft_id = f"eml_{uuid.uuid4().hex[:10]}"
        meta = {
            "draft_id": draft_id,
            "path": str(target),
            "relative_path": target.relative_to(self._workspace_root).as_posix(),
            "to": to_address.strip(),
            "subject": subject.strip()[:300],
            "attachments": attached_names,
            "sent": False,
            "status": "draft_created_pending_human_review",
            "created_at": round(time.time(), 3),
            "size_bytes": target.stat().st_size,
        }
        meta_path = target.with_suffix(".draft.json")
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        return meta


class PersonalizedOutreachBuilder:
    """Builds grounded, drafts-only outreach emails from verified ContactRecords and UserOutreachProfile."""

    def __init__(self, *, workspace_root: Path | None = None) -> None:
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._draft_builder = LocalEmailDraftBuilder(workspace_root=self._workspace_root)

    @staticmethod
    def _slugify(name: str) -> str:
        slug = re.sub(r"[^a-z0-9]+", "_", (name or "company").strip().lower()).strip("_")
        return slug[:48] or "company"

    @staticmethod
    def compose_grounded_email(
        record: ContactRecord,
        profile: UserOutreachProfile,
        *,
        verified_site_note: str = "",
    ) -> dict[str, Any]:
        """Compose a personalized subject and body strictly from verified site facts and user profile."""
        company = record.company_name.strip() or NOT_FOUND_LABEL
        website = record.official_website.strip() or NOT_FOUND_LABEL
        recipient = record.emails[0] if record.emails else ""
        city_phrase = ", ".join(record.locations[:2]) if record.locations else ""
        grounded_sources = list(record.source_urls)
        for src in record.field_sources.values():
            if src and src not in grounded_sources:
                grounded_sources.append(src)

        role_text = ", ".join(profile.target_roles[:3]) if profile.target_roles else (profile.headline or "relevant roles")
        skills_text = ", ".join(profile.skills[:5])

        if profile.language.strip().lower() == "ar":
            subject = f"استفسار مهني حول فرص {role_text} لدى {company}"
            lines = [f"تحية طيبة فريق {company}،", ""]
            if city_phrase:
                lines.append(
                    f"اطلعت على موقعكم الرسمي ({website}) وحضوركم في {city_phrase}، وأود التقديم لفرص العمل المتاحة في مجال {role_text}."
                )
            else:
                lines.append(
                    f"اطلعت على موقعكم الرسمي ({website})، وأود الاستفسار عن فرص التوظيف المتاحة لديكم في مجال {role_text}."
                )
            if verified_site_note.strip():
                lines.append(f"معلومة موثقة من الموقع: {verified_site_note.strip()[:240]}")
            if profile.headline or profile.summary:
                lines.append("")
                if profile.headline:
                    lines.append(f"نبذة مهنية: {profile.headline}")
                if profile.summary:
                    lines.append(profile.summary.strip())
            if skills_text:
                lines.append(f"المهارات الأساسية: {skills_text}")
            if profile.location_preference:
                lines.append(f"الموقع المفضل: {profile.location_preference}")
            lines.append("")
            lines.append("مع خالص التحية،")
            lines.append(profile.full_name)
            if profile.email:
                lines.append(f"البريد: {profile.email}")
            if profile.phone:
                lines.append(f"الهاتف: {profile.phone}")
            if profile.linkedin_url:
                lines.append(f"LinkedIn: {profile.linkedin_url}")
            if profile.portfolio_url:
                lines.append(f"Portfolio: {profile.portfolio_url}")
        else:
            subject = f"{role_text} Inquiry — {profile.full_name} ({company})"
            lines = [f"Hello {company} Team,", ""]
            if city_phrase:
                lines.append(
                    f"I reviewed your official website ({website}) and noted your recruitment presence in {city_phrase}. "
                    f"I am reaching out regarding {role_text} opportunities you may be recruiting for."
                )
            else:
                lines.append(
                    f"I reviewed your official website ({website}) and am reaching out regarding {role_text} "
                    "opportunities your team may be recruiting for."
                )
            if verified_site_note.strip():
                lines.append(f"Verified site note: {verified_site_note.strip()[:240]}")
            if profile.headline or profile.summary:
                lines.append("")
                if profile.headline:
                    lines.append(f"Profile: {profile.headline}")
                if profile.summary:
                    lines.append(profile.summary.strip())
            if skills_text:
                lines.append(f"Core Skills: {skills_text}")
            if profile.location_preference:
                lines.append(f"Location Preference: {profile.location_preference}")
            lines.append("")
            lines.append("Best regards,")
            lines.append(profile.full_name)
            if profile.email:
                lines.append(f"Email: {profile.email}")
            if profile.phone:
                lines.append(f"Phone: {profile.phone}")
            if profile.linkedin_url:
                lines.append(f"LinkedIn: {profile.linkedin_url}")
            if profile.portfolio_url:
                lines.append(f"Portfolio: {profile.portfolio_url}")

        return {
            "company_name": company,
            "recipient": recipient,
            "recipient_found": bool(recipient),
            "contact_page_url": record.contact_page_url.strip() or NOT_FOUND_LABEL,
            "subject": subject[:300],
            "body": "\n".join(lines).strip(),
            "grounded_sources": grounded_sources,
        }

    def create_drafts_for_records(
        self,
        records: list[ContactRecord],
        profile: UserOutreachProfile,
        *,
        output_dir: str = "drafts",
        site_notes_by_company: dict[str, str] | None = None,
        connector: Any | None = None,
        owner_id: str = "local_user",
    ) -> dict[str, Any]:
        """Generate local .eml drafts (and optional connector drafts) without ever sending mail."""
        deduped = InternetIntelligenceExtractor.deduplicate_records(records)
        drafts: list[dict[str, Any]] = []
        ready_count = 0
        manual_recipient_count = 0
        skipped: list[dict[str, str]] = []

        for idx, rec in enumerate(deduped, start=1):
            if rec.verification_status in {"blocked_challenge", "unreachable"}:
                skipped.append(
                    {
                        "company_name": rec.company_name,
                        "reason": rec.verification_status,
                        "notes": rec.notes,
                    }
                )
                continue

            site_note = (site_notes_by_company or {}).get(rec.company_name, "")
            composed = self.compose_grounded_email(rec, profile, verified_site_note=site_note)
            rel_path = f"{output_dir.strip('/')}/{idx:02d}_{self._slugify(rec.company_name)}.eml"
            meta = self._draft_builder.create_draft(
                rel_path=rel_path,
                to_address=composed["recipient"],
                subject=composed["subject"],
                body=composed["body"],
                from_address=profile.email or "operator@localhost",
            )

            recipient_status = "ready_for_review" if composed["recipient_found"] else "needs_manual_recipient"
            if composed["recipient_found"]:
                ready_count += 1
            else:
                manual_recipient_count += 1

            connector_draft: dict[str, Any] | None = None
            if connector is not None and callable(getattr(connector, "is_configured", None)) and connector.is_configured():
                if composed["recipient_found"]:
                    connector_draft = connector.create_draft(
                        owner_id=owner_id,
                        recipient=composed["recipient"],
                        subject=composed["subject"],
                        body=composed["body"],
                    )

            draft_entry = {
                **meta,
                "company_name": rec.company_name,
                "recipient": composed["recipient"] or NOT_FOUND_LABEL,
                "recipient_status": recipient_status,
                "contact_page_url": composed["contact_page_url"],
                "grounded_sources": composed["grounded_sources"],
                "connector_draft": connector_draft,
                "sent": False,
            }
            Path(meta["path"]).with_suffix(".draft.json").write_text(
                json.dumps(draft_entry, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            drafts.append(draft_entry)

        return {
            "total_companies": len(deduped),
            "drafts_created": len(drafts),
            "ready_for_review": ready_count,
            "needs_manual_recipient": manual_recipient_count,
            "skipped": skipped,
            "sent_count": 0,
            "drafts": drafts,
        }
