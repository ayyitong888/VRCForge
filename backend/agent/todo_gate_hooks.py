"""Bind TODO pointer reads to the native epoch and retain scoped receipt facts."""

from __future__ import annotations

import json
import ntpath
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone

from agent_progress_evidence import accepted_receipt, matched_checks
from agent_receipt_facts import extract_receipt_facts
from backend.common.values import ensure_dict, ensure_list
from backend.compaction.completion_facts import (
    DRIVER_SCAN, FACE_TRACKING, RUNTIME_READ, TRACKING_READS, confirmed_milestones, merge_receipts,
)
from backend.tasks import asset_trials, questions as question_tasks
from backend.tasks.progress import cited_progress_refs, progress_investigation_uses
from backend.tasks.todo_gates import (
    ACTIVE_STATUSES, UNCHECKED_TODO_STATUSES, is_evidence_observation,
)
from backend.tasks.todo_pointer import (
    WARDROBE_POINTER_ID, WARDROBE_SCAN_TOOL, todo_avatar_path, todo_pointer_read_call,
)
from backend.tasks.todo_wardrobe_evidence import ANIMATION_BINDINGS, receipt_avatar_path
from backend.tools.avatar_arguments import AVATAR_PATH, avatar_path_argument
from backend.tools.contracts import resolve_catalog_tool
from credential_redaction import redact_credential_text
from unity_read_input_schemas import PROGRESS_MUTATION_SCHEMAS


_RECEIPT_ARGUMENTS = (
    "rendererPath", "gameObjectPath", "game_object_path",
    "objectPath", "targetPath", "outfitPath", "outfit_path", "animatorRootPath",
)
PROGRESS_MUTATIONS = frozenset({
    "vrcforge_progress_replace", "vrcforge_progress_create", "vrcforge_progress_update", "vrcforge_progress_delete",
})
_WARDROBE_WRITES = frozenset({"vrcforge_create_wardrobe", "vrcforge_add_wardrobe_outfit", "vrcforge_manage_wardrobe"})
_OUTFIT_WRITES = _WARDROBE_WRITES | {"vrcforge_add_outfit", "vrcforge_setup_outfit", "vrcforge_add_outfit_part"}
_FACE_WRITES = frozenset({"vrcforge_run_face_tuning", "vrcforge_apply_tuning_preset"})
_MORPH_WRITES = _FACE_WRITES | {"vrcforge_apply_blendshapes", "vrcforge_undo_blendshapes"}
_WARDROBE_EFFECT_WRITES = frozenset({"vrcforge_write_animation_curve"})
_WARDROBE_RELEVANT_WRITES = _MORPH_WRITES | _OUTFIT_WRITES | _WARDROBE_EFFECT_WRITES
_MA_COMPONENT_WRITE = "vrcforge_add_modular_avatar_component"


def _shape_changer(value):
    return "shapechanger" in "".join(value.lower().replace("_", " ").split())


def _bind_wardrobe_target(progress, session_id, project_root, receipt, native_turn):
    if not (session_id and project_root and receipt and receipt["kind"] == "write"):
        return
    if receipt["tool"] != "vrcforge_add_wardrobe_outfit" and not (
        receipt["tool"] == "vrcforge_add_outfit" and receipt["arguments"].get("manageWardrobe") is True
    ):
        return
    avatar = receipt_avatar_path(receipt)
    if not avatar or receipt["result"].get("ok") is False or receipt["result"].get("error"):
        return
    progress.note_wardrobe_target(session_id, project_root, avatar, native_turn.compaction_epoch() if native_turn else 0)


def _settle_trial(progress, session_id, project_root, step, receipt):
    if session_id and receipt and receipt["tool"] in asset_trials.PROBES | {asset_trials.RESTORE}:
        facts = progress.settle_trial(session_id, project_root, {**receipt, "actionId": step.get("actionId"),
                                                                "harnessObservedAt": step.get("harnessObservedAt")})
        if facts:
            asset_trials.bounded_facts(step["result"], facts)
            outcome = step["outcome"]
            data = ensure_dict(outcome.get("data"))
            outcome["data"] = {**data, "journalWarnings": [*ensure_list(data.get("journalWarnings")),
                                                            asset_trials.receipt_warning(facts)]}


def bind_delta(progress, session_id, project_root, plan):
    delta = plan.get("progressDelta")
    if delta:
        for item in progress.scoped_todos(session_id, project_root):
            if item["progressId"] == delta["progressId"]:
                return {**delta, "instanceId": item.get("instanceId")}
    return None


def after_resumed_write(progress, session_id, project_root, step, arguments):
    receipt = accepted_receipt(step["tool"], "write", step["actionId"], arguments,
                               step["result"], step["outcome"], status="applied")
    _bind_wardrobe_target(progress, session_id, project_root, receipt, None)
    _settle_trial(progress, session_id, project_root, step, receipt)


def todo_gate_observe(observe, native_turn):
    if any(item.get("pointerId") and item.get("status") in ACTIVE_STATUSES
           for item in (observe.get("activeTodo") or ())):
        return {**observe, "compactionEpoch": native_turn.compaction_epoch()}
    return observe


def assignment_work(task_id, todos, actions=()):
    if not task_id:
        return []
    task = {"taskId": task_id, "actions": actions}
    return unfinished_task_todos({"task": task}, todos, resumed=True, substantive_progress=False, claim={})


def bind_assignment(request, task, objective, todos):
    """Only work that existed when this user input arrived can accompany it."""
    if not objective or request.get("replacesClientTurnId") or request.get("answerTaskId", task.task_id) != task.task_id:
        return request
    live = assignment_work(task.task_id, todos)
    if live:
        request.update(assignmentTaskId=task.task_id, assignmentObjective=objective, openWork=live)
    else:
        request.pop("answerTaskId", None)
    return request


def current_write_scope(request, seed, active_todo):
    """Recheck live ownership even for queued calls and resumed approvals."""
    scope = dict(request)
    previous = scope.pop("openWork", None)
    task_id = scope.get("assignmentTaskId") or scope.get("answerTaskId")
    if task_id and task_id == seed.get("taskId") and not scope.get("replacesClientTurnId"):
        actions = () if previous is not None else seed.get("actions") or seed.get("priorActions", ())
        live = assignment_work(task_id, active_todo, actions)
        if previous is not None:
            admitted = {(item["progressId"], item.get("instanceId"), item.get("title")) for item in previous}
            live = [item for item in live if (item["progressId"], item.get("instanceId"), item.get("title")) in admitted]
        if live:
            scope["openWork"] = live
    return scope


def unfinished_task_todos(assessment, active_todo, *, resumed, substantive_progress, claim):
    """A task owns the instances it created. An explicit resume also carries its progress receipts."""
    if not (resumed or substantive_progress or claim.get("satisfied") is not None):
        return []
    task = ensure_dict(assessment.get("task"))
    owned = set()
    for action in task.get("actions", ()) if resumed else ():
        if action.get("status") != "completed" or action.get("tool") not in PROGRESS_MUTATION_SCHEMAS:
            continue
        refs = ensure_dict(action["outcome"].get("references"))
        for ref in [*ensure_list(refs.get("items")), refs.get("progress")]:
            if isinstance(ref, dict) and ref.get("instanceId"):
                owned.add((ref.get("progressId"), ref["instanceId"]))
    return [{key: item[key] for key in ("progressId", "instanceId", "title", "status") if key in item}
            for item in active_todo or () if item.get("status") in {"pending", *ACTIVE_STATUSES}
            and (item.get("ownerTaskId") == task.get("taskId") if item.get("ownerTaskId") else
                 (item.get("progressId"), item.get("instanceId")) in owned)]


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
            native_turn.append_hidden(
                "Runtime TODO reminder (data): " + json.dumps(advisory, ensure_ascii=False),
            )
    return reason


def progress_scope_steps(tool, params, task_loop, steps):
    if tool not in PROGRESS_MUTATION_SCHEMAS:
        return ()
    if cited_progress_refs(progress_investigation_uses(params)):
        return (*task_loop.historical_steps(), *steps)
    return tuple(steps)


def feedback_source(inputs: list[tuple[str, str]], text: str, **source_ids: str) -> dict:
    """Keep the full input in this turn for verbatim checks. Only expose a bounded preview."""
    if not text:
        return {}
    inputs.append((source_ids.get("questionId") or source_ids.get("inputId") or source_ids["clientTurnId"], text))
    quote = redact_credential_text(text)
    return {**source_ids, "text": quote[:600], **({"truncated": True} if len(quote) > 600 else {})}


@contextmanager
def bind_completion_receipts(progress, tool, receipts, user_inputs=()):
    if tool not in PROGRESS_MUTATION_SCHEMAS or not (receipts or user_inputs):
        yield
        return
    turn = progress.turn.get()
    token = progress.turn.set(replace(turn, completion_receipts=tuple(receipts),
                                      user_inputs=tuple(user_inputs)))
    try:
        yield
    finally:
        progress.turn.reset(token)


def preview_todo_receipt(step, definition, arguments, receipt_id, display):
    """A successful preview can satisfy a TODO for that preview only, never a write or goal receipt."""
    from backend.tasks.progress import progress_result_confirmed

    result = ensure_dict(step.get("result"))
    outcome = ensure_dict(step.get("outcome"))
    dedicated = bool(definition and definition.preview_for)
    preview = dedicated or arguments.get("preview") is True or result.get("preview") is True
    if (not preview or not receipt_id or step.get("status") != "executed" or outcome.get("status") != "ok"
            or not result or not progress_result_confirmed(result)
            or any(row.get(key) is True for row in (arguments, result, outcome)
                   for key in ("mock", "mock_execute", "mockExecute"))):
        return None
    tool = step["tool"]
    return {"id": receipt_id, "tool": tool, "kind": "preview", "dedicatedPreview": dedicated,
            "completionTools": (tool, display) if display else (tool,),
            "arguments": {**arguments, "mode": "preview"} if dedicated else arguments,
            "result": result, "outcome": outcome}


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
    args = arguments or {}
    if tool not in _WARDROBE_RELEVANT_WRITES and tool != "vrcforge_gesture_manager_set_parameter" and not (
        tool == _MA_COMPONENT_WRITE and _shape_changer(str(args.get("componentType") or ""))
    ):
        return None
    # For saved presets avatar_path binds context, not the override.
    target = avatar_path_argument(
        {key: value for key, value in args.items() if key != "avatar_path"}
        if tool == "vrcforge_apply_tuning_preset" else args
    )
    if not target:
        return None
    active_items = [item for item in progress.scoped_todos(session_id, project_root)
                    if item.get("status") in ACTIVE_STATUSES]
    if len(active_items) != 1 or active_items[0].get("pointerId") != WARDROBE_POINTER_ID:
        return None
    active = active_items[0]
    todo_avatar = todo_avatar_path(active)
    if not todo_avatar or target == todo_avatar:
        return None
    mismatch = {"writeAvatarPath": target, "todoAvatarPath": todo_avatar}
    code = "todo_avatar_target_mismatch"
    summary = f"Write targets Avatar {target}; the current TODO checks Avatar {todo_avatar}."
    if full_permission:
        return {"warning": {"code": code, "summary": summary, "progressId": active["progressId"], **mismatch}}
    result = {"code": code, "summary": summary, "progressId": active["progressId"], **mismatch,
              "pointerId": active["pointerId"], "pointerReadCall": todo_pointer_read_call(active),
              "mutationStarted": False, "toolRoutingStarted": False}
    outcome = {"status": "not_executed", "summary": summary, "reason": code,
               "error": {"code": code, "message": summary, "retryable": True},
               "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
               "checkpointRecoveryRequired": False, "safeToRetry": True}
    return {"status": "not_executed", "result": result, "outcome": outcome}


_INSTALL_TOOLS = frozenset({
    "vrcforge_install_vpm_package", "vrcforge_package_install_request", "vrcforge_import_outfit_package",
})


def _path_identity(value):
    if not isinstance(value, str) or not value.strip():
        return ""
    return ntpath.normcase(ntpath.normpath(value.strip().replace("/", "\\")))


def _latest_ft_receipt(facts, avatar, progress, session_id, project_root, native_turn):
    from agent_handoff_operations import _receipts

    def matching(rows):
        return [row for row in rows if row.get("kind") == "completion" and row.get("capability") == FACE_TRACKING
                and row.get("target") == avatar]

    prior = matching(confirmed_milestones([{"milestones": facts}]))
    if not prior:
        return {}
    current = matching(confirmed_milestones(progress.scoped_todos(session_id, project_root)))
    for _, observation in _receipts(native_turn.snapshot().get("messages", ())):
        if observation.get("runtimeTool") in (RUNTIME_READ, DRIVER_SCAN):
            rows = ensure_list(ensure_dict(observation.get("handoffReceipt")).get("capabilityFacts"))
            current.extend(matching(confirmed_milestones([{"milestones": rows}])))
    return merge_receipts(prior, current)[-1]


def attach_install_history(step_payload, loop_step, progress, native_turn, session_id, project_root, arguments):
    tool = loop_step.get("tool")
    if tool not in _INSTALL_TOOLS or not session_id or not project_root:
        return
    outcome = ensure_dict(step_payload.get("outcome"))
    if not outcome or outcome.get("toolRoutingStarted") is False:
        return
    if _path_identity(arguments.get("projectPath") or arguments.get("project_path") or project_root) != _path_identity(project_root):
        return
    graph = native_turn.native_handoff_graph()
    node = ensure_dict(ensure_dict(ensure_dict(graph).get("nodes")).get("verified-receipt-facts"))
    facts = [row for row in ensure_list(node.get("verifiedReceiptFacts")) if isinstance(row, dict)]
    if tool == "vrcforge_import_outfit_package":
        target = _path_identity(arguments.get("packagePath") or arguments.get("package_path"))
        fact = next((row for row in reversed(facts) if row.get("kind") == "path"
                     and _path_identity(row.get("target")) == target), {})
        if (not target or fact.get("installed") is not True or fact.get("source") != tool
                or _path_identity(fact.get("value")) != target):
            return
        text = f"Outfit import from {fact['value']} was verified"
    else:
        target = avatar_path_argument(arguments).replace("\\", "/")
        if not target:
            return
        fact = _latest_ft_receipt(facts, target, progress, session_id, project_root, native_turn)
        if fact.get("status") != "completed":
            return
        text = f"Face tracking for {fact['target']} was confirmed"
    if receipt := fact.get("receiptId"):
        summary = f"{text} at receipt {receipt}."
        outcome["summary"] = " ".join(filter(None, (outcome.get("summary"), summary)))
        step_payload["outcome"] = loop_step["outcome"] = outcome


def pre_write_pointer_decision(*args, **kwargs):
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
            and step["tool"] not in ("vrcforge_scan_wardrobe", "vrcforge_capture_views", "vrcforge_get_runtime_observation", asset_trials.MATERIAL_READ)):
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


def after_tool_result(progress, native_turn, session_id, project_root, step, receipt, arguments, observed_at, todo_items,
                      *, requested_arguments, steps=()):
    retain_evidence_step(step, arguments, observed_at)
    if receipt and receipt["tool"] in (RUNTIME_READ, DRIVER_SCAN):
        reads = [row for row in steps if row is not step and row.get("tool") in TRACKING_READS]
        reads.append({**step, "receiptId": receipt["id"]})
        receipt["milestones"] = [fact for fact in extract_receipt_facts(reads)
                                 if fact.get("kind") == "completion" and fact["receiptId"] == receipt["id"]]
    _settle_trial(progress, session_id, project_root, step, receipt)
    _bind_wardrobe_target(progress, session_id, project_root, receipt, native_turn)
    if not (session_id and receipt and receipt["kind"] in {"read", "skill"}
            and receipt["result"].get("ok") is not False
            and receipt["outcome"].get("status") in {"ok", "done"}):
        return

    observed_avatar = ""
    if receipt["tool"] == WARDROBE_SCAN_TOOL:
        requested_avatar = avatar_path_argument(requested_arguments)
        project_keys = ("projectPath", "project_path")
        if (requested_avatar and receipt_avatar_path({**receipt, "arguments": {}}) == requested_avatar
                and not receipt["result"].get("truncated") and not receipt["result"].get("filtered")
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
