"""Deterministic Recovery Agent diagnosing computer-use failures and selecting bounded recovery actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.computer_use.schemas import InteractionMethod, UIStateSnapshot, VerificationDiff

_DISMISS_LABELS = ("OK", "Close", "Dismiss", "Cancel", "Continue", "Accept", "Not Now")


@dataclass(frozen=True)
class RecoveryDirective:
    """Actionable recovery decision for the closed-loop runner."""

    strategy: str  # "dismiss_modal" | "restore_focus" | "switch_method" | "scroll_search" | "wait_loading" | "human_handoff" | "abort"
    reason: str
    dismiss_target: str | None = None
    next_failed_method: InteractionMethod | None = None
    wait_seconds: float = 0.0
    scroll_direction: str = "down"

    def to_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "reason": self.reason,
            "dismiss_target": self.dismiss_target,
            "next_failed_method": self.next_failed_method.value if self.next_failed_method else None,
            "wait_seconds": self.wait_seconds,
            "scroll_direction": self.scroll_direction,
        }


class RecoveryAgent:
    """Diagnoses unexpected screen states, failed clicks, popups, focus loss, and repeated action loops."""

    def diagnose(
        self,
        *,
        snapshot: UIStateSnapshot,
        expected_window_id: str | None,
        method_attempted: InteractionMethod,
        diff: VerificationDiff | None,
        error: str | None,
        attempt: int,
        max_retries: int,
        repeated_action_detected: bool = False,
        target_not_found: bool = False,
        scroll_attempts: int = 0,
    ) -> RecoveryDirective:
        # 1. Human verification challenge (CAPTCHA / MFA / UAC / paywall) -> ALWAYS hand off to human
        if snapshot.challenge_detected:
            return RecoveryDirective(
                strategy="human_handoff",
                reason=f"Security/human verification gate detected ({snapshot.challenge_detected}); never bypass.",
            )

        # 2. Prevent infinite repeated unintended actions on unchanged screen
        if repeated_action_detected:
            return RecoveryDirective(
                strategy="abort",
                reason="Prevented repeated identical action on an unchanged screen state.",
            )

        if attempt >= max_retries:
            return RecoveryDirective(
                strategy="abort",
                reason=f"Exhausted bounded recovery retries ({attempt}/{max_retries}): {error or 'verification failed'}.",
            )

        # 3. Unexpected modal popup / dialog blocking interaction -> dismiss it first
        if snapshot.modal_detected or (diff is not None and diff.new_modal_detected):
            dismiss_label = self._pick_dismiss_label(snapshot)
            return RecoveryDirective(
                strategy="dismiss_modal",
                reason=f"Unexpected modal dialog detected; attempting dismissal via '{dismiss_label or 'Escape'}'.",
                dismiss_target=dismiss_label,
            )

        # 4. Loading spinner / transition still in progress -> brief bounded wait
        if snapshot.loading_detected or (diff is not None and diff.loading_active):
            return RecoveryDirective(
                strategy="wait_loading",
                reason="Loading state detected; waiting briefly before re-capturing.",
                wait_seconds=1.2,
            )

        # 5. Focus loss -> re-activate expected window
        if expected_window_id and snapshot.window_id and snapshot.window_id != expected_window_id:
            return RecoveryDirective(
                strategy="restore_focus",
                reason=f"Window focus lost (expected '{expected_window_id}', got '{snapshot.window_id}'); restoring focus.",
            )

        # 6. Target off-screen -> scroll to reveal target before abandoning
        if target_not_found and scroll_attempts < 2:
            return RecoveryDirective(
                strategy="scroll_search",
                reason="Target not visible in current viewport; scrolling down and re-perceiving.",
                scroll_direction="down",
            )

        # 7. Action executed or errored without expected state change -> switch interaction method!
        return RecoveryDirective(
            strategy="switch_method",
            reason=(
                f"Method '{method_attempted.value}' failed or produced no expected state change "
                f"({error or (diff.summary if diff else 'no diff')}); switching interaction strategy."
            ),
            next_failed_method=method_attempted,
        )

    @staticmethod
    def _pick_dismiss_label(snapshot: UIStateSnapshot) -> str | None:
        all_labels = [e.label for e in snapshot.elements] + [b.text for b in snapshot.ocr_boxes]
        low_map = {lbl.strip().lower(): lbl.strip() for lbl in all_labels if lbl and lbl.strip()}
        for candidate in _DISMISS_LABELS:
            if candidate.lower() in low_map:
                return low_map[candidate.lower()]
        return None
