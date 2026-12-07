"""Project roots carried in tool arguments."""

from pathlib import Path


def extract_project_root(payload: dict[str, Any]) -> Path | None:
    raw = str(payload.get("projectRoot") or payload.get("project_root") or payload.get("projectPath") or payload.get("project_path") or "").strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
