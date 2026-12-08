"""Checkpoint constants and small Gateway-independent checkpoint operations."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

from backend.unity.footprint import created_asset_hashes, validate_asset_footprint
from unity_asset_move import verify_move_checkpoint_after_state

CHECKPOINT_ARCHIVE_BYTES_PER_MB = 1024 * 1024
CHECKPOINT_RECORD_SCHEMA = "vrcforge.checkpoint.v1"
UNITY_PROJECT_CHECKPOINT_SCOPE = ("Assets", "Packages", "ProjectSettings")
LOCAL_STATE_CHECKPOINT_SCOPE = ("skill-packages", "skills")
PROJECT_CHAT_CHECKPOINT_TARGET = "vrcforge_repair_project_chat_store"
PROJECT_CHAT_CHECKPOINT_MEMBER = ".vrcforge/chat-transcripts.json"
LOCAL_STATE_CHECKPOINT_TARGETS = {
    "vrcforge_create_installed_skill", "vrcforge_import_skill_package", "vrcforge_export_skill_package",
    "vrcforge_set_skill_package_enabled", "vrcforge_uninstall_skill_package", "vrcforge_write_path_to_skill",
}
ROLLBACK_COVERAGE_AUDIT_SCHEMA = "vrcforge.rollback_coverage_audit.v1"
ADJUSTMENT_CHECKPOINT_KINDS = {"face", "shader"}
ADJUSTMENT_CHECKPOINT_TARGETS = {
    "vrcforge_apply_blendshapes": "face", "vrcforge_run_face_tuning": "face",
    "vrcforge_undo_blendshapes": "face", "vrcforge_apply_shader_tuning": "shader",
    "vrcforge_restore_shader_tuning": "shader",
}


def capture_created_asset_post_state(project_root: Path, record: dict[str, Any]) -> dict[str, Any]:
    """Verify the completed move before recording its destination files."""
    scope = validate_asset_footprint(project_root, record)
    if (record.get("assetFootprint") or {}).get("assetMove"):
        verify_move_checkpoint_after_state(project_root, record)
    return {**record, "createdAssetPostState": created_asset_hashes(project_root, scope["archiveAbsentFiles"])}


def checkpoint_record_state(payload: Any) -> str:
    """Return valid, unknown_schema, or invalid for one checkpoint record."""

    if not isinstance(payload, dict):
        return "invalid"
    schema = payload.get("schema")
    if schema is not None and (not isinstance(schema, str) or not schema.strip()):
        return "invalid"
    if isinstance(schema, str) and schema != CHECKPOINT_RECORD_SCHEMA:
        return "unknown_schema"
    # Versionless legacy records and the current schema share these durable
    # fields. They are required by listing, restore selection, and audit UI.
    return (
        "valid"
        if all(
            isinstance(payload.get(field), str) and bool(str(payload.get(field)).strip())
            for field in ("id", "createdAt", "targetTool", "status")
        )
        else "invalid"
    )


def checkpoint_pathspecs(git_root: Path, project_root: Path) -> list[str]:
    try:
        relative_project = project_root.resolve().relative_to(git_root.resolve())
        prefix = "" if str(relative_project) == "." else relative_project.as_posix().rstrip("/") + "/"
    except ValueError:
        prefix = ""
    names = ["Assets", "Packages", "ProjectSettings"]
    return [prefix + name for name in names if (project_root / name).exists()] or [prefix + name for name in names]


def is_unity_project_root(path: Path) -> bool:
    return (path / "Assets").is_dir() and (path / "Packages").is_dir() and (path / "ProjectSettings").is_dir()


def run_git(
    cwd: Path, args: list[str], timeout_seconds: int = 30, *,
    binary: bool = False, stdin: bytes | None = None, index_file: Path | None = None,
) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            input=stdin,
            env={**os.environ, "GIT_INDEX_FILE": str(index_file)} if index_file is not None else None,
            timeout=timeout_seconds,
            check=False,
        )
        stdout = proc.stdout.decode("utf-8", errors="replace") if not binary or proc.returncode else ""
        stderr = proc.stderr.decode("utf-8", errors="replace")
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout if binary else stdout.replace("\r\n", "\n").replace("\r", "\n"),
            "stderr": stderr.replace("\r\n", "\n").replace("\r", "\n"),
            "error": "" if proc.returncode == 0 else (stderr or stdout or f"git exited {proc.returncode}").strip(),
        }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "returncode": -1, "stdout": "", "stderr": "", "error": str(exc)}
