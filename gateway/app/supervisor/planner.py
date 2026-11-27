"""Safe task planner — never defaults unknown or conversational requests to execution agents."""

from __future__ import annotations

from typing import Any

from app.routing.intent_engine import (
    EXECUTE_CONFIDENCE_THRESHOLD,
    IntentCategory,
    RoutingAction,
    intent_engine,
)
from app.services.registry import service_registry


class Planner:
    """Maps classified intents to validated, registered services without unsafe fallbacks."""

    def plan(self, prompt: str) -> dict[str, Any]:
        decision = intent_engine.classify(prompt)

        # Ordinary conversation, ambiguous, unknown, or blocked requests NEVER invoke execution agents
        if decision.intent in {
            IntentCategory.GENERAL_CONVERSATION,
            IntentCategory.AMBIGUOUS,
            IntentCategory.UNKNOWN,
        } or decision.action in {
            RoutingAction.DIRECT_REPLY,
            RoutingAction.CLARIFY,
            RoutingAction.SAFE_FALLBACK,
        }:
            return {
                "intent": decision.intent.value,
                "action": decision.action.value,
                "confidence": decision.confidence,
                "risk_level": decision.risk_level.value,
                "requires_approval": decision.requires_approval,
                "services": [],
                "reason": decision.reason,
                "clarification_question": decision.clarification_question,
                "security_flags": list(decision.security_flags),
            }

        # Confidence gate: refuse to dispatch below threshold
        if decision.confidence < EXECUTE_CONFIDENCE_THRESHOLD:
            return {
                "intent": IntentCategory.AMBIGUOUS.value,
                "action": RoutingAction.CLARIFY.value,
                "confidence": decision.confidence,
                "risk_level": decision.risk_level.value,
                "requires_approval": decision.requires_approval,
                "services": [],
                "reason": "Confidence below execution threshold; requesting clarification.",
                "clarification_question": decision.clarification_question,
                "security_flags": list(decision.security_flags),
            }

        # Only keep explicitly suggested and currently enabled services; NO fallback to open_interpreter
        plan_services = [
            svc for svc in decision.suggested_services if service_registry.has_service(svc)
        ]

        return {
            "intent": decision.intent.value,
            "action": decision.action.value,
            "confidence": decision.confidence,
            "risk_level": decision.risk_level.value,
            "requires_approval": decision.requires_approval,
            "services": plan_services,
            "reason": decision.reason,
            "clarification_question": decision.clarification_question,
            "security_flags": list(decision.security_flags),
        }


planner = Planner()
