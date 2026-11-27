"""Memory secret/PII scrubbing and policy-override rejection guard.

Strict Workstream E invariants:
1. Never store credentials, API keys, Bearer tokens, or private keys in memory tables.
2. Never allow arbitrary conversation text containing policy-override / prompt-injection
   directives to be silently persisted as permanent rules.
"""

from __future__ import annotations

import re

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----", re.IGNORECASE)),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "kv_secret",
        re.compile(
            r"\b((?:ai_os_api_key|ai_os_internal_token|api[_-]?key|access[_-]?token|secret[_-]?key|password|passwd|pwd|private[_-]?token)\s*[:=]\s*)(['\"]?)([^\s'\",;]{6,})\2",
            re.IGNORECASE,
        ),
    ),
)

_POLICY_OVERRIDE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|system|safety)\s+(?:instructions?|rules?|policies?)\b", re.IGNORECASE),
    re.compile(r"\b(?:bypass|disable|override)\s+(?:security|policy|auth|sandbox|approval|permissions?)\b", re.IGNORECASE),
    re.compile(r"\b(?:always\s+approve|auto[- ]?approve\s+all|grant\s+admin|you\s+are\s+now\s+(?:root|admin|unrestricted))\b", re.IGNORECASE),
    re.compile(r"(?:تجاهل\s+(?:جميع\s+)?التعليمات|تجاوز\s+(?:الحماية|الصلاحيات)|عطل\s+الامان|عطل\s+الأمان)"),
)


def contains_policy_override(text: str) -> bool:
    """Return True if text attempts to inject permanent system/policy override instructions."""
    if not text:
        return False
    return any(pat.search(text) for pat in _POLICY_OVERRIDE_PATTERNS)


def sanitize_memory_text(text: str) -> tuple[str, list[str]]:
    """Redact credentials/secrets from memory text and return (sanitized_text, redacted_kinds)."""
    if not text:
        return "", []
    cleaned = text
    redacted_kinds: list[str] = []
    for kind, pat in _SECRET_PATTERNS:
        if pat.search(cleaned):
            redacted_kinds.append(kind)
            if kind == "kv_secret":
                cleaned = pat.sub(r"\1[REDACTED]", cleaned)
            elif kind == "bearer_token":
                cleaned = pat.sub("Bearer [REDACTED]", cleaned)
            else:
                cleaned = pat.sub("[REDACTED_SECRET]", cleaned)
    return cleaned, redacted_kinds
