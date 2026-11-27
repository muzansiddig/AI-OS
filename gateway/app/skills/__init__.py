"""Permission-separated Skills Architecture for AI-OS (Workstream F)."""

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
    "SkillMetadataSchema",
    "SkillRegistry",
    "SkillValidationError",
    "SkillValidationReport",
    "skill_registry",
]
