"""Strict Pydantic schemas for causal LLM-driven Manager plans and Specialist decisions."""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic import BaseModel, Field, ValidationError


class ToolSelection(BaseModel):
    tool: str = Field(..., min_length=1, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)


class GeneratedFileSpec(BaseModel):
    """Structured file output produced by an LLM specialist inside its bounded project workspace."""

    path: str = Field(..., min_length=1, max_length=256)
    content: str = Field(..., max_length=60_000)
    media_type: str = Field(default="text/plain", max_length=80)


class ReviewVerdictSchema(BaseModel):
    approved: bool
    defects: list[str] = Field(default_factory=list)
    required_fixes: list[str] = Field(default_factory=list)


class AgentDecisionSchema(BaseModel):
    """Structured decision returned by an LLM specialist that causally drives tools, files & outputs."""

    reasoning: str = Field(default="", max_length=2000)
    decision: str = Field(default="", max_length=500)
    selected_tools: list[ToolSelection] = Field(default_factory=list, max_length=8)
    generated_files: list[GeneratedFileSpec] = Field(default_factory=list, max_length=8)
    architecture_choices: dict[str, Any] = Field(default_factory=dict)
    review_verdict: ReviewVerdictSchema | None = None
    next_recommendations: list[str] = Field(default_factory=list, max_length=8)


class ManagerPlanTaskSchema(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=64)
    objective: str = Field(..., min_length=3, max_length=500)
    agent_id: str = Field(..., min_length=1, max_length=64)
    dependencies: list[str] = Field(default_factory=list)
    review_agent_id: str | None = None
    fallback_agent_id: str | None = None


class ManagerPlanSchema(BaseModel):
    agency_type: str = Field(..., min_length=1, max_length=64)
    rationale: str = Field(default="", max_length=1000)
    tasks: list[ManagerPlanTaskSchema] = Field(..., min_length=1, max_length=15)


_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Safely extract a JSON object from raw LLM output (handles fenced blocks and think tags)."""
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return None
    # Strip Qwen3 <think>...</think> reasoning blocks before JSON parsing
    cleaned = re.sub(r"<think>.*?</think>", "", cleaned, flags=re.DOTALL | re.IGNORECASE).strip()
    match = _JSON_FENCE_RE.search(cleaned)
    candidate = match.group(1) if match else cleaned
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def parse_agent_decision(raw_text: str) -> AgentDecisionSchema | None:
    obj = extract_json_object(raw_text)
    if obj is None:
        return None
    try:
        return AgentDecisionSchema.model_validate(obj)
    except ValidationError:
        return None


def parse_and_validate_manager_plan(
    raw_text: str,
    valid_agent_ids: set[str],
) -> tuple[ManagerPlanSchema | None, list[str]]:
    """Parse an LLM-proposed DAG plan and reject invalid agents, duplicates, or cycles."""
    obj = extract_json_object(raw_text)
    if obj is None:
        return None, ["Model output did not contain a valid JSON plan object."]
    try:
        plan = ManagerPlanSchema.model_validate(obj)
    except ValidationError as exc:
        return None, [f"Plan schema validation failed ({exc.error_count()} errors)."]

    errors: list[str] = []
    seen_ids: set[str] = set()
    for t in plan.tasks:
        if t.task_id in seen_ids:
            errors.append(f"Duplicate task_id '{t.task_id}'.")
        seen_ids.add(t.task_id)
        if t.agent_id not in valid_agent_ids:
            errors.append(f"Unknown agent_id '{t.agent_id}' in task '{t.task_id}'.")
        if t.review_agent_id and t.review_agent_id not in valid_agent_ids:
            errors.append(f"Unknown review_agent_id '{t.review_agent_id}' in task '{t.task_id}'.")
        if t.fallback_agent_id and t.fallback_agent_id not in valid_agent_ids:
            errors.append(f"Unknown fallback_agent_id '{t.fallback_agent_id}' in task '{t.task_id}'.")

    adj = {t.task_id: list(t.dependencies) for t in plan.tasks}
    for tid, deps in adj.items():
        for d in deps:
            if d not in seen_ids:
                errors.append(f"Task '{tid}' depends on nonexistent task '{d}'.")

    if not errors:
        visiting: set[str] = set()
        visited: set[str] = set()

        def dfs(node: str) -> None:
            if node in visiting:
                errors.append(f"Dependency cycle detected involving task '{node}'.")
                return
            if node in visited:
                return
            visiting.add(node)
            for dep in adj.get(node, []):
                dfs(dep)
            visiting.remove(node)
            visited.add(node)

        for tid in seen_ids:
            dfs(tid)

    return (plan if not errors else None), errors
