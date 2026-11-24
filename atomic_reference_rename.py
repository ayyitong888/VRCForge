from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any


RESULT_SCHEMA = "vrcforge.atomic_reference_rename.v1"
APPROVAL_PREVIEW_SCHEMA = "vrcforge.atomic_reference_rename_approval.v1"
TOOL_NAME = "vrc_atomic_reference_rename"

_COMMON_KEYS = {"operationKind", "scenePath", "avatarPath"}
_OBJECT_KEYS = {"targetObjectPath", "newName"}
_PARAMETER_KEYS = {"oldParameterName", "newParameterName"}
_CONTROL_KEYS = {"previewInstances", "preview", "saveScene", "previewTargetObjectId", "previewDefinitionAssetGuid"}
_GUID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
_PARAMETER_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_OBJECT_NAME_PATTERN = re.compile(r"^[^/\\\x00-\x1f]{1,128}$")
_OBJECT_REFERENCE_KINDS = {
    "hierarchy_object",
    "animation_binding",
    "avatar_mask_transform",
}
_PARAMETER_REFERENCE_KINDS = {
    "expression_parameter",
    "expression_menu_parameter",
    "animator_parameter",
    "animator_condition",
    "animator_state_parameter",
    "blend_tree_parameter",
    "state_behaviour_parameter",
    "contact_parameter",
    "physbone_parameter",
    "registered_component_parameter",
}
_REFERENCE_KINDS = _OBJECT_REFERENCE_KINDS | _PARAMETER_REFERENCE_KINDS
_MAX_ASSETS = 4096
_MAX_REFERENCES = 16384
_MAX_UNHANDLED_PREVIEW_FILES = 10
_PREVIEW_RESULT_KEYS = {
    "schema",
    "ok",
    "preview",
    "verified",
    "changed",
    "saved",
    "mutationCount",
    "projectPath",
    "operation",
    "scene",
    "avatar",
    "target",
    "scan",
    "assets",
    "references",
    "unhandledFileCount",
    "unhandledFiles",
}


class AtomicReferenceRenameError(ValueError):
    pass


def build_wrapper_arguments(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise AtomicReferenceRenameError("Atomic rename parameters are required.")
    nested = params.get("arguments")
    if not isinstance(nested, dict):
        nested = params.get("params")
    if not isinstance(nested, dict):
        allowed = _COMMON_KEYS | _OBJECT_KEYS | _PARAMETER_KEYS | _CONTROL_KEYS
        nested = {key: deepcopy(value) for key, value in params.items() if key in allowed}
    normalized = normalize_request(_without_expected(nested))
    return {
        "projectPath": deepcopy(params.get("projectPath")),
        "toolName": TOOL_NAME,
        "arguments": normalized,
    }


def build_preview_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    normalized = normalize_request(_without_expected(arguments))
    normalized["preview"] = True
    normalized["saveScene"] = False
    return normalized


def normalize_request(arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise AtomicReferenceRenameError("Atomic rename arguments are required.")
    operation_kind = _choice(
        arguments.get("operationKind"),
        label="operationKind",
        choices={"game_object", "parameter"},
    )
    operation_keys = _OBJECT_KEYS if operation_kind == "game_object" else _PARAMETER_KEYS
    allowed = _COMMON_KEYS | operation_keys | _CONTROL_KEYS
    if any(key not in allowed for key in arguments):
        raise AtomicReferenceRenameError("Atomic rename arguments contain unsupported fields.")
    if any(key not in arguments for key in _COMMON_KEYS | operation_keys):
        raise AtomicReferenceRenameError("Atomic rename arguments are incomplete.")

    normalized: dict[str, Any] = {
        "operationKind": operation_kind,
        "scenePath": _safe_asset_path(arguments.get("scenePath"), suffix=".unity"),
        "avatarPath": _safe_hierarchy_path(arguments.get("avatarPath"), label="avatarPath"),
    }
    if operation_kind == "game_object":
        target_path = _safe_hierarchy_path(
            arguments.get("targetObjectPath"),
            label="targetObjectPath",
        )
        avatar_path = normalized["avatarPath"]
        if target_path == avatar_path or not target_path.startswith(f"{avatar_path}/"):
            raise AtomicReferenceRenameError("The object target must be below the selected avatar.")
        new_name = _object_name(arguments.get("newName"))
        if target_path.rsplit("/", 1)[-1] == new_name:
            raise AtomicReferenceRenameError("The object name is unchanged.")
        normalized.update({"targetObjectPath": target_path, "newName": new_name})
        return normalized

    old_name = _parameter_name(arguments.get("oldParameterName"), label="oldParameterName")
    new_name = _parameter_name(arguments.get("newParameterName"), label="newParameterName")
    if old_name == new_name:
        raise AtomicReferenceRenameError("The parameter name is unchanged.")
    normalized.update({"oldParameterName": old_name, "newParameterName": new_name})
    return normalized


def bind_authoritative_preview(
    wrapper_arguments: dict[str, Any],
    payload: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(wrapper_arguments, dict):
        raise AtomicReferenceRenameError("Atomic rename wrapper arguments are required.")
    if wrapper_arguments.get("toolName", TOOL_NAME) != TOOL_NAME:
        raise AtomicReferenceRenameError("Atomic rename tool name is invalid.")
    nested = wrapper_arguments.get("arguments")
    if not isinstance(nested, dict):
        nested = wrapper_arguments.get("params")
    requested = normalize_request(_without_expected(nested))
    project_path = _canonical_project_path(wrapper_arguments.get("projectPath"))

    result = _require_dict(payload, "preview result")
    if set(result) != _PREVIEW_RESULT_KEYS or result.get("schema") != RESULT_SCHEMA:
        raise AtomicReferenceRenameError("Atomic rename preview result shape is invalid.")
    for key, expected in (("ok", True), ("preview", True), ("verified", True)):
        if result.get(key) is not expected:
            raise AtomicReferenceRenameError(f"Atomic rename preview {key} is invalid.")
    for key in ("changed", "saved"):
        if _strict_bool(result.get(key), label=key):
            raise AtomicReferenceRenameError(f"Atomic rename preview reported {key}.")
    if _bounded_int(result.get("mutationCount"), label="mutationCount", minimum=0, maximum=0) != 0:
        raise AtomicReferenceRenameError("Atomic rename preview reported a mutation.")
    actual_project = _canonical_project_path(result.get("projectPath"))
    if os.path.normcase(actual_project) != os.path.normcase(project_path):
        raise AtomicReferenceRenameError("Atomic rename preview changed the selected project.")

    operation = _canonical_operation(result.get("operation"), requested)
    scene = _canonical_scene(result.get("scene"), requested["scenePath"])
    avatar = _canonical_avatar(result.get("avatar"), requested["avatarPath"])
    target = _canonical_target(result.get("target"), requested)
    scan = _canonical_scan(result.get("scan"))
    assets = _canonical_assets(result.get("assets"))
    references = _canonical_references(result.get("references"), requested)
    unhandled_file_count, unhandled_files = _canonical_unhandled(
        result.get("unhandledFileCount"),
        result.get("unhandledFiles"),
    )
    if scan["assetCount"] != len(assets):
        raise AtomicReferenceRenameError("Atomic rename asset inventory count drifted.")
    if scan["knownReferenceCount"] != len(references):
        raise AtomicReferenceRenameError("Atomic rename reference count drifted.")
    reference_counts_by_asset: dict[str, int] = {}
    for reference in references:
        asset_path = reference["assetPath"]
        reference_counts_by_asset[asset_path] = reference_counts_by_asset.get(asset_path, 0) + 1
    asset_counts = {asset["assetPath"]: asset["mutationCount"] for asset in assets}
    if asset_counts != reference_counts_by_asset:
        raise AtomicReferenceRenameError("Atomic rename asset coverage drifted.")

    canonical_nested = deepcopy(requested)
    if requested["operationKind"] == "game_object":
        canonical_nested["previewTargetObjectId"] = target["objectId"]
        if "previewInstances" in target:
            canonical_nested["previewInstances"] = target["previewInstances"]
    else:
        canonical_nested["previewDefinitionAssetGuid"] = target["definitionAssetGuid"]
    canonical_nested.update(
        {
            "preview": False,
            "saveScene": True,
            "expectedProjectPath": project_path,
            "expectedSceneGuid": scene["guid"],
            "expectedAvatarObjectId": avatar["objectId"],
        }
    )
    canonical_wrapper = {
        "projectPath": project_path,
        "toolName": TOOL_NAME,
        "arguments": canonical_nested,
    }

    approval = {
        "schema": APPROVAL_PREVIEW_SCHEMA,
        "toolName": TOOL_NAME,
        "projectPath": project_path,
        "operation": operation,
        "target": target,
        "scene": scene,
        "avatar": avatar,
        "scan": scan,
        "assets": deepcopy(assets),
        "assetCount": len(assets),
        "referenceCount": len(references),
        "referenceCountsByKind": _reference_counts(references),
        "unhandledFileCount": unhandled_file_count,
        "unhandledFiles": unhandled_files,
        "mutationCount": len(references),
        "rollbackRequired": True,
    }
    return canonical_wrapper, approval


def validate_apply_result(
    wrapper_arguments: dict[str, Any],
    payload: Any,
) -> dict[str, Any]:
    if not isinstance(wrapper_arguments, dict):
        raise AtomicReferenceRenameError("Atomic rename wrapper arguments are required.")
    if wrapper_arguments.get("toolName") != TOOL_NAME:
        raise AtomicReferenceRenameError("Atomic rename tool name is invalid.")
    nested = wrapper_arguments.get("arguments")
    if not isinstance(nested, dict):
        raise AtomicReferenceRenameError("Atomic rename apply arguments are required.")
    requested = normalize_request(_without_expected(nested))
    if nested.get("preview") is not False or nested.get("saveScene") is not True:
        raise AtomicReferenceRenameError("Atomic rename apply controls are invalid.")
    project_path = _canonical_project_path(wrapper_arguments.get("projectPath"))
    expected_project = _canonical_project_path(nested.get("expectedProjectPath"))
    if os.path.normcase(project_path) != os.path.normcase(expected_project):
        raise AtomicReferenceRenameError("Atomic rename apply project binding is invalid.")

    expected_scene_guid = (
        _lower_hex(nested.get("expectedSceneGuid"), label="expectedSceneGuid", pattern=_GUID_PATTERN)
        if nested.get("expectedSceneGuid") not in (None, "")
        else ""
    )
    expected_avatar_id = (
        _global_object_id(nested.get("expectedAvatarObjectId"), label="expectedAvatarObjectId")
        if nested.get("expectedAvatarObjectId") not in (None, "")
        else ""
    )

    result = _require_dict(payload, "apply result")
    result_keys = {
        "schema",
        "ok",
        "preview",
        "verified",
        "changed",
        "saved",
        "mutationCount",
        "projectPath",
        "operation",
        "scene",
        "avatar",
        "target",
        "assets",
        "references",
        "unhandledFileCount",
        "unhandledFiles",
        "readback",
        "readbackExact",
        "checkpointRestoreRequired",
    }
    if set(result) != result_keys or result.get("schema") != RESULT_SCHEMA:
        raise AtomicReferenceRenameError("Atomic rename apply result shape is invalid.")
    for key, value in (
        ("ok", True),
        ("preview", False),
        ("verified", True),
        ("changed", True),
        ("saved", True),
        ("readbackExact", True),
        ("checkpointRestoreRequired", False),
    ):
        if _strict_bool(result.get(key), label=key) is not value:
            raise AtomicReferenceRenameError(f"Atomic rename apply {key} is invalid.")
    actual_project = _canonical_project_path(result.get("projectPath"))
    if os.path.normcase(actual_project) != os.path.normcase(project_path):
        raise AtomicReferenceRenameError("Atomic rename apply changed the selected project.")

    operation = _canonical_operation(result.get("operation"), requested)
    scene = _canonical_scene(result.get("scene"), requested["scenePath"])
    if expected_scene_guid and scene["guid"] != expected_scene_guid:
        raise AtomicReferenceRenameError("Atomic rename apply scene GUID drifted.")
    avatar = _canonical_avatar(result.get("avatar"), requested["avatarPath"])
    if expected_avatar_id and avatar["objectId"] != expected_avatar_id:
        raise AtomicReferenceRenameError("Atomic rename apply avatar drifted.")
    target = _canonical_target(result.get("target"), requested)
    assets = _canonical_assets(result.get("assets"))
    references = _canonical_references(result.get("references"), requested)
    unhandled_file_count, unhandled_files = _canonical_unhandled(
        result.get("unhandledFileCount"),
        result.get("unhandledFiles"),
    )
    mutation_count = _bounded_int(
        result.get("mutationCount"),
        label="mutationCount",
        minimum=1,
        maximum=_MAX_REFERENCES,
    )
    if mutation_count != len(references):
        raise AtomicReferenceRenameError("Atomic rename apply mutation count drifted.")

    readback = _canonical_apply_readback(
        result.get("readback"),
        requested=requested,
        operation=operation,
        avatar=avatar,
        target=target,
        references=references,
        apply_scene=scene,
    )
    return {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "preview": False,
        "verified": True,
        "changed": True,
        "saved": True,
        "mutationCount": mutation_count,
        "projectPath": actual_project,
        "operation": operation,
        "scene": scene,
        "avatar": avatar,
        "target": target,
        "assets": assets,
        "references": references,
        "unhandledFileCount": unhandled_file_count,
        "unhandledFiles": unhandled_files,
        "readback": readback,
        "readbackExact": True,
        "checkpointRestoreRequired": False,
    }


def validate_authoritative_apply_result(
    approved_arguments: dict[str, Any],
    payload: Any,
) -> dict[str, Any]:
    nested = _require_dict(approved_arguments, "approved arguments")
    project_path = _canonical_project_path(nested.get("expectedProjectPath"))
    return validate_apply_result(
        {
            "projectPath": project_path,
            "toolName": TOOL_NAME,
            "arguments": deepcopy(nested),
        },
        payload,
    )


def _reverse_request(requested: dict[str, Any]) -> dict[str, Any]:
    if requested["operationKind"] == "game_object":
        return normalize_request(
            {
                "operationKind": "game_object",
                "scenePath": requested["scenePath"],
                "avatarPath": requested["avatarPath"],
                "targetObjectPath": _renamed_object_path(
                    requested["targetObjectPath"], requested["newName"]
                ),
                "newName": requested["targetObjectPath"].rsplit("/", 1)[-1],
            }
        )
    return normalize_request(
        {
            "operationKind": "parameter",
            "scenePath": requested["scenePath"],
            "avatarPath": requested["avatarPath"],
            "oldParameterName": requested["newParameterName"],
            "newParameterName": requested["oldParameterName"],
        }
    )


def _canonical_apply_readback(
    value: Any,
    *,
    requested: dict[str, Any],
    operation: dict[str, str],
    avatar: dict[str, str],
    target: dict[str, str],
    references: list[dict[str, str]],
    apply_scene: dict[str, Any],
) -> dict[str, Any]:
    readback = _require_dict(value, "apply readback")
    expected_keys = {
        "operation",
        "scene",
        "avatar",
        "target",
        "scan",
        "assets",
        "references",
        "unhandledFileCount",
        "unhandledFiles",
    }
    if set(readback) != expected_keys:
        raise AtomicReferenceRenameError("Atomic rename apply readback shape is invalid.")
    reverse_requested = _reverse_request(requested)
    reverse_op = _canonical_operation(readback.get("operation"), reverse_requested)
    if reverse_op != {"kind": operation["kind"], "before": operation["after"], "after": operation["before"]}:
        raise AtomicReferenceRenameError("Atomic rename readback operation does not reverse the apply.")
    reverse_scene = _canonical_scene(readback.get("scene"), requested["scenePath"])
    if reverse_scene["guid"] != apply_scene["guid"]:
        raise AtomicReferenceRenameError("Atomic rename readback scene GUID drifted.")
    reverse_avatar = _canonical_avatar(readback.get("avatar"), requested["avatarPath"])
    if reverse_avatar != avatar:
        raise AtomicReferenceRenameError("Atomic rename readback avatar drifted.")
    reverse_target = _canonical_target(readback.get("target"), reverse_requested)
    if requested["operationKind"] == "game_object":
        if (
            reverse_target["objectId"] != target["objectId"]
            or reverse_target["parentObjectId"] != target["parentObjectId"]
            or reverse_target["objectPath"] != target["newObjectPath"]
        ):
            raise AtomicReferenceRenameError("Atomic rename readback target object drifted.")
    elif reverse_target["definitionAssetGuid"] != target["definitionAssetGuid"]:
        raise AtomicReferenceRenameError("Atomic rename readback target parameter drifted.")

    reverse_scan = _canonical_scan(readback.get("scan"))
    reverse_assets = _canonical_assets(readback.get("assets"))
    reverse_references = _canonical_references(readback.get("references"), reverse_requested)
    reverse_unhandled_count, reverse_unhandled_files = _canonical_unhandled(
        readback.get("unhandledFileCount"),
        readback.get("unhandledFiles"),
    )

    reverse_by_key = {
        (item["kind"], item["assetPath"], item["objectId"], item["propertyPath"]): item
        for item in reverse_references
    }
    for ref in references:
        key = (ref["kind"], ref["assetPath"], ref["objectId"], ref["propertyPath"])
        actual = reverse_by_key.get(key)
        if actual is None or actual["before"] != ref["after"] or actual["after"] != ref["before"]:
            raise AtomicReferenceRenameError("Atomic rename readback reference value drifted.")

    return {
        "operation": reverse_op,
        "scene": reverse_scene,
        "avatar": reverse_avatar,
        "target": reverse_target,
        "scan": reverse_scan,
        "assets": reverse_assets,
        "references": reverse_references,
        "unhandledFileCount": reverse_unhandled_count,
        "unhandledFiles": reverse_unhandled_files,
    }


def _canonical_operation(value: Any, requested: dict[str, Any]) -> dict[str, str]:
    operation = _require_dict(value, "operation")
    if set(operation) != {"kind", "before", "after"}:
        raise AtomicReferenceRenameError("Atomic rename operation shape is invalid.")
    kind = _choice(operation.get("kind"), label="operation kind", choices={"game_object", "parameter"})
    before = _bounded_text(operation.get("before"), label="operation before", maximum=512)
    after = _bounded_text(operation.get("after"), label="operation after", maximum=512)
    if kind != requested["operationKind"]:
        raise AtomicReferenceRenameError("Atomic rename operation kind drifted.")
    if kind == "game_object":
        expected_before = requested["targetObjectPath"]
        expected_after = _renamed_object_path(expected_before, requested["newName"])
    else:
        expected_before = requested["oldParameterName"]
        expected_after = requested["newParameterName"]
    if before != expected_before or after != expected_after:
        raise AtomicReferenceRenameError("Atomic rename operation values drifted.")
    return {"kind": kind, "before": before, "after": after}


def _canonical_scene(value: Any, requested_path: str) -> dict[str, Any]:
    scene = _require_dict(value, "scene")
    expected_keys = {
        "path",
        "guid",
        "handle",
        "dirtyBefore",
        "dirtyAfter",
    }
    if set(scene) != expected_keys:
        raise AtomicReferenceRenameError("Atomic rename scene receipt shape is invalid.")
    canonical = {
        "path": _safe_asset_path(scene.get("path"), suffix=".unity"),
        "guid": _lower_hex(scene.get("guid"), label="scene guid", pattern=_GUID_PATTERN),
        "handle": _nonzero_int32(scene.get("handle"), label="scene handle"),
        "dirtyBefore": _strict_bool(scene.get("dirtyBefore"), label="scene dirtyBefore"),
        "dirtyAfter": _strict_bool(scene.get("dirtyAfter"), label="scene dirtyAfter"),
    }
    if canonical["path"] != requested_path:
        raise AtomicReferenceRenameError("Atomic rename scene path drifted.")
    return canonical


def _canonical_avatar(value: Any, requested_path: str) -> dict[str, str]:
    avatar = _require_dict(value, "avatar")
    if set(avatar) != {"path", "objectId", "descriptorType"}:
        raise AtomicReferenceRenameError("Atomic rename avatar receipt shape is invalid.")
    path = _safe_hierarchy_path(avatar.get("path"), label="avatar path")
    if path != requested_path:
        raise AtomicReferenceRenameError("Atomic rename avatar path drifted.")
    descriptor_type = _bounded_text(avatar.get("descriptorType"), label="descriptor type", maximum=256)
    if descriptor_type != "VRC.SDK3.Avatars.Components.VRCAvatarDescriptor":
        raise AtomicReferenceRenameError("Atomic rename avatar descriptor type is invalid.")
    return {
        "path": path,
        "objectId": _global_object_id(avatar.get("objectId"), label="avatar object id"),
        "descriptorType": descriptor_type,
    }


def _canonical_target(value: Any, requested: dict[str, Any]) -> dict[str, str]:
    target = _require_dict(value, "target")
    kind = requested["operationKind"]
    if kind == "game_object":
        expected_keys = {"kind", "objectPath", "objectId", "parentObjectId", "newObjectPath"}
    else:
        expected_keys = {"kind", "oldParameterName", "newParameterName", "definitionAssetGuid"}
    if set(target) - ({"previewInstances"} if kind == "game_object" else set()) != expected_keys or target.get("kind") != kind:
        raise AtomicReferenceRenameError("Atomic rename target receipt shape is invalid.")
    if kind == "game_object":
        object_path = _safe_hierarchy_path(target.get("objectPath"), label="target object path")
        new_path = _safe_hierarchy_path(target.get("newObjectPath"), label="new object path")
        if object_path != requested["targetObjectPath"] or new_path != _renamed_object_path(object_path, requested["newName"]):
            raise AtomicReferenceRenameError("Atomic rename object target drifted.")
        return {
            "kind": kind,
            "objectPath": object_path,
            **({"previewInstances": deepcopy(target["previewInstances"])} if "previewInstances" in target else {}),
            "objectId": _global_object_id(target.get("objectId"), label="target object id"),
            "parentObjectId": _global_object_id(target.get("parentObjectId"), label="parent object id"),
            "newObjectPath": new_path,
        }
    old_name = _parameter_name(target.get("oldParameterName"), label="oldParameterName")
    new_name = _parameter_name(target.get("newParameterName"), label="newParameterName")
    if old_name != requested["oldParameterName"] or new_name != requested["newParameterName"]:
        raise AtomicReferenceRenameError("Atomic rename parameter target drifted.")
    return {
        "kind": kind,
        "oldParameterName": old_name,
        "newParameterName": new_name,
        "definitionAssetGuid": _lower_hex(target.get("definitionAssetGuid"), label="definition asset guid", pattern=_GUID_PATTERN),
    }


def _canonical_scan(value: Any) -> dict[str, Any]:
    scan = _require_dict(value, "scan")
    expected = {
        "objectCount",
        "assetCount",
        "knownReferenceCount",
        "unknownReferenceCount",
        "unresolvedReferenceCount",
        "unhandledFileCount",
        "unhandledFiles",
    }
    if set(scan) != expected:
        raise AtomicReferenceRenameError("Atomic rename scan receipt shape is invalid.")
    unhandled_count, unhandled_files = _canonical_unhandled(
        scan.get("unhandledFileCount"),
        scan.get("unhandledFiles"),
    )
    return {
        "objectCount": _bounded_int(scan.get("objectCount"), label="objectCount", minimum=1, maximum=1_000_000),
        "assetCount": _bounded_int(scan.get("assetCount"), label="assetCount", minimum=1, maximum=_MAX_ASSETS),
        "knownReferenceCount": _bounded_int(scan.get("knownReferenceCount"), label="knownReferenceCount", minimum=1, maximum=_MAX_REFERENCES),
        "unknownReferenceCount": _bounded_int(scan.get("unknownReferenceCount"), label="unknownReferenceCount", minimum=0, maximum=1_000_000),
        "unresolvedReferenceCount": _bounded_int(scan.get("unresolvedReferenceCount"), label="unresolvedReferenceCount", minimum=0, maximum=_MAX_REFERENCES),
        "unhandledFileCount": unhandled_count,
        "unhandledFiles": unhandled_files,
    }


def _canonical_unhandled(raw_count: Any, raw_files: Any) -> tuple[int, list[str]]:
    count = _bounded_int(raw_count, label="unhandledFileCount", minimum=0, maximum=1_000_000)
    if not isinstance(raw_files, list) or len(raw_files) > _MAX_UNHANDLED_PREVIEW_FILES or len(raw_files) > count:
        raise AtomicReferenceRenameError("Atomic rename unhandledFiles list is invalid.")
    files = [_safe_asset_path(item) for item in raw_files]
    return count, files


def _canonical_assets(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_ASSETS:
        raise AtomicReferenceRenameError("Atomic rename asset inventory is invalid.")
    result: list[dict[str, Any]] = []
    for raw in value:
        item = _require_dict(raw, "asset receipt")
        if set(item) != {"assetPath", "assetGuid", "mutationCount"}:
            raise AtomicReferenceRenameError("Atomic rename asset receipt shape is invalid.")
        result.append(
            {
                "assetPath": _safe_asset_path(item.get("assetPath")),
                "assetGuid": _lower_hex(item.get("assetGuid"), label="asset guid", pattern=_GUID_PATTERN),
                "mutationCount": _bounded_int(
                    item.get("mutationCount"),
                    label="asset mutationCount",
                    minimum=1,
                    maximum=_MAX_REFERENCES,
                ),
            }
        )
    if len({item["assetPath"] for item in result}) != len(result):
        raise AtomicReferenceRenameError("Atomic rename asset inventory contains duplicates.")
    if len({item["assetGuid"] for item in result}) != len(result):
        raise AtomicReferenceRenameError("Atomic rename asset inventory contains duplicate GUIDs.")
    if result != sorted(result, key=lambda item: (item["assetPath"], item["assetGuid"])):
        raise AtomicReferenceRenameError("Atomic rename asset inventory must be sorted.")
    return result


def _canonical_references(value: Any, requested: dict[str, Any]) -> list[dict[str, str]]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_REFERENCES:
        raise AtomicReferenceRenameError("Atomic rename reference plan is invalid.")
    expected_before = requested.get("targetObjectPath") or requested.get("oldParameterName")
    expected_after = (
        _renamed_object_path(requested["targetObjectPath"], requested["newName"])
        if requested["operationKind"] == "game_object"
        else requested["newParameterName"]
    )
    result: list[dict[str, str]] = []
    for raw in value:
        item = _require_dict(raw, "reference")
        if set(item) != {"kind", "assetPath", "objectId", "propertyPath", "before", "after"}:
            raise AtomicReferenceRenameError("Atomic rename reference shape is invalid.")
        kind = _choice(item.get("kind"), label="reference kind", choices=_REFERENCE_KINDS)
        allowed_kinds = (
            _OBJECT_REFERENCE_KINDS
            if requested["operationKind"] == "game_object"
            else _PARAMETER_REFERENCE_KINDS
        )
        if kind not in allowed_kinds:
            raise AtomicReferenceRenameError("Atomic rename reference kind does not match the operation.")
        before = _bounded_text(item.get("before"), label="reference before", maximum=512)
        after = _bounded_text(item.get("after"), label="reference after", maximum=512)
        if requested["operationKind"] == "game_object":
            if before != expected_before and not before.startswith(f"{expected_before}/"):
                raise AtomicReferenceRenameError("Atomic rename reference values drifted.")
            expected_reference_after = f"{expected_after}{before[len(expected_before):]}"
            if after != expected_reference_after:
                raise AtomicReferenceRenameError("Atomic rename reference values drifted.")
        elif before != expected_before or after != expected_after:
            raise AtomicReferenceRenameError("Atomic rename reference values drifted.")
        result.append(
            {
                "kind": kind,
                "assetPath": _safe_asset_path(item.get("assetPath")),
                "objectId": _global_object_id(item.get("objectId"), label="reference object id"),
                "propertyPath": _bounded_text(item.get("propertyPath"), label="property path", maximum=512),
                "before": before,
                "after": after,
            }
        )
    sort_key = lambda item: (item["assetPath"], item["objectId"], item["propertyPath"], item["kind"])
    if result != sorted(result, key=sort_key):
        raise AtomicReferenceRenameError("Atomic rename reference plan must be sorted.")
    if len({sort_key(item) for item in result}) != len(result):
        raise AtomicReferenceRenameError("Atomic rename reference plan contains duplicates.")
    return result


def _reference_counts(references: list[dict[str, str]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for reference in references:
        kind = reference["kind"]
        counts[kind] = counts.get(kind, 0) + 1
    return dict(sorted(counts.items()))


def _without_expected(arguments: Any) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise AtomicReferenceRenameError("Atomic rename arguments are required.")
    return {
        key: deepcopy(value)
        for key, value in arguments.items()
        if not key.startswith("expected") and key not in _CONTROL_KEYS
    }


def _canonical_project_path(value: Any) -> str:
    text = str(value or "").strip()
    path = Path(text)
    if not text or not path.is_absolute():
        raise AtomicReferenceRenameError("projectPath must be absolute.")
    try:
        return str(path.resolve(strict=False))
    except (OSError, RuntimeError, ValueError) as exc:
        raise AtomicReferenceRenameError("projectPath is invalid.") from exc


def _safe_asset_path(value: Any, *, suffix: str | None = None) -> str:
    text = str(value or "").replace("\\", "/").strip()
    path = PurePosixPath(text)
    if (
        not text.startswith("Assets/")
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise AtomicReferenceRenameError("Asset path is invalid.")
    if suffix and not text.lower().endswith(suffix):
        raise AtomicReferenceRenameError("Asset path type is invalid.")
    if len(text) > 512:
        raise AtomicReferenceRenameError("Asset path is too long.")
    return text


def _safe_hierarchy_path(value: Any, *, label: str) -> str:
    text = str(value or "").replace("\\", "/").strip(" /")
    parts = text.split("/") if text else []
    if not parts or len(text) > 512 or any(part in {"", ".", ".."} for part in parts):
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    if any(_OBJECT_NAME_PATTERN.fullmatch(part) is None for part in parts):
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return "/".join(parts)


def _object_name(value: Any) -> str:
    text = str(value or "").strip()
    if text in {".", ".."} or _OBJECT_NAME_PATTERN.fullmatch(text) is None:
        raise AtomicReferenceRenameError("newName is invalid.")
    return text


def _parameter_name(value: Any, *, label: str) -> str:
    text = str(value or "").strip()
    if _PARAMETER_PATTERN.fullmatch(text) is None:
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return text


def _renamed_object_path(path: str, new_name: str) -> str:
    parent = path.rsplit("/", 1)[0]
    return f"{parent}/{new_name}"


def _choice(value: Any, *, label: str, choices: set[str]) -> str:
    text = str(value or "").strip().lower()
    if text not in choices:
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return text


def _bounded_text(value: Any, *, label: str, maximum: int) -> str:
    text = str(value or "")
    if not text or len(text) > maximum or any(ord(char) < 32 for char in text):
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return text


def _global_object_id(value: Any, *, label: str) -> str:
    text = _bounded_text(value, label=label, maximum=256)
    if not text.startswith("GlobalObjectId_V1-"):
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return text


def _require_dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AtomicReferenceRenameError(f"{label} must be an object.")
    return value


def _strict_bool(value: Any, *, label: str) -> bool:
    if type(value) is not bool:
        raise AtomicReferenceRenameError(f"{label} must be a boolean.")
    return value


def _bounded_int(value: Any, *, label: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or value < minimum or value > maximum:
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return value


def _nonzero_int32(value: Any, *, label: str) -> int:
    result = _bounded_int(value, label=label, minimum=-(2**31), maximum=2**31 - 1)
    if result == 0:
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return result


def _lower_hex(value: Any, *, label: str, pattern: re.Pattern[str]) -> str:
    text = str(value or "").strip().lower()
    if pattern.fullmatch(text) is None:
        raise AtomicReferenceRenameError(f"{label} is invalid.")
    return text
