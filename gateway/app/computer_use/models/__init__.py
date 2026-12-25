"""Local AI model registry and hardware-aware resource management for Computer Use."""

from __future__ import annotations

from app.computer_use.models.registry import ModelCapabilityRegistry, model_capability_registry
from app.computer_use.models.resource_manager import ResourceManager, resource_manager

__all__ = [
    "ModelCapabilityRegistry",
    "ResourceManager",
    "model_capability_registry",
    "resource_manager",
]
