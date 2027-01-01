"""Bind proven scene-only workflow writes to one freshly revalidated scene."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable
from execution_target import is_lexical_path_within, is_untitled_scene_identity, lexical_abspath, same_lexical_path, scene_identity_matches
from prepared_unity_execution import build_prepared_execution_plan, prepared_evidence


def _targets_match_identity(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if left.get("scope") != right.get("scope"):
        return False
    for group in ("project", "editor", "avatar", "object", "component"):
        if (left.get(group) or None) != (right.get(group) or None):
            return False
    return scene_identity_matches(left.get("scene"), right.get("scene"))


_CORE_TOOLS = {
    "vrcforge_setup_outfit": "vrc_setup_outfit",
    "vrcforge_instantiate_prefab": "vrc_instantiate_prefab",
    "vrcforge_unpack_prefab": "vrc_unpack_prefab",
    "vrcforge_create_gameobject": "vrc_create_gameobject",
    "vrcforge_set_gameobject_active": "vrc_set_gameobject_active",
    "vrcforge_set_gameobject_layer": "vrc_set_gameobject_layer",
    "vrcforge_add_modular_avatar_component": "vrc_add_modular_avatar_component",
    "vrcforge_create_component_feature": "vrc_create_component_feature",
    "vrcforge_rename_gameobject": "vrc_rename_gameobject",
    "vrcforge_reparent_gameobject": "vrc_reparent_gameobject",
    "vrcforge_delete_gameobject": "vrc_delete_gameobject",
    "vrcforge_duplicate_scene_object": "vrc_duplicate_scene_object",
}


def prepare_add_outfit_checkpoint(project_root: Path, arguments: dict[str, Any], *, discover, prepare) -> dict[str, Any]:
    """Bind a sealed scene-only Add Outfit installation to its one saved scene."""
    def reject(message):
        return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                "error": message, "mutationStarted": False, "saved": False}
    try:
        evidence = prepared_evidence(arguments)
        calls = build_prepared_execution_plan(arguments)
        unpack = evidence.get("unpackPrefab") is True
        setup = evidence.get("setupOutfit") is True
        continuation_tools = []
        if unpack:
            continuation_tools.append("vrc_unpack_prefab")
        if setup:
            continuation_tools.append("vrc_setup_outfit")
        expected_tools = ["vrc_instantiate_prefab", *continuation_tools]
        if (evidence.get("schema") != "vrcforge.prepared-add-outfit.v1"
                or evidence.get("manageWardrobe") is not False
                or type(evidence.get("setupOutfit")) is not bool
                or type(evidence.get("unpackPrefab")) is not bool
                or [call[0] for call in calls] != expected_tools):
            raise ValueError("This Add Outfit plan has no proven scene-only installation footprint.")
        facts = evidence["readFacts"]
        asset, owner, parent = facts["asset"], facts["avatar"], facts["parent"]
        project = evidence["projectIdentity"]["projectPath"]
        if not same_lexical_path(project, project_root):
            raise ValueError("The sealed installation belongs to a different Unity project.")
        target = arguments.get("executionTarget")
        if (not isinstance(target, dict) or target.get("schema") != "vrcforge.execution_target.v1"
                or any(not isinstance(target.get(key), dict) for key in ("project", "editor", "scene", "avatar"))):
            avatar_id = owner.get("globalObjectId")
            parent_id = parent.get("globalObjectId")
            if not avatar_id or not parent_id:
                raise ValueError("The sealed installation has no exact Avatar and parent identity.")
            query = {
                "projectPath": str(project_root), "scope": "avatar" if avatar_id == parent_id else "object",
                "avatarGlobalObjectId": avatar_id,
            }
            if parent_id != avatar_id:
                query["objectGlobalObjectId"] = parent_id
            live = discover(query)
            targets = live.get("targets") if live.get("ok") is True else None
            if not isinstance(targets, list) or len(targets) != 1 or not isinstance(targets[0], dict):
                raise ValueError("Unity could not resolve the sealed Add Outfit Avatar and parent in one open scene.")
            target = targets[0]
            fresh_discovery = discover
            discover = lambda request: live if request == query else fresh_discovery(request)
        avatar = target["avatar"]
        scene = target["scene"]
        bound_parent = target["object"] if target.get("scope") in {"object", "component"} else avatar
        name = evidence["outfitName"]
        if not _hierarchy_path(name) or "/" in name or facts["outfitPath"] != parent["gameObjectPath"] + "/" + name:
            raise ValueError(
                f"Outfit destination {facts['outfitPath']!r} does not match "
                f"parent {parent['gameObjectPath']!r} and name {name!r}."
            )
        if facts["outfitPath"] in parent["children"]:
            raise ValueError(f"Outfit destination {facts['outfitPath']!r} already exists in the prepared hierarchy.")
        if owner["globalObjectId"] != avatar["globalObjectId"] or owner["gameObjectPath"] != avatar["exactHierarchyPath"]:
            raise ValueError(
                f"Prepared Avatar {owner['gameObjectPath']!r} ({owner['globalObjectId']}) differs from "
                f"bound Avatar {avatar['exactHierarchyPath']!r} ({avatar['globalObjectId']})."
            )
        if owner["scenePath"] != scene["assetPath"] or parent["scenePath"] != scene["assetPath"]:
            raise ValueError(
                f"Prepared Avatar scene {owner['scenePath']!r} and parent scene {parent['scenePath']!r} "
                f"must match bound scene {scene['assetPath']!r}."
            )
        if parent["globalObjectId"] != bound_parent["globalObjectId"]:
            raise ValueError(f"Prepared parent ID {parent['globalObjectId']!r} differs from bound parent ID {bound_parent['globalObjectId']!r}.")
        # Preparation already read Unity's prefab classification; a Model Prefab can have a model-file extension.
        if not asset["assetPath"].startswith("Assets/") or ".." in Path(asset["assetPath"]).parts:
            raise ValueError(f"Invalid project asset path for the prepared outfit: {asset['assetPath']!r}.")
        if len(asset["guid"]) != 32 or any(c not in "0123456789abcdef" for c in asset["guid"]):
            raise ValueError(f"Invalid asset GUID for the prepared outfit {asset['assetPath']!r}.")
        instantiate = dict(calls[0][1])
        instantiate.pop("expectedAssetDependencyHash", None)
        expected_instantiate = {
            "projectPath": project, "assetPath": asset["assetPath"], "guid": asset["guid"],
            "parentPath": parent["gameObjectPath"], "name": name,
            "worldPositionStays": instantiate["worldPositionStays"],
            "expectedPrefabGuid": asset["guid"],
            "expectedScenePath": scene["assetPath"], "expectedParentGlobalObjectId": parent["globalObjectId"],
            "expectedResultPath": facts["outfitPath"], "preview": False,
        }
        if type(instantiate.get("worldPositionStays")) is not bool or instantiate != expected_instantiate:
            raise ValueError("The sealed installation calls do not match their exact scene-only effects.")
        if setup and (
            not isinstance(calls[-1][1].get("saveScene"), bool)
            or calls[-1][1] != {
                "projectPath": project, "avatarPath": owner["gameObjectPath"],
                "outfitPath": facts["outfitPath"], "preview": False,
                "saveScene": calls[-1][1]["saveScene"],
                "targetGlobalObjectId": "",
            }
        ):
            raise ValueError("The sealed installation calls do not match their exact scene-only effects.")
        if unpack:
            unpack_tool, unpack_request = calls[1]
            unpack_request = dict(unpack_request)
            unpack_request.pop("expectedAssetDependencyHash", None)
            if unpack_tool != "vrc_unpack_prefab" or unpack_request != {
                "projectPath": project, "gameObjectPath": facts["outfitPath"],
                "expectedPrefabGuid": asset["guid"],
                "expectedScenePath": scene["assetPath"],
                "mode": unpack_request.get("mode"), "preview": False,
                "targetGlobalObjectId": "",
            } or unpack_request.get("mode") not in {"outermost", "completely"}:
                raise ValueError("The sealed unpack call does not continue the exact instantiated prefab in its bound scene.")
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
        return reject(str(exc))
    result = prepare_scene_workflow_checkpoint(
        project_root, {"executionTarget": target}, checkpoint_target="vrcforge_instantiate_prefab",
        build_plan=lambda _tool, _args: [calls[0]], discover=discover, prepare=prepare,
    )
    if result.get("ok") is True:
        result["archiveScopeReason"] = "revalidated_scene_only_add_outfit_owner"
    return result


def prepare_scene_workflow_checkpoint(
    project_root: Path,
    arguments: dict[str, Any],
    *,
    checkpoint_target: str,
    build_plan: Callable[[str, dict[str, Any]], list[tuple[str, dict[str, Any]]]],
    discover: Callable[[dict[str, Any]], dict[str, Any]],
    prepare: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Prepare one exact saved-scene checkpoint without trusting caller footprints."""

    def reject(message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "blocking": True,
            "code": "checkpoint_scope_unresolved",
            "error": message,
            "mutationStarted": False,
            "saved": False,
        }

    expected_core_tool = _CORE_TOOLS.get(checkpoint_target)
    if expected_core_tool is None:
        return reject("This write is not a proven scene-only workflow.")

    try:
        calls = build_plan(checkpoint_target, arguments)
    except Exception as exc:
        return reject(f"The approved scene workflow plan is invalid: {exc}")
    if (
        not isinstance(calls, list)
        or len(calls) != 1
        or not isinstance(calls[0], tuple)
        or len(calls[0]) != 2
        or calls[0][0] != expected_core_tool
        or not isinstance(calls[0][1], dict)
    ):
        return reject("The approved workflow must contain exactly one matching Core scene call.")
    request = calls[0][1]
    target = arguments.get("executionTarget")
    live = None
    if target is None:
        object_id = request.get("targetGlobalObjectId") or request.get("globalObjectId")
        if not object_id:
            scene_path = str(arguments.get("scenePath") or arguments.get("scene_path") or "").strip()
            if (scene_path.startswith("Assets/") and scene_path.lower().endswith(".unity")
                    and "\\" not in scene_path and all(part not in {"", ".", ".."} for part in scene_path.split("/"))):
                return prepare(project_root, checkpoint_files=[scene_path])
            return prepare(project_root)
        try:
            live = discover({"projectPath": str(project_root), "scope": "object", "objectGlobalObjectId": object_id})
        except Exception as exc:
            return reject(f"Fresh scene identity discovery failed: {exc}")
        targets = live.get("targets")
        if (live.get("ok") is not True or not isinstance(targets, list) or len(targets) != 1
                or not isinstance(targets[0], dict) or targets[0].get("scope") != "object"
                or (targets[0].get("object") or {}).get("globalObjectId") != object_id):
            return reject("Unity could not resolve the approved object in one loaded scene.")
        target = targets[0]
    if not isinstance(target, dict) or target.get("schema") != "vrcforge.execution_target.v1":
        return reject("The approved write has no complete materialized ExecutionTarget.")
    scope = target.get("scope")
    project = target.get("project") if isinstance(target.get("project"), dict) else {}
    editor = target.get("editor") if isinstance(target.get("editor"), dict) else {}
    scene = target.get("scene") if isinstance(target.get("scene"), dict) else {}
    avatar = target.get("avatar") if isinstance(target.get("avatar"), dict) else {}
    obj = target.get("object") if isinstance(target.get("object"), dict) else {}
    component = target.get("component") if isinstance(target.get("component"), dict) else {}
    is_untitled = is_untitled_scene_identity(scene)
    scene_path = "" if is_untitled else scene.get("assetPath")
    absolute_scene_path = "" if is_untitled else scene.get("absolutePath")
    if is_untitled:
        valid_scene_path = True
        scene_within_project = True
    else:
        try:
            expected_absolute_scene_path = Path(lexical_abspath(Path(project_root) / str(scene_path)))
            target_absolute_scene_path = str(absolute_scene_path or "")
            if not is_lexical_path_within(expected_absolute_scene_path, project_root):
                raise ValueError("scene outside project")
            scene_within_project = same_lexical_path(target_absolute_scene_path, expected_absolute_scene_path)
        except (OSError, RuntimeError, ValueError):
            return reject("The approved write does not identify a scene inside the project.")
        valid_scene_path = (
            isinstance(scene_path, str)
            and scene_path.startswith("Assets/")
            and scene_path.lower().endswith(".unity")
            and "\\" not in scene_path
            and all(part not in {"", ".", ".."} for part in scene_path.split("/"))
        )
    target_project_root = str(project.get("root") or "")
    valid_identity = (
        scope in {"scene", "avatar", "object", "component"}
        and target.get("ambiguous") is not True
        and target.get("resolutionCandidateCount") in (None, 1)
        and same_lexical_path(target_project_root, project_root)
        and bool(project.get("projectId"))
        and type(editor.get("unityPid")) is int
        and editor.get("unityPid", 0) > 0
        and bool(editor.get("processStartTime"))
        and bool(editor.get("coreInstanceId"))
        and valid_scene_path
        and scene_within_project
        and bool(scene.get("guid"))
    )
    if not valid_identity:
        return reject("The approved write does not identify one complete loaded-scene session.")
    # An object being reparented into an Avatar is, by definition, outside
    # the Avatar before the write: Core discovery then reports avatar=null.
    # Require the Avatar section only when this target actually carries one;
    # scene and object identity stay strictly validated either way.
    if avatar and scope in {"avatar", "object", "component"} and (
        not avatar.get("globalObjectId") or not _hierarchy_path(avatar.get("exactHierarchyPath"))
    ):
        return reject("The approved write has no exact Avatar identity.")
    if scope in {"object", "component"} and (
        not obj.get("globalObjectId") or not _hierarchy_path(obj.get("exactHierarchyPath"))
    ):
        return reject("The approved write has no exact object identity.")
    if scope == "component" and (
        not component.get("globalObjectId") or not component.get("type")
    ):
        return reject("The approved write has no exact component identity.")

    if checkpoint_target == "vrcforge_create_component_feature":
        if (scope not in {"object", "component"}
                or request.get("scenePath") != scene_path
                or request.get("expectedSceneGuid") != scene.get("guid")
                or request.get("expectedHostObjectId") != obj.get("globalObjectId")
                or not same_lexical_path(request.get("expectedProjectPath"), project_root)):
            return reject("The frozen component feature call does not match its exact scene, project, and host identities.")
    archive_scene_path = scene_path
    if checkpoint_target == "vrcforge_duplicate_scene_object":
        # Copy's canonical request names the destination explicitly. Its sealed
        # preview and Core pre-mutation verification own both object identities;
        # checkpoint only chooses the loaded scene changed by the copy.
        destination_scene = request.get("targetParentScenePath")
        destination_parent = _hierarchy_path(request.get("targetParentPath"))
        destination_name = _hierarchy_path(request.get("targetName"))
        dest_is_untitled = isinstance(destination_scene, str) and (
            destination_scene == "" or destination_scene.startswith("untitled:")
        )
        valid_dest_scene = dest_is_untitled or (
            isinstance(destination_scene, str)
            and destination_scene.startswith("Assets/")
            and destination_scene.lower().endswith(".unity")
            and "\\" not in destination_scene
            and all(part not in {"", ".", ".."} for part in destination_scene.split("/"))
        )
        if (request.get("sourceScenePath") != scene_path
                or request.get("expectedSourceSceneGuid") != scene.get("guid")
                or not valid_dest_scene
                or not destination_parent or not destination_name or "/" in destination_name
                or request.get("expectedDestinationPath") != destination_parent + "/" + destination_name
                or not request.get("expectedTargetSceneGuid")
                or not request.get("expectedTargetParentObjectId")
                or request.get("preview") is not False or type(request.get("saveScene")) is not bool):
            return reject("Duplicate must preserve the preview-bound source and exact target parent/scene destination.")
        archive_scene_path = "" if dest_is_untitled else destination_scene
    selector_error = _selector_error(checkpoint_target, request, scope, avatar, obj, scene_path=scene_path, discover=discover, project_root=project_root)
    if selector_error:
        return reject(selector_error)

    query: dict[str, Any] = {"projectPath": str(project_root), "scope": scope}
    for section, query_key in (
        (avatar, "avatarGlobalObjectId"),
        (obj, "objectGlobalObjectId"),
        (component, "componentGlobalObjectId"),
    ):
        if section.get("globalObjectId"):
            query[query_key] = section["globalObjectId"]
    if component.get("type"):
        query["componentType"] = component["type"]
    if live is None:
        try:
            live = discover(query)
        except Exception as exc:
            return reject(f"Fresh scene identity discovery failed: {exc}")
    if live.get("ok") is False or live.get("success") is False:
        return {
            **live,
            "ok": False,
            "blocking": True,
            "mutationStarted": False,
            "saved": False,
        }
    targets = live.get("targets")
    if (live.get("ok") is not True or not isinstance(targets, list) or len(targets) != 1
            or not isinstance(targets[0], dict)
            or targets[0].get("ambiguous") is True
            or targets[0].get("resolutionCandidateCount") not in (None, 1)
            or not _targets_match_identity(targets[0], target)):
        return reject("The approved scene workflow identity changed before checkpointing.")

    from unity_mcp_core_client import get_cached_session_token

    if not archive_scene_path:
        prepared = prepare(project_root)
        if prepared.get("ok") is not True:
            return prepared
        session_token = str(
            prepared.get("sessionToken")
            or get_cached_session_token(project_root)
            or prepared.get("coreInstanceId")
            or editor.get("coreInstanceId")
            or ""
        )
        return {
            **prepared,
            "checkpointStrategy": "scene_precision",
            "executionTarget": target,
            "scenePath": "",
            "sceneGuid": str(scene.get("guid") or ""),
            "sessionToken": session_token,
            "coreInstanceId": session_token,
            "archiveAssetPaths": [],
            "archiveScopeReason": "revalidated_untitled_scene_in_memory",
        }
    prepared = prepare(project_root, checkpoint_files=[archive_scene_path])
    if prepared.get("ok") is not True:
        return prepared
    session_token = str(
        prepared.get("sessionToken")
        or get_cached_session_token(project_root)
        or prepared.get("coreInstanceId")
        or editor.get("coreInstanceId")
        or ""
    )
    return {
        **prepared,
        "checkpointStrategy": "scene_precision",
        "executionTarget": target,
        "scenePath": archive_scene_path,
        "sceneGuid": str(scene.get("guid") or ""),
        "sessionToken": session_token,
        "coreInstanceId": session_token,
        "archiveAssetPaths": [archive_scene_path],
        "archiveScopeReason": "revalidated_scene_only_workflow_owner",
    }


def _hierarchy_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        return ""
    return value if all(part not in {"", ".", ".."} for part in value.split("/")) else ""


def _selector_error(
    checkpoint_target: str,
    request: dict[str, Any],
    scope: str,
    avatar: dict[str, Any],
    obj: dict[str, Any],
    *,
    scene_path: str | None = None,
    discover=None,
    project_root: Path | None = None,
) -> str:
    from unity_execution_plans_scene import scene_object_selector_matches

    avatar_path = _hierarchy_path(avatar.get("exactHierarchyPath"))
    object_path = _hierarchy_path(obj.get("exactHierarchyPath"))
    exact_object = scene_object_selector_matches(request, obj, scene_path)
    if checkpoint_target == "vrcforge_add_modular_avatar_component":
        if (scope not in {"object", "component"}
                or not object_path or request.get("gameObjectPath") != object_path
                or not avatar_path or not (object_path == avatar_path or object_path.startswith(avatar_path + "/"))
                or request.get("avatarPath", avatar_path) != avatar_path
                or request.get("preview") is not False
                or type(request.get("saveScene")) is not bool):
            return "Modular Avatar configuration must select the exact freshly bound Avatar object."
        return ""
    if checkpoint_target == "vrcforge_create_component_feature":
        if (scope not in {"object", "component"}
                or not object_path
                or request.get("gameObjectPath") != object_path
                or request.get("preview") is not False):
            return "Component feature creation must select the exact bound host in one loaded scene."
        return ""
    if checkpoint_target == "vrcforge_set_gameobject_layer":
        layer = request.get("layer")
        if scope in {"object", "component"} and exact_object and type(layer) is int and 0 <= layer <= 31 and request.get("preview") is False:
            return ""
        return "Layer requires the exact bound scene object and a layer index from 0 to 31."
    if checkpoint_target == "vrcforge_set_gameobject_active":
        if "items" in request:
            items = request.get("items")
            if (scope not in {"avatar", "object", "component"}
                    or not isinstance(items, list) or not items
                    or not set(request) <= {"items", "editModePreview", "preview"}
                    or request.get("preview") is not False):
                return "Batch visibility must bind the Avatar or scene target with valid items."
            for item in items:
                if not isinstance(item, dict) or type(item.get("active")) is not bool:
                    return "Batch visibility items must each carry an explicit Boolean state."
                item_path = _hierarchy_path(item.get("gameObjectPath"))
                if avatar_path and item_path and not (item_path == avatar_path or item_path.startswith(avatar_path + "/")):
                    return "Batch visibility targets must stay inside the freshly bound Avatar."
                if item.get("scenePath") and scene_path and item["scenePath"] != scene_path:
                    return "Batch visibility items must belong to the freshly bound scene."
            return ""
        if (scope not in {"object", "component"}
                or not exact_object
                or (avatar_path and not (object_path == avatar_path or object_path.startswith(avatar_path + "/")))
                or not set(request) <= {"gameObjectPath", "globalObjectId", "scenePath", "active", "editModePreview", "preview"}
                or type(request.get("active")) is not bool or request.get("preview") is not False):
            return "Visibility must select one exact freshly bound scene object with an explicit Boolean state."
        return ""
    if checkpoint_target == "vrcforge_setup_outfit":
        outfit_path = _hierarchy_path(request.get("outfitPath"))
        if (
            not avatar_path
            or request.get("avatarPath") != avatar_path
            or not outfit_path
            or not outfit_path.startswith(avatar_path + "/")
            or (request.get("targetGlobalObjectId") and (
                request["targetGlobalObjectId"] != obj.get("globalObjectId") or object_path != outfit_path
            ))
        ):
            return "Setup Outfit must target one strict descendant of the bound Avatar."
        return ""
    if checkpoint_target == "vrcforge_delete_gameobject":
        # Deletion proves the object being removed, not a parent.
        selected = _hierarchy_path(request.get("gameObjectPath"))
        if scope in {"object", "component"} and exact_object:
            return ""
        if scope == "avatar" and not request.get("globalObjectId") and selected and avatar_path and selected.startswith(avatar_path + "/"):
            return ""
        return "Delete must select the exact freshly bound object or an Avatar descendant."
    if checkpoint_target == "vrcforge_rename_gameobject":
        if scope in {"object", "component"} and exact_object and _hierarchy_path(request.get("newName")):
            return ""
        return "Rename must select the exact freshly bound object with a non-empty new name."
    if checkpoint_target == "vrcforge_duplicate_scene_object":
        selected = _hierarchy_path(request.get("sourceObjectPath"))
        bound_path = object_path if scope in {"object", "component"} else avatar_path if scope == "avatar" else ""
        if selected and selected == bound_path:
            return ""
        return "Duplicate must select the exact freshly bound source object."
    if checkpoint_target == "vrcforge_reparent_gameobject":
        # The source is the object being changed. Core resolves the explicit
        # parent path (or scene root) and rejects cross-scene/cyclic parents
        # before mutation; neither operation requires a sole scene Avatar.
        new_parent = request.get("newParentPath")
        claimed_parent_scene = request.get("newParentScenePath")
        if (scope in {"object", "component"} and exact_object
                and (not claimed_parent_scene or (scene_path and claimed_parent_scene.replace("\\", "/").casefold() == scene_path.casefold()))
                and (request.get("newParentGlobalObjectId") or new_parent == "" or _hierarchy_path(new_parent))):
            return ""
        return "Reparent must select the exact bound source and a parent in the same scene, or omit the parent for the scene root."
    if checkpoint_target == "vrcforge_unpack_prefab":
        selected_path = _hierarchy_path(request.get("gameObjectPath"))
        if (not selected_path or selected_path != (object_path or avatar_path)
                or (request.get("targetGlobalObjectId") and request["targetGlobalObjectId"] != obj.get("globalObjectId"))):
            return "Unpack Prefab must select the exact freshly bound object."
        return ""
    if checkpoint_target == "vrcforge_instantiate_prefab" and scope == "scene":
        if request.get("parentPath") == "":
            return ""
        return "A scene-root prefab instance must target the exact bound scene without a parent."
    if checkpoint_target == "vrcforge_create_gameobject" and scope == "scene":
        if request.get("parentPath") == "":
            return ""
        return "A scene-root GameObject must target the exact bound scene without a parent."
    parent_path = _hierarchy_path(request.get("parentPath"))
    if not parent_path:
        return "Creating a scene object requires an exact non-empty bound parent."
    if scope in {"object", "component"} and parent_path == object_path:
        return ""
    if scope == "avatar" and parent_path == avatar_path:
        return ""
    return "The requested parent is outside the exact freshly bound Avatar or object."
