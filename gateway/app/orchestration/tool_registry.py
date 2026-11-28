"""Strict Tool Registry separating tool discovery from tool authorization."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, Type

from pydantic import BaseModel, Field, ValidationError

from app.routing.intent_engine import RiskLevel


class UnknownToolError(KeyError):
    """Raised when a caller or model references an unregistered tool."""


class InvalidToolArgumentsError(ValueError):
    """Raised when tool arguments fail strict Pydantic schema validation."""


# --- Strict per-tool input schemas ---


class DirectChatInput(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=16_000)


class AgentDispatchInput(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=16_000)
    workspace: str | None = Field(default=None, max_length=512)
    session_id: str | None = Field(default=None, max_length=128)


class BrowserToolInput(BaseModel):
    prompt: str = Field(..., min_length=1, max_length=8_000)
    url: str | None = Field(default=None, max_length=2048)
    urls: list[str] | None = Field(default=None, max_length=5)
    workspace: str | None = Field(default=None, max_length=512)
    max_results: int = Field(default=3, ge=1, le=5)
    max_pages: int = Field(default=3, ge=1, le=5)
    max_snippet_chars: int = Field(default=600, ge=100, le=1200)


@dataclass(frozen=True)
class ToolSpec:
    tool_id: str
    description: str
    input_model: Type[BaseModel]
    output_description: str
    required_permissions: tuple[str, ...]
    risk_level: RiskLevel
    timeout_seconds: float
    idempotent: bool
    available: bool = True
    error_behavior: Literal["fail_fast", "retry_if_idempotent", "fallback"] = "fail_fast"
    service_name: str | None = None

    def to_discovery_dict(self) -> dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "description": self.description,
            "input_schema": self.input_model.model_json_schema(),
            "output_description": self.output_description,
            "required_permissions": list(self.required_permissions),
            "risk_level": self.risk_level.value,
            "timeout_seconds": self.timeout_seconds,
            "idempotent": self.idempotent,
            "available": self.available,
            "error_behavior": self.error_behavior,
            "service_name": self.service_name,
        }


class ToolRegistry:
    """Central catalog of validated tools; rejects unknown tools and invalid arguments."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._register_defaults()

    def _register_defaults(self) -> None:
        defaults = [
            ToolSpec(
                tool_id="direct_chat",
                description="Direct conversational response via local Ollama (no system side effects).",
                input_model=DirectChatInput,
                output_description="Plain text conversational response.",
                required_permissions=("chat",),
                risk_level=RiskLevel.LOW,
                timeout_seconds=60.0,
                idempotent=True,
                available=True,
                error_behavior="fallback",
            ),
            ToolSpec(
                tool_id="autogpt",
                description="Bounded multi-step goal-execution and research loop.",
                input_model=AgentDispatchInput,
                output_description="Structured research findings, step traces, and report artifact.",
                required_permissions=("chat",),
                risk_level=RiskLevel.LOW,
                timeout_seconds=120.0,
                idempotent=True,
                available=True,
                error_behavior="retry_if_idempotent",
                service_name="autogpt",
            ),
            ToolSpec(
                tool_id="crewai",
                description="3-role collaborative pipeline (Researcher -> Analyst -> Reviewer).",
                input_model=AgentDispatchInput,
                output_description="Structured role artifacts and reviewed final recommendation.",
                required_permissions=("chat",),
                risk_level=RiskLevel.LOW,
                timeout_seconds=150.0,
                idempotent=True,
                available=True,
                error_behavior="retry_if_idempotent",
                service_name="crewai",
            ),
            ToolSpec(
                tool_id="browser_use",
                description="SSRF-filtered safe web search, bounded page reading, and evidence extraction with source links.",
                input_model=BrowserToolInput,
                output_description="Untrusted web research evidence (title, url, collected_at, bounded snippet, source_tool) and grounded summary.",
                required_permissions=("chat",),
                risk_level=RiskLevel.MEDIUM,
                timeout_seconds=120.0,
                idempotent=True,
                available=True,
                error_behavior="retry_if_idempotent",
                service_name="browser_use",
            ),
            ToolSpec(
                tool_id="openhands",
                description="Workspace-jailed software engineering and file editing agent.",
                input_model=AgentDispatchInput,
                output_description="Workspace code edits and structured execution summary.",
                required_permissions=("chat",),
                risk_level=RiskLevel.MEDIUM,
                timeout_seconds=180.0,
                idempotent=False,
                available=True,
                error_behavior="fail_fast",
                service_name="openhands",
            ),
            ToolSpec(
                tool_id="open_interpreter",
                description="Isolated workspace file inspection and bounded CSV/JSON data analysis.",
                input_model=AgentDispatchInput,
                output_description="Workspace inspection or bounded data analysis summary.",
                required_permissions=("chat",),
                risk_level=RiskLevel.HIGH,
                timeout_seconds=90.0,
                idempotent=False,
                available=True,
                error_behavior="fail_fast",
                service_name="open_interpreter",
            ),
        ]
        for spec in defaults:
            self._tools[spec.tool_id] = spec

    def register(self, spec: ToolSpec) -> None:
        self._tools[spec.tool_id] = spec

    def get(self, tool_id: str) -> ToolSpec:
        spec = self._tools.get(tool_id)
        if spec is None:
            raise UnknownToolError(f"Tool '{tool_id}' is not registered.")
        return spec

    def has_tool(self, tool_id: str) -> bool:
        return tool_id in self._tools

    def list_tools(self) -> list[dict[str, Any]]:
        return [spec.to_discovery_dict() for spec in self._tools.values()]

    def validate_arguments(self, tool_id: str, arguments: dict[str, Any]) -> dict[str, Any]:
        spec = self.get(tool_id)
        if not spec.available:
            raise InvalidToolArgumentsError(f"Tool '{tool_id}' is currently unavailable.")
        try:
            validated = spec.input_model.model_validate(arguments)
        except ValidationError as exc:
            raise InvalidToolArgumentsError(f"Invalid arguments for tool '{tool_id}': {exc.error_count()} validation error(s).") from exc
        return validated.model_dump()


tool_registry = ToolRegistry()
