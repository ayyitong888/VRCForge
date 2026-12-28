"""Derive wardrobe delivery evidence from committed actions in the owning chat."""
from __future__ import annotations

from math import isfinite
from typing import Any

from backend.common.values import ensure_dict, ensure_list
from backend.tasks.todo_gates import CAPTURE_TOOLS
from backend.tasks.todo_wardrobe_evidence import PARAMETER_READ, rows
from chat_resource_image import avatar_view_previews, public_capture_previews


_VIEWS = ("full", "upper", "lower")
_WARDROBE_WRITE = "vrcforge_add_wardrobe_outfit"
_PARAMETER_WRITE = "vrcforge_gesture_manager_set_parameter"


def _count(n: int) -> str:
    if n >= 100:
        return str(n)
    digits = "零一二三四五六七八九"
    tens, units = divmod(n, 10)
    if not tens:
        return "两" if n == 2 else digits[units]
    return (digits[tens] if tens > 1 else "") + "十" + (digits[units] if units else "")


def missing_notice(slots):
    gaps = []
    missing = sum(not slot["gmVerified"] for slot in slots)
    if missing:
        gaps.append(f"{_count(missing)}套还没确认切换稳定")
    views = {}
    for region, description in zip(_VIEWS, ("全身", "上半身", "下半身")):
        absent = tuple(i for i, slot in enumerate(slots) if region not in slot["viewCoverage"])
        if absent:
            views.setdefault(absent, []).append(description)
    for absent, labels in views.items():
        gaps.append(f"{_count(len(absent))}套我还没检查{'、'.join(labels)}")
    missing = sum(not slot["meshChecked"] for slot in slots)
    if missing:
        gaps.append(f"{_count(missing)}套还没测量衣物交叉")
    if not gaps:
        return ""
    return f"{_count(len(slots))}套做好了，其中" + "，".join(gaps) + "，可能有穿模。要我现在检查吗？"


def _value(value):
    if type(value) is int or type(value) is float and isfinite(value) and value.is_integer():
        return int(value)


def _under(path, root):
    return isinstance(path, str) and (path == root or path.startswith(root + "/"))


def _measured(report, avatar, objects):
    """A completed measurement may report a crossing. It is never a claim of clearance."""
    if (report.get("schema") != "vrcforge.mesh_coverage.v1" or report.get("complete") is not True
            or report.get("avatarPath") != avatar
            or report.get("unmeasuredPairs")):
        return False
    body = report.get("bodyPath")
    outer = ensure_list(report.get("outerPaths"))
    retained = ensure_list(report.get("retainedPaths"))
    if not outer or not all(_under(path, avatar) for path in [body, *outer, *retained]):
        return False
    if objects and not all(any(_under(path, obj) for path in outer) for obj in objects):
        return False
    measured = {(pair["innerPath"], pair["outerPath"]) for pair in rows(report, "pairs")
                if isinstance(pair.get("innerPath"), str) and isinstance(pair.get("outerPath"), str)
                and (_value(pair.get("candidateVertexCount")) or 0) > 0}
    return (all((body, layer) in measured for layer in [*retained, *outer])
            and all((inside, outside) in measured for inside in retained for outside in outer))


def _slot(avatar, parameter, value, name):
    return dict(avatarPath=avatar, parameterName=parameter, value=value, name=name, stale=False,
                gmVerified=False, viewCoverage=[], meshChecked=False, captures=[])


def _record(slot, preview, turn, source):
    uri = preview["preview"]["resourceUri"]
    if not any(image["resourceUri"] == uri for image in slot["captures"]):
        slot["captures"].append({"label": preview["angle"] or slot["name"], "resourceUri": uri,
                                 "clientTurnId": turn, "sessionId": source})


def _read_parameters(result, avatar):
    if result.get("poseStable") is True and result.get("avatarPath") == avatar:
        yield from ensure_dict(result.get("parameterReadback")).items()
    for manager in rows(result, "managers"):
        if manager.get("avatarPath") == avatar and manager.get("moduleConnected") is True:
            for entry in rows(manager, "runtimeParameters"):
                yield entry.get("name"), entry.get("value")


def build(steps):
    """Fold ordered, scoped receipts. A parameter write selects a slot, a later observation verifies it."""
    slots: dict[tuple[str, str, int], dict[str, Any]] = {}
    targets = {}
    selected = {}
    settled = set()
    for step in steps:
        tool = step.get("tool")
        result = ensure_dict(step.get("result"))
        outcome = ensure_dict(step.get("outcome"))
        avatar = str(result.get("avatarPath") or ensure_dict(step.get("harnessArguments")).get("avatarPath") or "").strip("/")
        parameter = str(result.get("parameterName") or "")
        owner = (avatar, parameter)
        success = (step.get("status") in {"done", "executed", "applied", "completed"}
                   and result.get("ok") is True and result.get("preview") is not True)
        committed = result.get("committed", outcome.get("committed")) is True
        if tool == _PARAMETER_WRITE:
            selected.pop(owner, None)
            settled.discard(owner)
            value = _value(result.get("afterValue"))
            if (success and committed and result.get("readbackVerified") is True
                    and value == _value(result.get("requestedValue")) and (*owner, value) in slots):
                selected[owner] = value
            continue
        if tool in {"vrcforge_set_play_mode", "vrcforge_gesture_manager_enter_play_mode"}:
            selected.clear()
            settled.clear()
            continue
        restored = tool == "vrcforge_restore_checkpoint" and result.get("restored") is True
        if (step.get("kind") == "write" and tool not in CAPTURE_TOOLS and result.get("persistent") is not False
                and result.get("preview") is not True and (committed or restored or result.get("mutationApplied") is True)):
            selected.clear()
            settled.clear()
            for slot in slots.values():
                slot.update(stale=True, gmVerified=False, viewCoverage=[], meshChecked=False, captures=[])
            if (tool == _WARDROBE_WRITE and success and committed and avatar and parameter
                    and result.get("readbackVerified") is True):
                value = _value(result.get("assignedValue"))
                if value is None:
                    continue
                default = _value(result.get("wardrobeDefaultValue"))
                if default is not None:
                    names = [n for n in ensure_list(result.get("defaultWardrobeStateNames")) if isinstance(n, str) and n]
                    slots.setdefault((*owner, default), _slot(*owner, default, "、".join(names) or "默认档"))
                key = (*owner, value)
                slots[key] = _slot(*owner, value, str(result.get("outfitName") or result.get("fxStateName") or value))
                targets[key] = [path if _under(path, avatar) else avatar + "/" + path.strip("/")
                                for path in ensure_list(result.get("onObjects")) if isinstance(path, str) and path]
            continue
        if not success or not selected:
            continue
        for pair, active in list(selected.items()):
            root, name = pair
            key = (*pair, active)
            slot = slots[key]
            if tool in {PARAMETER_READ, "vrcforge_capture_views"}:
                readings = dict(_read_parameters(result, root))
                if name in readings:
                    if _value(readings[name]) != active:
                        selected.pop(pair)
                        settled.discard(pair)
                        continue
                    settled.add(pair)
                    slot.update(gmVerified=True, stale=False)
            if pair not in settled:
                continue
            turn, source = step["clientTurnId"], step["captureSessionId"]
            if tool == "vrcforge_capture_views" and avatar == root and name in readings:
                for frame, preview in avatar_view_previews(result):
                    _record(slot, preview, turn, source)
                    region = frame.get("viewRegion")
                    if (region not in _VIEWS or frame.get("projectionVerified") is not True
                            or (region == "lower" and frame.get("includesFeet") is not True)
                            or (region == "full" and (_value(result.get("height")) or 0) <= (_value(result.get("width")) or 0))):
                        continue
                    if region not in slot["viewCoverage"]:
                        slot["viewCoverage"].append(region)
            elif tool in CAPTURE_TOOLS and result.get("readbackVerified") is True:
                for capture in rows(result, "captures") if isinstance(result.get("captures"), list) else (result,):
                    target = ensure_dict(capture.get("cameraEvidence")).get("targetPath") or avatar
                    if _under(target, root):
                        for preview in public_capture_previews(capture):
                            _record(slot, preview, turn, source)
            elif tool == "vrcforge_inspect_skinned_mesh_deformation":
                if _measured(ensure_dict(result.get("meshCoverage")), root, targets.get(key)):
                    slot["meshChecked"] = True
    if not slots:
        return {}
    ordered = [slots[key] for key in sorted(slots)]
    return {"slots": ordered, "notice": missing_notice(ordered)}
