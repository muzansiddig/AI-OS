"""Unified machine-readable Capability Registry across Specialists, Local Tools, and Domain Adapters."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from typing import Any

from app.agency.specialists import SPECIALIST_PROFILES
from app.observability.circuit_breaker import circuit_breakers
from app.orchestration.tool_executor import TOOL_SCHEMAS
from app.services.registry import service_registry
from app.skills.registry import skill_registry


@dataclass(frozen=True)
class CapabilityDescriptor:
    entity_id: str
    entity_type: str  # "specialist" | "local_tool" | "service_adapter"
    name: str
    description: str
    capabilities: tuple[str, ...]
    risk_level: str
    required_permissions: tuple[str, ...]
    timeout_seconds: float
    health_status: str = "available"
    version: str = "2.1.0"
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "entity_type": self.entity_type,
            "name": self.name,
            "description": self.description,
            "capabilities": list(self.capabilities),
            "risk_level": self.risk_level,
            "required_permissions": list(self.required_permissions),
            "timeout_seconds": self.timeout_seconds,
            "health_status": self.health_status,
            "version": self.version,
            "metadata": dict(self.metadata),
        }


class CapabilityRegistry:
    """Single source of truth unifying Specialists (14), Local Tools (15), and Domain Services (5)."""

    def list_all(self) -> list[dict[str, Any]]:
        items: list[CapabilityDescriptor] = []

        for sp in SPECIALIST_PROFILES.values():
            items.append(
                CapabilityDescriptor(
                    entity_id=sp.agent_id,
                    entity_type="specialist",
                    name=sp.role,
                    description=sp.instructions,
                    capabilities=sp.capabilities,
                    risk_level="medium" if "workspace_write_file" in sp.allowed_tools else "low",
                    required_permissions=("chat",),
                    timeout_seconds=sp.timeout_seconds,
                    health_status="available",
                    metadata={
                        "allowed_tools": sorted(sp.allowed_tools),
                        "max_iterations": sp.max_iterations,
                        "token_budget": sp.token_budget,
                    },
                )
            )

        node_installed = shutil.which("node") is not None
        for tool_name, (schema_cls, risk, desc) in TOOL_SCHEMAS.items():
            req_perms = ("memory",) if tool_name.startswith("memory_") else ("chat",)
            tool_health = "unavailable" if (tool_name == "js_syntax_validate" and not node_installed) else "available"
            items.append(
                CapabilityDescriptor(
                    entity_id=tool_name,
                    entity_type="local_tool",
                    name=tool_name,
                    description=desc,
                    capabilities=(tool_name,),
                    risk_level=risk.value,
                    required_permissions=req_perms,
                    timeout_seconds=60.0,
                    health_status=tool_health,
                    metadata={"input_schema": schema_cls.model_json_schema()},
                )
            )

        for svc in service_registry.services.values():
            cb_state = circuit_breakers.state(svc.name).value
            if not svc.enabled:
                svc_health = "disabled"
            elif cb_state == "OPEN":
                svc_health = "degraded"
            elif svc.status == "healthy":
                svc_health = "available"
            else:
                # Never fabricate 'available' for unprobed/offline services
                svc_health = "unknown"
            items.append(
                CapabilityDescriptor(
                    entity_id=svc.name,
                    entity_type="service_adapter",
                    name=svc.name,
                    description=svc.description,
                    capabilities=tuple(svc.capabilities),
                    risk_level=svc.risk_level,
                    required_permissions=("chat",),
                    timeout_seconds=120.0,
                    health_status=svc_health,
                    metadata={"port": svc.port, "circuit_state": cb_state, "supports_cancellation": svc.supports_cancellation},
                )
            )

        for sk in skill_registry.list_skills(active_only=True):
            items.append(
                CapabilityDescriptor(
                    entity_id=f"skill:{sk['name']}",
                    entity_type="skill",
                    name=sk["name"],
                    description=sk["description"],
                    capabilities=tuple(sk["capabilities"]),
                    risk_level=sk["risk_level"],
                    required_permissions=tuple(sk["required_permissions"]),
                    timeout_seconds=120.0,
                    health_status="available",
                    version=sk["version"],
                    metadata={"origin": sk["origin"], "verified": sk["verified"]},
                )
            )

        return [item.to_dict() for item in items]

    def find_by_capability(
        self,
        capability: str,
        *,
        entity_type: str | None = None,
        max_risk: str = "high",
    ) -> list[dict[str, Any]]:
        risk_rank = {"low": 0, "medium": 1, "high": 2, "critical": 3}
        cap_low = capability.strip().lower()
        max_rank = risk_rank.get(max_risk.lower(), 2)
        matches = []
        for item in self.list_all():
            if entity_type and item["entity_type"] != entity_type:
                continue
            if item["health_status"] in {"disabled", "degraded"}:
                continue
            if risk_rank.get(item["risk_level"], 2) > max_rank:
                continue
            caps = [c.lower() for c in item["capabilities"]]
            if cap_low in caps or any(cap_low in c for c in caps):
                matches.append(item)
        return matches


capability_registry = CapabilityRegistry()
