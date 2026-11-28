"""Abstract Form-Fill & Submission Connector enforcing user-provided data, SSRF checks, and no CAPTCHA/MFA bypass."""

from __future__ import annotations

import time
import uuid
from abc import ABC, abstractmethod
from typing import Any

from app.connectors.email_connector import ConnectorUnavailableError
from app.security.url_validator import NetworkAccessPolicy, validate_url

# Sensitive credential/financial field names that MUST NEVER be submitted automatically on untrusted pages
_SENSITIVE_FORM_FIELDS = frozenset(
    {
        "password",
        "passwd",
        "passcode",
        "otp",
        "mfa",
        "mfa_code",
        "totp",
        "cookie",
        "cookies",
        "session_token",
        "api_key",
        "secret",
        "credit_card",
        "card_number",
        "cvv",
        "cvc",
        "ssn",
    }
)


def assert_no_sensitive_form_credentials(user_fields: dict[str, str]) -> None:
    """Stop and require human intervention if a form requests passwords, MFA, cookies, or payment secrets."""
    for key in user_fields:
        kl = str(key).strip().lower()
        if kl in _SENSITIVE_FORM_FIELDS or any(
            bad in kl for bad in ("password", "cookie", "cvv", "credit_card", "mfa", "otp", "secret")
        ):
            raise FormChallengeError(
                "sensitive_credential_gate",
                f"Form requests sensitive credential/payment field '{key}'; stopped for manual human entry.",
            )


class FormChallengeError(PermissionError):
    """Raised when a target form requires human intervention (CAPTCHA, MFA, login, payment)."""

    def __init__(self, challenge_type: str, message: str) -> None:
        super().__init__(message)
        self.challenge_type = challenge_type


class FormSubmissionConnector(ABC):
    """Abstract connector for previewing and (after explicit approval) submitting web forms."""

    provider_name: str = "abstract"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if a form backend is configured."""

    @abstractmethod
    def prepare_form(
        self,
        *,
        owner_id: str,
        form_url: str,
        user_fields: dict[str, str],
    ) -> dict[str, Any]:
        """Validate URL and user-supplied fields and return a final-review preview WITHOUT submitting."""

    @abstractmethod
    def submit_form(
        self,
        *,
        owner_id: str,
        form_url: str,
        user_fields: dict[str, str],
    ) -> dict[str, Any]:
        """Submit form values strictly after explicit per-action user approval."""


class UnconfiguredFormConnector(FormSubmissionConnector):
    """Honest default connector when no live form automation backend is configured."""

    provider_name = "unconfigured"

    def is_configured(self) -> bool:
        return False

    def prepare_form(self, *, owner_id: str, form_url: str, user_fields: dict[str, str]) -> dict[str, Any]:
        safe_url = validate_url(form_url)
        return {
            "form_url": safe_url,
            "fields": dict(user_fields),
            "status": "preview_ready_connector_unconfigured",
            "submitted": False,
            "note": "No live browser form-submission connector is configured; preview only.",
        }

    def submit_form(self, **_: Any) -> dict[str, Any]:
        raise ConnectorUnavailableError(
            "No external form-submission backend is configured; cannot submit live forms."
        )


class MockFormConnector(FormSubmissionConnector):
    """Safe offline mock form connector for deterministic testing (supports CAPTCHA/MFA & isolated browser profile)."""

    provider_name = "mock_form"
    browser_profile_mode = "isolated_ephemeral"

    def __init__(
        self,
        *,
        challenge_urls: dict[str, str] | None = None,
        network_policy: NetworkAccessPolicy | None = None,
    ) -> None:
        self._challenge_urls: dict[str, str] = dict(challenge_urls or {})
        self._network_policy = network_policy
        self.submissions: list[dict[str, Any]] = []

    def is_configured(self) -> bool:
        return True

    def _check_challenge(self, safe_url: str) -> None:
        for pattern, ch_type in self._challenge_urls.items():
            if pattern in safe_url:
                raise FormChallengeError(
                    ch_type,
                    f"Target form '{safe_url}' requires human intervention ({ch_type}); AI-OS will not bypass access controls.",
                )

    def prepare_form(
        self,
        *,
        owner_id: str,
        form_url: str,
        user_fields: dict[str, str],
    ) -> dict[str, Any]:
        safe_url = validate_url(form_url, policy=self._network_policy)
        self._check_challenge(safe_url)
        assert_no_sensitive_form_credentials(user_fields)
        return {
            "form_url": safe_url,
            "fields": {str(k): str(v) for k, v in user_fields.items()},
            "browser_profile": self.browser_profile_mode,
            "cookies_returned": False,
            "allow_external_storage": False,
            "allow_external_sharing": False,
            "status": "ready_for_review",
            "submitted": False,
        }

    def submit_form(
        self,
        *,
        owner_id: str,
        form_url: str,
        user_fields: dict[str, str],
    ) -> dict[str, Any]:
        safe_url = validate_url(form_url, policy=self._network_policy)
        self._check_challenge(safe_url)
        assert_no_sensitive_form_credentials(user_fields)
        rec = {
            "submission_id": f"sub_{uuid.uuid4().hex[:10]}",
            "owner_id": owner_id,
            "form_url": safe_url,
            "fields": {str(k): str(v) for k, v in user_fields.items()},
            "browser_profile": self.browser_profile_mode,
            "allow_external_storage": False,
            "allow_external_sharing": False,
            "status": "submitted",
            "submitted_at": round(time.time(), 3),
        }
        self.submissions.append(rec)
        return dict(rec)
