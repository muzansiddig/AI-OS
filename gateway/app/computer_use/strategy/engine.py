"""Intelligent Interaction Strategy Engine (Phase 2.3).

Dynamically selects the most reliable interaction method considering:
- Current application (native Windows app vs browser vs file/document OS workflow)
- Available interaction interfaces (UIA, Browser DOM/CDP, OS/App API, OCR, VLM, Coordinates)
- Target element reliability (e.g. switches from DOM -> Visual Grounding for <canvas>/inaccessible widgets)
- Current screen state (modal dialogs, security challenges, stale reference invalidation)
- Previous failures within the same task (mid-task method switching)
- Action safety classification (4-tier Read/Reversible/Sensitive/Irreversible)

Persists every strategy decision into SQLite `decision_records` for full auditability.
"""

from __future__ import annotations

import uuid
from typing import Any

from app.computer_use.perception.engine import ComputerPerceptionEngine
from app.computer_use.safety.classifier import ActionSafetyClassifier, action_safety_classifier
from app.computer_use.schemas import (
    BoundingBox,
    CaptureFrame,
    GroundingCandidate,
    InteractionDecision,
    InteractionMethod,
    UIStateSnapshot,
)
from app.storage.database import Database, db as default_db

_APP_OS_DIRECT_ACTIONS = frozenset(
    {
        "read_file",
        "write_workspace_file",
        "search_files",
        "create_spreadsheet",
        "create_email_draft",
        "list_processes",
        "system_info",
        "run_powershell",
        "delete_file",
    }
)


class InteractionStrategyEngine:
    """Selects and dynamically switches interaction methods with stale-reference protection and audit logging."""

    def __init__(
        self,
        *,
        perception: ComputerPerceptionEngine | None = None,
        safety: ActionSafetyClassifier | None = None,
        database: Database | None = None,
    ) -> None:
        self._perception = perception
        self._safety = safety or action_safety_classifier
        self._db = database or default_db

    @staticmethod
    def is_reference_stale(
        *,
        captured_snapshot: UIStateSnapshot,
        current_window_id: str | None,
        current_frame_sha256: str | None = None,
        max_age_seconds: float = 10.0,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Never blindly trust stale coordinates or outdated element references."""
        import time

        ts = now if now is not None else time.time()
        if current_window_id and captured_snapshot.window_id and captured_snapshot.window_id != current_window_id:
            return True, f"Active window changed from '{captured_snapshot.window_id}' to '{current_window_id}'."
        if current_frame_sha256 and captured_snapshot.frame_sha256 != current_frame_sha256:
            return True, "Screen frame hash changed since element was grounded; re-grounding required."
        if (ts - captured_snapshot.captured_at) > max_age_seconds:
            return True, f"Snapshot is older than {max_age_seconds:.1f}s; re-grounding required."
        return False, "fresh"

    def build_preference_chain(
        self,
        *,
        action: str,
        snapshot: UIStateSnapshot,
        target_query: str = "",
        target_is_canvas_or_opaque: bool = False,
        failed_methods: set[InteractionMethod] | None = None,
        vlm_available: bool = False,
    ) -> list[InteractionMethod]:
        """Compute context-aware method priority order for this specific step."""
        failed = set(failed_methods or ())
        act = (action or "").strip().lower()

        if act in _APP_OS_DIRECT_ACTIONS:
            ordered = [InteractionMethod.APP_OS_API]
        elif snapshot.is_browser:
            if target_is_canvas_or_opaque:
                # Element inside <canvas>/WebGL/inaccessible widget -> switch immediately to visual grounding!
                ordered = [
                    InteractionMethod.VISUAL_OCR,
                    InteractionMethod.VISUAL_VLM,
                    InteractionMethod.BROWSER_CDP,
                    InteractionMethod.COORDINATE_FALLBACK,
                ]
            else:
                ordered = [
                    InteractionMethod.BROWSER_DOM,
                    InteractionMethod.BROWSER_CDP,
                    InteractionMethod.VISUAL_OCR,
                    InteractionMethod.VISUAL_VLM,
                    InteractionMethod.COORDINATE_FALLBACK,
                ]
        else:
            # Native Windows desktop application: UIA first -> App/OS API -> OCR -> VLM -> Coords
            ordered = [
                InteractionMethod.UIA_ACCESSIBILITY,
                InteractionMethod.APP_OS_API,
                InteractionMethod.VISUAL_OCR,
                InteractionMethod.VISUAL_VLM,
                InteractionMethod.COORDINATE_FALLBACK,
            ]

        if not vlm_available:
            ordered = [m for m in ordered if m != InteractionMethod.VISUAL_VLM]
        return [m for m in ordered if m not in failed]

    def select_strategy(
        self,
        *,
        owner_id: str,
        action: str,
        target_query: str,
        snapshot: UIStateSnapshot,
        frame: CaptureFrame | None = None,
        failed_methods: set[InteractionMethod] | None = None,
        explicit_coords: tuple[int, int] | None = None,
        vlm_available: bool = False,
        has_explicit_confirmation: bool = False,
        run_id: str | None = None,
        step_id: str | None = None,
    ) -> InteractionDecision:
        """Choose the highest-reliability interaction method & grounded target, recording an auditable decision."""
        decision_id = f"dec_{uuid.uuid4().hex[:14]}"
        failed = set(failed_methods or ())

        # 1. Action safety & challenge classification
        safety = self._safety.classify(
            action,
            target_label=target_query,
            challenge_active=snapshot.challenge_detected,
            has_explicit_confirmation=has_explicit_confirmation,
        )

        # 2. Direct OS/Document API shortcut (never wastes GUI clicks when a reliable OS/doc API exists)
        if action.strip().lower() in _APP_OS_DIRECT_ACTIONS:
            decision = InteractionDecision(
                decision_id=decision_id,
                selected_method=InteractionMethod.APP_OS_API,
                fallback_chain=(),
                confidence=0.98,
                reason=f"Direct OS/application API selected for '{action}' (higher reliability than GUI automation).",
                target_query=target_query,
                candidate=None,
                action_category=safety.category,
                requires_confirmation=safety.requires_confirmation,
            )
            self._persist_decision(owner_id, decision, snapshot, run_id=run_id, step_id=step_id)
            return decision

        # 3. Inspect whether DOM target is an opaque canvas or inaccessible element
        dom_canvas_hit = any(
            e.source == "dom"
            and (e.role == "canvas" or e.attributes.get("tag") == "canvas")
            and (target_query.lower() in e.label.lower() or "canvas" in target_query.lower())
            for e in snapshot.elements
        )

        chain = self.build_preference_chain(
            action=action,
            snapshot=snapshot,
            target_query=target_query,
            target_is_canvas_or_opaque=dom_canvas_hit,
            failed_methods=failed,
            vlm_available=vlm_available,
        )

        # 4. Ground target across available semantic + visual sources
        candidates: list[GroundingCandidate] = []
        if self._perception is not None and target_query.strip():
            candidates = self._perception.ground(
                target_query,
                snapshot=snapshot,
                frame=frame,
                allow_vlm=(vlm_available and InteractionMethod.VISUAL_VLM in chain),
            )
        else:
            # Lightweight semantic-only grounding when perception engine wasn't injected
            from app.computer_use.perception.grounding import VisualGrounder

            candidates = VisualGrounder().ground_target(
                target_query,
                semantic_elements=[e for e in snapshot.elements if e.source in {"uia", "dom"}],
                frame=frame,
                ocr_boxes=snapshot.ocr_boxes,
                contours=[e for e in snapshot.elements if e.source == "cv_contour"],
                allow_vlm=False,
            )

        # Filter out failed methods and pick best candidate aligned with preference chain
        eligible = [c for c in candidates if c.method not in failed]
        chosen_candidate: GroundingCandidate | None = None
        selected_method: InteractionMethod = chain[0] if chain else InteractionMethod.COORDINATE_FALLBACK

        for preferred in chain:
            matched = [c for c in eligible if c.method == preferred]
            if matched:
                chosen_candidate = matched[0]
                selected_method = preferred
                break

        if chosen_candidate is None and eligible:
            chosen_candidate = eligible[0]
            selected_method = chosen_candidate.method

        if chosen_candidate is None and explicit_coords is not None and InteractionMethod.COORDINATE_FALLBACK not in failed:
            cx, cy = int(explicit_coords[0]), int(explicit_coords[1])
            chosen_candidate = GroundingCandidate(
                target_query=target_query,
                method=InteractionMethod.COORDINATE_FALLBACK,
                confidence=0.55,
                coords=(cx, cy),
                bounds=BoundingBox(max(0, cx - 10), max(0, cy - 10), 20, 20),
                reason="Fallback to explicit coordinates because semantic and visual grounding found no match.",
            )
            selected_method = InteractionMethod.COORDINATE_FALLBACK

        remaining_chain = tuple(m for m in chain if m != selected_method)
        if chosen_candidate is not None:
            conf = chosen_candidate.confidence
            reason = (
                f"Selected {selected_method.value} (conf={conf:.2f}) for '{target_query[:60]}' "
                f"in app='{snapshot.active_app}': {chosen_candidate.reason}"
            )
        else:
            conf = 0.0
            reason = (
                f"No grounded candidate found for '{target_query[:60]}' in app='{snapshot.active_app}' "
                f"(tried chain={[m.value for m in chain]}, failed={[m.value for m in failed]})."
            )

        decision = InteractionDecision(
            decision_id=decision_id,
            selected_method=selected_method,
            fallback_chain=remaining_chain,
            confidence=conf,
            reason=reason,
            target_query=target_query,
            candidate=chosen_candidate,
            action_category=safety.category,
            requires_confirmation=safety.requires_confirmation,
        )
        self._persist_decision(owner_id, decision, snapshot, run_id=run_id, step_id=step_id)
        return decision

    def _persist_decision(
        self,
        owner_id: str,
        decision: InteractionDecision,
        snapshot: UIStateSnapshot,
        *,
        run_id: str | None = None,
        step_id: str | None = None,
    ) -> None:
        try:
            self._db.record_decision(
                decision_id=decision.decision_id,
                owner_id=owner_id,
                run_id=run_id,
                step_id=step_id,
                decision_type="computer_use_interaction_strategy",
                decision_mode="dynamic_priority_grounding",
                inputs={
                    "active_app": snapshot.active_app,
                    "is_browser": snapshot.is_browser,
                    "target_query": decision.target_query[:120],
                    "action_category": decision.action_category.value,
                },
                candidates=[decision.candidate.to_dict()] if decision.candidate else [],
                selected_option=decision.selected_method.value,
                confidence=decision.confidence,
                constraints=[f"fallback_chain={[m.value for m in decision.fallback_chain]}"],
                explanation=decision.reason[:400],
                outcome="pending" if decision.candidate or decision.selected_method == InteractionMethod.APP_OS_API else "failed",
            )
        except Exception:
            pass
