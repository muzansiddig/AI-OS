"""Skills discovery, activation, reload, and Hermes Skills Evolution API routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from app.core.logger import request_id_var
from app.security.auth import Principal, require_principal
from app.skills.evolution import skill_evolution
from app.skills.registry import SkillValidationError, skill_registry
from app.storage.database import db

router = APIRouter(tags=["skills"])


@router.get("/skills")
def list_skills(
    active_only: bool = False,
    _principal: Principal = Depends(require_principal("services")),
):
    return {
        "skills": skill_registry.list_skills(active_only=active_only),
        "evolved_skills": skill_evolution.list_all_skills(),
        "load_errors": skill_registry.load_errors(),
    }


@router.get("/skills/evolution")
def list_evolved_skills(
    _principal: Principal = Depends(require_principal("services")),
):
    return {"skills": skill_evolution.list_all_skills()}


@router.get("/skills/{skill_name}")
def get_skill(
    skill_name: str,
    _principal: Principal = Depends(require_principal("services")),
):
    sk = skill_registry.get_skill(skill_name)
    if sk is None:
        raise HTTPException(status_code=404, detail=f"Skill '{skill_name}' not found.")
    return sk.to_detail_dict()


@router.post("/skills/{skill_name}/activate")
def activate_skill(
    skill_name: str,
    active: bool = True,
    test_passed: bool = False,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        sk = skill_registry.set_skill_activation(skill_name, active=active, test_passed=test_passed)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except SkillValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    db.record_audit(
        "skill_activation_updated",
        "active" if sk.active else "inactive",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource=f"skill:{skill_name}",
        details={"origin": sk.origin, "test_passed": test_passed},
    )
    return sk.to_summary_dict()


@router.post("/skills/reload")
def reload_skills(principal: Principal = Depends(require_principal("approvals"))):
    summary = skill_registry.reload()
    db.record_audit(
        "skills_reloaded",
        "reloaded",
        owner_id=principal.owner_id,
        request_id=request_id_var.get(),
        resource="skills",
        details=summary,
    )
    return summary


@router.get("/skills/{skill_name}/versions")
def list_skill_versions(
    skill_name: str,
    _principal: Principal = Depends(require_principal("services")),
):
    return {"skill_name": skill_name, "versions": skill_evolution.list_versions(skill_name)}


@router.post("/skills/{skill_name}/rollback")
def rollback_skill_version(
    skill_name: str,
    target_version: str,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        return skill_evolution.rollback_version(
            skill_name=skill_name,
            target_version=target_version,
            principal_id=principal.owner_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/skills/{skill_name}/approve")
def approve_skill_version(
    skill_name: str,
    version: str,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        return skill_evolution.approve_version(
            skill_name=skill_name,
            version=version,
            principal_id=principal.owner_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/skills/{skill_name}/deactivate")
def deactivate_evolved_skill(
    skill_name: str,
    principal: Principal = Depends(require_principal("approvals")),
):
    try:
        return skill_evolution.deactivate_skill(
            skill_name=skill_name,
            principal_id=principal.owner_id,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
