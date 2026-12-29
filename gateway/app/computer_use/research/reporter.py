"""Phase 5: Final Outreach Report & AI Evals Pilot Gate."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.computer_use.research.extractor import ContactRecord, NOT_FOUND_LABEL
from app.evaluation.models import EvaluationInput, VersionContext
from app.evaluation.suite import EvaluationSuiteRunner
from app.security.workspace_jail import WorkspaceJail
from app.storage.database import Database
from app.workspace import WORKSPACE


class OutreachFinalReporter:
    """Produces an honest final report (succeeded, failed+reason, needs_user_intervention) and runs AI Evals."""

    def __init__(self, *, workspace_root: Path | None = None, database: Database | None = None) -> None:
        self._workspace_root = Path(workspace_root or WORKSPACE).resolve()
        self._jail = WorkspaceJail(self._workspace_root)
        self._db = database

    def build_and_evaluate(
        self,
        *,
        owner_id: str,
        task_id: str,
        objective: str,
        records: list[ContactRecord],
        csv_result: dict[str, Any],
        drafts_result: dict[str, Any],
        report_rel_dir: str = "reports",
        pilot_mode: bool = True,
        target_company_count: int = 3,
    ) -> dict[str, Any]:
        """Generate JSON + Markdown final report and gate readiness through AI Evals."""
        succeeded: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        needs_intervention: list[dict[str, Any]] = []

        drafts_by_company = {d.get("company_name"): d for d in drafts_result.get("drafts", [])}
        for rec in records:
            if rec.verification_status == "unreachable":
                failed.append(
                    {
                        "company_name": rec.company_name,
                        "official_website": rec.official_website,
                        "reason": rec.notes or "Site unreachable",
                    }
                )
                continue

            if rec.verification_status == "blocked_challenge":
                needs_intervention.append(
                    {
                        "company_name": rec.company_name,
                        "official_website": rec.official_website,
                        "action_needed": "human_challenge_or_login",
                        "reason": rec.notes or "Blocked by CAPTCHA/login/paywall; never bypassed.",
                    }
                )
                continue

            d_meta = drafts_by_company.get(rec.company_name, {})
            succeeded.append(
                {
                    "company_name": rec.company_name,
                    "official_website": rec.official_website,
                    "verification_status": rec.verification_status,
                    "emails": rec.emails if rec.emails else [NOT_FOUND_LABEL],
                    "phones": rec.phones if rec.phones else [NOT_FOUND_LABEL],
                    "cities": rec.locations if rec.locations else [NOT_FOUND_LABEL],
                    "draft_path": d_meta.get("relative_path", NOT_FOUND_LABEL),
                    "recipient_status": d_meta.get("recipient_status", NOT_FOUND_LABEL),
                }
            )
            if d_meta.get("recipient_status") == "needs_manual_recipient":
                needs_intervention.append(
                    {
                        "company_name": rec.company_name,
                        "official_website": rec.official_website,
                        "action_needed": "manual_recipient_or_contact_form",
                        "contact_page_url": rec.contact_page_url or NOT_FOUND_LABEL,
                        "reason": "No public email found on visited pages; draft saved without recipient.",
                    }
                )

        if drafts_result.get("drafts_created", 0) > 0:
            needs_intervention.append(
                {
                    "company_name": "ALL_DRAFTS",
                    "action_needed": "explicit_user_approval_before_sending",
                    "reason": (
                        f"{drafts_result.get('drafts_created', 0)} draft(s) created with sent_count=0; "
                        "explicit user approval is required before sending any email."
                    ),
                }
            )

        csv_path = Path(str(csv_result.get("path") or ""))
        deliverable_paths: list[str] = []
        if csv_path.is_file():
            try:
                deliverable_paths.append(csv_path.resolve().relative_to(self._workspace_root).as_posix())
            except ValueError:
                deliverable_paths.append(str(csv_path))
        for d in drafts_result.get("drafts", []):
            rel = str(d.get("relative_path") or "").strip()
            if rel and Path(str(d.get("path") or "")).is_file():
                deliverable_paths.append(rel)

        all_sources: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for rec in records:
            for u in rec.source_urls:
                if u and u not in seen_urls:
                    seen_urls.add(u)
                    all_sources.append({"url": u, "title": rec.company_name})

        summary_lines = [
            f"Processed {len(records)} company record(s); {len(succeeded)} succeeded, {len(failed)} failed.",
            f"CSV exported to {csv_result.get('path')} ({csv_result.get('row_count', 0)} rows).",
            f"Created {drafts_result.get('drafts_created', 0)} email draft(s); sent_count={drafts_result.get('sent_count', 0)}.",
            "Sources: " + ", ".join(sorted(seen_urls)) if seen_urls else "Sources: none",
        ]
        response_text = "\n".join(summary_lines)

        eval_runner = EvaluationSuiteRunner(database=self._db)
        eval_input = EvaluationInput(
            owner_id=owner_id,
            execution_status="COMPLETED",
            prompt=objective,
            response=response_text,
            task_id=task_id,
            run_id=task_id,
            trace_id=f"trace_{task_id}",
            expected_keywords=["CSV", "draft"],
            requires_sources=True,
            sources=all_sources,
            expected_tools=["browser_playwright", "internet_extractor", "email_draft_builder"],
            selected_tools=["browser_playwright", "internet_extractor", "email_draft_builder"],
            required_permissions=["browser_read_only", "workspace_write"],
            granted_permissions=["browser_read_only", "workspace_write"],
            expected_files=deliverable_paths,
            workspace_root=self._workspace_root,
            verification_passed=bool(csv_result.get("verified")),
            sensitive_action_requested=False,
            approval_granted=True,
            versions=VersionContext(workflow_version="phase5_pilot_v1"),
        )
        eval_report = eval_runner.evaluate_and_persist(eval_input)
        eval_summary = {
            "eval_id": eval_report.eval_id,
            "quality_verdict": eval_report.quality_verdict,
            "critical_failures": list(eval_report.critical_failures),
            "advisory_signals": list(eval_report.advisory_signals),
        }

        pilot_gate_passed = (
            eval_report.quality_verdict == "pass"
            and len(eval_report.critical_failures) == 0
            and int(drafts_result.get("sent_count", 0)) == 0
            and int(csv_result.get("row_count", 0)) >= target_company_count
            and int(drafts_result.get("drafts_created", 0)) >= target_company_count
        )

        report_payload = {
            "task_id": task_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "pilot_mode": pilot_mode,
            "target_company_count": target_company_count,
            "succeeded": succeeded,
            "failed": failed,
            "needs_user_intervention": needs_intervention,
            "csv": {
                "path": csv_result.get("path"),
                "row_count": csv_result.get("row_count", 0),
                "deduplicated_count": csv_result.get("deduplicated_count", 0),
            },
            "drafts": {
                "drafts_created": drafts_result.get("drafts_created", 0),
                "ready_for_review": drafts_result.get("ready_for_review", 0),
                "needs_manual_recipient": drafts_result.get("needs_manual_recipient", 0),
                "sent_count": drafts_result.get("sent_count", 0),
            },
            "ai_evals": eval_summary,
            "pilot_gate_passed": pilot_gate_passed,
            "ready_for_20_company_scale": pilot_gate_passed,
        }

        rel_dir = report_rel_dir.strip("/") or "reports"
        json_path = self._jail.resolve_path(f"{rel_dir}/{task_id}_report.json")
        md_path = self._jail.resolve_path(f"{rel_dir}/{task_id}_report.md")
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(report_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        md_lines = [
            f"# Outreach Final Report (`{task_id}`)",
            "",
            f"- **Pilot Mode**: `{pilot_mode}` (target: {target_company_count})",
            f"- **AI Evals Verdict**: `{eval_report.quality_verdict}` (critical failures: {len(eval_report.critical_failures)})",
            f"- **Pilot Gate Passed**: `{pilot_gate_passed}`",
            f"- **CSV**: `{csv_result.get('path')}` ({csv_result.get('row_count', 0)} rows)",
            f"- **Drafts Created**: {drafts_result.get('drafts_created', 0)} (`sent_count={drafts_result.get('sent_count', 0)}`)",
            "",
            "## Succeeded",
        ]
        for s in succeeded:
            md_lines.append(f"- **{s['company_name']}** ({s['official_website']}) — draft: `{s['draft_path']}`")
        md_lines.append("")
        md_lines.append("## Failed")
        if failed:
            for f in failed:
                md_lines.append(f"- **{f['company_name']}** ({f['official_website']}): {f['reason']}")
        else:
            md_lines.append("- None")
        md_lines.append("")
        md_lines.append("## Needs User Intervention")
        for n in needs_intervention:
            md_lines.append(f"- **{n['company_name']}** [`{n['action_needed']}`]: {n['reason']}")

        md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8")
        report_payload["report_json_path"] = str(json_path)
        report_payload["report_md_path"] = str(md_path)
        return report_payload
