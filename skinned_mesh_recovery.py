"""Bounded readback for interrupted SkinnedMeshRenderer bone remaps."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any


def _norm_path(value: Any) -> str:
    return str(value or "").replace("\\", "/").strip("/")


def _unresolved(reason: str, **extra: Any) -> dict[str, Any]:
    return {
        "status": "unknown",
        "needsUserAttention": True,
        "reason": reason,
        **extra,
    }


def probe_remap_recovery_readback(
    recovery: Mapping[str, Any],
    *,
    project_root: str,
    read_gameobject: Callable[[dict[str, Any]], Mapping[str, Any]],
    inspect_usage: Callable[[dict[str, Any]], Mapping[str, Any]],
) -> dict[str, Any]:
    """Reconcile one remap using the exact stored selector and one Core audit.

    The Core audit is the authority for the positively weighted slot.  This
    intentionally does not fall back to a generic serialized ``bones`` read:
    that projection cannot prove a weighted slot and may be truncated.
    """
    target = recovery.get("target") if isinstance(recovery.get("target"), Mapping) else {}
    summary = recovery.get("argumentsSummary") if isinstance(recovery.get("argumentsSummary"), Mapping) else {}
    hint = recovery.get("readbackHint") if isinstance(recovery.get("readbackHint"), Mapping) else {}

    # These are the only receipt fields used for a remap.  Later records may
    # carry the same fields in target or hint; no field aliases are inferred.
    receipt: dict[str, Any] = {}
    for source in (summary, target, hint):
        for key in (
            "gameObjectPath", "componentIndex", "boneIndex", "expectedCurrentBonePath",
            "targetBonePath", "expectedMeshName", "scenePath", "globalObjectId",
            "componentGlobalObjectId", "executionTarget", "items",
        ):
            if key in source and source[key] not in (None, ""):
                receipt[key] = source[key]
    execution_target = recovery.get("executionTarget")
    execution_target = execution_target if isinstance(execution_target, Mapping) else receipt.get("executionTarget")
    execution_target = execution_target if isinstance(execution_target, Mapping) else {}
    target_object = execution_target.get("object")
    target_object = target_object if isinstance(target_object, Mapping) else {}
    target_component = execution_target.get("component")
    target_component = target_component if isinstance(target_component, Mapping) else {}
    target_scene = execution_target.get("scene")
    target_scene = target_scene if isinstance(target_scene, Mapping) else {}

    game_object_path = str(receipt.get("gameObjectPath") or target_object.get("exactHierarchyPath") or "").strip()
    component_type = str(target_component.get("type") or "UnityEngine.SkinnedMeshRenderer").strip()
    expected_component_id = str(
        receipt.get("componentGlobalObjectId") or target_component.get("globalObjectId") or ""
    ).strip()
    expected_scene_path = str(receipt.get("scenePath") or target_scene.get("assetPath") or "").strip()
    expected_object_id = str(receipt.get("globalObjectId") or target_object.get("globalObjectId") or "").strip()
    expected_mesh = str(receipt.get("expectedMeshName") or "").strip()
    mappings = receipt.get("items", [receipt])
    try:
        component_index = int(receipt.get("componentIndex"))
    except (TypeError, ValueError):
        component_index = -1
    if (not game_object_path or component_type != "UnityEngine.SkinnedMeshRenderer"
            or component_index < 0 or not expected_mesh or not isinstance(mappings, list) or not mappings
            or any(not isinstance(row, Mapping) or type(row.get("boneIndex")) is not int or row["boneIndex"] < 0
                   or not row.get("expectedCurrentBonePath") or not row.get("targetBonePath") for row in mappings)):
        return _unresolved("Remap recovery lacks a complete exact component, slot, mesh, or old/target path receipt.")

    try:
        game_object = dict(read_gameobject({"projectPath": project_root, "gameObjectPath": game_object_path}))
    except Exception as exc:  # noqa: BLE001 - unresolved recovery stays visible.
        return _unresolved(str(exc)[:400])
    if game_object.get("ok") is not True:
        return _unresolved(
            str(game_object.get("error") or f"Target GameObject '{game_object_path}' was not found during remap readback.")
        )
    if _norm_path(game_object.get("gameObjectPath")) != _norm_path(game_object_path):
        return _unresolved("Remap readback returned a different GameObject path.")

    actual_scene_path = str(game_object.get("scenePath") or "").strip()
    actual_object_id = str(game_object.get("globalObjectId") or "").strip()
    if expected_scene_path and _norm_path(actual_scene_path) != _norm_path(expected_scene_path):
        return _unresolved("Remap readback returned a different scene identity.")
    if expected_object_id and actual_object_id != expected_object_id:
        return _unresolved("Remap readback returned a different GameObject identity.")
    identities = game_object.get("componentIdentities")
    if not isinstance(identities, list):
        return _unresolved("Remap readback omitted exact component identities.")
    component = next(
        (
            candidate for candidate in identities
            if isinstance(candidate, Mapping)
            and str(candidate.get("type") or "").strip() == component_type
            and candidate.get("componentIndex") == component_index
        ),
        None,
    )
    if component is None:
        return _unresolved("Remap readback returned a different component type or index.")
    actual_component_id = str(component.get("globalObjectId") or "").strip()
    if expected_component_id and actual_component_id != expected_component_id:
        return _unresolved("Remap readback returned a different component identity.")

    try:
        usage = dict(inspect_usage({
            "projectPath": project_root,
            "gameObjectPath": game_object_path,
            "componentIndex": component_index,
            # HasPositiveWeightAt uses weight > 0; do not discard a valid
            # positively weighted slot by imposing a larger threshold.
            "minimumWeight": 0.0,
        }))
    except Exception as exc:  # noqa: BLE001 - unresolved recovery stays visible.
        return _unresolved(str(exc)[:400])
    if usage.get("ok") is not True:
        return _unresolved(str(usage.get("error") or "Remap bone usage readback was incomplete."))
    try:
        usage_component_index = int(usage.get("componentIndex", -1))
    except (TypeError, ValueError):
        usage_component_index = -1
    if (
        _norm_path(usage.get("gameObjectPath")) != _norm_path(game_object_path)
        or usage_component_index != component_index
        or str(usage.get("meshName") or "").strip() != expected_mesh
    ):
        return _unresolved("Remap audit returned a different component, object path, or mesh.")
    used_bones = usage.get("usedBones")
    if not isinstance(used_bones, list):
        return _unresolved("Remap audit omitted positively weighted bone slots.")
    slots = {row.get("index"): row.get("gameObjectPath") for row in used_bones if isinstance(row, Mapping)}
    rows = []
    for item in mappings:
        index = item["boneIndex"]
        actual = str(slots.get(index) or "").strip()
        rows.append({
            "boneIndex": index, "currentBonePath": actual, "expectedCurrentBonePath": item["expectedCurrentBonePath"],
            "targetBonePath": item["targetBonePath"], "slot": {"index": index, "gameObjectPath": actual},
        })
    readback = {
        "gameObjectPath": game_object_path,
        "componentIndex": component_index,
        "component": {key: component[key] for key in ("type", "componentIndex", "globalObjectId") if key in component},
        "meshName": expected_mesh,
        **({"items": rows} if "items" in receipt else rows[0]),
        "usage": {
            key: usage[key]
            for key in ("usedBoneCount", "allUsedBonesResolved")
            if key in usage
        },
    }
    if target_scene:
        readback["sceneIdentity"] = dict(target_scene)
    if all(_norm_path(row["currentBonePath"]) == _norm_path(row["targetBonePath"]) for row in rows):
        return {"status": "done", "needsUserAttention": False, "readback": readback}
    if all(_norm_path(row["currentBonePath"]) == _norm_path(row["expectedCurrentBonePath"]) for row in rows):
        return {"status": "not_executed", "needsUserAttention": False, "readback": readback}
    return _unresolved("Remap slot is neither the approved old nor target bone path.", readback=readback)
