from __future__ import annotations

import re
import json
from collections.abc import Mapping
from copy import deepcopy
from pathlib import PurePosixPath
import os
from typing import Any


TOOL_NAME = "vrc_set_renderer_material_slot"
GATEWAY_TOOL_NAME = "vrcforge_set_renderer_material_slot"
RESULT_SCHEMA = "vrcforge.renderer_material_slot.v1"
REQUEST_KEYS = (
    "assignments",
    "rendererPath",
    "rendererComponentId",
    "slotIndex",
    "newMaterialAssetPath",
)
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_GUID = re.compile(r"^[0-9a-f]{32}$")


class RendererMaterialSlotError(ValueError):
    pass


def build_wrapper_arguments(params: dict[str, Any]) -> dict[str, Any]:
    wrapper = deepcopy(params or {})
    if "assignments" in wrapper:
        _batch_assignments(wrapper)
    nested = wrapper.get("arguments")
    if not isinstance(nested, dict):
        nested = {key: wrapper[key] for key in REQUEST_KEYS if key in wrapper}
    for key in REQUEST_KEYS:
        wrapper.pop(key, None)
    wrapper.pop("params", None)
    wrapper.pop("tool_name", None)
    wrapper["toolName"] = TOOL_NAME
    wrapper["arguments"] = deepcopy(nested)
    return wrapper


def build_preview_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise RendererMaterialSlotError("Renderer material-slot arguments are required.")
    if "assignments" in arguments:
        _batch_assignments(arguments)
    preview = {key: deepcopy(arguments[key]) for key in REQUEST_KEYS if key in arguments}
    preview["preview"] = True
    return preview


def bind_authoritative_preview(
    wrapper_arguments: dict[str, Any], payload: Any
) -> tuple[dict[str, Any], dict[str, Any]]:
    nested = wrapper_arguments.get("arguments")
    if not isinstance(nested, dict):
        raise RendererMaterialSlotError("Renderer material-slot arguments are required.")
    if "assignments" in nested:
        return _bind_batch(wrapper_arguments, payload)
    result = _object(payload, "preview result")
    if result.get("schema") != RESULT_SCHEMA or result.get("preview") is not True:
        raise RendererMaterialSlotError("Renderer material-slot preview schema is invalid.")
    for key in ("mutationStarted", "applied", "committed", "sceneSaved", "persistedReadback"):
        if result.get(key) is not False:
            raise RendererMaterialSlotError(f"Preview field {key} must be false.")

    requested_path = _scene_path(nested.get("rendererPath"), "rendererPath")
    actual_path = _scene_path(result.get("rendererPath"), "rendererPath")
    if actual_path != requested_path and not actual_path.endswith("/" + requested_path):
        raise RendererMaterialSlotError("Preview changed the requested renderer path.")
    requested_slot = _integer(nested.get("slotIndex"), "slotIndex", 0, 1024)
    if _integer(result.get("slotIndex"), "slotIndex", 0, 1024) != requested_slot:
        raise RendererMaterialSlotError("Preview changed the requested material slot.")

    component_id = _hex(result.get("rendererComponentId"), "rendererComponentId", _DIGEST)
    caller_component_id = str(nested.get("rendererComponentId") or "").strip().lower()
    if caller_component_id and _hex(caller_component_id, "rendererComponentId", _DIGEST) != component_id:
        raise RendererMaterialSlotError("Preview changed the requested renderer identity.")
    component_type = _text(result.get("rendererComponentType"), "rendererComponentType", 512)
    component_index = _integer(result.get("rendererComponentIndex"), "rendererComponentIndex", 0, 1024)

    scene_path = _scene_or_untitled_path(result.get("scenePath"), "scenePath")
    is_untitled = _is_untitled_scene(scene_path, result.get("sceneGuid"))
    scene_guid = _scene_guid(result.get("sceneGuid"), is_untitled=is_untitled)
    scene_handle = _integer(result.get("sceneHandle"), "sceneHandle", -2_147_483_648, 2_147_483_647)
    if scene_handle == 0:
        raise RendererMaterialSlotError("sceneHandle must be nonzero.")

    scene_file = _scene_file_evidence(result, is_untitled=is_untitled)

    if "beforeMaterial" not in result:
        raise RendererMaterialSlotError("Preview is missing beforeMaterial evidence.")
    before = None if result["beforeMaterial"] is None else _material(result["beforeMaterial"], "beforeMaterial")
    new_material = _material(result.get("newMaterial"), "newMaterial")
    requested_new_path = _asset_path(nested.get("newMaterialAssetPath"), "newMaterialAssetPath", ".mat")
    new_path = _asset_path(result.get("newMaterialAssetPath"), "newMaterialAssetPath", ".mat")
    new_guid = _hex(result.get("newMaterialAssetGuid"), "newMaterialAssetGuid", _GUID)
    new_local_id = _local_id(result.get("newMaterialAssetLocalId"), "newMaterialAssetLocalId")
    if new_path != requested_new_path or new_material["assetPath"] != new_path or new_material["assetGuid"] != new_guid or new_material["assetLocalId"] != new_local_id:
        raise RendererMaterialSlotError("Preview changed the requested new material.")
    changed = before != new_material
    if result.get("changed", changed) is not changed:
        raise RendererMaterialSlotError("Preview change flag conflicts with material identity evidence.")

    canonical_nested = deepcopy(nested)
    before_keys = ("expectedBeforeMaterialAssetPath", "expectedBeforeMaterialGuid", "expectedBeforeMaterialLocalId", "expectedBeforeMaterialIsNull")
    for key in before_keys:
        canonical_nested.pop(key, None)
    if before is None:
        canonical_nested["expectedBeforeMaterialIsNull"] = True
    else:
        canonical_nested.update(dict(zip(before_keys[:3], (before["assetPath"], before["assetGuid"], before["assetLocalId"]))))
    canonical_nested.update(
        {
            "rendererPath": actual_path,
            "rendererComponentId": component_id,
            "slotIndex": requested_slot,
            "newMaterialAssetPath": new_path,
            "preview": False,
            "expectedScenePath": scene_path,
            "expectedSceneGuid": scene_guid,
            "expectedSceneHandle": scene_handle,
            **{"expected" + key[0].upper() + key[1:]: value for key, value in scene_file.items()},
            "expectedRendererComponentType": component_type,
            "expectedRendererComponentIndex": component_index,
            "expectedNewMaterialGuid": new_guid,
            "expectedNewMaterialLocalId": new_local_id,
        }
    )
    canonical_wrapper = deepcopy(wrapper_arguments)
    canonical_wrapper.pop("params", None)
    canonical_wrapper.pop("tool_name", None)
    canonical_wrapper["toolName"] = TOOL_NAME
    canonical_wrapper["arguments"] = canonical_nested
    approval = {
        "schema": "vrcforge.renderer_material_slot_approval.v1",
        "toolName": TOOL_NAME,
        "target": {
            "scenePath": scene_path,
            "sceneGuid": scene_guid,
            "sceneHandle": scene_handle,
            "rendererPath": actual_path,
            "rendererComponentId": component_id,
            "rendererComponentType": component_type,
            "rendererComponentIndex": component_index,
            "slotIndex": requested_slot,
        },
        "change": {"beforeMaterial": before, "newMaterial": new_material},
        "changed": changed,
        "rollbackRequired": changed,
        "freshReadbackRequired": True,
    }
    return canonical_wrapper, approval


def validate_apply_result(arguments: dict[str, Any], payload: Any) -> dict[str, Any]:
    if "assignments" in arguments:
        return _validate_batch_apply(arguments, payload)
    result = _object(payload, "apply result")
    if result.get("schema") != RESULT_SCHEMA or result.get("preview") is not False:
        raise RendererMaterialSlotError("Renderer material-slot apply schema is invalid.")
    unchanged = result.get("changed") is False
    for key in ("mutationStarted", "applied", "committed"):
        if result.get(key) is not (not unchanged):
            raise RendererMaterialSlotError(f"Apply field {key} conflicts with its change status.")
    persisted_ok = result.get("sceneSaved") is True and result.get("persistedReadback") is True
    in_memory_ok = (
        result.get("sceneSaved") is False
        and result.get("inMemoryReadback") is True
        and result.get("readbackVerified") is True
    )
    if not (persisted_ok or in_memory_ok):
        raise RendererMaterialSlotError("Apply result must confirm verified persisted or in-memory readback.")
    if _hex(result.get("rendererComponentId"), "rendererComponentId", _DIGEST) != _hex(arguments.get("rendererComponentId"), "rendererComponentId", _DIGEST):
        raise RendererMaterialSlotError("Apply renderer identity does not match approval.")
    if _integer(result.get("slotIndex"), "slotIndex", 0, 1024) != _integer(arguments.get("slotIndex"), "slotIndex", 0, 1024):
        raise RendererMaterialSlotError("Apply slot does not match approval.")
    if _asset_path(result.get("newMaterialAssetPath"), "newMaterialAssetPath", ".mat") != _asset_path(arguments.get("newMaterialAssetPath"), "newMaterialAssetPath", ".mat"):
        raise RendererMaterialSlotError("Apply material does not match approval.")
    if (_hex(result.get("newMaterialAssetGuid"), "newMaterialAssetGuid", _GUID) != arguments.get("expectedNewMaterialGuid")
            or _local_id(result.get("newMaterialAssetLocalId"), "newMaterialAssetLocalId") != arguments.get("expectedNewMaterialLocalId")):
        raise RendererMaterialSlotError("Apply material identity does not match approval.")
    if arguments.get("expectedBeforeMaterialIsNull") is True:
        if "beforeMaterial" not in result or result["beforeMaterial"] is not None:
            raise RendererMaterialSlotError("Apply empty-slot pre-state does not match approval.")
    if unchanged:
        before = _material(result.get("beforeMaterial"), "unchanged slot material")
        for field, suffix in (("assetPath", "AssetPath"), ("assetGuid", "Guid"), ("assetLocalId", "LocalId")):
            if before[field] != arguments.get("expectedBeforeMaterial" + suffix):
                raise RendererMaterialSlotError("Unchanged material differs from the approved pre-state.")
        if (before != _material(result.get("newMaterial"), "requested material")
                or result.get("verified") is not True or result.get("commitState") != "no_change"):
            raise RendererMaterialSlotError("The unchanged slot did not confirm the requested material.")
    return result


def observed_no_change(target_tool: str, arguments: dict[str, Any], preview: Any) -> dict[str, Any] | None:
    """Use only the freshly bound authoritative preview supplied by the preparer."""
    if (target_tool not in {"vrcforge_set_renderer_material_slot", "vrcforge_unity_mcp_write"}
            or arguments.get("toolName") != TOOL_NAME or not isinstance(preview, dict)
            or preview.get("schema") != "vrcforge.renderer_material_slot_approval.v1"
            or preview.get("changed") is not False):
        return None
    if preview.get("batch") is True:
        plan = preview["plan"]
        readback = {"scene": plan["scene"], "renderers": plan["beforeRenderers"]}
    else:
        readback = {**preview["target"], "material": preview["change"]["beforeMaterial"]}
    return {
        "ok": True, "status": "done", "changed": False, "verified": True, "preview": False,
        "mutationStarted": False, "mutationApplied": False, "committed": False,
        "commitState": "no_change", "commitStateKnown": True, "persistenceState": "unchanged",
        "readbackVerified": True, "readback": readback,
        "summary": "The requested renderer slots already use the requested materials.",
    }


def _is_untitled_scene(scene_path: str, scene_guid: Any) -> bool:
    return (not scene_path or scene_path.startswith("untitled:")) and str(scene_guid or "").strip().startswith("untitled:")


def _scene_or_untitled_path(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise RendererMaterialSlotError(f"{label} must be text.")
    raw = value.strip()
    if raw == "" or raw.startswith("untitled:"):
        return raw
    return _asset_path(raw, label, ".unity")


def _scene_guid(value: Any, *, is_untitled: bool) -> str:
    if is_untitled:
        parsed = _text(value, "sceneGuid", 64)
        if not parsed.startswith("untitled:"):
            raise RendererMaterialSlotError("sceneGuid is invalid.")
        return parsed
    return _hex(value, "sceneGuid", _GUID)


def _scene_hex_or_empty(value: Any, label: str, pattern: re.Pattern[str], *, is_untitled: bool) -> str:
    if is_untitled and (value is None or (isinstance(value, str) and not value.strip())):
        return ""
    return _hex(value, label, pattern)


def _scene_text_or_empty(value: Any, label: str, limit: int, *, is_untitled: bool) -> str:
    if is_untitled and (value is None or (isinstance(value, str) and not value.strip())):
        return ""
    return _text(value, label, limit)


def _scene_file_evidence(scene: dict[str, Any], *, is_untitled: bool = False) -> dict[str, str]:
    version = scene.get("sceneFileVersion")
    if not isinstance(version, str) or version and not re.fullmatch(r"[0-9]+(?::[0-9]+){3}", version):
        raise RendererMaterialSlotError("sceneFileVersion is invalid.")
    return {
        "sceneFileVersion": version,
        "sceneFileDigest": _scene_hex_or_empty(scene.get("sceneFileDigest"), "sceneFileDigest", _DIGEST, is_untitled=is_untitled),
        "sceneMetaDigest": _scene_hex_or_empty(scene.get("sceneMetaDigest"), "sceneMetaDigest", _DIGEST, is_untitled=is_untitled),
        "sceneMetaIdentity": _scene_text_or_empty(scene.get("sceneMetaIdentity"), "sceneMetaIdentity", 512, is_untitled=is_untitled),
    }


def _material(value: Any, label: str) -> dict[str, Any]:
    item = _object(value, label)
    return {
        "assetPath": _text(item.get("assetPath"), f"{label}.assetPath", 2048),
        "assetGuid": _hex(item.get("assetGuid"), f"{label}.assetGuid", _GUID),
        "assetLocalId": _local_id(item.get("assetLocalId"), f"{label}.assetLocalId"),
    }


def _local_id(value: Any, label: str) -> int:
    local_id = _integer(value, label, -(1 << 63), (1 << 63) - 1)
    if local_id == 0:
        raise RendererMaterialSlotError(f"{label} must be nonzero.")
    return local_id


def _material_identity(material: dict[str, Any]) -> str:
    return f'{material["assetPath"]}|{material["assetGuid"]}|{material["assetLocalId"]}'


def _object(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RendererMaterialSlotError(f"{label} must be an object.")
    return value


def _text(value: Any, label: str, limit: int) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or len(text) > limit or any(ord(char) < 32 for char in text):
        raise RendererMaterialSlotError(f"{label} is invalid.")
    return text


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise RendererMaterialSlotError(f"{label} is invalid.")
    return value


def _hex(value: Any, label: str, pattern: re.Pattern[str]) -> str:
    text = value.strip().lower() if isinstance(value, str) else ""
    if not pattern.fullmatch(text):
        raise RendererMaterialSlotError(f"{label} is invalid.")
    return text


def _scene_path(value: Any, label: str) -> str:
    text = _text(value, label, 2048).replace("\\", "/").strip("/")
    if any(part in {"", ".", ".."} for part in text.split("/")):
        raise RendererMaterialSlotError(f"{label} is invalid.")
    return text


def _asset_path(value: Any, label: str, suffix: str) -> str:
    text = _text(value, label, 2048).replace("\\", "/")
    parts = text.split("/")
    if text.startswith("/") or text.endswith("/") or any(part in {"", ".", ".."} for part in parts) or parts[0] != "Assets":
        raise RendererMaterialSlotError(f"{label} is outside Assets.")
    path = PurePosixPath(*parts).as_posix()
    if not path.lower().endswith(suffix):
        raise RendererMaterialSlotError(f"{label} has an unsupported file type.")
    return path


def _batch_assignments(arguments: dict[str, Any]) -> list[dict[str, Any]]:
    if any(key in arguments for key in ("rendererPath", "rendererComponentId", "slotIndex", "newMaterialAssetPath")):
        raise RendererMaterialSlotError("assignments cannot be combined with single-slot fields.")
    rows = arguments.get("assignments")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 256:
        raise RendererMaterialSlotError("assignments requires 1..256 entries.")
    if len(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 512 * 1024:
        raise RendererMaterialSlotError("assignments exceeds 512 KiB.")
    seen = set()
    for row in rows:
        row = _object(row, "assignment")
        if set(row) != {"rendererPath", "rendererComponentId", "slotIndex", "newMaterialAssetPath"}:
            raise RendererMaterialSlotError("Assignment requires exact renderer/slot/material fields.")
        _scene_path(row["rendererPath"], "rendererPath")
        identity = _hex(row["rendererComponentId"], "rendererComponentId", _DIGEST)
        slot = _integer(row["slotIndex"], "slotIndex", 0, 1024)
        _asset_path(row["newMaterialAssetPath"], "newMaterialAssetPath", ".mat")
        if (identity, slot) in seen:
            raise RendererMaterialSlotError("Duplicate renderer/slot assignment.")
        seen.add((identity, slot))
    return rows


def _validate_batch_plan(rows: list[dict[str, Any]], value: Any) -> dict[str, Any]:
    plan = _object(value, "batch plan")
    if set(plan) != {"scene", "beforeRenderers", "afterRenderers", "assignments"}:
        raise RendererMaterialSlotError("Batch plan fields are invalid.")
    scene = _object(plan["scene"], "scene")
    scene_path = _scene_or_untitled_path(scene.get("scenePath"), "scenePath")
    is_untitled = _is_untitled_scene(scene_path, scene.get("sceneGuid"))
    _scene_guid(scene.get("sceneGuid"), is_untitled=is_untitled)
    _scene_file_evidence(scene, is_untitled=is_untitled)
    if _integer(scene.get("sceneHandle"), "sceneHandle", -2147483648, 2147483647) == 0:
        raise RendererMaterialSlotError("sceneHandle must be nonzero.")
    before = plan["beforeRenderers"]
    if not isinstance(before, list) or not before or len(before) > len(rows):
        raise RendererMaterialSlotError("Batch renderer snapshots are invalid.")
    expected = deepcopy(before)
    by_id = {}
    for renderer in expected:
        renderer = _object(renderer, "renderer snapshot")
        identity = _hex(renderer.get("rendererComponentId"), "rendererComponentId", _DIGEST)
        if identity in by_id: raise RendererMaterialSlotError("Duplicate renderer snapshot.")
        _scene_path(renderer.get("rendererPath"), "rendererPath")
        _text(renderer.get("rendererComponentType"), "rendererComponentType", 512)
        _integer(renderer.get("rendererComponentIndex"), "rendererComponentIndex", 0, 1024)
        slots = renderer.get("slots")
        if not isinstance(slots, list) or not all(isinstance(slot, str) and slot for slot in slots):
            raise RendererMaterialSlotError("Renderer slots must be complete identity arrays.")
        by_id[identity] = renderer
    evidence = plan["assignments"]
    if not isinstance(evidence, list) or len(evidence) != len(rows):
        raise RendererMaterialSlotError("Batch assignment evidence count differs.")
    touched = set()
    for requested, actual in zip(rows, evidence):
        actual = _object(actual, "assignment evidence")
        if any(actual.get(key) != requested[key] for key in ("rendererPath", "rendererComponentId", "slotIndex", "newMaterialAssetPath")):
            raise RendererMaterialSlotError("Batch preview changed a requested assignment.")
        renderer = by_id.get(actual["rendererComponentId"])
        if renderer is None or renderer["rendererPath"] != actual["rendererPath"]:
            raise RendererMaterialSlotError("Batch renderer does not match assignment.")
        touched.add(actual["rendererComponentId"])
        slot = actual["slotIndex"]
        if slot >= len(renderer["slots"]): raise RendererMaterialSlotError("Batch slot is out of range.")
        old = None if actual.get("beforeMaterial") is None else _material(actual["beforeMaterial"], "beforeMaterial")
        old_identity = "null" if old is None else _material_identity(old)
        if renderer["slots"][slot] != old_identity: raise RendererMaterialSlotError("Before material differs from renderer slot.")
        new = _material(actual.get("newMaterial"), "newMaterial")
        if new["assetPath"] != actual["newMaterialAssetPath"]: raise RendererMaterialSlotError("New material differs from request.")
        new_identity = _material_identity(new)
        if actual.get("changed", new_identity != old_identity) is not (new_identity != old_identity):
            raise RendererMaterialSlotError("Batch row change flag conflicts with material identity evidence.")
        renderer["slots"][slot] = new_identity
    if touched != set(by_id) or expected != plan["afterRenderers"]:
        raise RendererMaterialSlotError("Batch final arrays changed untouched slots or renderer identity.")
    return deepcopy(plan)


def _bind_batch(wrapper: dict[str, Any], payload: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    nested = wrapper["arguments"]
    rows = _batch_assignments(nested)
    result = _object(payload, "batch preview")
    if result.get("schema") != RESULT_SCHEMA or result.get("batch") is not True or result.get("preview") is not True or result.get("verified") is not True:
        raise RendererMaterialSlotError("Batch preview schema is invalid.")
    if any(result.get(key) is not False for key in ("mutationStarted", "applied", "committed", "sceneSaved", "persistedReadback")):
        raise RendererMaterialSlotError("Batch preview reported a mutation.")
    plan = _validate_batch_plan(rows, result.get("plan"))
    changed = plan["beforeRenderers"] != plan["afterRenderers"]
    if result.get("changed", changed) is not changed:
        raise RendererMaterialSlotError("Batch change flag conflicts with the preview renderer arrays.")
    target = wrapper.get("executionTarget")
    if isinstance(target, Mapping):
        if target.get("scope") not in ("scene", "avatar"):
            raise RendererMaterialSlotError("Batch requires a scene or avatar ExecutionTarget envelope.")
        scene = _object(target.get("scene"), "ExecutionTarget scene")
        if _is_untitled_scene(plan["scene"]["scenePath"], plan["scene"]["sceneGuid"]):
            if scene.get("guid") != plan["scene"]["sceneGuid"]:
                raise RendererMaterialSlotError("Batch scene differs from its ExecutionTarget namespace.")
        else:
            expected_path = os.path.normcase(os.path.abspath(os.path.join(str(wrapper.get("projectPath") or ""), plan["scene"]["scenePath"])))
            actual_path = os.path.normcase(os.path.abspath(str(scene.get("absolutePath") or scene.get("path") or "")))
            if actual_path != expected_path or scene.get("guid") != plan["scene"]["sceneGuid"]:
                raise RendererMaterialSlotError("Batch scene differs from its ExecutionTarget namespace.")
        if target["scope"] == "avatar":
            root = str(_object(target.get("avatar"), "ExecutionTarget avatar").get("exactHierarchyPath") or "")
            if not root or any(row["rendererPath"] != root and not row["rendererPath"].startswith(root + "/") for row in rows):
                raise RendererMaterialSlotError("Batch renderer lies outside the bound avatar namespace.")
    canonical = deepcopy(wrapper)
    canonical["arguments"] = {"assignments": deepcopy(rows), "preview": False, "previewAssignments": plan["assignments"],
        "previewScene": {key: plan["scene"][key] for key in ("scenePath", "sceneGuid", "sceneHandle")},
        "expectedProjectPath": nested.get("expectedProjectPath") or wrapper.get("projectPath")}
    if len(json.dumps(canonical["arguments"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")) > 512 * 1024:
        raise RendererMaterialSlotError("Sealed renderer batch exceeds 512 KiB.")
    return canonical, {"schema": "vrcforge.renderer_material_slot_approval.v1", "toolName": TOOL_NAME, "batch": True,
        "assignmentCount": len(rows), "rendererCount": len(plan["beforeRenderers"]), "plan": plan,
        "changed": changed, "rollbackRequired": changed, "freshReadbackRequired": True}


def _validate_batch_apply(arguments: dict[str, Any], payload: Any) -> dict[str, Any]:
    rows = _batch_assignments(arguments)
    result = _object(payload, "batch apply")
    if result.get("schema") != RESULT_SCHEMA or result.get("batch") is not True or result.get("preview") is not False:
        raise RendererMaterialSlotError("Batch apply schema is invalid.")
    expected = _validate_batch_plan(rows, result.get("plan"))
    changed = expected["beforeRenderers"] != expected["afterRenderers"]
    if (
        any(result.get(key) is not True for key in ("verified", "commitStateKnown"))
        or any(result.get(key) is not changed for key in ("mutationStarted", "applied", "committed"))
        or result.get("changed", changed) is not changed
        or result.get("commitState") != ("committed" if changed else "no_change")
        or not (
            (result.get("sceneSaved") is True and result.get("persistedReadback") is True)
            or (result.get("sceneSaved") is False and result.get("inMemoryReadback") is True and result.get("readbackVerified") is True)
        )
    ):
        raise RendererMaterialSlotError("Batch apply lacks verified persistence or in-memory readback.")
    bindings = arguments["previewAssignments"]
    for bound, observed in zip(bindings, expected["assignments"]):
        for key in ("beforeMaterial", "newMaterial"):
            before = bound.get(key) or {}
            current = observed.get(key) or {}
            if any(before.get(field) != current.get(field) for field in ("assetGuid", "assetLocalId")):
                raise RendererMaterialSlotError("Batch material identity differs from approval.")
    if expected["scene"]["sceneGuid"] != arguments["previewScene"]["sceneGuid"]:
        raise RendererMaterialSlotError("The approved scene changed.")
    if result.get("assignmentCount") != len(rows) or result.get("rendererCount") != len(expected["beforeRenderers"]):
        raise RendererMaterialSlotError("Batch apply differs from sealed plan.")
    readback = _object(result.get("readback"), "batch readback")
    scene = _object(readback.get("scene"), "readback scene")
    if scene != {key: expected["scene"][key] for key in ("scenePath", "sceneGuid", "sceneHandle")} or readback.get("renderers") != expected["afterRenderers"]:
        raise RendererMaterialSlotError("Batch independent readback differs from expected arrays or scene identity.")
    return result
