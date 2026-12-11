"""Extract exact project facts from successful Unity tool receipts."""

from __future__ import annotations

import json
import math
import ntpath
import posixpath
from typing import Any, Mapping, Sequence

from external_tool_result_contract import INCOMPLETE_OPERATION_STATES, readback_error
from backend.compaction.completion_facts import RUNTIME_READ, capability_state, completion


PACKAGE_TOOLS = frozenset({
    "vrcforge_inspect_outfit_package", "vrcforge_plan_outfit_import", "vrcforge_import_outfit_package",
})
PREFAB_TOOLS = frozenset({
    "vrcforge_get_asset_info", "vrcforge_read_avatar_descriptor", "vrcforge_list_avatars",
})
RECIPE_TOOLS = frozenset({
    "vrcforge_apply_blendshapes", "vrcforge_manage_expression_menu",
    "vrcforge_ensure_expression_menu_control", "vrcforge_ensure_expression_parameter",
})
_SUCCESS = frozenset({"ok", "done", "verified", "executed", "completed", "applied"})
_UNSETTLED = INCOMPLETE_OPERATION_STATES | {
    "failed", "pending", "running", "queued", "needs_user_action", "awaiting_approval",
}
_INSPECTED_SOURCE_TYPES = frozenset({
    "folder", "zip", "unitypackage", "prefab", "assembly_definition", "texture", "material", "model",
})


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list[Mapping[str, Any]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _label(value: Any) -> bool:
    return (isinstance(value, str) and bool(value.strip()) and len(value) <= 700
            and not any(character in value for character in "\r\n\x00`"))


def normalized_receipt_path(value: Any) -> str:
    """Normalize a project asset or absolute file path for identity."""
    if not _label(value):
        return ""
    path = value.replace("\\", "/")
    if "outfit-imports/temp/" in path.casefold():
        return ""
    if ntpath.splitdrive(path)[0] and ntpath.isabs(path):
        return ntpath.normcase(ntpath.normpath(path)).replace("\\", "/").rstrip("/")
    if path.startswith("/"):
        return posixpath.normpath(path).rstrip("/")
    normalized = posixpath.normpath(path).casefold()
    root = path.casefold().partition("/")[0]
    return normalized if root in {"assets", "packages"} and normalized.startswith(root + "/") else ""


def _hierarchy_path(value: str) -> str:
    return "/".join(part for part in value.replace("\\", "/").split("/") if part)


def _number(value: Any) -> bool:
    return type(value) in {bool, int} or type(value) is float and math.isfinite(value)


def _result_views(result: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    # Unity calls arrive as a direct domain result or within the bridge's
    # result/payload/structuredContent/data envelope.
    views = [result]
    for view in views:
        if len(views) >= 12:
            break
        for key in ("result", "payload", "structuredContent", "data"):
            nested = _mapping(view.get(key))
            if nested and not any(nested is existing for existing in views):
                views.append(nested)
    return views


def _settled(step: Mapping[str, Any], tool: str) -> tuple[Mapping[str, Any], dict[str, Any]]:
    outcome = _mapping(step.get("outcome"))
    status = outcome.get("status") or step.get("status")
    if not isinstance(status, str) or status not in _SUCCESS:
        return {}, {}
    views = _result_views(_mapping(step.get("result")))
    readback = _mapping(step.get("readback") or outcome.get("readback"))
    payloads = [outcome, *views, *(_mapping(view.get("readback")) for view in views), readback]
    for payload in payloads:
        if (payload.get("ok") is False or payload.get("verified") is False
                or payload.get("success") is False or payload.get("isError") is True
                or payload.get("readbackVerified") is False
                or (payload.get("preview") is True and tool != "vrcforge_plan_outfit_import")
                or payload.get("pending") is True or payload.get("completionKnown") is False
                or str(payload.get("status") or "").strip().casefold() in _UNSETTLED
                or str(payload.get("commitState") or "").strip().casefold() in INCOMPLETE_OPERATION_STATES
                or _mapping(payload.get("verification")).get("state") in
                {"failed", "unverified", "unknown", "pending", "skipped", "needs_user_action"}
                or readback_error(payload)):
            return {}, {}
    if readback.get("error"):
        return {}, {}
    data: dict[str, Any] = {}
    for view in reversed(views):
        data.update(_mapping(view.get("readback")))
        data.update(view)
    data.update(readback)
    return outcome, data


def _recipe(target: str, owner: str, property_name: str, name: str, value: Any) -> dict[str, Any]:
    return {"target": target, "property": property_name, "kind": "recipe", "value": value,
            "text": f"Verified value for `{owner}`: `{name}={json.dumps(value, ensure_ascii=False)}`."}


def _blendshapes(data: Mapping[str, Any], verified: bool):
    for field, weight_key in (
        ("applied", "currentWeight"), ("after", "weight"), ("verifiedChanges", "actualWeight"),
    ):
        for row in _rows(data.get(field)):
            if (row.get("verified") is False or row.get("preview") is True
                    or not (verified or field == "verifiedChanges" and row.get("verified") is True)):
                continue
            name = row.get("blendshapeName") or row.get("blendShapeName") or row.get("shapeName")
            owner = row.get("rendererPath") or row.get("gameObjectPath") or data.get("gameObjectPath")
            value = row.get(weight_key)
            if not (_label(name) and _label(owner) and _number(value) and not isinstance(value, bool)):
                continue
            identity = row.get("rendererGlobalObjectId") or row.get("globalObjectId")
            target = (identity if isinstance(identity, str) and identity.startswith("GlobalObjectId_V1-")
                      else _hierarchy_path(owner))
            if target:
                yield _recipe(target, owner, f"blendshape:{name}", name, value)


def _menu_controls(data: Mapping[str, Any]):
    after = _mapping(data.get("after"))
    controls = _mapping(after.get("value")).get("controls")
    asset = after.get("assetPath") or data.get("rootMenuPath")
    target = normalized_receipt_path(asset)
    if not target:
        return
    if not after.get("assetPath") and _label(data.get("menuPath")):
        target += "#" + _hierarchy_path(data["menuPath"])
    if isinstance(controls, list):
        before = _mapping(data.get("before"))
        old = _rows(_mapping(before.get("value")).get("controls"))
        rows = [row for row in _rows(controls) if row not in old]
    elif data.get("action") == "ensure_expression_menu_control":
        controls = [
            (row.get("path"), control)
            for row in _rows(_mapping(data.get("readback")).get("assets"))
            for control in _rows(_mapping(row.get("state")).get("controls"))
            if control.get("name") == data.get("controlName")
        ]
        if len(controls) == 1:
            menu_asset, control = controls[0]
            menu_target = normalized_receipt_path(menu_asset)
            if menu_target:
                asset, target = menu_asset, menu_target
            rows = [control]
        else:
            rows = [data]
    else:
        rows = [data]
    for row in rows:
        name = row.get("controlName") or row.get("name")
        parameter = row.get("parameterName") or row.get("parameter")
        if isinstance(parameter, Mapping):
            parameter = parameter.get("name")
        value = row.get("controlFloat", row.get("value"))
        if _label(name) and _number(value):
            display = f"{name}/{parameter}" if _label(parameter) else name
            yield _recipe(target, asset, f"menu_control:{name}", display, value)


def _parameters(data: Mapping[str, Any]):
    transaction = _mapping(data.get("transaction"))
    rows = [
        (row.get("asset"), _mapping(row.get("after")))
        for row in _rows(transaction.get("items"))
        if row.get("status") == "succeeded" and row.get("rolled_back") is not True
    ]
    rows.append((data.get("parameterAssetPath") or data.get("assetPath"), data))
    for path, row in rows:
        target = normalized_receipt_path(path)
        name = row.get("parameterName") or row.get("name")
        value = row.get("actualValue", row.get("currentValue", row.get("value", row.get("defaultValue"))))
        if target and _label(name) and row.get("exists") is not False and _number(value):
            yield _recipe(target, path, f"parameter:{name}", name, value)


def _paths(tool: str, data: Mapping[str, Any], verified: bool, installed_sources=None):
    paths: list[tuple[Any, str]] = []
    if tool in PACKAGE_TOOLS:
        inspection = _mapping(data.get("inspection"))
        source = _mapping(data.get("source") or inspection.get("source"))
        if (tool != "vrcforge_import_outfit_package" and inspection.get("ok") is not False
                and isinstance(source.get("type"), str) and source["type"] in _INSPECTED_SOURCE_TYPES):
            value = source.get("path")
            target = normalized_receipt_path(value)
            if target and not target.startswith(("assets/", "packages/")):
                paths.append((value, "package source"))
        if tool == "vrcforge_import_outfit_package":
            originals = installed_sources if isinstance(installed_sources, list) else []
            imported = [item.get("path") for item in _rows(data.get("unityImports"))
                        if verified and item.get("ok") is True and data.get("committed") is not False]
            for value in [*imported, *originals]:
                target = normalized_receipt_path(value)
                if target and not target.startswith(("assets/", "packages/")):
                    paths.append((value, "package source"))
    if tool in PREFAB_TOOLS:
        for row in [data, *_rows(data.get("avatars"))]:
            if row.get("ok") is False or row.get("verified") is False:
                continue
            value = (row.get("avatarPrefabPath") or row.get("basePrefab")
                     or row.get("prefabPath") or row.get("assetPath"))
            target = normalized_receipt_path(value)
            if target.startswith(("assets/", "packages/")) and target.endswith(".prefab"):
                paths.append((value, "project prefab"))
    for value, label in paths:
        yield {"target": normalized_receipt_path(value), "property": "path", "kind": "path",
               "value": value, "text": f"Verified {label}: `{value}`.",
               **({"installed": True, "source": tool} if tool == "vrcforge_import_outfit_package" else {})}


def avatar_descriptor_binding_facts(step: Mapping[str, Any]) -> list[dict[str, str]]:
    """Read exact asset references from the owning descriptor inspection."""
    tool = "vrcforge_read_avatar_descriptor"
    if step.get("tool") != tool:
        return []
    _, data = _settled(step, tool)
    owner = data.get("avatarPath")
    if not _label(owner) or not (target := _hierarchy_path(owner)):
        return []
    bindings = []
    for property_name, label in (("expressionsMenuPath", "expression menu"),
                                 ("expressionParametersPath", "expression parameters")):
        asset_path = data.get(property_name)
        normalized = normalized_receipt_path(asset_path)
        if normalized.startswith(("assets/", "packages/")) and normalized.endswith(".asset"):
            bindings.append({"target": target, "property": property_name,
                             "text": f"Verified avatar {label} binding for `{owner}`: `{asset_path}`."})
    return bindings


def verified_import_sources(step):
    """Retain the executor's import targets even when the result body is paged."""
    tool = "vrcforge_import_outfit_package"
    _, data = _settled(step, tool)
    items = _rows(data.get("unityImports"))
    if (step.get("tool") != tool or not items or data.get("committed") is not True
            or data.get("readbackVerified") is not True or not all(row.get("ok") is True for row in items)):
        return []
    paths = [row["path"] for row in items if normalized_receipt_path(row.get("path"))]
    source = step.get("_importSource")
    if normalized_receipt_path(source) and any(row.get("role") == "target" for row in items):
        paths.append(source)
    return list(dict.fromkeys(paths))


def _capabilities(step, data, receipt_id):
    if step.get("tool") != RUNTIME_READ:
        return
    if data.get("ok") is True and data.get("isPlayMode") is True:
        for manager in _rows(data.get("managers")):
            avatar = manager.get("avatarPath")
            if _label(avatar) and (state := capability_state(manager)):
                yield completion(_hierarchy_path(avatar), "face_tracking", state,
                                 step.get("harnessObservedAt"), receipt_id, RUNTIME_READ)
    # The runtime preserved the scoped readback before a large result was paged.
    for row in _rows(step.get("capabilityFacts")):
        if row.get("source") == RUNTIME_READ and row.get("capability") == "face_tracking":
            yield completion(row.get("target"), row["capability"], row.get("status"),
                             row.get("observedAt"), receipt_id, RUNTIME_READ)


def extract_receipt_facts(steps: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep the latest confirmed value for each exact target and property."""
    facts: dict[tuple[str, str], dict[str, Any]] = {}
    for step in steps:
        receipt_id = step.get("receiptId") or step.get("actionId")
        tool = step.get("tool")
        if not isinstance(receipt_id, str) or not receipt_id or not isinstance(tool, str):
            continue
        outcome, data = _settled(step, tool)
        if data or outcome:
            for fact in _capabilities(step, data, receipt_id):
                if fact:
                    facts[fact["target"], fact["property"]] = fact
        if not data and not outcome:
            continue
        verified = (data.get("verified") is True or data.get("readbackVerified") is True
                    or _mapping(outcome.get("verification")).get("state") == "passed")
        for path in _paths(tool, data, verified, step.get("installedPackageSources")):
            key = path["target"], path["property"]
            if facts.get(key, {}).get("installed") and not path.get("installed"):
                continue
            facts.pop(key, None)
            facts[key] = {**path, "receiptId": receipt_id}
        if tool == "vrcforge_apply_blendshapes":
            recipes = _blendshapes(data, verified)
        elif verified and tool in {"vrcforge_manage_expression_menu", "vrcforge_ensure_expression_menu_control"}:
            recipes = _menu_controls(data)
        elif verified and tool == "vrcforge_ensure_expression_parameter":
            recipes = _parameters(data)
        else:
            continue
        for recipe in recipes:
            key = recipe["target"], recipe["property"]
            facts.pop(key, None)
            facts[key] = {**recipe, "receiptId": receipt_id}
    return list(facts.values())
