"""Project settled active-self readbacks for the scene and object they identify."""
from __future__ import annotations

import re

from agent_receipt_facts import _hierarchy_path, _label, _mapping, _settled, normalized_receipt_path
from backend.compaction.completion_facts import merge_receipts
from backend.sessions.history_format import _normalized_handoff_path


_OBJECT_READ = "vrcforge_get_gameobject"
_SCENE_SAVE = "vrcforge_scene_save"
_SCENE_SAVES = {_SCENE_SAVE, "vrcforge_save_current_scene"}
_ACTIVE_WRITES = {"vrcforge_toggle_scene_object", "vrcforge_set_gameobject_active"}
_SCOPED_TOOLS = _ACTIVE_WRITES | _SCENE_SAVES | {_OBJECT_READ, "vrcforge_import_outfit_package"}


def matches_project(tool, request, data, project_root):
    if not project_root or tool not in _SCOPED_TOOLS:
        return True
    request = _mapping(request)
    roots = (request.get("projectPath"), request.get("project_path"), _mapping(data).get("projectPath"))
    owner = _normalized_handoff_path(project_root)
    return all(isinstance(root, str) and _normalized_handoff_path(root) == owner for root in roots if root)


def receipt_text(fact):
    if (fact.get("installed") is True and fact.get("source") == "vrcforge_import_outfit_package"
            and fact.get("kind") == "path"):
        return f"Verified installed package source: `{fact['value']}`."
    return fact["text"]


def _object_text(fact):
    state = "active" if fact["value"] else "inactive"
    suffix = ""
    if fact.get("sceneSaved") is False:
        origin = fact.get("unsavedReceiptId")
        suffix = f" (scene edit not saved at receipt {origin})" if origin else " (scene edit not saved)"
    return f"Verified {state} for `{fact['target']}` in `{fact['scenePath']}`{suffix}."


def _active_fact(step, data):
    tool = step["tool"]
    readback = _mapping(step.get("readback") or data.get("readback"))
    if tool == _OBJECT_READ:
        owner, active = data.get("gameObjectPath"), data.get("activeSelf")
        if data.get("ok") is not True or data.get("hierarchyPathCount", 1) != 1:
            return None
        observed = data
    else:
        observed = _mapping(readback.get("data")) or readback
        owner = observed.get("objectPath") or observed.get("gameObjectPath")
        active = observed.get("active")
        if not (readback.get("verified") is True or data.get("readbackVerified") is True):
            return None
        if any(data.get(key) not in (None, owner) for key in ("objectPath", "gameObjectPath")):
            return None
        if "newActive" in data and data["newActive"] is not active:
            return None
    scene = observed.get("scenePath") or data.get("scenePath")
    identity = normalized_receipt_path(scene)
    if not (identity.startswith("assets/") and identity.endswith(".unity") and _label(owner)
            and (target := _hierarchy_path(owner)) and isinstance(active, bool)):
        return None
    fact = {"kind": "scene_object", "property": "activeSelf:" + identity, "target": target,
            "scenePath": scene, "source": tool, "receiptId": step["receiptId"], "value": active}
    guid = observed.get("sceneGuid") or data.get("sceneGuid")
    if not guid and tool == _OBJECT_READ and isinstance(global_id := observed.get("globalObjectId"), str):
        if match := re.fullmatch(r"GlobalObjectId_V1-2-([0-9a-fA-F]{32})-[0-9]+-[0-9]+", global_id):
            guid = match[1]
    if _label(guid):
        fact["sceneGuid"] = guid.lower()
    if (tool in _ACTIVE_WRITES and readback.get("inMemory") is True
            and readback.get("persisted") is False and data.get("sceneSaved") is False):
        fact["sceneSaved"] = False
    return fact


def _saved_scene(step, data):
    if step["tool"] == _SCENE_SAVE:
        result = _mapping(step.get("result"))
        readback = _mapping(step.get("readback") or result.get("readback"))
        if not data:
            # Finish may report a separately failed asset after it verified the saved scene.
            if not (_mapping(step.get("outcome")).get("status") == "partial" and result.get("preview") is False
                    and readback.get("assetSaveErrors")):
                return "", None
            data = readback
        path, guid = readback.get("path"), readback.get("guid")
        if not _label(guid):
            return "", None
    else:
        path, guid = data.get("scenePath"), data.get("sceneGuid")
    if data.get("sceneSaved") is True and data.get("sceneVerified") is True:
        return normalized_receipt_path(path), guid
    return "", None


def current_receipt_facts(prior, new, steps):
    """Fold readbacks in transaction order, including scene saves after an earlier compaction."""
    latest = {(fact["target"], fact["property"]): fact for fact in merge_receipts(prior, new)}
    for step in steps:
        tool = step.get("tool")
        if tool not in _ACTIVE_WRITES and tool not in _SCENE_SAVES and tool != _OBJECT_READ:
            continue
        _, data = _settled(step, tool)
        if tool in _SCENE_SAVES:
            scene, guid = _saved_scene(step, data)
            if not scene:
                continue
            for key, fact in latest.items():
                if (fact.get("kind") == "scene_object" and fact.get("sceneSaved") is False
                        and normalized_receipt_path(fact["scenePath"]) == scene
                        and (not fact.get("sceneGuid") or fact["sceneGuid"].lower() == str(guid).lower())):
                    # The save verifies the scene file, without reading this object's value back from disk.
                    revised = {k: v for k, v in fact.items() if k not in ("sceneSaved", "unsavedReceiptId")}
                    latest[key] = {**revised, "text": _object_text(revised)}
        elif data and (fact := _active_fact(step, data)):
            key = fact["target"], fact["property"]
            if tool == _OBJECT_READ:
                previous = latest.get(key)
                if previous is None:
                    continue
                guid = previous.get("sceneGuid")
                if guid:
                    if fact.setdefault("sceneGuid", guid).lower() != guid.lower():
                        continue
                if previous.get("sceneSaved") is False and previous["value"] == fact["value"]:
                    fact.update(sceneSaved=False, unsavedReceiptId=previous.get("unsavedReceiptId") or previous["receiptId"])
            latest.pop(key, None)
            latest[key] = {**fact, "text": _object_text(fact)}
    return list(latest.values())
