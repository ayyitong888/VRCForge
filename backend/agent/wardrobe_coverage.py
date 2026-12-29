"""Derive wardrobe delivery evidence from committed actions in the owning chat."""
from __future__ import annotations

from math import isfinite
from typing import Any

from backend.agent import runtime_review
from backend.common.values import ensure_dict, ensure_list
from backend.tasks.todo_gates import CAPTURE_TOOLS
from backend.tasks.todo_wardrobe_evidence import PARAMETER_READ, receipt_avatar_path, rows
from chat_resource_image import avatar_view_previews, public_capture_previews


_VIEWS = ("full", "upper", "lower")
_VIEW_LABELS = dict(zip(_VIEWS, ("全身", "上半身", "下半身")))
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
    for region, description in _VIEW_LABELS.items():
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


def visual_review(coverage):
    """Project the trusted ledger into generic review groups for the current evidence surface."""
    slots = coverage.get("slots") if isinstance(coverage, dict) else None
    if not slots:
        return {}
    groups = []
    for slot in slots:
        views = [label for region, label in _VIEW_LABELS.items() if region in slot["viewCoverage"]]
        details = [
            "档位切换稳定：已验证" if slot["gmVerified"] else "档位切换稳定：待验证",
            "已检查视角：" + ("、".join(views) if views else "暂无"),
            "衣物交叉测量：" + ("已完成" if slot["meshChecked"] else "待完成"),
        ]
        if slot["stale"]:
            details.append("本档检查结果已过期，需要重新检查。")
        groups.append({"label": slot["name"], "captures": slot["captures"], "details": details})
    review = {"groups": groups}
    if notice := coverage.get("notice"):
        review["notice"] = notice
        review["followup"] = "请按上方缺项补查，完成后再确认交付。"
    return review


def reviewed_visual_evidence(steps, selected, shown, *, runtime_frames=None):
    """Map a checkpoint to the complete ledgers for selectors its evidence spans."""
    capture_action_slots = {}
    coverage = build(steps, capture_action_slots=capture_action_slots, runtime_frames=runtime_frames)
    slots = coverage.get("slots") if isinstance(coverage, dict) else None
    if not slots:
        return {}
    slot_by_uri = {}
    tracked = set()
    for slot in slots:
        key = (slot["avatarPath"], slot["parameterName"], slot["value"])
        tracked.add(key)
        for capture in slot["captures"]:
            slot_by_uri.setdefault(capture["resourceUri"], set()).add(key)

    reviewed = set()
    for row in shown:
        if uri := row.get("resourceUri"):
            reviewed.update(slot_by_uri.get(uri, ()))
    available_actions = {row["actionId"] for row in selected if row.get("previewAvailable")}
    for row in selected:
        action_id = row.get("actionId")
        if action_id not in available_actions:
            reviewed.update(capture_action_slots.get(action_id, ()))

    values_by_selector = {}
    for avatar, parameter, value in reviewed & tracked:
        values_by_selector.setdefault((avatar, parameter), set()).add(value)
    selectors = {selector for selector, values in values_by_selector.items() if len(values) > 1}
    if not selectors:
        return {}
    matched_slots = [slot for slot in slots if (slot["avatarPath"], slot["parameterName"]) in selectors]
    if runtime_frames is not None:
        requested = {row.get("resourceUri") for row in shown}
        for slot in matched_slots:
            slot["captures"] = [image for image in slot["captures"] if image["resourceUri"] in requested]
    return visual_review({"slots": matched_slots, "notice": missing_notice(matched_slots)})


def _integer(value):
    if type(value) is int or type(value) is float and isfinite(value) and value.is_integer():
        return int(value)


def _value(value):
    return int(value) if type(value) is bool else _integer(value)


def _under(path, root):
    return isinstance(path, str) and (path == root or path.startswith(root + "/"))


def _target_path(avatar, path):
    return path if _under(path, avatar) else avatar + "/" + path.strip("/")


def _menu_controls(snapshot):
    return list(rows(ensure_dict(snapshot.get("value")), "controls"))


class _WrittenSelectors:
    """Join verified writes for one avatar, even when controls precede their parameters."""

    def __init__(self, avatar):
        self.avatar = avatar
        self.controls = {}
        self.types = {}
        self.objects = {}
        self.items = {}
        self.keys = set()

    def _control(self, source, control, label, automatic=False):
        self.controls.pop(source, None)
        name = ensure_dict(control.get("parameter")).get("name")
        # VRCExpressionsMenu.Control.ControlType.Toggle in EditorJsonUtility snapshots.
        if control.get("type") in ("Toggle", 102) and isinstance(name, str) and name.strip():
            self.controls[source] = (name, _value(control.get("value")), label, automatic)

    def _component(self, readback):
        path = readback.get("gameObjectPath")
        if readback.get("present") is not True or not _under(path, self.avatar):
            return
        component = str(readback.get("componentType")).rsplit(".", 1)[-1]
        fields = ensure_dict(readback.get("fields"))
        if component == "ModularAvatarParameters":
            for param in rows(fields, "parameters"):
                name = param.get("nameOrPrefix")
                if isinstance(name, str) and name and not param.get("isPrefix"):
                    self.types[name] = param.get("syncType")
        elif component == "ModularAvatarObjectToggle" and ("Objects" in fields or "m_objects" in fields):
            targets = []
            for obj in rows(fields, "Objects", "m_objects"):
                ref = ensure_dict(obj.get("Object"))
                target = ref.get("referencePath") or ref.get("hierarchyPath")
                if isinstance(target, str) and target and type(obj.get("Active")) is bool:
                    targets.append((_target_path(self.avatar, target), obj["Active"]))
            self.objects[path] = targets
        elif component == "ModularAvatarMenuItem":
            item = self.items.setdefault(path, {})
            item.update(fields)
            control = ensure_dict(item.get("Control"))
            label = item.get("label") or control.get("name") or path.rsplit("/", 1)[-1]
            self._control(path, control, label, item.get("automaticValue") is True)

    def record(self, tool, result):
        readback = ensure_dict(result.get("readback"))
        if tool == "vrcforge_add_modular_avatar_component":
            self._component(readback)
        elif tool == "vrcforge_ensure_expression_parameter":
            self.types[result.get("parameterName")] = result.get("valueType")
        elif tool == "vrcforge_manage_expression_parameters":
            for param in rows(result, "after"):
                if param not in ensure_list(result.get("before")):
                    self.types[param.get("name")] = param.get("valueType")
        elif tool == "vrcforge_manage_fx_animator":
            for param in rows(ensure_dict(readback.get("state")), "parameters"):
                self.types[param.get("name")] = param.get("type")
        elif tool == "vrcforge_apply_clothing_fx":
            for item in rows(result, "created"):
                name, path = item.get("parameterName"), item.get("sampleObjectPath")
                if isinstance(name, str) and name and isinstance(path, str) and path:
                    key = ("fx", name)
                    self.types[name] = "Bool"
                    self.objects[key] = [(_target_path(self.avatar, path), True)]
                    self.controls[key] = (name, 1, item.get("displayName") or name, False)
        elif tool in ("vrcforge_ensure_expression_menu_control", "vrcforge_manage_expression_menu"):
            menu = (result.get("rootMenuPath"), result.get("menuPath"))
            if tool == "vrcforge_ensure_expression_menu_control":
                label = result.get("controlName")
                self._control((*menu, label), dict(type=result.get("controlType"),
                              parameter={"name": result.get("parameterName")}, value=result.get("controlFloat")), label)
            else:
                if not isinstance(result.get("before"), dict) or not isinstance(result.get("after"), dict):
                    return False
                before = _menu_controls(result["before"])
                after = _menu_controls(result["after"])
                for control in before:
                    if control not in after:
                        self.controls.pop((*menu, control.get("name")), None)
                for control in after:
                    if control not in before:
                        label = control.get("name")
                        self._control((*menu, label), control, label)
        else:
            return False
        return True

    def project(self):
        for source, (name, value, label, automatic) in self.controls.items():
            kind = self.types.get(name)
            objects = self.objects.get(source, [])
            # MA ParameterSyncType.Int and .Bool are serialized as 1 and 3.
            if kind not in (None, "Int", "Bool", 1, 3):
                continue
            if source in self.items and not objects and kind is None:
                continue
            boolean = kind in ("Bool", 3) or (kind is None and source in self.items and value == 1)
            if automatic:
                if not boolean:
                    continue  # MA assigns automatic Int values at build time.
                value = 1
            if value is None or (boolean and value not in (0, 1)):
                continue
            key = (self.avatar, name, value)
            yield key, label or name, [path for path, active in objects if active]
            if boolean:
                other = 1 - value
                yield (self.avatar, name, other), f"{label or name}（关）", [path for path, active in objects if not active]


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
                and (_integer(pair.get("candidateVertexCount")) or 0) > 0}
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


def _record_view(slot, result, frame, preview, step):
    _record(slot, preview, step["clientTurnId"], step["captureSessionId"])
    region = frame.get("viewRegion")
    if (region not in _VIEWS or frame.get("projectionVerified") is not True
            or (region == "lower" and frame.get("includesFeet") is not True)
            or (region == "full" and (_integer(result.get("height")) or 0) <= (_integer(result.get("width")) or 0))):
        return
    if region not in slot["viewCoverage"]:
        slot["viewCoverage"].append(region)


def _committed(step, result):
    outcome = ensure_dict(step.get("outcome"))
    return result.get("committed", outcome.get("committed", result.get("commitState") == "committed")) is True


def invalidates_views(step):
    tool = step.get("tool")
    if step.get("kind") != "write" or tool in CAPTURE_TOOLS or tool in {
        _PARAMETER_WRITE, runtime_review.START, "vrcforge_set_play_mode", "vrcforge_gesture_manager_enter_play_mode",
    }:
        return False
    result = ensure_dict(step.get("result"))
    restored = tool == "vrcforge_restore_checkpoint" and result.get("restored") is True
    return (result.get("persistent") is not False and result.get("preview") is not True
            and (_committed(step, result) or restored or result.get("mutationApplied") is True))


def build(steps, *, capture_action_slots: dict[str, set[tuple[str, str, int]]] | None = None,
          delivery_turns: set[str] | None = None, runtime_frames=None):
    """Fold ordered, scoped receipts. A parameter write selects a slot, a later observation verifies it."""
    slots: dict[tuple[str, str, int], dict[str, Any]] = {}
    targets = {}
    selectors = {}
    dedicated = set()
    selected = {}
    settled = set()
    delivered = set()
    switches = {}
    starts = {}
    affected_states = set()
    candidates = {}
    for step in steps:
        delivering = delivery_turns is not None and step["clientTurnId"] in delivery_turns
        tool = step.get("tool")
        result = ensure_dict(step.get("result"))
        avatar = receipt_avatar_path({"result": result, "arguments": ensure_dict(step.get("harnessArguments"))})
        parameter = str(result.get("parameterName") or "")
        owner = (avatar, parameter)
        success = (step.get("status") in {"done", "executed", "applied", "completed"}
                   and result.get("ok") is True and result.get("preview") is not True)
        committed = _committed(step, result)
        if tool == runtime_review.START:
            # An approved asynchronous start is pending until get returns the terminal receipt.
            pending = (step.get("status") in {"pending", "running"} and result.get("ok") is True
                       and result.get("status") == "pending" and result.get("preview") is not True)
            if (pending or success) and result.get("jobId") and (committed or result.get("mutationStarted") is True):
                starts[result["jobId"]] = step
            continue
        if tool == runtime_review.READ:
            run = result.get("observationRunId")
            if not success or not run or run not in starts:
                continue
            start = starts[run]
            for sample, views in runtime_review.samples(step, start["result"]):
                measurements = [ensure_dict(row.get("measurement")) for row in rows(sample, "regions") if not row.get("omitted")]
                reports = [ensure_dict(m.get("meshCoverage")) for m in measurements]
                state = (run, sample["stateIndex"])
                if (any(ensure_dict(m.get("layerFit")).get("status") == "protrusion" for m in measurements)
                        or any((_integer(pair.get("confirmedProtrudingCount")) or 0) > 0
                               for report in reports for pair in rows(report, "pairs"))):
                    affected_states.add(state)
                if not views:
                    continue
                measured = not any(root == avatar for root, _, _ in slots) and any(
                    _measured(report, avatar, ()) for report in reports)
                for reading in rows(sample, "parameters"):
                    pair = (avatar, reading["parameterName"])
                    key = (*pair, _value(reading["actual"]))
                    if key not in slots:
                        continue
                    slot = slots[key]
                    if delivering:
                        delivered.add(pair)
                    measured = any(_measured(report, avatar, targets.get(key)) for report in reports)
                    slot.update(gmVerified=True, stale=False, meshChecked=slot["meshChecked"] or measured)
                    for view, preview in views:
                        _record_view(slot, result, view, preview, step)
                if runtime_frames is not None:
                    for _, preview in views:
                        candidates[preview["preview"]["resourceUri"]] = (state, measured)
            continue
        if tool == _PARAMETER_WRITE:
            selected.pop(owner, None)
            settled.discard(owner)
            value = _value(result.get("afterValue"))
            if (success and committed and result.get("readbackVerified") is True
                    and value == _value(result.get("requestedValue")) and (*owner, value) in slots):
                selected[owner] = value
                if delivering:
                    switches.setdefault(owner, set()).add(value)
                    if len(switches[owner]) > 1:
                        delivered.add(owner)
            continue
        if tool in {"vrcforge_set_play_mode", "vrcforge_gesture_manager_enter_play_mode"}:
            selected.clear()
            settled.clear()
            continue
        if invalidates_views(step):
            starts.clear()
            candidates.clear()
            selected.clear()
            settled.clear()
            if capture_action_slots is not None:
                capture_action_slots.clear()
            for slot in slots.values():
                slot.update(stale=True, gmVerified=False, viewCoverage=[], meshChecked=False, captures=[])
            verified = result.get("readbackVerified", result.get("verified") and result.get("persistedReadback"))
            if not (success and committed and avatar and verified is True) or result.get("verified") is False:
                continue
            if tool == _WARDROBE_WRITE and parameter:
                value = _value(result.get("assignedValue"))
                if value is None:
                    continue
                if delivering:
                    delivered.add(owner)
                default = _value(result.get("wardrobeDefaultValue"))
                if default is not None:
                    names = [n for n in ensure_list(result.get("defaultWardrobeStateNames")) if isinstance(n, str) and n]
                    dedicated.add((*owner, default))
                    slots.setdefault((*owner, default), _slot(*owner, default, "、".join(names) or "默认档"))
                key = (*owner, value)
                slots[key] = _slot(*owner, value, str(result.get("outfitName") or result.get("fxStateName") or value))
                targets[key] = [_target_path(avatar, path) for path in ensure_list(result.get("onObjects"))
                                if isinstance(path, str) and path]
                dedicated.add(key)
            else:
                written = selectors.setdefault(avatar, _WrittenSelectors(avatar))
                if written.record(tool, result):
                    entries = {key: (label, paths) for key, label, paths in written.project() if key not in dedicated}
                    for key in written.keys - entries.keys() - dedicated:
                        if delivering:
                            delivered.add(key[:2])
                        slots.pop(key, None)
                        targets.pop(key, None)
                    for key, (label, paths) in entries.items():
                        if delivering and (key not in slots or slots[key]["name"] != label or targets[key] != paths):
                            delivered.add(key[:2])
                        slots.setdefault(key, _slot(*key, label))["name"] = label
                        targets[key] = paths
                    written.keys = set(entries)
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
            if capture_action_slots is not None and tool in CAPTURE_TOOLS | {"vrcforge_capture_views"}:
                action_id = step.get("actionId")
                captures = result.get("captures") if isinstance(result.get("captures"), list) else [result]
                target_paths = {
                    str(ensure_dict(capture.get("cameraEvidence")).get("targetPath")
                        or capture.get("avatarPath") or avatar or "").strip("/")
                    for capture in captures if isinstance(capture, dict)
                }
                if isinstance(action_id, str) and any(
                    target == root or any(_under(target, obj) for obj in targets.get(key, ()))
                    for target in target_paths
                ):
                    capture_action_slots.setdefault(action_id, set()).add(key)
            turn, source = step["clientTurnId"], step["captureSessionId"]
            if tool == "vrcforge_capture_views" and avatar == root and name in readings:
                for frame, preview in avatar_view_previews(result):
                    camera = ensure_dict(frame.get("cameraEvidence") or result.get("cameraEvidence"))
                    target = camera.get("targetPath") or frame.get("avatarPath") or result.get("avatarPath")
                    if target != root:
                        continue
                    _record_view(slot, result, frame, preview, step)
            elif tool in CAPTURE_TOOLS and result.get("readbackVerified") is True:
                for capture in rows(result, "captures") if isinstance(result.get("captures"), list) else (result,):
                    target = ensure_dict(capture.get("cameraEvidence")).get("targetPath") or avatar
                    if not runtime_review.diagnostic(capture) and (target == root or any(_under(target, obj) for obj in targets.get(key, ()))):
                        for preview in public_capture_previews(capture):
                            _record(slot, preview, turn, source)
            elif tool == "vrcforge_inspect_skinned_mesh_deformation":
                if _measured(ensure_dict(result.get("meshCoverage")), root, targets.get(key)):
                    slot["meshChecked"] = True
    for uri, (state, measured) in candidates.items():
        run = state[0]
        start = starts[run]
        runtime_frames[uri] = (run, start.get("harnessObservedAt") or start.get("observedAt"),
                               measured, state in affected_states)
    ordered = [slots[key] for key in sorted(slots) if delivery_turns is None or key[:2] in delivered]
    if not ordered:
        return {}
    return {"slots": ordered, "notice": missing_notice(ordered)}
