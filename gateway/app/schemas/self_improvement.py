"""Schemas for bounded, assisted self-improvement runs."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class SelfImprovementRequest(BaseModel):
    task: str = Field(..., min_length=1)
    repository: str | None = None
    test_commands: list[list[str]] = Field(default_factory=list)
    validation_commands: list[list[str]] = Field(default_factory=list)
    max_iterations: int | None = Field(default=None, ge=1, le=20)
    mode: Literal["ASSISTED"] = "ASSISTED"

    @field_validator("test_commands", "validation_commands")
    @classmethod
    def commands_must_not_be_empty(cls, commands: list[list[str]]) -> list[list[str]]:
        if any(not command or any(not part.strip() for part in command) for command in commands):
            raise ValueError("commands must be non-empty argument lists")
        return commands


class TestReport(BaseModel):
    executed: list[str] = Field(default_factory=list)
    passed: bool = False


class SelfImprovementReport(BaseModel):
    status: Literal["completed", "failed", "incomplete"]
    task: str
    iterations: int = 0
    files_changed: list[str] = Field(default_factory=list)
    tests: TestReport = Field(default_factory=TestReport)
    validation: bool = False
    git_diff: str = ""
    errors: list[str] = Field(default_factory=list)
    artifacts: list[str] = Field(default_factory=list)
