import os
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1]
_BASE = Path("/tmp/ai_os_workspace/open-interpreter") if os.getenv("VERCEL") else SERVICE_ROOT

OUTPUTS = _BASE / "outputs"
OUTPUTS.mkdir(parents=True, exist_ok=True)

DEFAULT_WORKSPACE = _BASE / "workspace"
DEFAULT_WORKSPACE.mkdir(parents=True, exist_ok=True)
