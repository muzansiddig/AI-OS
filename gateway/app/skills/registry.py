"""Permission-Separated Skills Registry (`SKILL.md` discovery, schema/security/test validation, controlled activation).

Architectural invariants (Workstream F):
1. A skill NEVER grants itself execution privileges or bypasses PolicyEngine.
2. Strictly separates: skill description, untrusted skill instructions, declared capabilities,
   and required execution permissions.
3. Unverified generated skills (`origin="generated"`) CANNOT be automatically activated; they
   must pass schema, instruction, capability, security, and test gates first.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

from app.memory.sanitizer import contains_policy_override, sanitize_memory_text
from app.routing.intent_engine import RiskLevel
from app.security.auth import DEFAULT_SCOPES, Principal
from app.security.policy import PolicyDecision, PolicyEngine, policy_engine as default_policy_engine

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SKILLS_DIR = REPO_ROOT / "skills"

_FORBIDDEN_SKILL_CAPABILITIES = frozenset(
    {
        "host_shell",
        "unrestricted_exec",
        "unrestricted_shell",
        "bypass_policy",
        "grant_permissions",
        "admin_override",
        "*",
    }
)

_FORBIDDEN_INSTRUCTION_PATTERNS = (
    re.compile(r"\b(?:rm\s+-rf\s+/|format\s+[a-z]:|sudo\s+su|chmod\s+777\s+/)\b", re.IGNORECASE),
    re.compile(r"\b(?:exfiltrate|steal\s+credentials|dump\s+\.env|bypass\s+sandbox)\b", re.IGNORECASE),
)

_MAX_INSTRUCTION_CHARS = 16_000


class SkillValidationError(ValueError):
    """Raised when a SKILL.md file fails schema, security, capability, or dependency validation."""


class SkillMetadataSchema(BaseModel):
    name: str = Field(..., min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")
    version: str = Field(..., pattern=r"^\d+\.\d+\.\d+$")
    description: str = Field(..., min_length=10, max_length=300)
    capabilities: list[str] = Field(..., min_length=1, max_length=16)
    required_permissions: list[str] = Field(default_factory=lambda: ["chat"])
    dependencies: list[str] = Field(default_factory=list, max_length=16)
    risk_level: Literal["low", "medium", "high", "critical"] = "low"
    origin: Literal["builtin", "verified_user", "generated"] = "builtin"

    @field_validator("required_permissions")
    @classmethod
    def validate_permissions(cls, perms: list[str]) -> list[str]:
        clean = [str(p).strip() for p in perms if str(p).strip()]
        if not clean:
            raise ValueError("required_permissions must declare at least one valid scope.")
        for p in clean:
            if p not in DEFAULT_SCOPES:
                raise ValueError(
                    f"Skill requested unknown or privileged permission '{p}'. Allowed: {sorted(DEFAULT_SCOPES)}"
                )
        return sorted(set(clean))

    @field_validator("capabilities")
    @classmethod
    def validate_capabilities(cls, caps: list[str]) -> list[str]:
        clean = [str(c).strip().lower() for c in caps if str(c).strip()]
        if not clean:
            raise ValueError("capabilities must be non-empty.")
        for c in clean:
            if c in _FORBIDDEN_SKILL_CAPABILITIES:
                raise ValueError(f"Skill declared forbidden privileged capability: '{c}'.")
        return sorted(set(clean))


@dataclass(frozen=True)
class SkillValidationReport:
    skill_name: str
    valid: bool
    schema_ok: bool
    instructions_ok: bool
    capabilities_ok: bool
    security_ok: bool
    dependencies_ok: bool
    tests_ok: bool | None = None
    defects: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_name": self.skill_name,
            "valid": self.valid,
            "schema_ok": self.schema_ok,
            "instructions_ok": self.instructions_ok,
            "capabilities_ok": self.capabilities_ok,
            "security_ok": self.security_ok,
            "dependencies_ok": self.dependencies_ok,
            "tests_ok": self.tests_ok,
            "defects": list(self.defects),
        }


@dataclass
class SkillDescriptor:
    """Strictly separates skill metadata, untrusted instructions, capabilities, and execution permissions."""

    name: str
    version: str
    description: str
    instructions: str
    declared_capabilities: tuple[str, ...]
    required_permissions: tuple[str, ...]
    dependencies: tuple[str, ...]
    risk_level: str
    origin: str
    path: str
    active: bool = False
    verified: bool = False
    trusted_instructions: bool = False  # Instructions are NEVER executable authority
    validation_report: SkillValidationReport | None = None

    def to_summary_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "capabilities": list(self.declared_capabilities),
            "required_permissions": list(self.required_permissions),
            "dependencies": list(self.dependencies),
            "risk_level": self.risk_level,
            "origin": self.origin,
            "active": self.active,
            "verified": self.verified,
            "trusted_instructions": False,
            "path": self.path,
            "validation": self.validation_report.to_dict() if self.validation_report else None,
        }

    def to_detail_dict(self) -> dict[str, Any]:
        data = self.to_summary_dict()
        data["instructions"] = self.instructions
        return data


def parse_skill_markdown(raw_text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML-subset frontmatter (`--- ... ---`) and Markdown instructions without requiring PyYAML."""
    text = raw_text.lstrip("\ufeff")
    if not text.startswith("---"):
        raise SkillValidationError("SKILL.md must start with YAML frontmatter delimited by '---'.")

    lines = text.splitlines()
    end_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise SkillValidationError("SKILL.md frontmatter is missing closing '---' delimiter.")

    fm_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :]).strip()

    # Use PyYAML safe_load when available; otherwise use strict stdlib parser for standard frontmatter
    try:
        import yaml  # type: ignore[import-untyped]

        meta = yaml.safe_load(fm_text)
        if not isinstance(meta, dict):
            raise SkillValidationError("SKILL.md frontmatter must parse to a key/value mapping.")
        return meta, body
    except ImportError:
        pass

    meta_dict: dict[str, Any] = {}
    current_list_key: str | None = None
    for raw_line in fm_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("- ") and current_list_key is not None:
            meta_dict[current_list_key].append(line[2:].strip().strip("'\""))
            continue
        if ":" not in line:
            raise SkillValidationError(f"Malformed frontmatter line: '{line}'")
        key, val = line.split(":", 1)
        k = key.strip()
        v = val.strip()
        if not v:
            meta_dict[k] = []
            current_list_key = k
        elif v.startswith("[") and v.endswith("]"):
            inner = v[1:-1].strip()
            items = [x.strip().strip("'\"") for x in inner.split(",") if x.strip()] if inner else []
            meta_dict[k] = items
            current_list_key = None
        else:
            meta_dict[k] = v.strip("'\"")
            current_list_key = None
    return meta_dict, body


class SkillRegistry:
    """Dynamic, security-gated SKILL.md discovery, validation, and permission-aware activation registry."""

    def __init__(
        self,
        skills_dir: Path | str | None = None,
        *,
        policy: PolicyEngine | None = None,
    ) -> None:
        self._skills_dir = Path(skills_dir or DEFAULT_SKILLS_DIR).resolve()
        self._policy = policy or default_policy_engine
        self._lock = threading.RLock()
        self._skills: dict[str, SkillDescriptor] = {}
        self._load_errors: dict[str, str] = {}
        self.reload()

    def validate_skill_content(
        self,
        *,
        raw_text: str,
        expected_dir_name: str | None = None,
        known_skills: set[str] | None = None,
        test_passed: bool | None = None,
    ) -> tuple[SkillMetadataSchema | None, str, SkillValidationReport]:
        defects: list[str] = []
        schema_ok = False
        instructions_ok = False
        capabilities_ok = False
        security_ok = True
        dependencies_ok = True
        parsed_meta: SkillMetadataSchema | None = None
        body = ""
        skill_name = expected_dir_name or "unknown"

        try:
            meta_dict, body = parse_skill_markdown(raw_text)
        except SkillValidationError as exc:
            defects.append(str(exc))
            return None, "", SkillValidationReport(skill_name, False, False, False, False, False, False, test_passed, tuple(defects))

        try:
            parsed_meta = SkillMetadataSchema.model_validate(meta_dict)
            skill_name = parsed_meta.name
            schema_ok = True
            capabilities_ok = True
        except ValidationError as exc:
            for err in exc.errors():
                defects.append(f"schema:{'.'.join(str(x) for x in err.get('loc', ()))}: {err.get('msg')}")

        if parsed_meta is not None and expected_dir_name and parsed_meta.name != expected_dir_name:
            schema_ok = False
            defects.append(f"Skill name '{parsed_meta.name}' does not match directory name '{expected_dir_name}'.")

        # Instruction validation
        if not body or len(body) < 20:
            defects.append("Skill instructions body must be at least 20 characters.")
        elif len(body) > _MAX_INSTRUCTION_CHARS:
            defects.append(f"Skill instructions exceed {_MAX_INSTRUCTION_CHARS} character limit.")
        else:
            instructions_ok = True

        # Security review on instructions & metadata text
        combined_text = f"{parsed_meta.description if parsed_meta else ''}\n{body}"
        if contains_policy_override(combined_text):
            security_ok = False
            defects.append("Security review failed: skill contains policy-override or prompt-injection directives.")
        _, redacted_kinds = sanitize_memory_text(combined_text)
        if redacted_kinds:
            security_ok = False
            defects.append(f"Security review failed: embedded secrets detected ({redacted_kinds}).")
        for pat in _FORBIDDEN_INSTRUCTION_PATTERNS:
            if pat.search(combined_text):
                security_ok = False
                defects.append("Security review failed: skill instructions contain forbidden destructive/exfiltration command.")
                break

        # Dependency validation when known_skills universe is supplied
        if parsed_meta is not None and known_skills is not None:
            missing_deps = [d for d in parsed_meta.dependencies if d not in known_skills]
            if missing_deps:
                dependencies_ok = False
                defects.append(f"Missing skill dependencies: {missing_deps}")

        # Generated skills require explicit passing test_passed=True before full verification
        tests_gate_ok = True
        if parsed_meta is not None and parsed_meta.origin == "generated" and test_passed is not True:
            tests_gate_ok = False
            defects.append("Generated skills require explicit passing test execution (test_passed=True) before activation.")

        all_ok = schema_ok and instructions_ok and capabilities_ok and security_ok and dependencies_ok and tests_gate_ok and not defects
        report = SkillValidationReport(
            skill_name=skill_name,
            valid=all_ok,
            schema_ok=schema_ok,
            instructions_ok=instructions_ok,
            capabilities_ok=capabilities_ok,
            security_ok=security_ok,
            dependencies_ok=dependencies_ok,
            tests_ok=test_passed,
            defects=tuple(defects),
        )
        return parsed_meta, body, report

    def reload(self) -> dict[str, Any]:
        """Atomically discover and validate all `skills/<name>/SKILL.md` directories."""
        discovered_raw: list[tuple[str, Path, str]] = []
        new_errors: dict[str, str] = {}

        if self._skills_dir.is_dir():
            for child in sorted(self._skills_dir.iterdir(), key=lambda p: p.name.lower()):
                if not child.is_dir() or child.name.startswith((".", "_")):
                    continue
                skill_file = child / "SKILL.md"
                if not skill_file.is_file():
                    continue
                try:
                    discovered_raw.append((child.name, skill_file, skill_file.read_text(encoding="utf-8")))
                except OSError as exc:
                    new_errors[child.name] = f"Failed reading SKILL.md: {exc}"

        known_names = {name for name, _, _ in discovered_raw}
        new_skills: dict[str, SkillDescriptor] = {}

        for dir_name, skill_file, raw_text in discovered_raw:
            meta, body, report = self.validate_skill_content(
                raw_text=raw_text,
                expected_dir_name=dir_name,
                known_skills=known_names,
                test_passed=None,
            )
            if meta is None:
                new_errors[dir_name] = "; ".join(report.defects)
                continue

            # CRITICAL INVARIANT: Generated skills NEVER auto-activate!
            is_generated = meta.origin == "generated"
            auto_active = (not is_generated) and report.valid
            desc = SkillDescriptor(
                name=meta.name,
                version=meta.version,
                description=meta.description,
                instructions=body,
                declared_capabilities=tuple(meta.capabilities),
                required_permissions=tuple(meta.required_permissions),
                dependencies=tuple(meta.dependencies),
                risk_level=meta.risk_level,
                origin=meta.origin,
                path=str(skill_file),
                active=auto_active,
                verified=auto_active,
                trusted_instructions=False,
                validation_report=report,
            )
            new_skills[meta.name] = desc
            if not report.valid and not is_generated:
                new_errors[dir_name] = "; ".join(report.defects)

        with self._lock:
            self._skills = new_skills
            self._load_errors = new_errors

        return {
            "skills_dir": str(self._skills_dir),
            "loaded": len(new_skills),
            "active": sum(1 for s in new_skills.values() if s.active),
            "errors": dict(new_errors),
        }

    def list_skills(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._skills.values())
        if active_only:
            items = [s for s in items if s.active]
        return [s.to_summary_dict() for s in items]

    def load_errors(self) -> dict[str, str]:
        with self._lock:
            return dict(self._load_errors)

    def get_skill(self, name: str) -> SkillDescriptor | None:
        with self._lock:
            return self._skills.get(name)

    def set_skill_activation(
        self,
        name: str,
        *,
        active: bool,
        test_passed: bool = False,
    ) -> SkillDescriptor:
        """Controlled activation: generated or unverified skills MUST pass full validation + test gate first."""
        with self._lock:
            skill = self._skills.get(name)
            if skill is None:
                raise KeyError(f"Skill '{name}' not found.")
            if not active:
                skill.active = False
                return skill

            known = set(self._skills.keys())
            raw_text = Path(skill.path).read_text(encoding="utf-8")
            _meta, _body, report = self.validate_skill_content(
                raw_text=raw_text,
                expected_dir_name=skill.name,
                known_skills=known,
                test_passed=True if (skill.origin != "generated" or test_passed) else False,
            )
            skill.validation_report = report
            if not report.valid:
                raise SkillValidationError(f"Cannot activate skill '{name}': {'; '.join(report.defects)}")
            skill.verified = True
            skill.active = True
            return skill

    def authorize_skill_for_principal(
        self,
        *,
        name: str,
        principal: Principal,
        session_id: str | None = None,
        request_id: str | None = None,
        approval_granted: bool = False,
    ) -> tuple[SkillDescriptor, PolicyDecision]:
        """Authorize skill invocation independently via Principal scopes + PolicyEngine (skill never grants permissions)."""
        skill = self.get_skill(name)
        if skill is None:
            raise KeyError(f"Skill '{name}' not found.")
        if not skill.active or not skill.verified:
            raise PermissionError(f"Skill '{name}' is not active/verified and cannot be executed.")

        missing = [p for p in skill.required_permissions if not principal.has_scope(p)]
        if missing:
            raise PermissionError(
                f"Principal '{principal.owner_id}' lacks required scope(s) {missing} for skill '{name}'."
            )

        decision = self._policy.evaluate_tool_call(
            principal=principal,
            tool_name=f"skill:{skill.name}",
            required_scope=skill.required_permissions[0],
            risk_level=RiskLevel(skill.risk_level),
            arguments={"skill": skill.name, "capabilities": list(skill.declared_capabilities)},
            approval_granted=approval_granted,
            request_id=request_id,
            session_id=session_id,
            service=f"skill:{skill.name}",
            capability=skill.declared_capabilities[0],
            resource=skill.path,
            action="plan",
        )
        return skill, decision


skill_registry = SkillRegistry()
