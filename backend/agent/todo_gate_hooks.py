"""Bind TODO pointer reads to the native epoch and retain scoped receipt facts."""

from __future__ import annotations

import json
import ntpath
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone

from agent_progress_evidence import accepted_receipt, matched_checks
from agent_receipt_facts import extract_receipt_facts
from backend.agent.wardrobe_auto_checks import attach_wardrobe_auto_checks
from backend.common.values import ensure_dict, ensure_list, utc_now_iso
from backend.compaction.completion_facts import RUNTIME_READ
from backend.context.engram_graph import derive_suspicion_checks, measured_regions_for_write, objection_regions, regions_in
from backend.tasks import asset_trials, questions as question_tasks
from backend.tasks.progress import cited_progress_refs, progress_investigation_uses
from backend.tasks.todo_gates import (
    ACTIVE_STATUSES, UNCHECKED_TODO_STATUSES, is_evidence_observation, receipt_avatar_path,
)
from backend.tasks.todo_pointer import WARDROBE_POINTER_ID, WARDROBE_SCAN_TOOL, pointer_stale, todo_pointer_read_call
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, FX_SCAN, wardrobe_effect_groups
from backend.tools.avatar_arguments import AVATAR_ARGUMENTS, AVATAR_PATH, avatar_path_argument
from backend.tools.contracts import resolve_catalog_tool


_CODE = "todo_pointer_read_required"
_RECEIPT_ARGUMENTS = (
    "rendererPath", "gameObjectPath", "game_object_path",
    "objectPath", "targetPath", "outfitPath", "outfit_path", "animatorRootPath",
)
_WARDROBE_WRITES = frozenset({"vrcforge_create_wardrobe", "vrcforge_add_wardrobe_outfit", "vrcforge_manage_wardrobe"})
_OUTFIT_WRITES = _WARDROBE_WRITES | {"vrcforge_add_outfit", "vrcforge_setup_outfit", "vrcforge_add_outfit_part"}
_FACE_WRITES = frozenset({"vrcforge_run_face_tuning", "vrcforge_apply_tuning_preset"})
_MORPH_WRITES = _FACE_WRITES | {"vrcforge_apply_blendshapes", "vrcforge_undo_blendshapes"}
_WARDROBE_EFFECT_WRITES = frozenset({"vrcforge_write_animation_curve"})
_SUSPICION_WRITES = _MORPH_WRITES | _OUTFIT_WRITES | _WARDROBE_EFFECT_WRITES
_MA_COMPONENT_WRITE = "vrcforge_add_modular_avatar_component"


def _shape_changer(value):
    return "shapechanger" in "".join(value.lower().replace("_", " ").split())


def _observed_wardrobes(steps, avatar):
    for step in reversed(steps):
        if step.get("tool") != "vrcforge_scan_wardrobe" or step.get("status") != "executed":
            continue
        result = ensure_dict(step.get("result"))
        if result.get("ok") is not False and receipt_avatar_path({"arguments": ensure_dict(step.get("harnessArguments")), "result": result}) == avatar:
            return [row for row in map(ensure_dict, ensure_list(result.get("wardrobes")))
                    if len(ensure_list(row.get("outfits"))) > 1]
    return []


def _bound_wardrobes(progress, session_id, project_root, avatar):
    items = progress.scoped_todos(session_id, project_root)
    bound = {}
    for item in items:
        if item.get("status") in {"completed", "cancelled", "deleted"}:
            continue
        for check in ensure_list(item.get("harnessChecks")):
            if (check.get("requiredEvidenceKind") == "wardrobe_roundtrip_readback"
                    and (check.get("avatarPath") or "").strip("/") == avatar):
                parameter = check.get("wardrobeParameter", "")
                bound[parameter] = {"parameterName": parameter, "parameterDefault": check.get("wardrobeDefault")}
    return list(bound.values())


def _wardrobe_check(check, source):
    parameter = source.get("parameterName")
    if not isinstance(parameter, str) or not parameter:
        return check
    default = source.get("wardrobeDefaultValue", source.get("parameterDefault"))
    return {**check, "checkId": f"{check['checkId']}:{parameter}", "wardrobeParameter": parameter,
            **({"wardrobeDefault": default} if type(default) in (int, float) else {})}


def attach_write_checks(progress, session_id, project_root, receipt, steps=()):
    if not (session_id and project_root and receipt and receipt["kind"] == "write"):
        return
    tool, arguments, result = receipt["tool"], receipt["arguments"], receipt["result"]
    if result.get("ok") is False or result.get("error"):
        return
    avatar = receipt_avatar_path(receipt)
    wardrobe = tool == "vrcforge_add_wardrobe_outfit" or tool == "vrcforge_add_outfit" and arguments.get("manageWardrobe") is True
    driver = str(result.get("componentType") or arguments.get("componentType") or "")
    if tool not in _SUSPICION_WRITES and not (tool == _MA_COMPONENT_WRITE and _shape_changer(driver)):
        return
    renderers = {}
    adjustments = ensure_list(result.get("appliedAdjustments"))
    for row in map(ensure_dict, adjustments):
        if isinstance(path := row.get("rendererPath"), str) and path:
            renderers.setdefault(path, [path.rsplit("/", 1)[-1]]).append(row.get("blendshapeName") or row.get("name"))
    if not renderers and isinstance(path := result.get("rendererPath") or arguments.get("rendererPath"), str) and path:
        renderers[path] = [path.rsplit("/", 1)[-1]]
    outfit = str(result.get("outfitPath") or arguments.get("outfitPath") or arguments.get("outfit_path")
                 or arguments.get("gameObjectPath") or arguments.get("game_object_path") or "")
    regions = ("face",) if tool in _FACE_WRITES else regions_in(outfit.removeprefix(avatar + "/"))
    wardrobes = [result] if wardrobe else _observed_wardrobes(steps, avatar) if avatar else []
    direct = tool in (asset_trials.CURVE, asset_trials.SHAPES)
    if direct and avatar and not wardrobes:
        wardrobes = _bound_wardrobes(progress, session_id, project_root, avatar)
    checks = derive_suspicion_checks(renderers, regions, bool(wardrobes),
                                    (driver,), (), avatar_path=avatar, target_path=outfit,
                                    measured_regions=measured_regions_for_write(steps, avatar, renderers) if avatar else None,
                                    requires_readback=tool == "vrcforge_apply_blendshapes" and bool(adjustments))
    if checks and checks[-1]["requiredEvidenceKind"] == "wardrobe_roundtrip_readback":
        template = checks.pop()
        groups = list(wardrobe_effect_groups(receipt, avatar)) if direct else []
        for row in wardrobes:
            base = _wardrobe_check(template, row)
            if not direct:
                checks.append(base)
                continue
            clips = {item.get("clipPath") for item in row.get("outfits", ()) if item.get("clipPath")}
            for clip, effects in groups:
                if not effects or clip and clips and clip not in clips:
                    continue
                check = {**base, "wardrobeEffects": [{"key": list(k), "value": v} for k, v in effects.items()]}
                if clip:
                    check.update(wardrobeClipPath=clip, checkId=f"{base['checkId']}:{clip}")
                check["summaryOneLine"] += " 写后重扫衣柜，默认→目标→切走→切回，核对显隐和目标键值。"
                checks.append(check)
    if checks and progress.attach_harness_checks(session_id, project_root, checks):
        progress.publish(session_id, project_root)


def _settle_trial(progress, session_id, project_root, step, receipt):
    if session_id and receipt and receipt["tool"] in asset_trials.PROBES | {asset_trials.RESTORE}:
        progress.settle_trial(session_id, project_root, {**receipt, "actionId": step.get("actionId"),
                                                         "harnessObservedAt": step.get("harnessObservedAt")})


def attach_resumed_write_checks(progress, session_id, project_root, step, arguments, steps):
    receipt = accepted_receipt(step["tool"], "write", step["actionId"], arguments,
                               step["result"], step["outcome"], status="applied")
    attach_write_checks(progress, session_id, project_root, receipt, steps)
    _settle_trial(progress, session_id, project_root, step, receipt)
    attach_wardrobe_auto_checks(progress, session_id, project_root, receipt, step.get("harnessObservedAt") or utc_now_iso(),
                                known_wardrobe_switch=_is_wardrobe_switch(receipt, steps))


def attach_objection_checks(progress, session_id, project_root, feedback, visual_feedback):
    if not (session_id and project_root) or not (regions := objection_regions(feedback.get("text"))):
        return
    issue = next((row for row in visual_feedback if row["questionId"] == feedback.get("questionId")), {})
    captures = issue.get("reviewedCaptures") or ()
    avatars = {capture["avatarPath"] for capture in captures if capture.get("avatarPath")}
    checks = derive_suspicion_checks({}, (), False, (), regions, avatar_path=next(iter(avatars)) if len(avatars) == 1 else "",
                                    target_path=str(issue.get("visualEvidenceTarget") or ""))
    answered_at = datetime.fromisoformat(issue.get("answeredAt") or utc_now_iso()).astimezone(timezone.utc).isoformat()
    for check in checks:
        check["observedAfter"] = answered_at
    if progress.attach_harness_checks(session_id, project_root, checks, issue.get("reviewedTodoIds") or ()):
        progress.publish(session_id, project_root)


def todo_gate_observe(observe, native_turn):
    if any(item.get("pointerId") and item.get("status") in ACTIVE_STATUSES
           for item in (observe.get("activeTodo") or ())):
        return {**observe, "compactionEpoch": native_turn.compaction_epoch()}
    return observe


def _completion_advisory(plan, assessment, active_todo, *, substantive_progress: bool):
    claim = ensure_dict(plan.get("completionClaim") or plan.get("completion_claim")).get("satisfied")
    if (assessment.get("nextStep") != "done" or assessment.get("completionGate") or claim is False
            or not (claim is True or substantive_progress and str(plan.get("reply") or "").strip())):
        return None
    items = [{key: item[key] for key in ("progressId", "title", "status") if key in item}
             for item in ensure_list(active_todo) if isinstance(item, dict)
             and item.get("status") in UNCHECKED_TODO_STATUSES]
    return {"code": "unchecked_todo", "items": items,
            "message": "These TODOs are still unchecked. Recheck their current state and receipts before reporting them complete."} if items else None


def final_reply_advice(reason, conflicting_writes, plan, assessment, active_todo, *, enabled, substantive_progress,
                       native_turn, steps, questions, session_id, project_root):
    if reason and not conflicting_writes and question_tasks.find_current_pending_question(
        steps, questions, session_id=session_id, project_root=project_root,
    ):
        # The model finished independent work. Settlement returns the pending card.
        reason = ""
    if enabled and not reason and (advisory := _completion_advisory(
        plan, assessment, active_todo, substantive_progress=substantive_progress,
    )):
        plan["todoCompletionAdvisory"] = advisory
        if native_turn is not None:
            native_turn.append_hidden_after_pending_calls(
                "Runtime TODO reminder (data): " + json.dumps(advisory, ensure_ascii=False),
            )
    return reason


def progress_scope_steps(tool, params, task_loop, steps):
    if not tool.startswith("vrcforge_progress_"):
        return ()
    if cited_progress_refs(progress_investigation_uses(params)):
        return (*task_loop.historical_steps(), *steps)
    return tuple(steps)


@contextmanager
def bind_completion_receipts(progress, tool, receipts):
    if not receipts or not tool.startswith("vrcforge_progress_"):
        yield
        return
    token = progress.turn.set(replace(progress.turn.get(), completion_receipts=tuple(receipts)))
    try:
        yield
    finally:
        progress.turn.reset(token)


def project_completion_receipt(receipt, plan, read_catalog):
    """Preserve the executed projection when a runtime tool has several projections."""
    runtime = receipt["tool"]
    display = plan.get("writeDisplayTool") or plan.get("skillDisplayTool")
    catalog = read_catalog() if display else ()
    projection = resolve_catalog_tool(catalog, display or runtime)
    if projection and projection.runtime_name == runtime:
        canonical = resolve_catalog_tool(catalog, runtime)
        names = (projection.name, runtime) if canonical == projection else (projection.name,)
    else:
        names = () if any(tool.runtime_name == runtime for tool in catalog) else (runtime,)
    return {**receipt, "completionTools": names}


def check_pre_write_pointer_gate(
    progress, native_turn, session_id, project_root, kind, definition, *, tool="", arguments=None, full_permission=False,
):
    if not session_id or not (kind == "write" or definition and definition.write):
        return None
    active = progress.active_harness_pointer(session_id, project_root)
    if not active:
        return None
    call = todo_pointer_read_call(active)
    mismatch = {}
    if active["pointerId"] == WARDROBE_POINTER_ID:
        args = arguments or {}
        if tool not in _SUSPICION_WRITES and tool != "vrcforge_gesture_manager_set_parameter" and not (
            tool == _MA_COMPONENT_WRITE and _shape_changer(str(args.get("componentType") or ""))
        ):
            return None
        # For saved presets avatar_path still binds context, not the override.
        target = avatar_path_argument(
            {key: value for key, value in args.items() if key != "avatar_path"}
            if tool == "vrcforge_apply_tuning_preset" else args
        )
        todo_avatar = call["arguments"][AVATAR_PATH] if call else ""
        if target and todo_avatar and target != todo_avatar:
            mismatch = {"writeAvatarPath": target, "todoAvatarPath": todo_avatar}
    if mismatch:
        code = "todo_avatar_target_mismatch"
        summary = (
            f"Write targets Avatar {mismatch['writeAvatarPath']}; "
            f"the current TODO checks Avatar {mismatch['todoAvatarPath']}."
        )
        if full_permission:
            return {"warning": {"code": code, "summary": summary, "progressId": active["progressId"], **mismatch}}
    elif not pointer_stale(active, native_turn.compaction_epoch()):
        return None
    elif call:
        code = _CODE
        command = f"{call['tool']}({json.dumps(call['arguments'], ensure_ascii=False, separators=(',', ':'))})"
        summary = f"Read the TODO pointer before writing: {command}"
    else:
        code = _CODE
        summary = f"TODO pointer {active['pointerId']} has no read call. Update its harness binding."
    result = {"code": code, "summary": summary, "progressId": active["progressId"], **mismatch,
              "pointerId": active["pointerId"], "pointerReadCall": call,
              "mutationStarted": False, "toolRoutingStarted": False}
    outcome = {"status": "not_executed", "summary": summary, "reason": code,
               "error": {"code": code, "message": summary, "retryable": True},
               "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
               "checkpointRecoveryRequired": False, "safeToRetry": True}
    return {"status": "not_executed", "result": result, "outcome": outcome}


_RESTORED_INSTALL_WRITES = frozenset({
    "vrcforge_install_vpm_package", "vrcforge_package_install_request", "vrcforge_import_outfit_package",
})


def _path_identity(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    return ntpath.normcase(ntpath.normpath(value.strip().replace("/", "\\")))


def _receipt_views(step):
    pending = [ensure_dict(step.get("result"))]
    seen = set()
    while pending and len(seen) < 12:
        view = pending.pop(0)
        if id(view) in seen:
            continue
        seen.add(id(view))
        yield view
        for key in ("result", "payload", "structuredContent", "data"):
            nested = view.get(key)
            if isinstance(nested, dict):
                pending.append(nested)


def _successful_current_step(step):
    if step.get("historical") is True:
        return False
    outcome = ensure_dict(step.get("outcome"))
    if (outcome.get("error") or step.get("error")
            or str(outcome.get("status") or step.get("status") or "").casefold()
            not in {"ok", "done", "verified", "executed", "completed", "applied"}):
        return False
    return True


def _matching_install_read(tool, arguments, steps, project_root):
    project = _path_identity(arguments.get("projectPath") or arguments.get("project_path") or project_root)
    if tool in {"vrcforge_install_vpm_package", "vrcforge_package_install_request"}:
        package_id = str(arguments.get("packageId") or arguments.get("package_id") or "").casefold()
        for step in steps:
            if step.get("tool") != "vrcforge_package_install_plan" or not _successful_current_step(step):
                continue
            for result in _receipt_views(step):
                state = ensure_dict(result.get("packageState"))
                if (result.get("ok") is True and result.get("readOnly") is True
                        and _path_identity(result.get("projectPath")) == project
                        and str(state.get("packageId") or "").casefold() == package_id):
                    return True
        return False
    package = _path_identity(arguments.get("packagePath") or arguments.get("package_path"))
    for step in steps:
        if step.get("tool") != "vrcforge_plan_outfit_import" or not _successful_current_step(step):
            continue
        for result in _receipt_views(step):
            if result.get("ok") is not True or result.get("preview") is not True:
                continue
            plan = ensure_dict(result.get("plan"))
            source = ensure_dict(plan.get("source"))
            if (_path_identity(plan.get("projectPath")) == project
                    and _path_identity(source.get("path")) == package):
                return True
    return False


def _restored_install_readback_decision(native_turn, session_id, project_root, kind, definition,
                                        tool, arguments, steps):
    if not session_id or not (kind == "write" or definition and definition.write) or tool not in _RESTORED_INSTALL_WRITES:
        return None
    graph_reader = getattr(native_turn, "native_handoff_graph", None)
    graph = graph_reader() if callable(graph_reader) else None
    node = ensure_dict(ensure_dict(ensure_dict(graph).get("nodes")).get("verified-receipt-facts"))
    facts = ensure_list(node.get("verifiedReceiptFacts"))
    args = ensure_dict(arguments)
    avatar = avatar_path_argument(args)
    same_avatar = bool(avatar) and any(
        fact.get("kind") == "completion" and fact.get("capability") == "face_tracking"
        and fact.get("status") == "completed" and _path_identity(fact.get("target")) == _path_identity(avatar)
        for fact in map(ensure_dict, facts)
    )
    imported_source = next((fact for fact in map(ensure_dict, facts)
                            if fact.get("kind") == "path" and fact.get("installed") is True
                            and fact.get("source") == "vrcforge_import_outfit_package"
                            and _path_identity(fact.get("target")) == _path_identity(
                                args.get("packagePath") or args.get("package_path"))), None)
    if not same_avatar and not (tool == "vrcforge_import_outfit_package" and imported_source):
        return None
    if _matching_install_read(tool, args, steps, project_root):
        return None

    if tool in {"vrcforge_install_vpm_package", "vrcforge_package_install_request"}:
        read_arguments = {
            "projectPath": args.get("projectPath") or args.get("project_path") or project_root,
            "packageId": args.get("packageId") or args.get("package_id"),
        }
        for key in ("packageVersion", "upgrade"):
            if key in args:
                read_arguments[key] = args[key]
        read_tool = "vrcforge_package_install_plan"
    else:
        read_arguments = {
            "packagePath": imported_source.get("value") if imported_source else args.get("packagePath") or args.get("package_path"),
            "projectPath": args.get("projectPath") or args.get("project_path") or project_root,
        }
        read_tool = "vrcforge_plan_outfit_import"
    if not read_arguments.get("projectPath") or (read_tool == "vrcforge_package_install_plan" and not read_arguments.get("packageId")):
        return None
    source_receipt_id = str((imported_source or {}).get("receiptId") or "")
    summary = ("A restored face-tracking completion matches this Avatar. Read the exact package state before repeating the install."
               if same_avatar else "This exact UnityPackage source was already imported. Read its current project plan before importing it again.")
    result = {
        "code": "restored_install_readback_required", "summary": summary,
        "progressId": "", "pointerReadCall": {"tool": read_tool, "arguments": read_arguments},
        "sourceReceiptId": source_receipt_id, "mutationStarted": False, "toolRoutingStarted": False,
    }
    outcome = {"status": "not_executed", "summary": summary, "reason": result["code"],
               "error": {"code": result["code"], "message": summary, "retryable": True},
               "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
               "checkpointRecoveryRequired": False, "safeToRetry": True}
    return {"status": "not_executed", "result": result, "outcome": outcome}


def pre_write_pointer_decision(*args, steps=(), **kwargs):
    if len(args) >= 6:
        if (args[4] == "write" or args[5] and args[5].write) and (blocked := asset_trials.before_probe(
                args[0], args[2], args[3], kwargs.get("tool"), ensure_dict(kwargs.get("arguments")))):
            return blocked, None
        decision = _restored_install_readback_decision(
            args[1], args[2], args[3], args[4], args[5],
            kwargs.get("tool", ""), kwargs.get("arguments"), steps,
        )
        if decision:
            return decision, None
    decision = check_pre_write_pointer_gate(*args, **kwargs)
    if decision and (warning := decision.get("warning")):
        return None, warning
    return decision, None


def attach_pointer_warning(step_payload, loop_step, warning):
    outcome = ensure_dict(step_payload.get("outcome"))
    data = ensure_dict(outcome.get("data"))
    outcome["data"] = {**data, "todoTargetWarning": warning,
                       "journalWarnings": [*ensure_list(data.get("journalWarnings")), warning["summary"]]}
    outcome["summary"] = " ".join(filter(None, (outcome.get("summary"), warning["summary"])))
    step_payload["outcome"] = loop_step["outcome"] = outcome


def retain_evidence_step(step, arguments, observed_at):
    """Retain selectors excluded from the public step, without copying arguments wholesale."""
    if (step["kind"] != "write" and not is_evidence_observation(step["tool"])
            and step["tool"] not in ("vrcforge_scan_wardrobe", asset_trials.MATERIAL_READ)):
        return
    step["harnessObservedAt"] = datetime.fromisoformat(observed_at).astimezone(timezone.utc).isoformat()
    selectors = {key: arguments[key] for key in _RECEIPT_ARGUMENTS if isinstance(arguments.get(key), str)}
    if avatar := avatar_path_argument(arguments):
        selectors[AVATAR_PATH] = avatar
    if step["tool"] == ANIMATION_BINDINGS:
        clips = arguments.get("clipPaths") or arguments.get("clip_paths")
        if isinstance(clips, list) and all(isinstance(clip, str) for clip in clips):
            selectors["clipPaths"] = clips
    if selectors:
        step["harnessArguments"] = selectors


def _is_wardrobe_switch(receipt, steps):
    if not receipt or receipt["tool"] != "vrcforge_gesture_manager_set_parameter":
        return False
    result = receipt["result"]
    return (result.get("readbackVerified") is True and result.get("beforeValue") != result.get("afterValue")
            and any(row.get("parameterName") == result.get("parameterName")
                    for row in _observed_wardrobes(steps, receipt_avatar_path(receipt))))


def after_tool_result(progress, native_turn, session_id, project_root, step, receipt, arguments, observed_at, todo_items,
                      *, requested_arguments, steps=()):
    retain_evidence_step(step, arguments, observed_at)
    if receipt and receipt["tool"] == RUNTIME_READ:
        receipt["milestones"] = extract_receipt_facts([{**step, "receiptId": receipt["id"]}])
    _settle_trial(progress, session_id, project_root, step, receipt)
    attach_write_checks(progress, session_id, project_root, receipt, steps)
    attach_wardrobe_auto_checks(progress, session_id, project_root, receipt, step.get("harnessObservedAt") or observed_at,
                                known_wardrobe_switch=_is_wardrobe_switch(receipt, steps))
    if not (session_id and receipt and receipt["kind"] in {"read", "skill"}
            and receipt["result"].get("ok") is not False
            and receipt["outcome"].get("status") in {"ok", "done"}):
        return

    observed_avatar = ""
    if receipt["tool"] == WARDROBE_SCAN_TOOL:
        requested_avatar = avatar_path_argument(requested_arguments)
        project_keys = ("projectPath", "project_path")
        if (requested_avatar and receipt_avatar_path({**receipt, "arguments": {}}) == requested_avatar
                and not requested_arguments.keys() - {*AVATAR_ARGUMENTS, *project_keys}
                and all(ntpath.normcase(ntpath.normpath(str(requested_arguments[k]))) ==
                        ntpath.normcase(ntpath.normpath(str(project_root))) for k in project_keys if k in requested_arguments)):
            observed_avatar = requested_avatar

    def consumed(call):
        if receipt["tool"] == call["tool"] == WARDROBE_SCAN_TOOL:
            return bool(observed_avatar) and observed_avatar == call["arguments"].get(AVATAR_PATH)
        return requested_arguments.keys() == call["arguments"].keys() and bool(matched_checks(
            [{**call, "result": {}}], {}, [{**receipt, "arguments": requested_arguments}],
        ))

    if not observed_avatar and todo_items is not None and not any(
        item.get("status") in ACTIVE_STATUSES and (call := todo_pointer_read_call(item)) and consumed(call)
        for item in todo_items
    ):
        return
    progress.note_harness_pointer_read(
        session_id, project_root, native_turn.compaction_epoch, consumed, observed_avatar=observed_avatar,
    )
