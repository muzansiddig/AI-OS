"""Evidence-Grounded Public Contact & Entity Extractor (Phase 4).

Strictly separates:
- `found`: verbatim observed on an official/verified webpage with source URL & timestamp
- `inferred`: derived from domain/page metadata without verbatim confirmation
- `not_verified`: missing, unreachable, or gated behind CAPTCHA/login/paywall

NEVER fabricates missing emails, phone numbers, addresses, or URLs.
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
from pathlib import Path
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urljoin, urlparse

NOT_FOUND_LABEL = "غير موجود"

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,12}\b")
_PHONE_RE = re.compile(
    r"(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\b\d{3})[\s.-]?\d{3}[\s.-]?\d{4}\b"
)
_IGNORED_EMAIL_DOMAINS = frozenset({"example.com", "example.org", "sentry.io", "wixpress.com", "schema.org"})
_IGNORED_EMAIL_PREFIXES = ("noreply@", "no-reply@", "donotreply@", "example@")

_CONTACT_HREF_RE = re.compile(r"(?:contact|about|locations?|offices?|reach-us|get-in-touch)", re.IGNORECASE)
_CANADA_CITY_RE = re.compile(
    r"\b(?:Toronto|Vancouver|Montreal|Montréal|Calgary|Ottawa|Edmonton|Winnipeg|Quebec City|"
    r"Halifax|Mississauga|Brampton|Hamilton|London,?\s*ON|Victoria|Saskatoon|Regina|Kitchener|"
    r"Waterloo|Markham|Oakville|Burnaby|Surrey|Laval|Ontario|British Columbia|Alberta|Quebec|"
    r"Manitoba|Nova Scotia|Saskatchewan|Canada)\b",
    re.IGNORECASE,
)


@dataclass
class ContactRecord:
    """Verified public organization contact record with explicit per-field provenance."""

    company_name: str
    official_website: str
    emails: list[str] = field(default_factory=list)
    phones: list[str] = field(default_factory=list)
    locations: list[str] = field(default_factory=list)
    contact_page_url: str = ""
    email_status: str = "not_verified"  # "found" | "inferred" | "not_verified"
    phone_status: str = "not_verified"
    location_status: str = "not_verified"
    verification_status: str = "not_verified"  # "verified_official_site" | "partial_verified" | "blocked_challenge" | "unreachable" | "not_verified"
    source_urls: list[str] = field(default_factory=list)
    field_sources: dict[str, str] = field(default_factory=dict)
    notes: str = ""
    collected_at: float = field(default_factory=time.time)
    collected_date: str = field(default_factory=lambda: datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    @staticmethod
    def csv_headers() -> list[str]:
        return [
            "Company Name",
            "Official Website",
            "City",
            "City Source URL",
            "Email",
            "Email Source URL",
            "Phone",
            "Phone Source URL",
            "Contact Page URL",
            "Contact Page Source URL",
            "Collection Date",
            "Verification Status",
            "Notes",
        ]

    def to_csv_row(self, missing_label: str = NOT_FOUND_LABEL) -> list[str]:
        city_val = "; ".join(self.locations) if self.locations else missing_label
        city_src = (self.field_sources.get("city", "").strip() or missing_label) if self.locations else missing_label
        email_val = "; ".join(self.emails) if self.emails else missing_label
        email_src = (self.field_sources.get("email", "").strip() or missing_label) if self.emails else missing_label
        phone_val = "; ".join(self.phones) if self.phones else missing_label
        phone_src = (self.field_sources.get("phone", "").strip() or missing_label) if self.phones else missing_label
        contact_val = self.contact_page_url.strip() or missing_label
        contact_src = (
            (self.field_sources.get("contact_page_url", "").strip() or missing_label)
            if self.contact_page_url.strip()
            else missing_label
        )
        return [
            self.company_name.strip() or missing_label,
            self.official_website.strip() or missing_label,
            city_val,
            city_src,
            email_val,
            email_src,
            phone_val,
            phone_src,
            contact_val,
            contact_src,
            self.collected_date.strip() or missing_label,
            self.verification_status,
            self.notes.strip() or missing_label,
        ]

    def to_verified_dict(self, missing_label: str = NOT_FOUND_LABEL) -> dict[str, Any]:
        row = self.to_csv_row(missing_label=missing_label)
        return dict(zip(self.csv_headers(), row))

    def to_row(self) -> list[Any]:
        return [
            self.company_name,
            self.official_website,
            "; ".join(self.emails),
            self.email_status,
            "; ".join(self.phones),
            self.phone_status,
            "; ".join(self.locations),
            self.location_status,
            self.contact_page_url,
            self.verification_status,
            "; ".join(self.source_urls),
            self.notes,
        ]

    @staticmethod
    def spreadsheet_headers() -> list[str]:
        return [
            "Company Name",
            "Official Website",
            "Public Email(s)",
            "Email Provenance",
            "Public Phone(s)",
            "Phone Provenance",
            "Location(s)",
            "Location Provenance",
            "Contact Page URL",
            "Verification Status",
            "Source URL(s)",
            "Notes",
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "company_name": self.company_name,
            "official_website": self.official_website,
            "emails": list(self.emails),
            "phones": list(self.phones),
            "locations": list(self.locations),
            "contact_page_url": self.contact_page_url,
            "email_status": self.email_status,
            "phone_status": self.phone_status,
            "location_status": self.location_status,
            "verification_status": self.verification_status,
            "source_urls": list(self.source_urls),
            "field_sources": dict(self.field_sources),
            "notes": self.notes,
            "collected_at": round(self.collected_at, 3),
            "collected_date": self.collected_date,
        }


class InternetIntelligenceExtractor:
    """Extracts verified public contact information without fabricating missing values."""

    @staticmethod
    def extract_emails(text: str, links: list[dict[str, Any]] | None = None) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        candidates: list[str] = _EMAIL_RE.findall(text or "")
        for lk in links or []:
            href = str(lk.get("href") or "")
            if href.lower().startswith("mailto:"):
                addr = href[7:].split("?", 1)[0].strip()
                if _EMAIL_RE.fullmatch(addr):
                    candidates.append(addr)
        for raw in candidates:
            low = raw.strip().lower().rstrip(".,;:")
            if not low or low in seen:
                continue
            dom = low.split("@", 1)[-1]
            if dom in _IGNORED_EMAIL_DOMAINS or any(low.startswith(p) for p in _IGNORED_EMAIL_PREFIXES):
                continue
            if low.endswith((".png", ".jpg", ".jpeg", ".svg", ".webp", ".gif", ".css", ".js")):
                continue
            seen.add(low)
            found.append(low)
            if len(found) >= 5:
                break
        return found

    @staticmethod
    def extract_phones(text: str, links: list[dict[str, Any]] | None = None) -> list[str]:
        found: list[str] = []
        seen_digits: set[str] = set()
        candidates: list[str] = _PHONE_RE.findall(text or "")
        for lk in links or []:
            href = str(lk.get("href") or "")
            if href.lower().startswith("tel:"):
                candidates.append(href[4:].strip())
        for raw in candidates:
            digits = re.sub(r"\D", "", raw)
            if len(digits) == 11 and digits.startswith("1"):
                digits = digits[1:]
            if len(digits) != 10:
                continue
            # Reject obvious non-phone digit sequences (e.g. 0000000000, 1234567890)
            if len(set(digits)) <= 2 or digits in {"1234567890", "0123456789"}:
                continue
            if digits in seen_digits:
                continue
            seen_digits.add(digits)
            formatted = f"+1-{digits[:3]}-{digits[3:6]}-{digits[6:]}"
            found.append(formatted)
            if len(found) >= 5:
                break
        return found

    @staticmethod
    def extract_locations(text: str) -> list[str]:
        found: list[str] = []
        seen: set[str] = set()
        for m in _CANADA_CITY_RE.finditer(text or ""):
            val = re.sub(r"\s+", " ", m.group(0)).strip()
            low = val.lower()
            if low not in seen:
                seen.add(low)
                found.append(val)
            if len(found) >= 6:
                break
        return found

    @staticmethod
    def find_contact_page_url(base_url: str, links: list[dict[str, Any]] | None = None) -> str:
        base_host = (urlparse(base_url).hostname or "").lower().removeprefix("www.")
        best = ""
        for lk in links or []:
            href = str(lk.get("href") or "").strip()
            label = str(lk.get("text") or "").strip()
            if not href or href.startswith(("mailto:", "tel:", "javascript:", "#")):
                continue
            resolved = urljoin(base_url, href)
            host = (urlparse(resolved).hostname or "").lower().removeprefix("www.")
            if host != base_host:
                continue
            if _CONTACT_HREF_RE.search(resolved) or _CONTACT_HREF_RE.search(label):
                if "contact" in resolved.lower() or "contact" in label.lower():
                    return resolved
                if not best:
                    best = resolved
        return best

    def extract_contact_record(
        self,
        *,
        company_name: str,
        official_website: str,
        pages: list[dict[str, Any]],
        challenge_detected: str | None = None,
        error: str | None = None,
    ) -> ContactRecord:
        """Synthesize an honest ContactRecord strictly from actually visited pages."""
        if challenge_detected:
            return ContactRecord(
                company_name=company_name,
                official_website=official_website,
                verification_status="blocked_challenge",
                source_urls=[official_website],
                notes=f"Stopped at site gate ({challenge_detected}); never bypassed.",
            )
        if error or not pages:
            return ContactRecord(
                company_name=company_name,
                official_website=official_website,
                verification_status="unreachable",
                source_urls=[official_website],
                notes=str(error or "Site did not return readable content.")[:200],
            )

        all_emails: list[str] = []
        all_phones: list[str] = []
        all_locs: list[str] = []
        email_sources: list[str] = []
        phone_sources: list[str] = []
        city_sources: list[str] = []
        source_urls: list[str] = []
        contact_url = ""
        contact_source = ""

        for page in pages:
            url = str(page.get("url") or official_website)
            if url not in source_urls:
                source_urls.append(url)
            text = str(page.get("text") or "")
            links = page.get("links") if isinstance(page.get("links"), list) else []
            for e in self.extract_emails(text, links):
                if e not in all_emails:
                    all_emails.append(e)
                    if url and url not in email_sources:
                        email_sources.append(url)
            for p in self.extract_phones(text, links):
                if p not in all_phones:
                    all_phones.append(p)
                    if url and url not in phone_sources:
                        phone_sources.append(url)
            for loc in self.extract_locations(text):
                if loc not in all_locs:
                    all_locs.append(loc)
                    if url and url not in city_sources:
                        city_sources.append(url)
            if not contact_url:
                found_contact = self.find_contact_page_url(url, links)
                if found_contact:
                    contact_url = found_contact
                    contact_source = url

        email_st = "found" if all_emails else "not_verified"
        phone_st = "found" if all_phones else "not_verified"
        loc_st = "found" if all_locs else "not_verified"

        if all_emails or all_phones or contact_url:
            ver_st = "verified_official_site"
        elif all_locs or any(len(str(p.get("text") or "")) >= 120 for p in pages):
            ver_st = "partial_verified"
        else:
            ver_st = "not_verified"

        field_sources: dict[str, str] = {}
        if company_name.strip():
            field_sources["company_name"] = official_website or (source_urls[0] if source_urls else "")
        if official_website.strip():
            field_sources["official_website"] = official_website
        if all_locs and city_sources:
            field_sources["city"] = "; ".join(city_sources)
        if all_emails and email_sources:
            field_sources["email"] = "; ".join(email_sources)
        if all_phones and phone_sources:
            field_sources["phone"] = "; ".join(phone_sources)
        if contact_url and contact_source:
            field_sources["contact_page_url"] = contact_source

        note_parts = [f"Visited {len(source_urls)} page(s)."]
        if not all_emails and contact_url:
            note_parts.append("No public email listed in plain text; contact form/page available.")
        elif not all_emails and not all_phones:
            note_parts.append("No public email or phone found on visited pages; left blank honestly.")

        return ContactRecord(
            company_name=company_name,
            official_website=official_website,
            emails=all_emails[:3],
            phones=all_phones[:3],
            locations=all_locs[:4],
            contact_page_url=contact_url,
            email_status=email_st,
            phone_status=phone_st,
            location_status=loc_st,
            verification_status=ver_st,
            source_urls=source_urls,
            field_sources=field_sources,
            notes=" ".join(note_parts),
        )

    @staticmethod
    def _dedup_key(record: ContactRecord) -> str:
        parsed = urlparse(record.official_website or "")
        host = (parsed.hostname or "").lower().removeprefix("www.").strip()
        norm_name = re.sub(r"\s+", " ", (record.company_name or "").strip().lower())
        if host in {"127.0.0.1", "localhost", "::1"}:
            first_seg = (parsed.path or "/").strip("/").split("/", 1)[0].lower()
            return f"local:{host}:{first_seg or norm_name}"
        if host:
            return f"domain:{host}"
        return f"name:{norm_name}"

    @classmethod
    def deduplicate_records(cls, records: list[ContactRecord]) -> list[ContactRecord]:
        """Deduplicate ContactRecords by normalized domain or company name, merging verified fields."""
        merged: dict[str, ContactRecord] = {}
        order: list[str] = []

        for rec in records:
            key = cls._dedup_key(rec)
            if key not in merged:
                merged[key] = ContactRecord(
                    company_name=rec.company_name,
                    official_website=rec.official_website,
                    emails=list(rec.emails),
                    phones=list(rec.phones),
                    locations=list(rec.locations),
                    contact_page_url=rec.contact_page_url,
                    email_status=rec.email_status,
                    phone_status=rec.phone_status,
                    location_status=rec.location_status,
                    verification_status=rec.verification_status,
                    source_urls=list(rec.source_urls),
                    field_sources=dict(rec.field_sources),
                    notes=rec.notes,
                    collected_at=rec.collected_at,
                    collected_date=rec.collected_date,
                )
                order.append(key)
                continue

            cur = merged[key]
            if not cur.company_name and rec.company_name:
                cur.company_name = rec.company_name
            if not cur.official_website and rec.official_website:
                cur.official_website = rec.official_website
            for e in rec.emails:
                if e not in cur.emails and len(cur.emails) < 3:
                    cur.emails.append(e)
            for p in rec.phones:
                if p not in cur.phones and len(cur.phones) < 3:
                    cur.phones.append(p)
            for loc in rec.locations:
                if loc not in cur.locations and len(cur.locations) < 4:
                    cur.locations.append(loc)
            if not cur.contact_page_url and rec.contact_page_url:
                cur.contact_page_url = rec.contact_page_url
            for src in rec.source_urls:
                if src and src not in cur.source_urls:
                    cur.source_urls.append(src)
            for fk, fv in rec.field_sources.items():
                if not fv:
                    continue
                if fk not in cur.field_sources or not cur.field_sources[fk]:
                    cur.field_sources[fk] = fv
                elif fv not in cur.field_sources[fk]:
                    cur.field_sources[fk] = f"{cur.field_sources[fk]}; {fv}"

            cur.email_status = "found" if cur.emails else cur.email_status
            cur.phone_status = "found" if cur.phones else cur.phone_status
            cur.location_status = "found" if cur.locations else cur.location_status
            if cur.emails or cur.phones or cur.contact_page_url:
                cur.verification_status = "verified_official_site"
            elif cur.locations and cur.verification_status == "not_verified":
                cur.verification_status = "partial_verified"

        return [merged[k] for k in order]

    @classmethod
    def export_csv(
        cls,
        records: list[ContactRecord],
        output_path: str | Path,
        *,
        deduplicate: bool = True,
        missing_label: str = NOT_FOUND_LABEL,
        workspace_root: str | Path | None = None,
    ) -> dict[str, Any]:
        """Export ContactRecords to UTF-8 BOM CSV with explicit missing-value labels and source URLs."""
        target = Path(output_path)
        if workspace_root is not None:
            root = Path(workspace_root).resolve()
            resolved = (root / target).resolve() if not target.is_absolute() else target.resolve()
            if resolved != root and root not in resolved.parents:
                raise PermissionError(f"CSV output path escapes workspace root: {output_path}")
            target = resolved
        else:
            target = target.resolve()

        target.parent.mkdir(parents=True, exist_ok=True)
        final_records = cls.deduplicate_records(records) if deduplicate else list(records)
        headers = ContactRecord.csv_headers()

        with target.open("w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(headers)
            for rec in final_records:
                writer.writerow(rec.to_csv_row(missing_label=missing_label))

        return {
            "path": str(target),
            "row_count": len(final_records),
            "input_count": len(records),
            "deduplicated_count": len(records) - len(final_records),
            "headers": headers,
            "verified": True,
        }
