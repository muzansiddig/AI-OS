"""Closed-Loop Perception -> Strategy -> Action -> Verification -> Recovery Runner (Phases 3.1 & 5)."""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from app.computer_use.adapters.browser_playwright import PlaywrightBrowserAdapter
from app.computer_use.adapters.os_windows import WindowsOSAdapter
from app.computer_use.documents.email_draft import LocalEmailDraftBuilder
from app.computer_use.documents.spreadsheet import SpreadsheetBuilder
from app.computer_use.loop.checkpoints import CheckpointStore
from app.computer_use.loop.recovery import RecoveryAgent
from app.computer_use.models.resource_manager import ResourceManager, resource_manager
from app.computer_use.perception.engine import ComputerPerceptionEngine
from app.computer_use.safety.classifier import ActionSafetyClassifier, action_safety_classifier
from app.computer_use.schemas import (
    ActionOutcome,
    CaptureFrame,
    DetectedElement,
    InteractionMethod,
    LoopCheckpoint,
    OperatingMode,
    UIStateSnapshot,
)
from app.computer_use.strategy.engine import InteractionStrategyEngine
from app.desktop.backend import DesktopBackend, DesktopInputCancelledError


@dataclass
class ComputerUseStep:
    """Single declarative goal step executed through the closed perception-action-verification loop."""

    step_id: str
    action: str  # "click" | "type_text" | "press_key" | "scroll" | "browser_navigate" | "open_app" | "create_spreadsheet" | "create_email_draft" | "read_file" | "write_workspace_file" | "extract_page"
    target: str = ""
    text: str = ""
    keys: list[str] = field(default_factory=list)
    url: str = ""
    app_name: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    expect_visual_change: bool = True
    max_retries: int = 1  # Default: 2 total attempts per step (initial + 1 retry)
    timeout_seconds: float = 45.0
    cost_units: float = 1.0
    explicit_confirmation: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action": self.action,
            "target": self.target,
            "text": self.text,
            "keys": list(self.keys),
            "url": self.url,
            "app_name": self.app_name,
            "params": dict(self.params),
            "expect_visual_change": self.expect_visual_change,
            "max_retries": self.max_retries,
            "timeout_seconds": self.timeout_seconds,
            "cost_units": self.cost_units,
            "explicit_confirmation": self.explicit_confirmation,
        }


class ClosedLoopComputerUseRunner:
    """Executes multi-step computer-use objectives with perception, dynamic strategy switching, verification, recovery, and checkpoints."""

    def __init__(
        self,
        *,
        perception: ComputerPerceptionEngine,
        strategy: InteractionStrategyEngine | None = None,
        recovery: RecoveryAgent | None = None,
        safety: ActionSafetyClassifier | None = None,
        checkpoints: CheckpointStore | None = None,
        res_manager: ResourceManager | None = None,
        desktop_backend: DesktopBackend | None = None,
        browser_adapter: PlaywrightBrowserAdapter | None = None,
        os_adapter: WindowsOSAdapter | None = None,
        spreadsheet_builder: SpreadsheetBuilder | None = None,
        email_draft_builder: LocalEmailDraftBuilder | None = None,
    ) -> None:
        self.perception = perception
        self.strategy = strategy or InteractionStrategyEngine(perception=perception)
        self.recovery = recovery or RecoveryAgent()
        self.safety = safety or action_safety_classifier
        self.checkpoints = checkpoints or CheckpointStore()
        self.res_manager = res_manager or resource_manager
        self.desktop = desktop_backend
        self.browser = browser_adapter
        self.os_adapter = os_adapter or WindowsOSAdapter()
        self.spreadsheets = spreadsheet_builder or SpreadsheetBuilder()
        self.email_drafts = email_draft_builder or LocalEmailDraftBuilder()

    def _perceive_current_state(self, *, use_browser: bool) -> tuple[UIStateSnapshot, CaptureFrame]:
        if use_browser and self.browser is not None and self.browser.is_started:
            tabs = self.browser.list_tabs()
            active_tab = next((t for t in tabs if t.get("active")), tabs[0] if tabs else {})
            dom_elems = self.browser.read_dom_elements()
            frame = self.browser.capture_viewport()
            ocr_boxes = self.perception.ocr.extract_text_boxes(frame)
            modal_detected, _cues = self.perception.vision.detect_modal_dialog(frame, ocr_boxes)
            challenge = self.perception.vision.detect_security_challenge(
                ocr_boxes,
                window_title=str(active_tab.get("title") or ""),
                url=str(active_tab.get("url") or ""),
            )
            snap = UIStateSnapshot(
                snapshot_id=f"snap_{uuid.uuid4().hex[:10]}",
                captured_at=frame.captured_at,
                active_app="browser",
                window_id=str(active_tab.get("tab_id") or "tab_1"),
                window_title=str(active_tab.get("title") or ""),
                is_browser=True,
                url=str(active_tab.get("url") or ""),
                frame_sha256=frame.sha256,
                width=frame.width,
                height=frame.height,
                dpi_scale=1.0,
                elements=dom_elems,
                ocr_boxes=ocr_boxes,
                modal_detected=modal_detected,
                loading_detected=False,
                challenge_detected=challenge,
                trusted=False,
            )
            return snap, frame

        # Desktop perception path
        active_app = "desktop"
        win_id: str | None = None
        win_title = ""
        is_browser = False
        url: str | None = None
        semantic: list[DetectedElement] = []
        if self.desktop is not None:
            try:
                w = self.desktop.get_active_window()
                if w is not None:
                    active_app = w.app_name
                    win_id = w.window_id
                    win_title = w.title
                    is_browser = w.is_browser
                    url = w.url
                    for ui in self.desktop.read_ui_elements(w.window_id):
                        b = ui.bounds
                        from app.computer_use.schemas import BoundingBox

                        semantic.append(
                            DetectedElement(
                                element_id=ui.element_id,
                                source="uia",
                                role=ui.role,
                                label=ui.label,
                                bounds=BoundingBox(int(b["x"]), int(b["y"]), int(b["width"]), int(b["height"])),
                                enabled=ui.enabled,
                                is_sensitive=ui.is_sensitive or ui.is_password,
                            )
                        )
            except Exception:
                pass

        return self.perception.perceive(
            active_app=active_app,
            window_id=win_id,
            window_title=win_title,
            is_browser=is_browser,
            url=url,
            semantic_elements=semantic,
            run_ocr=True,
            run_contours=True,
        )

    def run_plan(
        self,
        *,
        owner_id: str,
        objective: str,
        steps: list[ComputerUseStep],
        task_id: str | None = None,
        use_browser: bool = False,
        cancel_event: threading.Event | None = None,
        start_from_checkpoint: bool = False,
        total_timeout_seconds: float = 300.0,
        max_steps: int = 25,
        max_cost_units: float = 100.0,
        max_attempts_per_step: int = 2,
    ) -> dict[str, Any]:
        """Execute a sequence of steps through the closed loop with step/time/cost budgets and checkpoint resume."""
        tid = task_id or f"cu_{uuid.uuid4().hex[:12]}"
        eff_max_steps = max(1, int(max_steps))
        eff_max_cost = max(0.5, float(max_cost_units))
        eff_timeout = max(1.0, float(total_timeout_seconds))
        eff_max_attempts = max(1, int(max_attempts_per_step))
        t_run_start = time.perf_counter()

        existing = self.checkpoints.load(owner_id, tid) if start_from_checkpoint else None
        if existing is not None:
            checkpoint = existing
            checkpoint.state = "RUNNING"
            start_idx = checkpoint.current_step_index
        else:
            checkpoint = LoopCheckpoint(
                checkpoint_id=f"chk_{uuid.uuid4().hex[:10]}",
                task_id=tid,
                owner_id=owner_id,
                objective=objective,
                state="RUNNING",
                current_step_index=0,
                completed_steps=[],
                pending_steps=[s.to_dict() for s in steps],
                cost_units_used=0.0,
                max_cost_units=eff_max_cost,
                max_steps=eff_max_steps,
                elapsed_seconds=0.0,
                total_timeout_seconds=eff_timeout,
            )
            start_idx = 0
            self.checkpoints.save(checkpoint)

        prior_elapsed = float(checkpoint.elapsed_seconds)
        outcomes: list[ActionOutcome] = []
        expected_window_id: str | None = None
        mode, _mode_reason = self.res_manager.determine_operating_mode()
        vlm_enabled = mode == OperatingMode.FULL

        for idx in range(start_idx, len(steps)):
            step = steps[idx]
            total_elapsed_now = prior_elapsed + (time.perf_counter() - t_run_start)
            checkpoint.elapsed_seconds = total_elapsed_now

            # Enforce hard bounds on steps, total time, and cost before executing next step
            if cancel_event and cancel_event.is_set():
                checkpoint.state = "CANCELLED"
                checkpoint.current_step_index = idx
                checkpoint.pending_steps = [s.to_dict() for s in steps[idx:]]
                self.checkpoints.save(checkpoint)
                break
            if idx >= eff_max_steps or len(checkpoint.completed_steps) >= eff_max_steps:
                checkpoint.state = "FAILED"
                checkpoint.current_step_index = idx
                checkpoint.pending_steps = [s.to_dict() for s in steps[idx:]]
                checkpoint.error_history.append(f"step_limit_exceeded: max_steps={eff_max_steps}")
                self.checkpoints.save(checkpoint)
                break
            if total_elapsed_now >= eff_timeout:
                checkpoint.state = "FAILED"
                checkpoint.current_step_index = idx
                checkpoint.pending_steps = [s.to_dict() for s in steps[idx:]]
                checkpoint.error_history.append(f"time_budget_exceeded: {total_elapsed_now:.2f}s >= {eff_timeout:.2f}s")
                self.checkpoints.save(checkpoint)
                break
            if checkpoint.cost_units_used + float(step.cost_units) > eff_max_cost:
                checkpoint.state = "FAILED"
                checkpoint.current_step_index = idx
                checkpoint.pending_steps = [s.to_dict() for s in steps[idx:]]
                checkpoint.error_history.append(
                    f"cost_budget_exceeded: used={checkpoint.cost_units_used:.2f} + step={step.cost_units:.2f} > max={eff_max_cost:.2f}"
                )
                self.checkpoints.save(checkpoint)
                break

            outcome, expected_window_id, pause_state = self._execute_single_step(
                owner_id=owner_id,
                task_id=tid,
                step_index=idx,
                step=step,
                use_browser=use_browser,
                expected_window_id=expected_window_id,
                vlm_enabled=vlm_enabled,
                cancel_event=cancel_event,
                checkpoint=checkpoint,
                max_attempts=eff_max_attempts,
            )
            outcomes.append(outcome)
            checkpoint.elapsed_seconds = prior_elapsed + (time.perf_counter() - t_run_start)

            if pause_state in {"WAITING_CONFIRMATION", "WAITING_HUMAN_CHALLENGE", "CANCELLED"}:
                checkpoint.state = pause_state
                checkpoint.current_step_index = idx
                checkpoint.pending_steps = [s.to_dict() for s in steps[idx:]]
                self.checkpoints.save(checkpoint)
                break

            if not outcome.succeeded:
                checkpoint.state = "FAILED"
                checkpoint.current_step_index = idx
                checkpoint.pending_steps = [s.to_dict() for s in steps[idx:]]
                if outcome.error:
                    checkpoint.error_history.append(f"step_{idx}:{outcome.error}")
                self.checkpoints.save(checkpoint)
                break

            checkpoint.completed_steps.append(outcome.to_dict())
            checkpoint.current_step_index = idx + 1
            checkpoint.pending_steps = [s.to_dict() for s in steps[idx + 1 :]]
            self.checkpoints.save(checkpoint)
        else:
            checkpoint.elapsed_seconds = prior_elapsed + (time.perf_counter() - t_run_start)
            checkpoint.state = "COMPLETED"
            checkpoint.pending_steps = []
            self.checkpoints.save(checkpoint)

        return {
            "task_id": tid,
            "checkpoint_id": checkpoint.checkpoint_id,
            "objective": objective,
            "state": checkpoint.state,
            "operating_mode": mode.value,
            "completed_count": len(checkpoint.completed_steps),
            "total_steps": len(steps),
            "cost_units_used": round(checkpoint.cost_units_used, 3),
            "max_cost_units": eff_max_cost,
            "max_steps": eff_max_steps,
            "elapsed_seconds": round(checkpoint.elapsed_seconds, 3),
            "outcomes": [o.to_dict() for o in outcomes],
            "recovery_history": list(checkpoint.recovery_history),
            "error_history": list(checkpoint.error_history),
            "duration_ms": round((time.perf_counter() - t_run_start) * 1000.0, 2),
        }

    def _execute_single_step(
        self,
        *,
        owner_id: str,
        task_id: str,
        step_index: int,
        step: ComputerUseStep,
        use_browser: bool,
        expected_window_id: str | None,
        vlm_enabled: bool,
        cancel_event: threading.Event | None,
        checkpoint: LoopCheckpoint,
        max_attempts: int = 2,
    ) -> tuple[ActionOutcome, str | None, str | None]:
        t0 = time.perf_counter()
        failed_methods: set[InteractionMethod] = set()
        seen_attempts: set[tuple[str, str, str, str]] = set()
        recovery_applied: str | None = None
        scroll_attempts = 0
        last_method = InteractionMethod.APP_OS_API
        allowed_attempts = max(1, min(int(step.max_retries) + 1, int(max_attempts)))

        for attempt in range(allowed_attempts):
            if cancel_event and cancel_event.is_set():
                return (
                    ActionOutcome(step_index, step.action, last_method, False, False, (time.perf_counter() - t0) * 1000.0, error="cancelled"),
                    expected_window_id,
                    "CANCELLED",
                )

            # Direct OS / Document steps follow explicit observe -> decide -> act -> verify cycle
            if step.action in {"create_spreadsheet", "create_email_draft", "read_file", "write_workspace_file", "search_files", "system_info", "list_processes", "run_powershell"}:
                safety = self.safety.classify(step.action, target_label=step.target, has_explicit_confirmation=step.explicit_confirmation)
                if safety.blocked:
                    return (
                        ActionOutcome(step_index, step.action, InteractionMethod.APP_OS_API, False, False, (time.perf_counter() - t0) * 1000.0, error=safety.reason),
                        expected_window_id,
                        "WAITING_CONFIRMATION",
                    )
                try:
                    checkpoint.cost_units_used += float(step.cost_units)
                    details = self._exec_os_or_doc_action(step)
                    details["cycle"] = {
                        "observe": f"workspace_ready:{step.target or step.action}",
                        "decide": "app_os_api",
                        "act": step.action,
                        "verify": bool(details.get("verified", True)),
                        "attempts": attempt + 1,
                    }
                    return (
                        ActionOutcome(step_index, step.action, InteractionMethod.APP_OS_API, True, True, (time.perf_counter() - t0) * 1000.0, details=details),
                        expected_window_id,
                        None,
                    )
                except Exception as exc:
                    if attempt + 1 < allowed_attempts:
                        continue
                    return (
                        ActionOutcome(step_index, step.action, InteractionMethod.APP_OS_API, False, False, (time.perf_counter() - t0) * 1000.0, error=str(exc)),
                        expected_window_id,
                        None,
                    )

            checkpoint.cost_units_used += float(step.cost_units)

            # 1-3. Perceive current screen & active window
            before_snap, before_frame = self._perceive_current_state(use_browser=use_browser)
            checkpoint.active_app = before_snap.active_app
            checkpoint.browser_url = before_snap.url
            if expected_window_id is None and before_snap.window_id:
                expected_window_id = before_snap.window_id

            # 4. Challenge gate (never bypass CAPTCHA/MFA/paywall)
            if before_snap.challenge_detected:
                return (
                    ActionOutcome(
                        step_index,
                        step.action,
                        InteractionMethod.BROWSER_DOM if use_browser else InteractionMethod.UIA_ACCESSIBILITY,
                        False,
                        False,
                        (time.perf_counter() - t0) * 1000.0,
                        error=f"Human challenge detected: {before_snap.challenge_detected}",
                    ),
                    expected_window_id,
                    "WAITING_HUMAN_CHALLENGE",
                )

            # 4b. Pre-action modal popup recovery!
            if before_snap.modal_detected and step.action not in {"press_key"}:
                rec = self.recovery.diagnose(
                    snapshot=before_snap,
                    expected_window_id=expected_window_id,
                    method_attempted=InteractionMethod.VISUAL_OCR,
                    diff=None,
                    error="unexpected_modal_before_action",
                    attempt=attempt,
                    max_retries=step.max_retries,
                )
                if rec.strategy == "dismiss_modal":
                    recovery_applied = f"dismiss_modal:{rec.dismiss_target or 'Escape'}"
                    checkpoint.recovery_history.append({"step": step_index, **rec.to_dict()})
                    self._apply_modal_dismissal(rec.dismiss_target, before_snap, use_browser=use_browser)
                    continue

            # 5. Strategy Selection & Grounding
            decision = self.strategy.select_strategy(
                owner_id=owner_id,
                action=step.action,
                target_query=step.target or step.app_name or step.url,
                snapshot=before_snap,
                frame=before_frame,
                failed_methods=failed_methods,
                vlm_available=vlm_enabled,
                has_explicit_confirmation=step.explicit_confirmation,
                run_id=task_id,
                step_id=step.step_id,
            )
            last_method = decision.selected_method

            # 6. Action Safety Confirmation Gate
            safety = self.safety.classify(
                step.action,
                target_label=step.target,
                text_payload=step.text,
                source_trusted=True,
                challenge_active=before_snap.challenge_detected,
                has_explicit_confirmation=step.explicit_confirmation,
            )
            if safety.blocked:
                return (
                    ActionOutcome(step_index, step.action, last_method, False, False, (time.perf_counter() - t0) * 1000.0, error=safety.reason),
                    expected_window_id,
                    "WAITING_CONFIRMATION",
                )

            # Prevent repeated unintended identical actions on unchanged screen
            sig = (step.action, step.target, last_method.value, before_frame.sha256)
            if sig in seen_attempts and step.action not in {"scroll", "browser_navigate", "open_app"}:
                return (
                    ActionOutcome(
                        step_index,
                        step.action,
                        last_method,
                        False,
                        False,
                        (time.perf_counter() - t0) * 1000.0,
                        recovery_applied=recovery_applied,
                        error="Prevented repeated identical action on unchanged screen state.",
                    ),
                    expected_window_id,
                    None,
                )
            seen_attempts.add(sig)

            # Check if grounding required a candidate but found none
            needs_target = step.action in {"click", "double_click", "right_click", "type_text"}
            if needs_target and decision.candidate is None:
                rec = self.recovery.diagnose(
                    snapshot=before_snap,
                    expected_window_id=expected_window_id,
                    method_attempted=last_method,
                    diff=None,
                    error=f"target_not_found:{step.target}",
                    attempt=attempt,
                    max_retries=allowed_attempts - 1,
                    target_not_found=True,
                    scroll_attempts=scroll_attempts,
                )
                checkpoint.recovery_history.append({"step": step_index, **rec.to_dict()})
                if rec.strategy == "scroll_search":
                    scroll_attempts += 1
                    recovery_applied = "scroll_search"
                    self._perform_scroll(rec.scroll_direction, use_browser=use_browser)
                    continue
                if rec.strategy == "switch_method" and rec.next_failed_method:
                    failed_methods.add(rec.next_failed_method)
                    recovery_applied = f"switch_from:{rec.next_failed_method.value}"
                    continue
                return (
                    ActionOutcome(step_index, step.action, last_method, False, False, (time.perf_counter() - t0) * 1000.0, recovery_applied=recovery_applied, error=rec.reason),
                    expected_window_id,
                    None,
                )

            # 7. Execute Safe Action
            action_err: str | None = None
            details: dict[str, Any] = {}
            try:
                details = self._dispatch_action(step, decision, use_browser=use_browser)
                if step.action == "open_app" and isinstance(details.get("window"), dict):
                    expected_window_id = details["window"].get("window_id")
            except DesktopInputCancelledError as exc:
                return (
                    ActionOutcome(step_index, step.action, last_method, False, False, (time.perf_counter() - t0) * 1000.0, error=str(exc)),
                    expected_window_id,
                    "CANCELLED",
                )
            except Exception as exc:
                action_err = str(exc)

            # 8-9. Re-capture resulting screen and verify transition
            after_snap, after_frame = self._perceive_current_state(use_browser=use_browser)
            diff = self.perception.verify_transition(
                before_frame,
                after_frame,
                before_snapshot=before_snap,
                after_snapshot=after_snap,
                expect_change=step.expect_visual_change,
            )

            # 10. Confirm success or invoke RecoveryAgent
            if action_err is None and (diff.expected_met or not step.expect_visual_change):
                details["cycle"] = {
                    "observe": before_snap.snapshot_id,
                    "decide": last_method.value,
                    "act": step.action,
                    "verify": diff.summary,
                    "attempts": attempt + 1,
                }
                return (
                    ActionOutcome(
                        step_index=step_index,
                        action=step.action,
                        method_used=last_method,
                        succeeded=True,
                        verified=True,
                        duration_ms=(time.perf_counter() - t0) * 1000.0,
                        diff=diff,
                        recovery_applied=recovery_applied,
                        details=details,
                    ),
                    expected_window_id,
                    None,
                )

            rec = self.recovery.diagnose(
                snapshot=after_snap,
                expected_window_id=expected_window_id,
                method_attempted=last_method,
                diff=diff,
                error=action_err,
                attempt=attempt,
                max_retries=allowed_attempts - 1,
            )
            checkpoint.recovery_history.append({"step": step_index, **rec.to_dict()})
            if rec.strategy == "human_handoff":
                return (
                    ActionOutcome(step_index, step.action, last_method, False, False, (time.perf_counter() - t0) * 1000.0, diff=diff, error=rec.reason),
                    expected_window_id,
                    "WAITING_HUMAN_CHALLENGE",
                )
            if rec.strategy == "dismiss_modal":
                recovery_applied = f"dismiss_modal:{rec.dismiss_target or 'Escape'}"
                self._apply_modal_dismissal(rec.dismiss_target, after_snap, use_browser=use_browser)
                continue
            if rec.strategy == "wait_loading":
                recovery_applied = "wait_loading"
                time.sleep(min(2.0, rec.wait_seconds))
                continue
            if rec.strategy == "restore_focus" and expected_window_id and self.desktop is not None:
                recovery_applied = "restore_focus"
                try:
                    self.desktop.activate_window(expected_window_id)
                except Exception:
                    pass
                continue
            if rec.strategy == "switch_method":
                if rec.next_failed_method is not None:
                    failed_methods.add(rec.next_failed_method)
                recovery_applied = f"switch_from:{last_method.value}"
                continue

            return (
                ActionOutcome(
                    step_index=step_index,
                    action=step.action,
                    method_used=last_method,
                    succeeded=False,
                    verified=False,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                    diff=diff,
                    recovery_applied=recovery_applied,
                    error=action_err or rec.reason,
                ),
                expected_window_id,
                None,
            )

        return (
            ActionOutcome(step_index, step.action, last_method, False, False, (time.perf_counter() - t0) * 1000.0, recovery_applied=recovery_applied, error="max_retries_exhausted"),
            expected_window_id,
            None,
        )

    def _exec_os_or_doc_action(self, step: ComputerUseStep) -> dict[str, Any]:
        p = step.params
        if step.action == "create_spreadsheet":
            return self.spreadsheets.create_workbook(
                str(p.get("path") or step.target),
                sheet_name=str(p.get("sheet_name") or "Results"),
                headers=list(p.get("headers") or []),
                rows=list(p.get("rows") or []),
                extra_sheets=p.get("extra_sheets"),
            )
        if step.action == "create_email_draft":
            return self.email_drafts.create_draft(
                rel_path=str(p.get("path") or step.target),
                to_address=str(p.get("to") or ""),
                subject=str(p.get("subject") or ""),
                body=str(p.get("body") or step.text),
                attachments=list(p.get("attachments") or []),
            )
        if step.action == "read_file":
            return {"content": self.os_adapter.read_text_file(str(p.get("path") or step.target))}
        if step.action == "write_workspace_file":
            return self.os_adapter.write_text_file(str(p.get("path") or step.target), str(p.get("content") or step.text))
        if step.action == "search_files":
            return {"matches": self.os_adapter.search_files(str(p.get("pattern") or step.target), root=str(p.get("root") or "."))}
        if step.action == "system_info":
            return self.os_adapter.system_info()
        if step.action == "list_processes":
            return {"processes": self.os_adapter.list_processes(name_filter=p.get("name_filter"))}
        if step.action == "run_powershell":
            return self.os_adapter.run_powershell(str(p.get("command") or step.text), explicit_approval=step.explicit_confirmation)
        raise ValueError(f"Unsupported OS/document action: {step.action}")

    def _dispatch_action(self, step: ComputerUseStep, decision: Any, *, use_browser: bool) -> dict[str, Any]:
        cand = decision.candidate
        method = decision.selected_method

        if use_browser and self.browser is not None:
            if step.action == "browser_navigate":
                return self.browser.navigate(step.url or step.target)
            if step.action == "extract_page":
                return self.browser.extract_page_content()
            if step.action == "scroll":
                return self.browser.scroll(str(step.params.get("direction") or "down"), int(step.params.get("amount") or 500))
            if step.action == "press_key":
                return self.browser.press_key(step.keys[0] if step.keys else "Enter")
            if step.action == "click" and cand is not None:
                if method == InteractionMethod.BROWSER_DOM and cand.element and cand.element.selector:
                    return self.browser.click(selector=cand.element.selector)
                return self.browser.click(coords=cand.coords)
            if step.action == "type_text" and cand is not None:
                if method == InteractionMethod.BROWSER_DOM and cand.element and cand.element.selector:
                    return self.browser.fill(cand.element.selector, step.text)
                self.browser.click(coords=cand.coords)
                return self.browser.press_key(step.text)

        if self.desktop is None:
            raise RuntimeError("No desktop backend configured for desktop action execution.")
        if step.action == "open_app":
            w = self.desktop.open_app({"app_name": step.app_name or step.target, **step.params})
            return {"window": w.to_safe_dict()}
        if step.action == "scroll":
            return self.desktop.scroll(str(step.params.get("direction") or "down"), int(step.params.get("amount") or 3))
        if step.action == "press_key":
            return self.desktop.press_key(step.keys or ["enter"])
        if step.action == "click" and cand is not None:
            if method == InteractionMethod.UIA_ACCESSIBILITY and cand.element is not None:
                return self.desktop.click(element_id=cand.element.element_id)
            return self.desktop.click(coords=cand.coords)
        if step.action == "double_click" and cand is not None:
            return self.desktop.double_click(coords=cand.coords)
        if step.action == "right_click" and cand is not None:
            return self.desktop.right_click(coords=cand.coords)
        if step.action == "type_text" and cand is not None:
            if method == InteractionMethod.UIA_ACCESSIBILITY and cand.element is not None:
                return self.desktop.type_text(cand.element.element_id, step.text)
            self.desktop.click(coords=cand.coords)
            return self.desktop.type_text(cand.element.element_id if cand.element else "focused", step.text)
        raise ValueError(f"Cannot dispatch action '{step.action}' with method '{method.value}'.")

    def _apply_modal_dismissal(self, dismiss_label: str | None, snap: UIStateSnapshot, *, use_browser: bool) -> None:
        if dismiss_label:
            cands = self.perception.ground(dismiss_label, snapshot=snap, allow_vlm=False)
            if cands:
                top = cands[0]
                if use_browser and self.browser is not None:
                    if top.element and top.element.selector:
                        self.browser.click(selector=top.element.selector)
                    else:
                        self.browser.click(coords=top.coords)
                    return
                if self.desktop is not None:
                    self.desktop.click(coords=top.coords)
                    return
        # Fallback: press Escape to dismiss dialog
        if use_browser and self.browser is not None:
            self.browser.press_key("Escape")
        elif self.desktop is not None:
            self.desktop.press_key(["escape"])

    def _perform_scroll(self, direction: str, *, use_browser: bool) -> None:
        if use_browser and self.browser is not None:
            self.browser.scroll(direction, 500)
        elif self.desktop is not None:
            self.desktop.scroll(direction, 4)
