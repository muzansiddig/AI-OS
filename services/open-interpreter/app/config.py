"""Configuration for the isolated Open Interpreter service (no global interpreter mutation)."""

from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[3]
env_path = REPO_ROOT / ".env"
if env_path.exists():
    load_dotenv(dotenv_path=env_path)

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").rstrip("/")
MODEL_NAME = os.getenv("OPENINTERPRETER_MODEL", os.getenv("OLLAMA_MODEL", "ollama/qwen3:8b"))
SERVICE_PORT = int(os.getenv("OPENINTERPRETER_PORT", 8101))
DEFAULT_WORKSPACE = (REPO_ROOT / "workspace" / "temp").resolve()
MAX_CONCURRENCY = max(1, int(os.getenv("OPENINTERPRETER_MAX_CONCURRENCY", 1)))
SANDBOX_MODE = os.getenv("AI_OS_SANDBOX_MODE", "restricted").strip().lower()
