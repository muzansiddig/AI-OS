"""Backward-compatible wrapper around the safe IntentEngine."""

from __future__ import annotations

from typing import NamedTuple

from app.routing.intent_engine import IntentDecision, IntentEngine, intent_engine


class IntentResult(NamedTuple):
    intent: str
    suggested_services: list[str]
    confidence: float
    action: str = "safe_fallback"
    risk_level: str = "low"
    requires_approval: bool = False
    reason: str = ""
    clarification_question: str | None = None
    security_flags: list[str] = []


class IntentClassifier:
    """Delegates all classification to the safe, policy-aware IntentEngine."""

    def __init__(self, engine: IntentEngine | None = None) -> None:
        self._engine = engine or intent_engine

    def classify_decision(self, prompt: str) -> IntentDecision:
        return self._engine.classify(prompt)

    def classify(self, prompt: str) -> IntentResult:
        decision = self._engine.classify(prompt)
        return IntentResult(
            intent=decision.intent.value,
            suggested_services=list(decision.suggested_services),
            confidence=decision.confidence,
            action=decision.action.value,
            risk_level=decision.risk_level.value,
            requires_approval=decision.requires_approval,
            reason=decision.reason,
            clarification_question=decision.clarification_question,
            security_flags=list(decision.security_flags),
        )


classifier = IntentClassifier()
