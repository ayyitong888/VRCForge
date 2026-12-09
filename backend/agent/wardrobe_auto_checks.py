"""Attach scoped wardrobe checks to the existing system-owned TODO journal."""

from __future__ import annotations

import math
import os
from collections import defaultdict

from backend.common.values import ensure_dict, ensure_list
from backend.context.engram_graph import regions_in
from backend.tasks.todo_gates import ACTIVE_STATUSES, pending_chest_author_read, receipt_avatar_path
from backend.tasks.todo_wardrobe_evidence import FX_SCAN


_OUTFIT_CHANGES = {
    "vrcforge_add_wardrobe_outfit", "vrcforge_manage_wardrobe", "vrcforge_add_outfit",
    "vrcforge_setup_outfit", "vrcforge_add_outfit_part",
}
_SHAPE_OBSERVATIONS = {"vrcforge_scan_blendshapes", "vrcforge_apply_blendshapes"}
_LIMBS = {
    "upper_arm": "上臂", "forearm": "前臂", "thigh": "大腿", "calf": "小腿", "foot": "脚跟与足部",
}


def _enabled(setting: str) -> bool:
    return os.environ.get(setting, "1").strip().lower() not in {"0", "false", "off", "no"}


def _check(avatar, key, region, kind, summary, observed_at):
    return {"checkId": f"{key}@{avatar}", "origin": "harness", "category": "visual_review",
            "status": "open", "avatarPath": avatar, "region": region, "requiredEvidenceKind": kind,
            "summaryOneLine": summary, "observedAfter": observed_at}


def _wardrobe_checks(avatar, observed_at):
    checks = [_check(avatar, "wardrobe:chest", "chest", "chest_author_default_then_closeup",
                     "胸档位：先用 unity_scan_fx_animator 找作者默认状态，再用 unity_scan_animation_bindings 读曲线并比对素体与启用衣物，最后拍胸部近景（focusRegion=chest）", observed_at)]
    for segment, name in _LIMBS.items():
        for side, side_name in (("left", "左"), ("right", "右")):
            region = f"{segment}_{side}"
            instruction = ("实测鞋面穿出和鞋底相对参考面的读数" if segment == "foot"
                           else "核对启用衣物的该段蒙皮权重，露出的部分须完整。保留覆盖处的作者缩体。构建删面须每套都盖住")
            checks.append(_check(avatar, f"wardrobe:{region}", region, "wardrobe_limb_geometry",
                                 f"{side_name}{name}：{instruction}", observed_at))
    return checks


def _suspected_chest_stack(result, avatar):
    weights = defaultdict(set)

    def record(row, *, default_path=""):
        path = row.get("rendererPath") or default_path
        name = row.get("blendshapeName") or row.get("name")
        weight = row.get("currentWeight", row.get("targetWeight"))
        if (isinstance(path, str) and path.strip("/").startswith(avatar + "/") and "chest" in regions_in(name)
                and type(weight) in (int, float) and math.isfinite(weight) and weight != 0):
            weights[path.strip("/")].add(name)

    for field in ("blendshapes", "appliedAdjustments", "otherActiveBlendshapes"):
        for row in map(ensure_dict, ensure_list(result.get(field))):
            if field == "otherActiveBlendshapes":
                for shape in map(ensure_dict, ensure_list(row.get("blendshapes"))):
                    record(shape, default_path=row.get("rendererPath"))
            else:
                record(row)
    for field, nested in (("nonZeroByRenderer", "nonZeroBlendshapes"), ("coActiveNonZeroOnTouchedRenderers", "blendshapes")):
        for group in map(ensure_dict, ensure_list(result.get(field))):
            for shape in map(ensure_dict, ensure_list(group.get(nested))):
                record(shape, default_path=group.get("rendererPath"))
    return next(((path, sorted(names)) for path, names in weights.items() if len(names) > 1), None)


def attach_wardrobe_auto_checks(progress, session_id, project_root, receipt, observed_at, *, known_wardrobe_switch=False):
    if not (session_id and project_root and receipt and observed_at):
        return
    result = receipt["result"]
    if result.get("ok") is False or result.get("error") or not (avatar := receipt_avatar_path(receipt)):
        return
    tool, kind = receipt["tool"], receipt["kind"]
    outfit_change = kind == "write" and (tool in _OUTFIT_CHANGES or known_wardrobe_switch)
    wardrobe_checks = _wardrobe_checks(avatar, observed_at) if outfit_change and _enabled("VRCFORGE_WARDROBE_AUTO_CHECKS") else []
    stack = (_suspected_chest_stack(result, avatar)
             if tool in _SHAPE_OBSERVATIONS and _enabled("VRCFORGE_CHEST_STACK_AUTO_CHECK") else None)
    if not (wardrobe_checks or stack):
        return
    items = progress.scoped_todos(session_id, project_root)
    active = next((item for item in items if item["status"] in ACTIVE_STATUSES), None)
    if not active:
        return
    existing = {row["checkId"]: row for row in active.get("harnessChecks", ())}
    if known_wardrobe_switch:
        # Runtime round-trip checks also switch costumes. Preserve the original
        # observation window rather than reopening every check on the way back.
        wardrobe_checks = [row for row in wardrobe_checks if row["checkId"] not in existing]
    if stack:
        path, names = stack
        chest = _check(avatar, "wardrobe:chest", "chest", "chest_author_default_then_closeup",
                       "疑似胸型叠加：先用 unity_scan_fx_animator 找原装默认动画，再用 unity_scan_animation_bindings 核对哪些键能共存，最后拍胸部近景（focusRegion=chest）", observed_at)
        chest.update(rendererPath=path, blendshapeNames=names)
        # Repeated unchanged reads must not invalidate the evidence needed to settle the same check.
        previous = existing.get(chest["checkId"], {})
        if previous.get("rendererPath") != path or previous.get("blendshapeNames") != names:
            wardrobe_checks.append(chest)
    if wardrobe_checks and progress.attach_harness_checks(session_id, project_root, wardrobe_checks, (active["progressId"],)):
        progress.publish(session_id, project_root)


def check_chest_capture_prerequisite(progress, session_id, project_root, tool, arguments, steps):
    if (tool != "vrcforge_capture_screenshot" or arguments.get("focusRegion") != "chest"
            or not session_id or not project_root or not arguments.get("avatarPath")):
        return None
    avatar = arguments["avatarPath"].strip("/")
    for item in progress.scoped_todos(session_id, project_root):
        if item["status"] not in ACTIVE_STATUSES:
            continue
        for check in item.get("harnessChecks", ()):
            if (check.get("requiredEvidenceKind") != "chest_author_default_then_closeup"
                    or check.get("status") != "open" or check.get("avatarPath") != avatar):
                continue
            flag = "VRCFORGE_CHEST_STACK_AUTO_CHECK" if check.get("blendshapeNames") else "VRCFORGE_WARDROBE_AUTO_CHECKS"
            if _enabled(flag) and (needed := pending_chest_author_read(item, check, steps)):
                code = "chest_author_default_read_required"
                summary = ("先用 unity_scan_fx_animator 读取该角色的作者默认状态和动画。" if needed == FX_SCAN
                           else "先用 unity_scan_animation_bindings 读该默认动画的胸部形态键实际曲线。")
                state = {"toolRoutingStarted": False, "mutationStarted": False}
                return {"status": "not_executed",
                        "result": {"ok": False, "code": code, "summary": summary, "requiredReadTool": needed, **state},
                        "outcome": {"status": "not_executed", "reason": code, "summary": summary,
                                    "error": {"code": code, "message": summary, "retryable": True}, **state}}
