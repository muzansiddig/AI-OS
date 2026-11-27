"""Vercel ASGI serverless entrypoint for AI-OS V2 Gateway.

Configures writable `/tmp` runtime_data and workspace paths before importing FastAPI `app`
so AI-OS runs cleanly on Vercel's read-only `/var/task` deployment filesystem.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
GATEWAY_DIR = REPO_ROOT / "gateway"
if str(GATEWAY_DIR) not in sys.path:
    sys.path.insert(0, str(GATEWAY_DIR))

# On Vercel serverless functions, only /tmp is writable (never hardcode secrets here)
if os.getenv("VERCEL"):
    os.environ.setdefault("AI_OS_RUNTIME_DATA_DIR", "/tmp/ai_os_runtime")
    os.environ.setdefault("AI_OS_WORKSPACE_DIR", "/tmp/ai_os_workspace")
    os.environ.setdefault("AI_OS_PERSISTENT_MEMORY_ENABLED", "true")
    os.environ.setdefault("AI_OS_SANDBOX_MODE", "restricted")
    os.environ.setdefault("AI_OS_ALLOW_UNRESTRICTED_EXECUTION", "false")

from app.main import app  # noqa: E402, F401
