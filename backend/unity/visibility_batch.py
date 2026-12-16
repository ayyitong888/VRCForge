"""Batch visibility helpers and schema fragments for in-memory Unity scene toggles."""
from __future__ import annotations

from typing import Any, Mapping

EDIT_MODE_PREVIEW_PROPERTY: dict[str, Any] = {
    "type": "boolean",
    "description": "Mark this change as an edit-mode preview intended to be restored before saving.",
}

SET_GAMEOBJECT_ACTIVE_ITEMS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": 64,
    "description": (
        "Optional batch list of {gameObjectPath/globalObjectId/scenePath, active} entries "
        "executed in a single Unity Undo group."
    ),
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["active"],
        "anyOf": [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}],
        "properties": {
            "gameObjectPath": {"type": "string", "minLength": 1},
            "scenePath": {"type": "string", "minLength": 1},
            "globalObjectId": {"type": "string", "minLength": 1},
            "active": {"type": "boolean"},
        },
    },
}

TOGGLE_SCENE_OBJECT_ITEMS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": 64,
    "description": (
        "Optional batch list of {objectPath, active} entries toggled in a single Unity Undo group "
        "(edit-mode preview)."
    ),
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["objectPath", "active"],
        "properties": {
            "objectPath": {"type": "string", "minLength": 1},
            "scenePath": {"type": "string", "minLength": 1},
            "globalObjectId": {"type": "string", "minLength": 1},
            "active": {"type": "boolean"},
        },
    },
}

_ALLOWED_SET_ACTIVE_ITEM_KEYS = frozenset({"gameObjectPath", "game_object_path", "objectPath", "object_path", "scenePath", "scene_path", "globalObjectId", "global_object_id", "active"})
_ALLOWED_TOGGLE_ITEM_KEYS = frozenset({"objectPath", "object_path", "gameObjectPath", "game_object_path", "scenePath", "scene_path", "globalObjectId", "global_object_id", "active"})


def _normalize_hierarchy_path(value: Any) -> str:
    return str(value or "").strip().replace("\\", "/").strip("/")


def normalize_set_active_batch_items(params: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Validate and normalize batch items for vrcforge_set_gameobject_active."""
    if any(
        params.get(key) is not None
        for key in ("gameObjectPath", "game_object_path", "globalObjectId", "global_object_id", "active", "isActive")
    ):
        raise ValueError("Batch items cannot be combined with top-level gameObjectPath, globalObjectId, or active.")
    raw_items = params.get("items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 64:
        raise ValueError("items must be a non-empty list of 1 to 64 objects.")

    normalized: list[dict[str, Any]] = []
    seen_targets: set[tuple[str, str, str]] = set()
    default_scene = str(params.get("scene_path") or params.get("scenePath") or "").strip().replace("\\", "/")
    for index, entry in enumerate(raw_items):
        if not isinstance(entry, Mapping):
            raise ValueError(f"items[{index}] must be an object.")
        unknown = set(entry) - _ALLOWED_SET_ACTIVE_ITEM_KEYS
        if unknown:
            raise ValueError(f"items[{index}] has unsupported field(s): {', '.join(sorted(unknown))}.")
        active = entry.get("active")
        if type(active) is not bool:
            raise ValueError(f"items[{index}].active must be an explicit boolean.")
        go_path = _normalize_hierarchy_path(
            entry.get("gameObjectPath") or entry.get("game_object_path") or entry.get("objectPath") or entry.get("object_path")
        )
        global_id = str(entry.get("globalObjectId") or entry.get("global_object_id") or "").strip()
        if not go_path and not global_id:
            raise ValueError(f"items[{index}] requires gameObjectPath or globalObjectId.")
        scene_path = str(entry.get("scenePath") or entry.get("scene_path") or default_scene).strip().replace("\\", "/")
        dedupe_key = (scene_path, go_path, global_id)
        if dedupe_key in seen_targets:
            raise ValueError(f"Duplicate target in items[{index}].")
        seen_targets.add(dedupe_key)
        row: dict[str, Any] = {"active": active}
        if go_path:
            row["gameObjectPath"] = go_path
        if scene_path:
            row["scenePath"] = scene_path
        if global_id:
            row["globalObjectId"] = global_id
        normalized.append(row)
    return normalized


def normalize_toggle_batch_items(params: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Validate and normalize batch items for vrcforge_toggle_scene_object."""
    if any(params.get(key) is not None for key in ("objectPath", "object_path", "active")):
        raise ValueError("Batch items cannot be combined with top-level objectPath or active.")
    raw_items = params.get("items")
    if not isinstance(raw_items, list) or not 1 <= len(raw_items) <= 64:
        raise ValueError("items must be a non-empty list of 1 to 64 objects.")

    normalized: list[dict[str, Any]] = []
    seen_targets: set[tuple[str, str, str]] = set()
    for index, entry in enumerate(raw_items):
        if not isinstance(entry, Mapping):
            raise ValueError(f"items[{index}] must be an object.")
        unknown = set(entry) - _ALLOWED_TOGGLE_ITEM_KEYS
        if unknown:
            raise ValueError(f"items[{index}] has unsupported field(s): {', '.join(sorted(unknown))}.")
        active = entry.get("active")
        if type(active) is not bool:
            raise ValueError(f"items[{index}].active must be an explicit boolean.")
        object_path = _normalize_hierarchy_path(
            entry.get("objectPath") or entry.get("object_path") or entry.get("gameObjectPath") or entry.get("game_object_path")
        )
        if not object_path:
            raise ValueError(f"items[{index}].objectPath is required.")
        scene_path = str(entry.get("scenePath") or entry.get("scene_path") or "").strip().replace("\\", "/")
        global_id = str(entry.get("globalObjectId") or entry.get("global_object_id") or "").strip()
        dedupe_key = (scene_path, object_path, global_id)
        if dedupe_key in seen_targets:
            raise ValueError(f"Duplicate target in items[{index}]: {object_path}.")
        seen_targets.add(dedupe_key)
        row: dict[str, Any] = {"objectPath": object_path, "active": active}
        if scene_path:
            row["scenePath"] = scene_path
        if global_id:
            row["globalObjectId"] = global_id
        normalized.append(row)
    return normalized


def build_set_gameobject_active_core_request(
    params: Mapping[str, Any],
    selector: Mapping[str, Any],
    *,
    preview: bool,
) -> dict[str, Any]:
    """Build the Core payload for single or batch vrc_set_gameobject_active calls."""
    edit_mode_preview = params.get("editModePreview")
    if edit_mode_preview is not None and type(edit_mode_preview) is not bool:
        raise ValueError("editModePreview must be a boolean.")
    if params.get("items") is not None:
        request: dict[str, Any] = {
            "items": normalize_set_active_batch_items(params),
            "preview": preview,
        }
        if edit_mode_preview is not None:
            request["editModePreview"] = edit_mode_preview
        return request
    if not (selector.get("gameObjectPath") or selector.get("globalObjectId")):
        raise ValueError("gameObjectPath or globalObjectId is required.")
    if "active" not in params and "isActive" not in params:
        raise ValueError("active is required.")
    raw_active = params.get("active", params.get("isActive"))
    if type(raw_active) is not bool:
        raise ValueError("active must be a boolean.")
    request = {**selector, "active": raw_active, "preview": preview}
    if edit_mode_preview is not None:
        request["editModePreview"] = edit_mode_preview
    return request


def build_toggle_scene_object_core_request(params: Mapping[str, Any]) -> dict[str, Any]:
    """Build the Core payload for single or batch vrc_toggle_scene_object calls."""
    save_assets = params.get("save_assets", params.get("saveAssets", False))
    if type(save_assets) is not bool:
        raise ValueError("saveAssets (true/false) must be an explicit boolean.")
    edit_mode_preview = params.get("editModePreview")
    if edit_mode_preview is not None and type(edit_mode_preview) is not bool:
        raise ValueError("editModePreview must be a boolean.")
    if params.get("items") is not None:
        return {
            "items": normalize_toggle_batch_items(params),
            "editModePreview": True if edit_mode_preview is None else edit_mode_preview,
            "saveAssets": save_assets,
        }
    object_path = str(params.get("object_path") or params.get("objectPath") or "")
    if not object_path:
        raise ValueError("objectPath is required.")
    if "active" not in params:
        raise ValueError("active (true/false) is required.")
    request: dict[str, Any] = {
        "objectPath": object_path,
        "active": bool(params.get("active")),
        "saveAssets": save_assets,
    }
    if edit_mode_preview is not None:
        request["editModePreview"] = edit_mode_preview
    return request
