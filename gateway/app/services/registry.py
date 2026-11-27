"""Honest, capability-annotated Service Registry for AI-OS V2."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from app.config import settings
from app.workspace import DOWNLOADS, PROJECTS, TEMP


@dataclass
class ServiceConfig:
    name: str
    port: int
    workspace: str
    capabilities: list[str]
    description: str
    risk_level: str = "medium"
    requires_approval_for_write: bool = False
    supports_cancellation: bool = True
    enabled: bool = True
    status: str = "unknown"
    last_check: float | None = None
    url: str = field(init=False)

    def __post_init__(self) -> None:
        self.url = f"http://127.0.0.1:{self.port}"


class ServiceRegistry:
    """Central registry describing actual agent services and their security/risk contracts."""

    def __init__(self) -> None:
        self.services: dict[str, ServiceConfig] = {
            "open_interpreter": ServiceConfig(
                name="open_interpreter",
                port=settings.openinterpreter_port,
                workspace=str(TEMP),
                capabilities=[
                    "workspace_files",
                    "data_analysis",
                    "sandboxed_python",
                ],
                description=(
                    "Isolated Workspace Execution & Data Analysis Engine "
                    "(unrestricted host shell disabled by default; workspace-jailed subprocesses)"
                ),
                risk_level="high",
                requires_approval_for_write=True,
                supports_cancellation=True,
                enabled=True,
            ),
            "browser_use": ServiceConfig(
                name="browser_use",
                port=settings.browser_use_port,
                workspace=str(DOWNLOADS),
                capabilities=[
                    "web_browsing",
                    "url_extraction",
                ],
                description=(
                    "SSRF-Hardened Web Browser Automation Engine "
                    "(blocks localhost, private IPs, cloud metadata, and non-HTTP schemes)"
                ),
                risk_level="medium",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
            ),
            "openhands": ServiceConfig(
                name="openhands",
                port=settings.openhands_port,
                workspace=str(PROJECTS),
                capabilities=[
                    "code_editing",
                    "software_engineering",
                    "refactoring",
                ],
                description=(
                    "Workspace-Jailed Software Engineering Agent "
                    "(FileEditorTool scoped to workspace; TerminalTool gated behind sandbox approval)"
                ),
                risk_level="medium",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
            ),
            "crewai": ServiceConfig(
                name="crewai",
                port=settings.crewai_port,
                workspace=str(PROJECTS),
                capabilities=[
                    "multi_agent_collaboration",
                    "structured_review",
                    "research_synthesis",
                ],
                description=(
                    "Multi-Role Collaborative Pipeline "
                    "(Researcher -> Analyst/Planner -> Independent Reviewer exchanging structured artifacts)"
                ),
                risk_level="low",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
            ),
            "autogpt": ServiceConfig(
                name="autogpt",
                port=settings.autogpt_port,
                workspace=str(PROJECTS),
                capabilities=[
                    "research",
                    "bounded_goal_execution",
                    "planning",
                ],
                description=(
                    "Bounded Goal-Execution & Research Loop (AutoGPT-compatible endpoint; "
                    "structured plan -> bounded steps -> verification -> stop condition)"
                ),
                risk_level="low",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
            ),
        }

    def get_service(self, name: str) -> Optional[ServiceConfig]:
        service = self.services.get(name)
        if service and service.enabled:
            return service
        return None

    def has_service(self, name: str) -> bool:
        service = self.services.get(name)
        return service is not None and service.enabled

    def list_services(self) -> list[str]:
        return [name for name, s in self.services.items() if s.enabled]


service_registry = ServiceRegistry()
