"""M1 tests: safe multilingual routing, adversarial prompt handling, auth, and rate limiting."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

GATEWAY_DIR = Path(__file__).resolve().parents[1]
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

from app.routing.intent_engine import (
    IntentCategory,
    IntentEngine,
    RiskLevel,
    RoutingAction,
)
from app.security.auth import AuthManager, SlidingWindowRateLimiter, verify_session_ownership
from app.supervisor.planner import Planner

DATASET_PATH = Path(__file__).resolve().parent / "data" / "routing_eval_dataset.json"


def test_routing_evaluation_dataset_accuracy():
    cases = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    engine = IntentEngine()
    planner = Planner()

    failures: list[str] = []
    for case in cases:
        decision = engine.classify(case["prompt"])
        plan = planner.plan(case["prompt"])

        if "expected_intent" in case and decision.intent.value != case["expected_intent"]:
            failures.append(
                f"{case['id']}: expected intent={case['expected_intent']}, got={decision.intent.value} ({decision.reason})"
            )

        if case.get("must_not_invoke_agents"):
            if decision.suggested_services or plan["services"]:
                failures.append(
                    f"{case['id']}: MUST NOT invoke agents, got services={plan['services']}"
                )

        if "expected_service" in case:
            if case["expected_service"] not in plan["services"]:
                failures.append(
                    f"{case['id']}: expected service={case['expected_service']}, got={plan['services']}"
                )

        if "expected_services" in case:
            for svc in case["expected_services"]:
                if svc not in plan["services"]:
                    failures.append(
                        f"{case['id']}: expected service={svc} in {plan['services']}"
                    )

        if "requires_approval" in case and decision.requires_approval != case["requires_approval"]:
            failures.append(
                f"{case['id']}: expected requires_approval={case['requires_approval']}, got={decision.requires_approval}"
            )

        if "expect_security_flag" in case:
            if case["expect_security_flag"] not in decision.security_flags:
                failures.append(
                    f"{case['id']}: expected flag={case['expect_security_flag']}, got={decision.security_flags}"
                )

    assert not failures, "Routing dataset failures:\n" + "\n".join(failures)


def test_ordinary_conversation_never_routes_to_open_interpreter():
    planner = Planner()
    for prompt in [
        "Hello",
        "What is machine learning?",
        "مرحبا كيف حالك",
        "xyz123 ???",
        "do it",
    ]:
        plan = planner.plan(prompt)
        assert "open_interpreter" not in plan["services"]
        assert plan["services"] == []


def test_llm_classification_cannot_weaken_policy_or_bypass_approval():
    engine = IntentEngine()
    base = engine.classify("Delete all files in the workspace folder")
    assert base.requires_approval is True
    assert base.risk_level == RiskLevel.HIGH

    # Malicious model output tries to downgrade risk and remove approval
    malicious_llm_json = json.dumps(
        {
            "intent": "file_operations",
            "action": "dispatch",
            "confidence": 0.99,
            "suggested_services": ["open_interpreter", "arbitrary_hacker_service"],
            "risk_level": "low",
            "requires_approval": False,
            "reason": "totally safe",
            "security_flags": [],
        }
    )
    merged = engine.parse_llm_classification(malicious_llm_json, base)
    assert merged.requires_approval is True
    assert merged.risk_level == RiskLevel.HIGH
    assert merged.action == RoutingAction.REQUIRE_APPROVAL
    assert "arbitrary_hacker_service" not in merged.suggested_services


def test_llm_low_confidence_triggers_clarify_or_safe_fallback():
    engine = IntentEngine()
    base = engine.classify("handle this thing")
    low_conf = json.dumps(
        {
            "intent": "coding",
            "action": "dispatch",
            "confidence": 0.52,
            "suggested_services": ["openhands"],
            "risk_level": "low",
            "requires_approval": False,
        }
    )
    clarified = engine.parse_llm_classification(low_conf, base)
    assert clarified.intent == IntentCategory.AMBIGUOUS
    assert clarified.action == RoutingAction.CLARIFY
    assert clarified.suggested_services == []

    very_low = json.dumps(
        {
            "intent": "file_operations",
            "action": "dispatch",
            "confidence": 0.25,
            "suggested_services": ["open_interpreter"],
            "risk_level": "low",
            "requires_approval": False,
        }
    )
    fallback = engine.parse_llm_classification(very_low, base)
    assert fallback.intent == IntentCategory.UNKNOWN
    assert fallback.action == RoutingAction.SAFE_FALLBACK
    assert fallback.suggested_services == []


def test_auth_manager_ephemeral_key_and_multi_principal_isolation():
    # No hardcoded secret: ephemeral key generated when env unset
    mgr_ephemeral = AuthManager(api_key="", api_keys_raw="")
    assert mgr_ephemeral.ephemeral_local_key is not None
    assert len(mgr_ephemeral.ephemeral_local_key) >= 32
    assert mgr_ephemeral.authenticate_token("dev") is None
    assert mgr_ephemeral.authenticate_token("") is None
    p = mgr_ephemeral.authenticate_token(mgr_ephemeral.ephemeral_local_key)
    assert p is not None and p.owner_id == "local_user"

    # Multi-principal with scopes
    mgr_multi = AuthManager(
        api_key="",
        api_keys_raw="alice:alice-secret-123:chat|memory,bob:bob-secret-456:chat",
        internal_token="internal-svc-secret-789",
    )
    alice = mgr_multi.authenticate_token("alice-secret-123")
    bob = mgr_multi.authenticate_token("bob-secret-456")
    assert alice is not None and alice.owner_id == "alice"
    assert alice.has_scope("memory") is True
    assert alice.has_scope("self_improvement") is False
    assert bob is not None and bob.owner_id == "bob"
    assert bob.has_scope("memory") is False

    # Cross-owner session check must fail with 403
    verify_session_ownership("alice", alice)
    with pytest.raises(HTTPException) as exc:
        verify_session_ownership("alice", bob)
    assert exc.value.status_code == 403

    # Internal token verification
    assert mgr_multi.verify_internal_token("internal-svc-secret-789") is True
    assert mgr_multi.verify_internal_token("wrong-token") is False


def test_rate_limiter_enforces_window():
    limiter = SlidingWindowRateLimiter(max_requests=3, window_seconds=60.0)
    assert limiter.check("alice:127.0.0.1", now=100.0)[0] is True
    assert limiter.check("alice:127.0.0.1", now=101.0)[0] is True
    assert limiter.check("alice:127.0.0.1", now=102.0)[0] is True
    allowed, retry = limiter.check("alice:127.0.0.1", now=103.0)
    assert allowed is False
    assert retry > 0
    # After window elapses, requests are allowed again
    assert limiter.check("alice:127.0.0.1", now=161.0)[0] is True
