"""Derive an exact checkpoint for scene saves with a full-project fallback."""
from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

import scene_asset_save
import scene_asset_save_current
from backend.common.values import ensure_dict
from backend.unity.footprint import validate_asset_footprint
from execution_target import is_lexical_path_within


_GUID_RE = re.compile(r"^[0-9a-f]{32}$")
_META_GUID_RE = re.compile(r"(?m)^guid:\s*([0-9a-fA-F]{32})\s*$")
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


def _is_link_like(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(st.st_mode):
        return True
    if bool(getattr(st, "st_file_attributes", 0) & _REPARSE_ATTR):
        return True
    is_junction = getattr(path, "is_junction", None)
    return bool(callable(is_junction) and is_junction())


def _canonical_assets_path(value: Any, *, require_unity_scene: bool = False) -> str | None:
    if not isinstance(value, str) or not value.startswith("Assets/" if require_unity_scene else ("Assets/", "Packages/")) or "\\" in value:
        return None
    if value.endswith(".meta"):
        return None
    posix = PurePosixPath(value)
    if str(posix) != value or any(part in {"", ".", ".."} for part in posix.parts):
        return None
    if require_unity_scene and not value.lower().endswith(".unity"):
        return None
    return value


def _meta_guid_matches(meta_path: Path, expected_guid: str) -> bool:
    if not _GUID_RE.fullmatch(expected_guid.lower()):
        return False
    try:
        with meta_path.open("rb") as handle:
            snippet = handle.read(4096).decode("utf-8", errors="replace")
    except OSError:
        return False
    match = _META_GUID_RE.search(snippet)
    return bool(match and match.group(1).lower() == expected_guid.lower())


def _has_link_ancestor(path: Path, root_abs: Path) -> bool:
    current = path.parent
    while current != root_abs and is_lexical_path_within(current, root_abs):
        if _is_link_like(current):
            return True
        current = current.parent
    return False


def _regular_existing_asset(project_root: Path, rel_path: str, expected_guid: str) -> bool:
    root_abs = Path(os.path.abspath(project_root))
    target = Path(os.path.abspath(root_abs.joinpath(*PurePosixPath(rel_path).parts)))
    meta = Path(str(target) + ".meta")
    if not is_lexical_path_within(target, root_abs) or not is_lexical_path_within(meta, root_abs):
        return False
    if _has_link_ancestor(target, root_abs):
        return False
    if _is_link_like(target) or _is_link_like(meta):
        return False
    if not target.is_file() or not meta.is_file():
        return False
    return _meta_guid_matches(meta, expected_guid)


def _fallback(project_root: Path, reason: str) -> dict[str, Any]:
    return {
        "ok": True,
        "projectPath": str(project_root),
        "mode": "approved_checkpoint_scope",
        "archiveScopeReason": f"full_project_scene_save_fallback:{reason}",
    }


def prepare_scene_save_checkpoint(
    project_root: Path,
    arguments: Mapping[str, Any],
    preview: Any,
) -> dict[str, Any]:
    """Derive exact file/footprint scope for vrcforge_scene_save or fall back safely."""
    tool = arguments.get("toolName") or arguments.get("tool_name") or "vrc_scene_save"
    result = _prepare_scope(project_root, arguments, preview, tool)
    result["toolName"] = tool
    return result


def _prepare_scope(project_root: Path, arguments: Mapping[str, Any], preview: Any, tool: str) -> dict[str, Any]:
    if not isinstance(preview, Mapping):
        return _fallback(project_root, "missing_approval_preview")
    nested = ensure_dict(arguments.get("arguments"))
    scene_path = nested.get("scenePath")
    if tool == scene_asset_save.TOOL_NAME:
        schema, operation, action = scene_asset_save.APPROVAL_SCHEMA, scene_asset_save.OPERATION, "save_as"
        destination = scene_path
    elif tool == scene_asset_save_current.TOOL_NAME:
        schema, operation, action = scene_asset_save_current.APPROVAL_SCHEMA, scene_asset_save_current.OPERATION, "save"
        destination = None
    else:
        action = str(nested.get("action") or "").strip().lower()
        schema, operation = "vrcforge.scene_save_approval.v1", f"scene_save_{action}"
        destination = nested.get("destinationScenePath")
    if preview.get("schema") != schema or preview.get("requiresExplicitUserApproval") is not True:
        return _fallback(project_root, "invalid_approval_preview")
    try:
        if Path(str(preview.get("projectPath") or "")).resolve() != project_root.resolve():
            return _fallback(project_root, "preview_project_mismatch")
    except (OSError, RuntimeError, ValueError):
        return _fallback(project_root, "preview_project_mismatch")

    effect = preview.get("effect")
    if (
        not isinstance(effect, Mapping)
        or effect.get("saveScope") != "scene_and_approved_assets"
        or effect.get("saveCallbacksMayAffectOtherAssets") is not False
    ):
        return _fallback(project_root, "uncertain_save_callbacks")

    if action not in {"save", "save_as"} or preview.get("operation") != operation:
        return _fallback(project_root, "operation_mismatch")
    if tool in {scene_asset_save.TOOL_NAME, scene_asset_save_current.TOOL_NAME} and preview.get("scenePath") != scene_path:
        return _fallback(project_root, "operation_mismatch")

    assets_to_save = preview.get("assetsToSave")
    if not isinstance(assets_to_save, list):
        return _fallback(project_root, "missing_assets_to_save")

    raw_guids = nested.get("targetAssetGuids")
    if raw_guids is None:
        target_guids: list[str] = []
    elif isinstance(raw_guids, list) and all(isinstance(item, str) for item in raw_guids):
        target_guids = list(raw_guids)
    else:
        return _fallback(project_root, "invalid_target_asset_guids")

    verified_assets: list[str] = []
    guid_to_path: dict[str, str] = {}
    for row in assets_to_save:
        if not isinstance(row, Mapping):
            return _fallback(project_root, "invalid_asset_row")
        if row.get("reason"):
            return _fallback(project_root, "protected_asset_in_save_list")
        raw_path = row.get("path")
        raw_guid = str(row.get("guid") or "").strip()
        asset_path = _canonical_assets_path(raw_path)
        if asset_path is None or not _GUID_RE.fullmatch(raw_guid.lower()):
            return _fallback(project_root, "non_canonical_dirty_asset")
        if not _regular_existing_asset(project_root, asset_path, raw_guid):
            return _fallback(project_root, "dirty_asset_or_meta_unverified")
        norm_guid = raw_guid.lower()
        if norm_guid in guid_to_path and guid_to_path[norm_guid] != asset_path:
            return _fallback(project_root, "duplicate_dirty_asset_guid")
        guid_to_path[norm_guid] = asset_path
        verified_assets.append(asset_path)

    if any(guid.lower() not in guid_to_path for guid in target_guids):
        return _fallback(project_root, "unmapped_target_asset_guid")

    if action == "save":
        scene_path = _canonical_assets_path(nested.get("scenePath"), require_unity_scene=True)
        expected_scene_guid = str(nested.get("expectedSceneGuid") or "").strip()
        if scene_path is None or not _regular_existing_asset(project_root, scene_path, expected_scene_guid):
            return _fallback(project_root, "scene_or_meta_unverified")
        # Core revalidates this preview binding before dispatch. A clean scene
        # takes the SaveAssetIfDirty path and never runs scene save callbacks.
        assets_only = tool == "vrc_scene_save" and nested.get("expectedSceneClean") is True and bool(verified_assets)
        scoped_paths = list(dict.fromkeys(verified_assets if assets_only else [scene_path, *verified_assets]))
        return {
            "ok": True,
            "projectPath": str(project_root),
            "mode": "approved_checkpoint_scope",
            "archiveAssetPaths": scoped_paths,
            "archiveScopeReason": "approved_clean_scene_assets_only" if assets_only else "approved_scene_save_exact_files",
        }

    dest_path = _canonical_assets_path(destination, require_unity_scene=True)
    if dest_path is None:
        return _fallback(project_root, "save_as_destination_unverified")
    root_abs = Path(os.path.abspath(project_root))
    dest_abs = Path(os.path.abspath(root_abs.joinpath(*PurePosixPath(dest_path).parts)))
    dest_meta_abs = Path(str(dest_abs) + ".meta")
    if (
        not is_lexical_path_within(dest_abs, root_abs)
        or not is_lexical_path_within(dest_meta_abs, root_abs)
        or not dest_abs.parent.is_dir()
        or _has_link_ancestor(dest_abs, root_abs)
        or os.path.lexists(dest_abs)
        or os.path.lexists(dest_meta_abs)
    ):
        return _fallback(project_root, "save_as_destination_unverified")

    existing_files = sorted({member for path in verified_assets for member in (path, path + ".meta")})
    absent_files = sorted([dest_path, dest_path + ".meta"])
    footprint = {
        "schema": "vrcforge.asset_checkpoint_footprint.v1",
        "archiveFiles": existing_files,
        "archiveAbsentFiles": absent_files,
        "archiveAbsentDirectories": [],
    }
    try:
        validate_asset_footprint(project_root, {"assetFootprint": footprint, **footprint}, preparing=True)
    except (OSError, ValueError, TypeError):
        return _fallback(project_root, "footprint_validation_failed")
    return {
        "ok": True,
        "projectPath": str(project_root),
        "mode": "approved_checkpoint_scope",
        "assetFootprint": footprint,
        "archiveScopeReason": "approved_scene_save_as_exact_footprint",
    }
