"""Dynamic, schema-validated, capability-annotated Service Registry for AI-OS V2.

Supports:
- Single source of truth: optional validated JSON/YAML file (`AI_OS_SERVICES_CONFIG`) or built-in defaults
- Atomic validate-before-swap configuration reload (bad config never leaves partial state)
- Secret-free config enforcement (rejects embedded tokens/API keys/passwords in config files)
- Thread-safe enable/disable controls and live health status updates
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.config import settings
from app.memory.sanitizer import sanitize_memory_text
from app.workspace import DOWNLOADS, PROJECTS, TEMP

_FORBIDDEN_CONFIG_KEYS = frozenset(
    {"api_key", "apikey", "token", "secret", "password", "passwd", "authorization", "private_key"}
)


class ServiceDefinitionSchema(BaseModel):
    name: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9_-]+$")
    port: int = Field(..., ge=1, le=65535)
    host: str = Field(default="127.0.0.1", min_length=1, max_length=128)
    endpoint_url: str | None = Field(default=None, max_length=256)
    binding_env: str | None = Field(default=None, max_length=64)
    workspace: str = Field(..., min_length=1, max_length=512)
    capabilities: list[str] = Field(default_factory=list)
    description: str = Field(default="", max_length=500)
    risk_level: Literal["low", "medium", "high", "critical"] = "medium"
    requires_approval_for_write: bool = False
    supports_cancellation: bool = True
    enabled: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlparse(value.strip())
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError(f"Invalid endpoint_url '{value}': must use http:// or https:// with host.")
        return value.strip().rstrip("/")


class ServiceRegistryConfigSchema(BaseModel):
    version: str = Field(default="2.0", min_length=1, max_length=32)
    services: list[ServiceDefinitionSchema] = Field(..., min_length=1)


def _assert_no_secrets_in_config(obj: Any, path: str = "root") -> None:
    """Reject configuration files that contain secret keys or raw credential values."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            kl = str(k).strip().lower()
            if kl in _FORBIDDEN_CONFIG_KEYS or any(bad in kl for bad in ("secret", "password", "api_key", "token")):
                raise ValueError(f"Forbidden secret key '{k}' found in service registry config at '{path}'.")
            _assert_no_secrets_in_config(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_secrets_in_config(item, f"{path}[{idx}]")
    elif isinstance(obj, str):
        _, redacted = sanitize_memory_text(obj)
        if redacted:
            raise ValueError(f"Potential secret ({redacted}) detected in service registry config at '{path}'.")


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
    host: str = "127.0.0.1"
    endpoint_url: str | None = None
    binding_env: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def url(self) -> str:
        """Resolve service URL dynamically at runtime (Vercel service binding -> explicit endpoint -> local host:port)."""
        if self.binding_env:
            bound = os.getenv(self.binding_env, "").strip()
            if bound:
                return bound.rstrip("/")
        if self.endpoint_url:
            return self.endpoint_url.rstrip("/")
        return f"http://{self.host}:{self.port}"


class ServiceRegistry:
    """Central thread-safe registry with optional JSON/YAML single-source config, atomic reload, and live health."""

    def __init__(self, config_path: Path | str | None = None) -> None:
        self._lock = threading.RLock()
        self.config_version: str = "2.0-builtin"
        self.config_source: str = "builtin"
        self.services: dict[str, ServiceConfig] = {}

        env_cfg = os.getenv("AI_OS_SERVICES_CONFIG", "").strip()
        target_cfg = config_path or (Path(env_cfg) if env_cfg else None)
        if target_cfg is not None:
            self.reload_from_file(target_cfg)
        else:
            self.services = self._build_default_services()

    @staticmethod
    def _build_default_services() -> dict[str, ServiceConfig]:
        return {
            "open_interpreter": ServiceConfig(
                name="open_interpreter",
                port=settings.openinterpreter_port,
                workspace=str(TEMP),
                capabilities=["workspace_files", "data_analysis", "sandboxed_python"],
                description=(
                    "Isolated Workspace Execution & Data Analysis Engine "
                    "(unrestricted host shell disabled by default; workspace-jailed subprocesses)"
                ),
                risk_level="high",
                requires_approval_for_write=True,
                supports_cancellation=True,
                enabled=True,
                binding_env="OPEN_INTERPRETER_URL",
            ),
            "browser_use": ServiceConfig(
                name="browser_use",
                port=settings.browser_use_port,
                workspace=str(DOWNLOADS),
                capabilities=["web_search", "safe_web_reading", "web_browsing", "url_extraction"],
                description=(
                    "SSRF-Hardened Safe Web Research & Browser Engine "
                    "(read-only bounded search/fetch, robots.txt & rate-limit aware, blocks localhost/private IPs/metadata, "
                    "no CAPTCHA/paywall bypass, strict untrusted-content isolation)"
                ),
                risk_level="medium",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
                binding_env="BROWSER_USE_URL",
            ),
            "openhands": ServiceConfig(
                name="openhands",
                port=settings.openhands_port,
                workspace=str(PROJECTS),
                capabilities=["code_editing", "software_engineering", "refactoring"],
                description=(
                    "Workspace-Jailed Software Engineering Agent "
                    "(FileEditorTool scoped to workspace; TerminalTool gated behind sandbox approval)"
                ),
                risk_level="medium",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
                binding_env="OPENHANDS_URL",
            ),
            "crewai": ServiceConfig(
                name="crewai",
                port=settings.crewai_port,
                workspace=str(PROJECTS),
                capabilities=["multi_agent_collaboration", "structured_review", "research_synthesis"],
                description=(
                    "Multi-Role Collaborative Pipeline "
                    "(Researcher -> Analyst/Planner -> Independent Reviewer exchanging structured artifacts)"
                ),
                risk_level="low",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
                binding_env="CREWAI_URL",
            ),
            "autogpt": ServiceConfig(
                name="autogpt",
                port=settings.autogpt_port,
                workspace=str(PROJECTS),
                capabilities=["research", "bounded_goal_execution", "planning"],
                description=(
                    "Bounded Goal-Execution & Research Loop (AutoGPT-compatible endpoint; "
                    "structured plan -> bounded steps -> verification -> stop condition)"
                ),
                risk_level="low",
                requires_approval_for_write=False,
                supports_cancellation=True,
                enabled=True,
                binding_env="AUTOGPT_URL",
            ),
        }

    @staticmethod
    def _parse_config_file(path: Path) -> dict[str, Any]:
        if not path.is_file():
            raise ValueError(f"Service registry config file not found: '{path}'.")
        raw_text = path.read_text(encoding="utf-8")
        suffix = path.suffix.lower()
        if suffix in {".yaml", ".yml"}:
            try:
                import yaml  # type: ignore[import-untyped]
            except ImportError as exc:
                raise ValueError(
                    "YAML service config requires PyYAML ('pip install pyyaml') or use JSON format."
                ) from exc
            data = yaml.safe_load(raw_text)
        else:
            try:
                data = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON in service registry config: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("Service registry configuration root must be a mapping/object.")
        return data

    def reload_from_dict(self, data: dict[str, Any], *, source_label: str = "dict") -> dict[str, Any]:
        """Validate configuration completely before atomically swapping registry state."""
        _assert_no_secrets_in_config(data)
        try:
            parsed = ServiceRegistryConfigSchema.model_validate(data)
        except ValidationError as exc:
            raise ValueError(f"Invalid service registry schema: {exc.error_count()} validation error(s).") from exc

        new_services: dict[str, ServiceConfig] = {}
        seen_names: set[str] = set()
        for item in parsed.services:
            if item.name in seen_names:
                raise ValueError(f"Duplicate service name in configuration: '{item.name}'.")
            seen_names.add(item.name)
            new_services[item.name] = ServiceConfig(
                name=item.name,
                port=item.port,
                host=item.host,
                endpoint_url=item.endpoint_url,
                binding_env=item.binding_env,
                workspace=item.workspace,
                capabilities=list(item.capabilities),
                description=item.description,
                risk_level=item.risk_level,
                requires_approval_for_write=item.requires_approval_for_write,
                supports_cancellation=item.supports_cancellation,
                enabled=item.enabled,
                metadata=dict(item.metadata),
            )

        with self._lock:
            # Preserve recent health status for services whose endpoint did not change
            for name, cfg in new_services.items():
                prev = self.services.get(name)
                if prev is not None and prev.url == cfg.url:
                    cfg.status = prev.status
                    cfg.last_check = prev.last_check
            self.services = new_services
            self.config_version = parsed.version
            self.config_source = source_label
        return {
            "version": parsed.version,
            "source": source_label,
            "service_count": len(new_services),
            "enabled_services": [n for n, s in new_services.items() if s.enabled],
        }

    def reload_from_file(self, config_path: Path | str) -> dict[str, Any]:
        path = Path(config_path).resolve()
        data = self._parse_config_file(path)
        return self.reload_from_dict(data, source_label=str(path))

    def set_enabled(self, name: str, enabled: bool) -> ServiceConfig:
        with self._lock:
            svc = self.services.get(name)
            if svc is None:
                raise KeyError(f"Service '{name}' is not registered.")
            svc.enabled = bool(enabled)
            return svc

    def update_health(
        self,
        name: str,
        *,
        healthy: bool,
        latency_ms: float | None = None,
        error: str | None = None,
        now: float | None = None,
    ) -> None:
        with self._lock:
            svc = self.services.get(name)
            if svc is None:
                return
            svc.status = "healthy" if healthy else "unhealthy"
            svc.last_check = now if now is not None else time.time()
            if latency_ms is not None:
                svc.metadata["last_latency_ms"] = round(float(latency_ms), 2)
            if error:
                svc.metadata["last_error"] = str(error)[:200]
            elif healthy:
                svc.metadata.pop("last_error", None)

    def get_service(self, name: str) -> Optional[ServiceConfig]:
        with self._lock:
            service = self.services.get(name)
            if service and service.enabled:
                return service
            return None

    def has_service(self, name: str) -> bool:
        with self._lock:
            service = self.services.get(name)
            return service is not None and service.enabled

    def list_services(self) -> list[str]:
        with self._lock:
            return [name for name, s in self.services.items() if s.enabled]


service_registry = ServiceRegistry()
