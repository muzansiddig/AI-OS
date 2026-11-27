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


verification_engine = VerificationEngine()
