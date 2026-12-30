"""Permission-separated Skills Architecture for AI-OS (Workstream F)."""

from app.skills.evolution import SkillEvolutionEngine, skill_evolution
from app.skills.registry import (
    SkillDescriptor,
    SkillMetadataSchema,
    SkillRegistry,
    SkillValidationError,
    SkillValidationReport,
    skill_registry,
)

__all__ = [
    "SkillDescriptor",
    "SkillEvolutionEngine",
    "SkillMetadataSchema",
    "SkillRegistry",
    "SkillValidationError",
    "SkillValidationReport",
    "skill_evolution",
    "skill_registry",
]
