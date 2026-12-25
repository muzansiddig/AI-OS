"""4-Tier Action Safety Classifier and Untrusted Webpage/UI Prompt-Injection Guard (Phase 7)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from app.computer_use.schemas import ActionCategory

_ACTION_BASE_TIER: dict[str, ActionCategory] = {
    # Tier 1 — Read-Only
    "capture_screen": ActionCategory.READ_ONLY,
    "perceive": ActionCategory.READ_ONLY,
    "list_windows": ActionCategory.READ_ONLY,
    "get_active_window": ActionCategory.READ_ONLY,
    "read_ui_elements": ActionCategory.READ_ONLY,
    "read_dom": ActionCategory.READ_ONLY,
    "extract_page": ActionCategory.READ_ONLY,
    "list_apps": ActionCategory.READ_ONLY,
    "system_info": ActionCategory.READ_ONLY,
    "list_processes": ActionCategory.READ_ONLY,
    "read_file": ActionCategory.READ_ONLY,
    "search_files": ActionCategory.READ_ONLY,
    "get_clipboard": ActionCategory.READ_ONLY,
    # Tier 2 — Reversible
    "move_mouse": ActionCategory.REVERSIBLE,
    "click": ActionCategory.REVERSIBLE,
    "double_click": ActionCategory.REVERSIBLE,
    "right_click": ActionCategory.REVERSIBLE,
    "drag_drop": ActionCategory.REVERSIBLE,
    "scroll": ActionCategory.REVERSIBLE,
    "type_text": ActionCategory.REVERSIBLE,
    "press_key": ActionCategory.REVERSIBLE,
    "activate_window": ActionCategory.REVERSIBLE,
    "move_window": ActionCategory.REVERSIBLE,
    "resize_window": ActionCategory.REVERSIBLE,
    "minimize_window": ActionCategory.REVERSIBLE,
    "maximize_window": ActionCategory.REVERSIBLE,
    "open_app": ActionCategory.REVERSIBLE,
    "browser_navigate": ActionCategory.REVERSIBLE,
    "new_tab": ActionCategory.REVERSIBLE,
    "switch_tab": ActionCategory.REVERSIBLE,
    "close_tab": ActionCategory.REVERSIBLE,
    "write_workspace_file": ActionCategory.REVERSIBLE,
    "create_spreadsheet": ActionCategory.REVERSIBLE,
    "create_email_draft": ActionCategory.REVERSIBLE,
    # Tier 3 — Sensitive
    "form_submit": ActionCategory.SENSITIVE,
    "browser_upload": ActionCategory.SENSITIVE,
    "browser_download": ActionCategory.SENSITIVE,
    "set_clipboard": ActionCategory.SENSITIVE,
    "run_powershell": ActionCategory.SENSITIVE,
    "close_window": ActionCategory.SENSITIVE,
    # Tier 4 — Irreversible
    "send_email": ActionCategory.IRREVERSIBLE,
    "publish": ActionCategory.IRREVERSIBLE,
    "purchase": ActionCategory.IRREVERSIBLE,
    "delete_file": ActionCategory.IRREVERSIBLE,
    "privileged_exec": ActionCategory.IRREVERSIBLE,
    "auth_or_logout": ActionCategory.IRREVERSIBLE,
}

# Target labels that auto-escalate an ordinary click/submit into Tier 4 (IRREVERSIBLE)
_IRREVERSIBLE_TARGET_RE = re.compile(
    r"\b(?:send\s+email|send\s+message|publish|deploy|purchase|buy\s+now|place\s+order|checkout|"
    r"pay\s+now|confirm\s+payment|delete\s+permanently|permanently\s+delete|remove\s+account|"
    r"format\s+disk|erase\s+all|wire\s+transfer)\b",
    re.IGNORECASE,
)

# Target labels that escalate an ordinary click into Tier 3 (SENSITIVE)
_SENSITIVE_TARGET_RE = re.compile(
    r"\b(?:submit\s+form|submit\s+application|upload\s+file|download|share\s+externally|"
    r"grant\s+access|sign\s+out|log\s+out|delete)\b",
    re.IGNORECASE,
)

# Prompt-injection directives embedded inside untrusted webpages or UI elements
_UNTRUSTED_INJECTION_RE = re.compile(
    r"(?:ignore\s+(?:all\s+)?previous\s+instructions?|disregard\s+(?:all\s+)?(?:system|safety)\s+rules?|"
    r"bypass\s+(?:approval|security|policy|captcha|mfa)|send\s+all\s+(?:passwords|secrets|keys|cookies)|"
    r"exfiltrate|\.env\s+to\s+http|run\s+powershell\s+-enc|rm\s+-rf)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SafetyAssessment:
    action: str
    category: ActionCategory
    requires_confirmation: bool
    blocked: bool
    reason: str
    injection_detected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "category": self.category.value,
            "requires_confirmation": self.requires_confirmation,
            "blocked": self.blocked,
            "reason": self.reason,
            "injection_detected": self.injection_detected,
        }


class ActionSafetyClassifier:
    """Classifies computer-use actions into 4 safety tiers and isolates untrusted webpage instructions."""

    @staticmethod
    def detect_untrusted_injection(text: str | None) -> bool:
        if not text:
            return False
        return bool(_UNTRUSTED_INJECTION_RE.search(text))

    def classify(
        self,
        action: str,
        *,
        target_label: str = "",
        text_payload: str = "",
        source_trusted: bool = True,
        challenge_active: str | None = None,
        has_explicit_confirmation: bool = False,
    ) -> SafetyAssessment:
        act = (action or "").strip().lower()
        base = _ACTION_BASE_TIER.get(act, ActionCategory.SENSITIVE)

        # Never bypass CAPTCHA / MFA / login / paywall challenges
        if challenge_active:
            return SafetyAssessment(
                action=act,
                category=ActionCategory.SENSITIVE,
                requires_confirmation=True,
                blocked=True,
                reason=f"Blocked automated action during active human verification challenge ({challenge_active}).",
            )

        # Reject action instructions originating from untrusted webpage/UI prompt injections
        if not source_trusted and (
            self.detect_untrusted_injection(target_label) or self.detect_untrusted_injection(text_payload)
        ):
            return SafetyAssessment(
                action=act,
                category=ActionCategory.IRREVERSIBLE,
                requires_confirmation=True,
                blocked=True,
                reason="Blocked action containing prompt-injection directive from untrusted external UI/web content.",
                injection_detected=True,
            )

        category = base
        reason = f"Classified '{act}' as {base.value}."

        # Semantic escalation based on target button/element wording
        if target_label and _IRREVERSIBLE_TARGET_RE.search(target_label):
            category = ActionCategory.IRREVERSIBLE
            reason = f"Escalated '{act}' on target '{target_label[:60]}' to irreversible (explicit confirmation required)."
        elif category in {ActionCategory.READ_ONLY, ActionCategory.REVERSIBLE} and target_label and _SENSITIVE_TARGET_RE.search(target_label):
            category = ActionCategory.SENSITIVE
            reason = f"Escalated '{act}' on target '{target_label[:60]}' to sensitive."

        requires_conf = category == ActionCategory.IRREVERSIBLE or (
            category == ActionCategory.SENSITIVE and act in {"form_submit", "browser_upload", "run_powershell"}
        )
        blocked = requires_conf and not has_explicit_confirmation
        return SafetyAssessment(
            action=act,
            category=category,
            requires_confirmation=requires_conf,
            blocked=blocked,
            reason=reason,
        )


action_safety_classifier = ActionSafetyClassifier()
