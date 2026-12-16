"""Project scene visibility and animation binding receipts in execution order."""
from __future__ import annotations

import re

from agent_receipt_facts import _hierarchy_path, _label, _mapping, _rows, _settled, normalized_receipt_path
from backend.compaction.completion_facts import merge_receipts
from backend.sessions.history_format import _normalized_handoff_path


_OBJECT_READ = "vrcforge_get_gameobject"
_SCENE_SAVE = "vrcforge_scene_save"
_SCENE_SAVES = {_SCENE_SAVE, "vrcforge_save_current_scene"}
_ACTIVE_WRITES = {"vrcforge_toggle_scene_object", "vrcforge_set_gameobject_active"}
_PROPERTY = "vrcforge_set_property"
_CURVE = "vrcforge_write_animation_curve"
_RESTORE = "vrcforge_restore_checkpoint"
_SCOPED_TOOLS = _ACTIVE_WRITES | _SCENE_SAVES | {_OBJECT_READ, _PROPERTY, _CURVE, _RESTORE, "vrcforge_import_outfit_package"}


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
    if "component" in fact:
        state = "enabled" if fact["value"] else "disabled"
        if fact["value"] is None:
            state = "state unknown"
        elif fact.get("unchanged"):
            state = "already " + state
        return f"Renderer `{fact['component']}` {state} on `{fact['target']}` in `{fact['scenePath']}`{suffix}."
    if fact["value"] is None:
        return f"Active state unknown for `{fact['target']}` in `{fact['scenePath']}`."
    if fact.get("unchanged"):
        state = "already " + state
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
    if tool in _ACTIVE_WRITES and data.get("oldActive") is active:
        fact["unchanged"] = True
    return fact


def _active_facts(step, data):
    tool = step["tool"]
    readback = _mapping(step.get("readback") or data.get("readback"))
    if tool == _OBJECT_READ or not (data.get("batch") is True or readback.get("batch") is True):
        if fact := _active_fact(step, data):
            yield fact
        return
    if not (readback.get("verified") is True or data.get("readbackVerified") is True):
        return
    rb_data = _mapping(readback.get("data"))
    items = data.get("items") if isinstance(data.get("items"), list) else rb_data.get("items") or readback.get("items")
    if not isinstance(items, list):
        return
    scene = rb_data.get("scenePath") or readback.get("scenePath") or data.get("scenePath")
    identity = normalized_receipt_path(scene)
    if not (identity.startswith("assets/") and identity.endswith(".unity")):
        return
    guid = rb_data.get("sceneGuid") or readback.get("sceneGuid") or data.get("sceneGuid")
    unsaved = (readback.get("inMemory") is True and readback.get("persisted") is False
               and data.get("sceneSaved") is False)
    for item in items:
        row = _mapping(item)
        owner = row.get("objectPath") or row.get("gameObjectPath")
        active = row.get("active") if isinstance(row.get("active"), bool) else row.get("newActive")
        if not (_label(owner) and (target := _hierarchy_path(owner)) and isinstance(active, bool)):
            continue
        fact = {"kind": "scene_object", "property": "activeSelf:" + identity, "target": target,
                "scenePath": scene, "source": tool, "receiptId": step["receiptId"], "value": active}
        if _label(guid):
            fact["sceneGuid"] = guid.lower()
        if unsaved:
            fact["sceneSaved"] = False
        if row.get("oldActive") is active:
            fact["unchanged"] = True
        yield fact


def _renderer_fact(step, data, settled):
    component = data.get("componentType")
    if _label(component) and "." not in component:
        component = "UnityEngine." + component
    index = data.get("componentIndex")
    scene, owner = data.get("scenePath"), data.get("gameObjectPath")
    identity = normalized_receipt_path(scene)
    if not (_label(component) and component.endswith("Renderer") and data.get("propertyPath") in ("enabled", "m_Enabled")
            and type(index) is int and index >= 0 and identity.startswith("assets/") and identity.endswith(".unity")
            and _label(owner) and (target := _hierarchy_path(owner))):
        return None
    value = data.get("after")
    verified = (settled and data.get("readbackVerified") is True and type(value) is bool
                and data.get("newValue", value) is value)
    fact = {"kind": "scene_object", "property": f"enabled:{identity}:{component}:{index}", "target": target,
            "scenePath": scene, "component": f"{component}[{index}]", "source": step["tool"],
            "receiptId": step["receiptId"], "value": value if verified else None}
    if _label(data.get("sceneGuid")):
        fact["sceneGuid"] = data["sceneGuid"].lower()
    if verified:
        fact["unchanged"] = data.get("changed") is False
        if (not fact["unchanged"] and data.get("inMemoryReadback") is True
                and data.get("persistedReadback") is False and data.get("sceneSaved") is False):
            fact["sceneSaved"] = False
    return fact


def _curve_fact(step, path, row, state):
    clip = normalized_receipt_path(path)
    binding, component, prop = row.get("bindingPath"), row.get("componentType"), row.get("propertyName")
    if _label(component) and "." not in component:
        component = "UnityEngine." + component
    if not (clip.startswith("assets/") and clip.endswith(".anim") and (binding == "" or _label(binding))
            and _label(component) and ((component in ("UnityEngine.GameObject", "GameObject") and prop == "m_IsActive")
                                      or (component.endswith("Renderer") and prop == "m_Enabled"))):
        return None
    display = f"`{path}` binding `{binding or '(root)'}` `{component}.{prop}`"
    return {"kind": "animation_curve", "target": clip, "property": f"{component}.{prop}:{binding}",
            "receiptId": step["receiptId"], "source": step["tool"], "value": state,
            "text": f"{display}: {state}. Current scene visibility unknown."}


def _curve_facts(step, data, settled):
    rb = _mapping(data.get("readback"))
    verified = settled and data.get("persistedReadback") is True and rb.get("persisted") is True
    if data.get("batch") is not True and not rb.get("clipPath"):
        verified = False
    if rb.get("clipPath") and data.get("clipPath") not in (None, rb["clipPath"]):
        return
    if isinstance(rb.get("clips"), list):
        clips = rb["clips"]
    else:
        clips = [rb]
    for clip in clips:
        clip = _mapping(clip)
        path = clip.get("clipPath") or data.get("clipPath")
        single = not data.get("batch") and "curves" not in clip
        rows = [{**data, "curve": clip.get("curve")}] if single else clip.get("curves")
        for row in rows if isinstance(rows, list) else ():
            row = _mapping(row)
            keys = _mapping(row.get("curve")).get("keys")
            deleted = (single and data.get("action") == "delete_curve" and "curve" in clip
                       and clip["curve"] is None and clip.get("keyCount") == 0)
            state = "curve state unknown"
            if verified and deleted:
                state = "curve removed"
            elif verified and isinstance(keys, list):
                for key in keys:
                    value = _mapping(key).get("value")
                    if type(value) in (int, float):
                        # A bounded receipt may omit later keys. Only describe the key we have.
                        state = "enabled key read back"
                        if value < 0.5:
                            state = "disabling key read back"
                            break
            if fact := _curve_fact(step, path, row, state):
                yield fact
            if single and verified and isinstance(keys, list) and keys and data.get("action") == "retarget_curve" and data.get("deleteSource") is True:
                source = {field: data.get("source" + field[0].upper() + field[1:])
                          for field in ("bindingPath", "componentType", "propertyName")}
                if fact := _curve_fact(step, path, source, "curve removed"):
                    yield fact


def _uncertain_writes(step, raw):
    """Identify possibly affected targets. A requested value never establishes their state."""
    args = _mapping(step.get("request"))
    tool = step["tool"]
    if tool == _CURVE:
        from animation_curve_input import expand_animation_curve_sets
        from jsonschema import ValidationError

        try:
            request = expand_animation_curve_sets(dict(args))
        except (TypeError, ValueError, KeyError, ValidationError):
            return
        for clip in _rows(request.get("clips")) or [request]:
            path = clip.get("clipPath") or raw.get("clipPath")
            for row in _rows(clip.get("curves")) or [clip]:
                binding = row.get("bindingPath", row.get("objectPath", ""))
                if isinstance(binding, str):
                    binding = binding.replace("\\", "/").strip("/")
                if fact := _curve_fact(step, path, {**row, "bindingPath": binding}, "curve state unknown"):
                    yield fact
                if row.get("action") in ("retarget_curve", "retarget", "move_binding") and row.get("deleteSource", True):
                    source = {"bindingPath": row.get("sourceBindingPath", binding),
                              "componentType": row.get("sourceComponentType") or row.get("componentType"),
                              "propertyName": row.get("sourcePropertyName")}
                    if fact := _curve_fact(step, path, source, "curve state unknown"):
                        yield fact
        if not args.get("clipPath") and not args.get("clips"):
            yield from _curve_facts(step, raw, False)
        return
    if tool in _ACTIVE_WRITES and isinstance(args.get("items"), list):
        default_scene = raw.get("scenePath") or args.get("scenePath") or args.get("scene_path")
        for item in _rows(args.get("items")):
            item_owner = (item.get("gameObjectPath") or item.get("game_object_path")
                          or item.get("objectPath") or item.get("object_path"))
            item_scene = item.get("scenePath") or item.get("scene_path") or default_scene
            item_identity = normalized_receipt_path(item_scene)
            if _label(item_owner) and item_identity.startswith("assets/") and item_identity.endswith(".unity"):
                fact = {"kind": "scene_object", "property": "activeSelf:" + item_identity,
                        "target": _hierarchy_path(item_owner), "scenePath": item_scene,
                        "source": tool, "receiptId": step["receiptId"], "value": None}
                yield {**fact, "text": _object_text(fact)}
        return
    owner = (raw.get("gameObjectPath") or raw.get("objectPath") or args.get("gameObjectPath")
             or args.get("game_object_path") or args.get("objectPath") or args.get("object_path"))
    scene = raw.get("scenePath") or args.get("scenePath") or args.get("scene_path")
    identity = normalized_receipt_path(scene)
    if not (_label(owner) and identity.startswith("assets/") and identity.endswith(".unity")):
        return
    if tool == _PROPERTY:
        descriptor = {"gameObjectPath": owner, "scenePath": scene,
                      "componentType": raw.get("componentType") or args.get("componentType") or args.get("component_type"),
                      "componentIndex": raw.get("componentIndex", args.get("componentIndex", args.get("component_index", 0))),
                      "propertyPath": (raw.get("propertyPath") or args.get("propertyPath") or args.get("serializedPropertyPath")
                                       or args.get("property_path") or args.get("serialized_property_path"))}
        fact = _renderer_fact(step, descriptor, False)
    else:
        fact = {"kind": "scene_object", "property": "activeSelf:" + identity, "target": _hierarchy_path(owner),
                "scenePath": scene, "source": tool, "receiptId": step["receiptId"], "value": None}
    if fact:
        yield {**fact, "text": _object_text(fact)}


def _may_have_changed(step, raw):
    status = _mapping(step.get("outcome")).get("status") or step.get("status")
    uncertain = (raw.get("mutationStarted") is True or raw.get("requestMayHaveCommitted") is True
                 or (raw.get("commitState") == "unknown" and raw.get("mutationStarted") is not False
                     and status in ("failed", "partial")))
    return (uncertain and status != "not_executed" and raw.get("preview") is not True
            and _mapping(step.get("request")).get("preview") is not True
            and raw.get("commitState") not in ("rolled_back", "no_change", "not_started")
            and not (raw.get("restored") is True and raw.get("cleanupVerified") is True))


def _curve_notice(facts):
    # Count the observed bindings in one pass. Keep at most four candidates per priority.
    groups = ([], [], [])
    count = 0
    for fact in facts:
        count += 1
        priority = {"disabling key read back": 0, "curve state unknown": 1}.get(fact["value"], 2)
        if len(groups[priority]) < 4:
            groups[priority].append(fact["text"].removesuffix(" Current scene visibility unknown."))
    if not count:
        return None
    lines = []
    available = 1100
    for group in groups:
        for text in group:
            if len(lines) < 4 and len(text) <= available:
                lines.append(text)
                available -= len(text) + 1
    omitted = count - len(lines)
    if omitted:
        lines.append(f"{omitted} more visibility binding(s) omitted.")
    lines.append("Current scene visibility unknown.")
    return " ".join(lines)


def visibility_notice(step):
    """Describe observed visibility within the immediate native tool reply budget."""
    tool = step.get("tool")
    if tool not in _ACTIVE_WRITES and tool not in (_PROPERTY, _CURVE):
        return None
    step = {**step, "receiptId": step.get("actionId"), "request": step.get("arguments")}
    _, data = _settled(step, tool)
    if not data:
        raw = _mapping(step.get("result"))
        if _may_have_changed(step, raw):
            facts = list(_uncertain_writes(step, raw))
            if tool == _CURVE:
                return _curve_notice(facts)
            if len(facts) > 1:
                shown = [fact["text"] for fact in facts[:4]]
                if len(facts) > 4:
                    shown.append(f"{len(facts) - 4} more scene object(s) omitted.")
                return " ".join(shown)
            return facts[0]["text"] if facts else None
        return None
    if tool == _CURVE:
        return _curve_notice(_curve_facts(step, data, True))
    if tool in _ACTIVE_WRITES and data.get("batch") is True:
        facts = list(_active_facts(step, data))
        if not facts:
            return None
        shown = [_object_text(fact) for fact in facts[:4]]
        if len(facts) > 4:
            shown.append(f"{len(facts) - 4} more scene object(s) omitted.")
        return " ".join(shown)
    fact = _renderer_fact(step, data, True) if tool == _PROPERTY else _active_fact(step, data)
    if not fact:
        return None
    changed = data.get("changed") is True or (type(data.get("oldActive")) is bool
                                              and data["oldActive"] is not fact["value"])
    return _object_text(fact) + (" Changed by this write." if changed and fact["value"] is not None else "")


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
        if tool not in _SCOPED_TOOLS or tool == "vrcforge_import_outfit_package":
            continue
        _, data = _settled(step, tool)
        if tool in _ACTIVE_WRITES or tool in (_CURVE, _PROPERTY):
            raw = _mapping(step.get("result"))
            if not data:
                if _may_have_changed(step, raw):
                    for fact in _uncertain_writes(step, raw):
                        latest[fact["target"], fact["property"]] = fact
                continue
            if tool == _CURVE:
                for fact in _curve_facts(step, data, True):
                    key = fact["target"], fact["property"]
                    latest.pop(key, None)
                    latest[key] = fact
                continue
        if tool == _RESTORE:
            paths = {normalized_receipt_path(path) for field in ("restoredFiles", "deletedFiles")
                     if isinstance(data.get(field), list) for path in data[field]}
            for key, fact in latest.items():
                if fact.get("kind") not in ("animation_curve", "scene_object"):
                    continue
                if normalized_receipt_path(fact.get("scenePath") or fact["target"]) not in paths:
                    continue
                revised = {k: v for k, v in fact.items() if k not in ("sceneSaved", "unsavedReceiptId", "unchanged")}
                revised.update(value=None, receiptId=step["receiptId"], source=tool)
                revised["text"] = (_object_text(revised) if fact["kind"] == "scene_object" else
                                   f"After checkpoint restore, curve state unknown for `{key[0]}` binding `{key[1]}`.")
                latest[key] = revised
        elif tool in _SCENE_SAVES:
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
        else:
            facts = ([_renderer_fact(step, data, True)] if tool == _PROPERTY
                     else list(_active_facts(step, data)) if tool in _ACTIVE_WRITES
                     else [_active_fact(step, data)] if data else [])
            for fact in facts:
                if not fact:
                    continue
                key = fact["target"], fact["property"]
                if tool == _OBJECT_READ or fact.get("unchanged"):
                    previous = latest.get(key)
                    if previous is None and tool == _OBJECT_READ:
                        continue
                    previous = previous or {}
                    guid = previous.get("sceneGuid")
                    if guid:
                        if fact.setdefault("sceneGuid", guid).lower() != guid.lower():
                            continue
                    if previous.get("sceneSaved") is False and previous["value"] == fact["value"]:
                        fact.update(sceneSaved=False, unsavedReceiptId=previous.get("unsavedReceiptId") or previous["receiptId"])
                latest.pop(key, None)
                latest[key] = {**fact, "text": _object_text(fact)}
    return list(latest.values())
