"""Unity/dashboard result and artifact helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.common.values import resolve_local_path, sanitize_artifact_name
from dashboard_api_models import DashboardRequest
from vrchat_blendshape_agent import Settings, load_export_payload


# The host assigns the active runtime artifact root after data-root activation.
DASHBOARD_ARTIFACTS_DIR: Path


class UnityOperationRejected(RuntimeError):
    """A domain rejection whose original failure is returned to HTTP and tool clients."""

    def __init__(self, error: RuntimeError):
        super().__init__(str(error))
        self.error = error


def load_dashboard_export_payload(
    settings: Settings,
    request: DashboardRequest,
) -> tuple[dict[str, Any], str, bool]:
    source_mode = request.source_mode
    export_json_path: Path | None = None
    skip_export = False
    mvp_mode = False

    if source_mode == "mvp_sample":
        mvp_mode = True
    elif source_mode == "configured_export":
        skip_export = True
    elif source_mode == "custom_export":
        if not request.export_json:
            raise RuntimeError("source_mode=custom_export requires an export_json path.")
        export_json_path = resolve_local_path(request.export_json)
    elif source_mode != "unity_live_export":
        raise RuntimeError(f"Unsupported source mode: {source_mode}")

    return load_export_payload(
        settings=settings,
        export_json_path=export_json_path,
        skip_export=skip_export,
        mvp_mode=mvp_mode,
        mock_execute=request.mock_execute,
    )


def build_dashboard_artifact_path(prefix: str, avatar_path: str | None, suffix: str) -> Path:
    latest_dir = DASHBOARD_ARTIFACTS_DIR / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)
    safe_avatar = sanitize_artifact_name(str(avatar_path or "avatar"))
    return latest_dir / f"{prefix}_{safe_avatar}.{suffix.lstrip('.')}"


def write_dashboard_json_artifact(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    payload.setdefault("jsonPath", str(path))
