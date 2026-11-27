"""Hybrid Decision Intelligence Engine with Explainable, Auditable Decision Records.

Combines deterministic constraints, capability matching, risk penalties, health state,
and historical execution reliability — persisting every decision to SQLite `decision_records`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from app.intelligence.capability_registry import CapabilityRegistry, capability_registry
from app.security.auth import Principal
from app.storage.database import Database, db as default_db

_RISK_PENALTY = {"low": 0.0, "medium": 0.12, "high": 0.30, "critical": 0.60}


@dataclass(frozen=True)
class CandidateEvaluation:
    option_id: str
    capability_fit: float
    health_score: float
    historical_reliability: float
    risk_penalty: float
    total_score: float
    disqualified_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "option_id": self.option_id,
            "capability_fit": round(self.capability_fit, 4),
            "health_score": round(self.health_score, 4),
            "historical_reliability": round(self.historical_reliability, 4),
            "risk_penalty": round(self.risk_penalty, 4),
            "total_score": round(self.total_score, 4),
            "disqualified_reason": self.disqualified_reason,
        }


@dataclass
class DecisionOutcome:
    decision_id: str
    decision_type: str
    decision_mode: str
    selected_option: str
    confidence: float
    explanation: str
    candidates: list[CandidateEvaluation] = field(default_factory=list)
    constraints_applied: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision_id": self.decision_id,
            "decision_type": self.decision_type,
            "decision_mode": self.decision_mode,
            "selected_option": self.selected_option,
            "confidence": round(self.confidence, 4),
            "explanation": self.explanation,
            "candidates": [c.to_dict() for c in self.candidates],
            "constraints_applied": list(self.constraints_applied),
        }


class DecisionEngine:
    """Auditable multi-criteria decision maker for agent, tool, and model-tier selection."""

    def __init__(
        self,
        *,
        database: Database | None = None,
        registry: CapabilityRegistry | None = None,
    ) -> None:
        self._db = database or default_db
        self._registry = registry or capability_registry

    def historical_success_rate(self, owner_id: str, entity_id: str) -> float:
        """Compute owner-isolated empirical reliability from past persisted decisions (prevents cross-owner poisoning)."""
        with self._db.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN outcome = 'verified_success' THEN 1 ELSE 0 END) AS ok
                FROM decision_records
                WHERE owner_id = ? AND selected_option = ? AND outcome IN ('verified_success', 'failed')
                """,
                (owner_id, entity_id),
            ).fetchone()
        if not row or not row["total"]:
            return 0.80
        # Laplace-smoothed owner-scoped reliability score
        return (float(row["ok"] or 0) + 1.6) / (float(row["total"]) + 2.0)

    def select_agent_for_capability(
        self,
        *,
        owner_id: str,
        required_capability: str,
        max_risk: str = "high",
        entity_type: str = "specialist",
        principal: Principal | None = None,
        run_id: str | None = None,
        step_id: str | None = None,
    ) -> DecisionOutcome:
        """Rank eligible agents by capability fit + owner-scoped historical reliability - risk penalty.

        Security permissions and health availability are enforced as hard disqualification constraints.
        """
        all_items = [x for x in self._registry.list_all() if x["entity_type"] == entity_type]
        risk_rank = {"low": 0, "medium": 1, "high": 2, "critical": 3}
        max_r = risk_rank.get(max_risk.lower(), 2)
        req_low = required_capability.strip().lower()

        evals: list[CandidateEvaluation] = []
        constraints = [f"entity_type={entity_type}", f"max_risk<={max_risk}", f"capability={req_low}"]

        for item in all_items:
            caps = [c.lower() for c in item["capabilities"]]
            exact_fit = 1.0 if req_low in caps else (0.65 if any(req_low in c or c in req_low for c in caps) else 0.0)
            if exact_fit == 0.0:
                continue

            # Hard constraint 1: Principal scope authorization
            if principal is not None:
                missing_scopes = [s for s in item.get("required_permissions", []) if not principal.has_scope(s)]
                if missing_scopes:
                    evals.append(
                        CandidateEvaluation(
                            option_id=item["entity_id"],
                            capability_fit=exact_fit,
                            health_score=0.0,
                            historical_reliability=0.0,
                            risk_penalty=1.0,
                            total_score=0.0,
                            disqualified_reason=f"Principal lacks required scopes: {missing_scopes}",
                        )
                    )
                    continue

            # Hard constraint 2: Risk ceiling
            item_risk = item["risk_level"].lower()
            if risk_rank.get(item_risk, 2) > max_r:
                evals.append(
                    CandidateEvaluation(
                        option_id=item["entity_id"],
                        capability_fit=exact_fit,
                        health_score=0.0,
                        historical_reliability=0.0,
                        risk_penalty=1.0,
                        total_score=0.0,
                        disqualified_reason=f"Risk level '{item_risk}' exceeds max_risk '{max_risk}'",
                    )
                )
                continue

            # Hard constraint 3: Availability / health status
            if item["health_status"] in {"disabled", "degraded", "unavailable"}:
                evals.append(
                    CandidateEvaluation(
                        option_id=item["entity_id"],
                        capability_fit=exact_fit,
                        health_score=0.0,
                        historical_reliability=0.0,
                        risk_penalty=0.0,
                        total_score=0.0,
                        disqualified_reason=f"Unavailable (health_status={item['health_status']})",
                    )
                )
                continue

            health = 1.0 if item["health_status"] == "available" else 0.5
            rel = self.historical_success_rate(owner_id, item["entity_id"])
            penalty = _RISK_PENALTY.get(item_risk, 0.2)
            # Clean normalized weights (no dead constant terms)
            score = max(0.0, 0.60 * exact_fit + 0.40 * rel - penalty) * (1.0 if health >= 1.0 else 0.75)
            evals.append(
                CandidateEvaluation(
                    option_id=item["entity_id"],
                    capability_fit=exact_fit,
                    health_score=health,
                    historical_reliability=rel,
                    risk_penalty=penalty,
                    total_score=score,
                )
            )

        eligible = sorted(
            [e for e in evals if e.disqualified_reason is None],
            key=lambda e: (-e.total_score, e.option_id),
        )
        decision_id = f"dec_{uuid.uuid4().hex[:14]}"

        if not eligible:
            outcome = DecisionOutcome(
                decision_id=decision_id,
                decision_type="agent_selection",
                decision_mode="constraint_scoring",
                selected_option="none",
                confidence=0.0,
                explanation=f"No eligible {entity_type} satisfies capability '{required_capability}' within max_risk='{max_risk}'.",
                candidates=evals,
                constraints_applied=constraints,
            )
        else:
            winner = eligible[0]
            margin = winner.total_score - (eligible[1].total_score if len(eligible) > 1 else 0.0)
            confidence = min(0.98, max(0.55, 0.70 + margin))
            outcome = DecisionOutcome(
                decision_id=decision_id,
                decision_type="agent_selection",
                decision_mode="constraint_scoring",
                selected_option=winner.option_id,
                confidence=confidence,
                explanation=(
                    f"Selected '{winner.option_id}' (score={winner.total_score:.3f}, "
                    f"fit={winner.capability_fit:.2f}, reliability={winner.historical_reliability:.2f}, "
                    f"risk_penalty={winner.risk_penalty:.2f}) among {len(eligible)} eligible candidate(s)."
                ),
                candidates=evals,
                constraints_applied=constraints,
            )

        self._db.record_decision(
            decision_id=outcome.decision_id,
            owner_id=owner_id,
            run_id=run_id,
            step_id=step_id,
            decision_type=outcome.decision_type,
            decision_mode=outcome.decision_mode,
            inputs={"required_capability": required_capability, "max_risk": max_risk, "entity_type": entity_type},
            candidates=[c.to_dict() for c in outcome.candidates],
            selected_option=outcome.selected_option,
            confidence=outcome.confidence,
            constraints=outcome.constraints_applied,
            explanation=outcome.explanation,
            outcome="pending" if outcome.selected_option != "none" else "failed",
        )
        return outcome

    def select_model_tier(
        self,
        *,
        owner_id: str,
        task_complexity: str,
        available_ram_gb: float,
        run_id: str | None = None,
    ) -> DecisionOutcome:
        """Select local model tier ('fast' vs 'reasoning') based on complexity and measured RAM headroom."""
        decision_id = f"dec_{uuid.uuid4().hex[:14]}"
        comp = task_complexity.strip().lower()
        constraints = [f"task_complexity={comp}", f"available_ram_gb={available_ram_gb:.2f}"]

        if available_ram_gb < 3.5 or comp in {"routing", "classification", "summary", "low"}:
            selected = "fast"
            reason = (
                f"Selected 'fast' model tier (available_ram_gb={available_ram_gb:.2f}, complexity='{comp}') "
                "to avoid local memory paging on constrained workstation hardware."
            )
            conf = 0.90
        else:
            selected = "reasoning"
            reason = (
                f"Selected 'reasoning' model tier (available_ram_gb={available_ram_gb:.2f}, complexity='{comp}') "
                "for deep synthesis/coding quality."
            )
            conf = 0.88

        outcome = DecisionOutcome(
            decision_id=decision_id,
            decision_type="model_tier_selection",
            decision_mode="deterministic_rule",
            selected_option=selected,
            confidence=conf,
            explanation=reason,
            candidates=[
                CandidateEvaluation("fast", 0.8, 1.0, 0.85, 0.0, 0.85 if selected == "fast" else 0.70),
                CandidateEvaluation("reasoning", 1.0, 1.0, 0.85, 0.15 if available_ram_gb < 3.5 else 0.0, 0.90 if selected == "reasoning" else 0.60),
            ],
            constraints_applied=constraints,
        )
        self._db.record_decision(
            decision_id=outcome.decision_id,
            owner_id=owner_id,
            run_id=run_id,
            decision_type=outcome.decision_type,
            decision_mode=outcome.decision_mode,
            inputs={"task_complexity": comp, "available_ram_gb": round(available_ram_gb, 2)},
            candidates=[c.to_dict() for c in outcome.candidates],
            selected_option=outcome.selected_option,
            confidence=outcome.confidence,
            constraints=outcome.constraints_applied,
            explanation=outcome.explanation,
            outcome="verified_success",
        )
        return outcome

    def record_outcome(self, decision_id: str, verified_success: bool) -> None:
        self._db.update_decision_outcome(decision_id, "verified_success" if verified_success else "failed")


decision_engine = DecisionEngine()
