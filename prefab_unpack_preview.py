"""Read-only Core preview and approval binding for one prefab instance unpack."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re
from typing import Any, Callable

from agent_tool_result_contract import normalize_agent_tool_result
from backend.unity.asset_dependency_versions import normalize_asset_dependency_hashes
from unity_execution_plans_scene import build_unpack_prefab_request


_SCENE_TOKEN = re.compile(r"[0-9a-f]{32}")


class PrefabUnpackPreviewError(ValueError):
    def __init__(self, message: str, payload: Any = None) -> None:
        super().__init__(message)
        self.raw_result = deepcopy(payload) if isinstance(payload, dict) else None


def prepare_unpack_prefab(
    params: dict[str, Any], invoke_preview: Callable[[dict[str, Any]], Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Always obtain current Core evidence; never trust a caller-supplied preview."""
    arguments = deepcopy(params or {})
    request = build_unpack_prefab_request(arguments, preview=True)
    path = request["gameObjectPath"]
    if not path or request["mode"] not in {"completely", "outermost"}:
        raise PrefabUnpackPreviewError("An exact gameObjectPath and completely/outermost mode are required.")
    target = arguments.get("executionTarget")
    project = str(arguments.get("projectPath") or "").strip()
    avatar_path = str(arguments.get("avatarPath") or arguments.get("avatar_path") or "").strip()
    expected_object: dict[str, Any] = {}
    if target is not None:
        if not isinstance(target, dict) or target.get("schema") != "vrcforge.execution_target.v1":
            raise PrefabUnpackPreviewError("A resolved live executionTarget is required for prefab preview.")
        bound_project = str((target.get("project") or {}).get("root") or "").strip()
        if not project or Path(project).resolve() != Path(bound_project).resolve():
            raise PrefabUnpackPreviewError("Prefab preview project differs from the bound project.")
        avatar = target.get("avatar") or {}
        avatar_path = str(avatar.get("exactHierarchyPath") or "").strip()
        if not avatar_path or (path != avatar_path and not path.startswith(avatar_path + "/")):
            raise PrefabUnpackPreviewError("Prefab target must be the exact bound Avatar or its descendant.")
        scene = target.get("scene") or {}
        absolute_scene = str(scene.get("absolutePath") or "").strip()
        try:
            scene_path = Path(absolute_scene).resolve().relative_to(Path(project).resolve()).as_posix()
        except ValueError as exc:
            raise PrefabUnpackPreviewError("The bound saved scene must belong to the selected project.") from exc
        if not scene_path.startswith("Assets/") or not scene_path.endswith(".unity"):
            raise PrefabUnpackPreviewError("A bound saved Assets scene is required for prefab preview.")
        request["expectedScenePath"] = scene_path
        obj = target.get("object") or {}
        expected_object = obj if obj.get("exactHierarchyPath") == path else avatar if path == avatar_path else {}
        if expected_object.get("globalObjectId"):
            request["expectedGlobalObjectId"] = expected_object["globalObjectId"]
    else:
        scene_path = str(arguments.get("scenePath") or arguments.get("scene_path") or "").strip()
        if scene_path:
            request["expectedScenePath"] = scene_path
        if arguments.get("globalObjectId") or arguments.get("global_object_id"):
            request["expectedGlobalObjectId"] = str(arguments.get("globalObjectId") or arguments.get("global_object_id")).strip()
    payload = invoke_preview(request)
    if not isinstance(payload, dict):
        raise PrefabUnpackPreviewError("Core prefab preview did not return an object.")
    # Preserve Core's own non-prefab/no-unpack rejection before parsing guards.
    # Authoritative preview transport may return the MCP envelope so its raw
    # error remains available. Reuse the transport-neutral contract parser to
    # read structuredContent/result/content text without replacing the
    # original raw payload kept on PrefabUnpackPreviewError.
    normalized = normalize_agent_tool_result(
        payload, fallback_summary="Core rejected the prefab preview.", write=False
    )
    if normalized.get("status") == "failed":
        message = str(normalized.get("summary") or "Core rejected the prefab preview.")
        raise PrefabUnpackPreviewError(message, payload)
    if (payload.get("action") != "unpack_prefab" or payload.get("preview") is not True
            or payload.get("gameObjectPath") != path or payload.get("unpackMode") != request["mode"]
            or (scene_path and payload.get("scenePath") != scene_path)):
        raise PrefabUnpackPreviewError("Core prefab preview does not match the selected object, mode and scene.", payload)
    resolved_scene_path = scene_path or str(payload.get("scenePath") or "").strip()
    global_id = payload.get("globalObjectId")
    guid = payload.get("prefabGuid")
    if (not isinstance(global_id, str) or not global_id.strip()
            or not isinstance(guid, str) or not re.fullmatch(r"[a-fA-F0-9]{32}", guid)):
        raise PrefabUnpackPreviewError("Core prefab preview is missing a stable prefab identity.", payload)
    if expected_object.get("globalObjectId") and global_id != expected_object["globalObjectId"]:
        raise PrefabUnpackPreviewError("Core prefab object identity differs from the bound target.", payload)
    try:
        dependency_hashes = normalize_asset_dependency_hashes(payload.get("assetDependencyHashes"))
    except ValueError as exc:
        raise PrefabUnpackPreviewError(
            "Core prefab preview is missing a complete asset dependency hash map.", payload
        ) from exc
    if not dependency_hashes:
        raise PrefabUnpackPreviewError("Core prefab preview has no asset dependency hashes.", payload)
    scene_revision = payload.get("sceneRevision")
    scene_epoch = payload.get("sceneRevisionEpoch")
    scene_lifetime = payload.get("sceneLifetime")
    if (type(scene_revision) is not int or not 0 <= scene_revision <= 9_223_372_036_854_775_807
            or not all(isinstance(token, str) and _SCENE_TOKEN.fullmatch(token)
                       for token in (scene_epoch, scene_lifetime))):
        raise PrefabUnpackPreviewError("Core prefab preview is missing a valid scene revision.", payload)
    guards = {"expectedGlobalObjectId": global_id, "expectedPrefabGuid": guid,
              "expectedScenePath": resolved_scene_path,
              "expectedAssetDependencyHashes": dependency_hashes,
              "expectedSceneRevision": scene_revision,
              "expectedSceneRevisionEpoch": scene_epoch,
              "expectedSceneLifetime": scene_lifetime}
    for key, value in guards.items():
        if key not in arguments:
            continue
        if key == "expectedAssetDependencyHashes":
            try:
                existing = normalize_asset_dependency_hashes(arguments[key])
            except ValueError as exc:
                raise PrefabUnpackPreviewError(f"Prefab preview drifted from {key}.", payload) from exc
            if existing != value:
                raise PrefabUnpackPreviewError(f"Prefab preview drifted from {key}.", payload)
            continue
        if type(arguments[key]) is not type(value) or arguments[key] != value:
            raise PrefabUnpackPreviewError(f"Prefab preview drifted from {key}.", payload)
    arguments.update(guards)
    arguments.update({"gameObjectPath": path, "mode": request["mode"], "preview": False})
    return arguments, {"ok": True, **deepcopy(payload)}
