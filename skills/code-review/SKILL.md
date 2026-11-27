---
name: code-review
version: 1.0.0
description: Structured security, correctness, and maintainability review checklist for Python and JavaScript workspace code.
capabilities:
  - code_review
  - static_analysis
required_permissions:
  - chat
dependencies: []
risk_level: low
origin: builtin
---

# Code Review Skill

## Purpose
Guide a deterministic, evidence-backed code review of modified workspace files without executing arbitrary commands.

## Checklist
1. Verify input validation, boundary checks, and error sanitization (zero stack-trace or secret leakage).
2. Confirm workspace path confinement and owner isolation for every file or database operation.
3. Check concurrency invariants (locks, atomic transactions, idempotency, cancellation safety).
4. Verify automated unit and regression tests cover both happy paths and failure cases.
5. Report findings with exact file paths, line numbers, severity, root cause, and minimal remediation.
