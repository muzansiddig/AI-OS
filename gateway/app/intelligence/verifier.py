"""Standalone Independent Verification Engine.

Strictly distinguishes three non-equivalent trust levels:
1. agent_reported_success
2. tool_reported_success
3. independently_verified_success
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class VerificationReport:
    target_type: str  # "file" | "json_artifact" | "coding" | "data" | "research"
    agent_reported_success: bool
    tool_reported_success: bool
    independently_verified: bool
    checks: list[dict[str, Any]] = field(default_factory=list)
    defects: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_type": self.target_type,
            "agent_reported_success": self.agent_reported_success,
            "tool_reported_success": self.tool_reported_success,
            "independently_verified": self.independently_verified,
            "checks": list(self.checks),
            "defects": list(self.defects),
        }


class VerificationEngine:
    """Performs deterministic, evidence-backed verification independent of agent claims."""

    @staticmethod
    def verify_file_artifact(
        path: Path,
        *,
        min_bytes: int = 1,
        required_substrings: list[str] | None = None,
        agent_reported: bool = True,
        tool_reported: bool = True,
    ) -> VerificationReport:
        checks: list[dict[str, Any]] = []
        defects: list[str] = []

        exists = path.is_file()
        checks.append({"check": "file_exists", "passed": exists, "path": str(path)})
        if not exists:
            defects.append(f"Expected artifact file does not exist: {path.name}")
            return VerificationReport("file", agent_reported, tool_reported, False, checks, defects)

        data = path.read_bytes()
        size_ok = len(data) >= min_bytes
        sha = hashlib.sha256(data).hexdigest()[:16]
        checks.append({"check": "size_bytes", "passed": size_ok, "size": len(data), "sha256_prefix": sha})
        if not size_ok:
            defects.append(f"Artifact file is smaller than {min_bytes} bytes ({len(data)} bytes).")

        text = data.decode("utf-8", errors="replace")
        for sub in required_substrings or []:
            found = sub in text
            checks.append({"check": f"contains:{sub[:32]}", "passed": found})
            if not found:
                defects.append(f"Artifact missing required content: '{sub[:40]}'")

        return VerificationReport(
            target_type="file",
            agent_reported_success=agent_reported,
            tool_reported_success=tool_reported,
            independently_verified=(len(defects) == 0),
            checks=checks,
            defects=defects,
        )

    @staticmethod
    def verify_json_artifact(
        path: Path,
        *,
        required_keys: list[str] | None = None,
        agent_reported: bool = True,
        tool_reported: bool = True,
    ) -> VerificationReport:
        checks: list[dict[str, Any]] = []
        defects: list[str] = []
        if not path.is_file():
            return VerificationReport(
                "json_artifact", agent_reported, tool_reported, False,
                [{"check": "file_exists", "passed": False}],
                [f"JSON artifact not found: {path.name}"],
            )
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            is_dict = isinstance(payload, dict)
            checks.append({"check": "valid_json_object", "passed": is_dict})
            if not is_dict:
                defects.append("JSON artifact root is not an object.")
                payload = {}
        except json.JSONDecodeError as exc:
            return VerificationReport(
                "json_artifact", agent_reported, tool_reported, False,
                [{"check": "valid_json_object", "passed": False}],
                [f"Invalid JSON syntax: {exc}"],
            )

        for key in required_keys or []:
            present = key in payload and payload[key] not in (None, "", [], {})
            checks.append({"check": f"key_non_empty:{key}", "passed": present})
            if not present:
                defects.append(f"Required JSON key missing or empty: '{key}'")

        return VerificationReport(
            target_type="json_artifact",
            agent_reported_success=agent_reported,
            tool_reported_success=tool_reported,
            independently_verified=(len(defects) == 0),
            checks=checks,
            defects=defects,
        )

    @staticmethod
    def verify_coding_outcome(
        *,
        tests_passed: bool,
        static_scan_passed: bool,
        js_syntax_valid: bool | None = None,
        contract_valid: bool | None = None,
        agent_reported: bool = True,
        tool_reported: bool = True,
    ) -> VerificationReport:
        checks = [
            {"check": "automated_tests", "passed": tests_passed},
            {"check": "static_security_scan", "passed": static_scan_passed},
        ]
        defects: list[str] = []
        if not tests_passed:
            defects.append("Automated test suite failed or did not run.")
        if not static_scan_passed:
            defects.append("Static AST security scan reported findings.")
        if js_syntax_valid is not None:
            checks.append({"check": "js_syntax", "passed": js_syntax_valid})
            if not js_syntax_valid:
                defects.append("Frontend JavaScript syntax validation failed.")
        if contract_valid is not None:
            checks.append({"check": "api_contract", "passed": contract_valid})
            if not contract_valid:
                defects.append("Frontend/Backend API contract mismatch detected.")

        return VerificationReport(
            target_type="coding",
            agent_reported_success=agent_reported,
            tool_reported_success=tool_reported,
            independently_verified=(len(defects) == 0),
            checks=checks,
            defects=defects,
        )

    @staticmethod
    def verify_coding_evidence(
        *,
        test_tool_outcome: dict[str, Any] | None,
        static_scan_outcome: dict[str, Any] | None,
        js_tool_outcome: dict[str, Any] | None = None,
        contract_tool_outcome: dict[str, Any] | None = None,
        agent_reported: bool = True,
    ) -> VerificationReport:
        """Independently inspect actual tool execution outputs (returncode, finding_count, contract_valid)."""
        checks: list[dict[str, Any]] = []
        defects: list[str] = []

        test_out = (test_tool_outcome or {}).get("output", {})
        test_ok = bool(test_tool_outcome and test_tool_outcome.get("success") and test_out.get("returncode") == 0 and test_out.get("passed") is True)
        checks.append({"check": "sandbox_tests_returncode_zero", "passed": test_ok, "returncode": test_out.get("returncode")})
        if not test_ok:
            defects.append(f"Automated tests failed or missing evidence (returncode={test_out.get('returncode')}).")

        scan_out = (static_scan_outcome or {}).get("output", {})
        scan_ok = bool(static_scan_outcome and static_scan_outcome.get("success") and scan_out.get("finding_count") == 0 and scan_out.get("passed") is True)
        checks.append({"check": "ast_security_zero_findings", "passed": scan_ok, "finding_count": scan_out.get("finding_count")})
        if not scan_ok:
            defects.append(f"Static AST security scan failed or reported findings ({scan_out.get('finding_count')}).")

        if js_tool_outcome is not None:
            js_out = js_tool_outcome.get("output", {})
            js_ok = bool(js_tool_outcome.get("success") and js_out.get("valid") is True and js_out.get("returncode") == 0)
            checks.append({"check": "js_syntax_valid", "passed": js_ok})
            if not js_ok:
                defects.append("JavaScript syntax validation failed.")

        if contract_tool_outcome is not None:
            ct_out = contract_tool_outcome.get("output", {})
            ct_ok = bool(contract_tool_outcome.get("success") and ct_out.get("contract_valid") is True)
            checks.append({"check": "api_contract_valid", "passed": ct_ok, "unmatched": ct_out.get("unmatched_calls")})
            if not ct_ok:
                defects.append(f"API contract verification failed: {ct_out.get('unmatched_calls')}")

        tool_reported = bool(test_tool_outcome and test_tool_outcome.get("success") and static_scan_outcome and static_scan_outcome.get("success"))
        return VerificationReport(
            target_type="coding",
            agent_reported_success=agent_reported,
            tool_reported_success=tool_reported,
            independently_verified=(len(defects) == 0),
            checks=checks,
            defects=defects,
        )

    @staticmethod
    def verify_step_outcome(
        *,
        step_id: str,
        service_name: str,
        result: dict[str, Any] | None,
        workspace_root: Path | None = None,
    ) -> VerificationReport:
        """Independently verify an orchestrated step result rather than trusting `success=True` blindly."""
        checks: list[dict[str, Any]] = []
        defects: list[str] = []

        if not isinstance(result, dict):
            return VerificationReport(
                target_type="step",
                agent_reported_success=False,
                tool_reported_success=False,
                independently_verified=False,
                checks=[{"check": "result_dict", "passed": False, "step_id": step_id}],
                defects=[f"Step '{step_id}' ({service_name}) returned non-dict result."],
            )

        agent_ok = bool(result.get("success"))
        checks.append({"check": "agent_reported_success", "passed": agent_ok, "step_id": step_id, "service": service_name})
        if not agent_ok:
            defects.append(f"Step '{step_id}' ({service_name}) reported failure: {result.get('error') or result.get('message') or 'unknown'}")

        status_code = result.get("status_code")
        http_ok = status_code is None or (isinstance(status_code, int) and 200 <= status_code < 400)
        checks.append({"check": "http_status_ok", "passed": http_ok, "status_code": status_code})
        if not http_ok:
            defects.append(f"Step '{step_id}' ({service_name}) returned error HTTP status {status_code}.")

        data = result.get("data")
        non_empty_data = data is not None and data != "" and data != [] and data != {}
        inner_failed = isinstance(data, dict) and str(data.get("status", "")).lower() in {"failed", "error", "rejected"}
        if isinstance(data, dict) and set(data.keys()) == {"result"} and data.get("result") in (None, "", [], {}):
            non_empty_data = False
        tool_ok = agent_ok and http_ok and non_empty_data and not inner_failed
        checks.append({"check": "substantive_non_failed_payload", "passed": non_empty_data and not inner_failed})
        if not non_empty_data:
            defects.append(f"Step '{step_id}' ({service_name}) produced empty or null payload.")
        if inner_failed:
            defects.append(f"Step '{step_id}' ({service_name}) payload status indicates failure: {data.get('status')}.")

        # Independently verify web_research source provenance (no silent success on empty/ungrounded sources)
        if service_name == "browser_use" and isinstance(data, dict):
            inner_res = data.get("result")
            if isinstance(inner_res, dict) and inner_res.get("mode") == "web_research":
                sources = inner_res.get("sources")
                valid_sources = isinstance(sources, list) and len(sources) > 0
                checks.append(
                    {
                        "check": "web_research_non_empty_sources",
                        "passed": valid_sources,
                        "source_count": len(sources) if isinstance(sources, list) else 0,
                    }
                )
                if not valid_sources:
                    defects.append(
                        f"Step '{step_id}' (browser_use) returned web_research result without any verified sources."
                    )
                else:
                    for idx, src in enumerate(sources, start=1):
                        if not isinstance(src, dict):
                            defects.append(f"Step '{step_id}' source #{idx} is not a structured object.")
                            continue
                        u = str(src.get("url") or "").strip()
                        if not (u.startswith("http://") or u.startswith("https://")):
                            defects.append(f"Step '{step_id}' source #{idx} has invalid or missing URL.")
                        if not str(src.get("source_tool") or "").strip():
                            defects.append(f"Step '{step_id}' source #{idx} is missing source_tool metadata.")
                        if src.get("collected_at") is None:
                            defects.append(f"Step '{step_id}' source #{idx} is missing collected_at timestamp.")
                        if src.get("trusted") is not False:
                            defects.append(
                                f"Step '{step_id}' source #{idx} must be explicitly marked trusted=False (untrusted external data)."
                            )

        # Independently verify claimed artifact files exist on disk when paths are reported
        if isinstance(data, dict) and isinstance(data.get("artifacts"), list):
            for raw_art in data["artifacts"]:
                if isinstance(raw_art, str) and raw_art.strip():
                    art_path = Path(raw_art)
                    if not art_path.is_absolute() and workspace_root is not None:
                        art_path = (workspace_root / art_path).resolve()
                    exists = art_path.is_file()
                    checks.append({"check": "claimed_artifact_exists", "passed": exists, "path": raw_art})
                    if not exists:
                        defects.append(f"Step '{step_id}' claimed artifact '{raw_art}' does not exist on disk.")

        return VerificationReport(
            target_type="step",
            agent_reported_success=agent_ok,
            tool_reported_success=tool_ok,
            independently_verified=(len(defects) == 0),
            checks=checks,
            defects=defects,
        )

    @staticmethod
    def verify_spreadsheet_artifact(
        path: Path,
        *,
        expected_sheet: str | None = None,
        min_data_rows: int = 1,
        required_columns: list[str] | None = None,
        agent_reported: bool = True,
        tool_reported: bool = True,
    ) -> VerificationReport:
        """Independently open and validate a generated .xlsx workbook using openpyxl."""
        checks: list[dict[str, Any]] = []
        defects: list[str] = []

        if not path.is_file():
            return VerificationReport(
                "spreadsheet",
                agent_reported,
                tool_reported,
                False,
                [{"check": "file_exists", "passed": False, "path": str(path)}],
                [f"Spreadsheet file not found: {path.name}"],
            )
        try:
            import openpyxl  # type: ignore[import-untyped]

            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            sheet_names = list(wb.sheetnames)
            checks.append({"check": "valid_xlsx_workbook", "passed": True, "sheets": sheet_names})
            ws = wb[expected_sheet] if (expected_sheet and expected_sheet in wb.sheetnames) else wb.active
            if expected_sheet and expected_sheet not in wb.sheetnames:
                defects.append(f"Expected worksheet '{expected_sheet}' missing (found {sheet_names}).")
            rows = list(ws.iter_rows(values_only=True)) if ws is not None else []
            wb.close()
        except Exception as exc:
            return VerificationReport(
                "spreadsheet",
                agent_reported,
                tool_reported,
                False,
                [{"check": "valid_xlsx_workbook", "passed": False}],
                [f"Failed to read Excel workbook '{path.name}': {exc}"],
            )

        headers = [str(c or "").strip() for c in (rows[0] if rows else [])]
        data_rows = [r for r in rows[1:] if any(cell is not None and str(cell).strip() != "" for cell in r)]
        row_ok = len(data_rows) >= min_data_rows
        checks.append({"check": "min_data_rows", "passed": row_ok, "data_rows": len(data_rows), "required": min_data_rows})
        if not row_ok:
            defects.append(f"Spreadsheet has {len(data_rows)} data row(s); expected at least {min_data_rows}.")

        header_low = {h.lower() for h in headers}
        for col in required_columns or []:
            present = col.strip().lower() in header_low
            checks.append({"check": f"column:{col}", "passed": present})
            if not present:
                defects.append(f"Spreadsheet missing required column header '{col}' (found {headers}).")

        return VerificationReport(
            target_type="spreadsheet",
            agent_reported_success=agent_reported,
            tool_reported_success=tool_reported,
            independently_verified=(len(defects) == 0),
            checks=checks,
            defects=defects,
        )


verification_engine = VerificationEngine()
