import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_custom_ws = os.getenv("AI_OS_WORKSPACE_DIR", "").strip()
if _custom_ws:
    WORKSPACE = Path(_custom_ws).resolve()
elif os.getenv("VERCEL"):
    WORKSPACE = Path("/tmp/ai_os_workspace").resolve()
else:
    WORKSPACE = ROOT / "workspace"
PROJECTS = WORKSPACE / "projects"
DOWNLOADS = WORKSPACE / "downloads"
UPLOADS = WORKSPACE / "uploads"
TEMP = WORKSPACE / "temp"
OUTPUTS = WORKSPACE / "outputs"
LOGS = WORKSPACE / "logs"

for folder in (
    PROJECTS,
    DOWNLOADS,
    UPLOADS,
    TEMP,
    OUTPUTS,
    LOGS,
):
    folder.mkdir(parents=True, exist_ok=True)
