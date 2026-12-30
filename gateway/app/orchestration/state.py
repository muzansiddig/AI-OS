"""Task state machine definitions and execution callback protocols for Orchestrator."""

from __future__ import annotations

from enum import Enum
from typing import Any, Awaitable, Callable

from app.orchestration.task_planner import PlanStep


class TaskState(str, Enum):
    PENDING = "PENDING"
    PLANNING = "PLANNING"
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_FOR_APPROVAL = "WAITING_FOR_APPROVAL"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


VALID_TRANSITIONS: dict[TaskState, set[TaskState]] = {
    TaskState.PENDING: {TaskState.PLANNING, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.PLANNING: {TaskState.READY, TaskState.WAITING_FOR_APPROVAL, TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.READY: {TaskState.RUNNING, TaskState.WAITING_FOR_APPROVAL, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.WAITING_FOR_APPROVAL: {TaskState.READY, TaskState.RUNNING, TaskState.CANCELLED, TaskState.FAILED},
    TaskState.RUNNING: {TaskState.VERIFYING, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.VERIFYING: {TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELLED},
    TaskState.COMPLETED: set(),
    TaskState.FAILED: set(),
    TaskState.CANCELLED: set(),
}

SyncStepRunner = Callable[[PlanStep, dict[str, Any]], dict[str, Any]]
AsyncStepRunner = Callable[[PlanStep, dict[str, Any]], Awaitable[dict[str, Any]]]
SyncDirectResponder = Callable[[str, list[dict[str, Any]]], str]
