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


def cleanup_expired_temp_files(
    temp_dir: Path | None = None,
    *,
    max_age_seconds: float = 86_400.0,
    now: float | None = None,
) -> int:
    """Remove expired temporary files older than max_age_seconds inside TEMP only."""
    target = Path(temp_dir or TEMP).resolve()
    if not target.is_dir():
        return 0
    cutoff = (now if now is not None else __import__("time").time()) - max(1.0, float(max_age_seconds))
    removed = 0
    for item in list(target.rglob("*")):
        if item.is_file():
            try:
                if item.stat().st_mtime <= cutoff:
                    item.unlink()
                    removed += 1
            except OSError:
                continue
    return removed
