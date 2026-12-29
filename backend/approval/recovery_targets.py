"""Readback targets, including the complete approved Unity group footprint."""
import copy
from typing import Any, Mapping

from apply_recovery_recheck import scene_save_asset_guids, scene_save_target_path
from backend.common.redaction import redact_sensitive


_ASSET_PATH_KEYS = (
    "assetPath", "asset_path",
    "materialPath", "material_path",
    "materialAssetPath", "material_asset_path",
    "controllerPath", "controller_path",
    "clipPath", "clip_path",
    "textureAssetPath", "texture_asset_path",
    "prefabPath", "prefab_path",
    "scenePath", "scene_path",
    "packagePath", "package_path",
    "unityPackagePath", "unity_package_path",
    "destinationPath", "destination_path",
    "targetAssetPath", "target_asset_path",
    "filePath", "file_path", "path",
)
_OBJECT_TARGET_KEYS = (
    "gameObjectPath", "game_object_path",
    "objectPath", "object_path",
    "parentPath", "parent_path",
    "avatarPath", "avatar_path",
    "rendererPath", "renderer_path",
    "globalObjectId", "global_object_id",
)


def _norm_target_token(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.strip("/").casefold()


def _extract_target_buckets_and_display(
    arguments: Mapping[str, Any] | None,
) -> tuple[dict[str, set[str]], list[str]]:
    args = arguments if isinstance(arguments, Mapping) else {}
    nested = args.get("arguments")
    if not isinstance(nested, Mapping):
        nested = args.get("params")
    sources: list[Mapping[str, Any]] = [args]
    if isinstance(nested, Mapping):
        sources.append(nested)
    buckets: dict[str, set[str]] = {"assets": set(), "objects": set(), "jobs": set()}
    display: list[str] = []
    seen_display: set[str] = set()

    def _add(bucket: str, raw_val: Any) -> None:
        if not isinstance(raw_val, str):
            return
        raw_text = raw_val.strip().replace("\\", "/")
        if not raw_text:
            return
        norm = _norm_target_token(raw_text)
        if not norm:
            return
        buckets[bucket].add(norm)
        if raw_text not in seen_display and len(display) < 20:
            seen_display.add(raw_text)
            display.append(raw_text)

    for src in sources:
        for key in _ASSET_PATH_KEYS:
            _add("assets", src.get(key))
        for key in _OBJECT_TARGET_KEYS:
            _add("objects", src.get(key))
        for key in ("jobId", "job_id"):
            _add("jobs", src.get(key))
        expected_assets = src.get("expectedAssetPaths")
        if isinstance(expected_assets, list):
            for item in expected_assets[:50]:
                _add("assets", item)
        for seq_key, item_key in (
            ("assignments", "materialAssetPath"),
            ("clips", "clipPath"),
            ("edits", "motionClipPath"),
        ):
            seq = src.get(seq_key)
            if isinstance(seq, list):
                for row in seq[:50]:
                    if isinstance(row, Mapping):
                        _add("assets", row.get(item_key))
        exec_target = src.get("executionTarget")
        if isinstance(exec_target, Mapping):
            scene = exec_target.get("scene")
            if isinstance(scene, Mapping):
                _add("assets", scene.get("assetPath"))
            avatar = exec_target.get("avatar")
            if isinstance(avatar, Mapping):
                _add("objects", avatar.get("exactHierarchyPath"))
            obj = exec_target.get("object")
            if isinstance(obj, Mapping):
                _add("objects", obj.get("hierarchyPath"))
                _add("objects", obj.get("globalObjectId"))
    plan = args.get("transactionOperation") or (args.get("_authoring") if "steps" in args else None)
    scope = plan.get("scope") if isinstance(plan, Mapping) else None
    if isinstance(scope, Mapping):
        for path in (*scope.get("existing", []), *scope.get("absent", []), *scope.get("directories", [])):
            _add("assets", path)
        for identity in scope.get("objects", {}):
            _add("objects", identity)
    return buckets, display


def _extract_recovery_affected_targets(target_tool: str, arguments: Mapping[str, Any] | None) -> list[str]:
    _, display = _extract_target_buckets_and_display(arguments)
    if display:
        return display
    tool = str(target_tool or "").strip()
    return [tool] if tool else []


def _build_recovery_readback_hint(target_tool: str, arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    args = arguments if isinstance(arguments, Mapping) else {}
    nested = args.get("arguments")
    merged: dict[str, Any] = dict(args)
    if isinstance(nested, Mapping):
        merged = {**nested, **args}
    hint: dict[str, Any] = {}
    if target_tool:
        hint["targetTool"] = target_tool
    scalar_keys = (
        "projectPath", "projectRoot",
        *_ASSET_PATH_KEYS,
        *_OBJECT_TARGET_KEYS,
        "componentType", "componentIndex", "propertyPath", "serializedPropertyPath",
        # Preserve the complete remap receipt so an interrupted write can be
        # reconciled after a process restart. Older records may not have these
        # in readbackHint; the probe also reads argumentsSummary and target.
        "boneIndex", "expectedCurrentBonePath", "targetBonePath", "expectedMeshName",
        "jobId", "job_id", "active", "isActive", "name", "newName",
        "shaderName", "value", "enabled",
    )
    for key in scalar_keys:
        if key not in merged:
            continue
        val = merged[key]
        if isinstance(val, (str, bool, int, float)):
            hint[key] = val[:400] if isinstance(val, str) else val
    if target_tool == "vrcforge_remap_skinned_mesh_bone" and "items" in merged:
        hint["items"] = copy.deepcopy(merged["items"])
    expected_assets = merged.get("expectedAssetPaths")
    if isinstance(expected_assets, list):
        hint["expectedAssetPaths"] = [str(item)[:300] for item in expected_assets[:50] if isinstance(item, str) and item.strip()]
    approved_guids = scene_save_asset_guids(target_tool, merged)
    if approved_guids is not None:
        hint["sceneSaveAssetGuids"] = approved_guids
    scene_path = scene_save_target_path(target_tool, merged)
    if scene_path:
        hint["sceneSavePath"] = scene_path
    exec_target = merged.get("executionTarget")
    if isinstance(exec_target, Mapping):
        hint["executionTarget"] = copy.deepcopy(dict(exec_target))
    return redact_sensitive(hint)
