"""Bind a recorded fitting experiment to its actual write and recovery receipt."""
from __future__ import annotations

import ntpath

from backend.common.values import ensure_dict, ensure_list
from backend.tools.contracts import AgentGatewayError


MATERIAL = "vrcforge_set_material_shader"
CURVE = "vrcforge_write_animation_curve"
SHAPES = "vrcforge_apply_blendshapes"
RESTORE = "vrcforge_restore_checkpoint"
PROBES = frozenset((MATERIAL, CURVE, SHAPES))
_OBSERVATIONS = frozenset({
    "vrcforge_capture_screenshot", "vrcforge_gesture_manager_status",
    "vrcforge_inspect_skinned_mesh_deformation", "vrcforge_scan_blendshapes",
    "vrcforge_scan_animation_bindings", "vrcforge_read_material", "vrcforge_inspect_material",
})


def _data(row):
    data = ensure_dict(row.get("result"))
    for key in ("result", "payload", "structuredContent", "data"):
        if data.get("ok") is False or data.get("isError") is True or data.get("preview") is True:
            return {}
        data = ensure_dict(data.get(key)) or data
    return data if data.get("ok") is True and data.get("preview") is not True else {}


def _success(row):
    return (not row.get("historical") and ensure_dict(row.get("outcome")).get("status") in ("ok", "done")
            and not row.get("error") and bool(_data(row)))


def _queue(state):
    return state.get("rawRenderQueue", state.get("renderQueue"))


def _scalars(state):
    return {row["name"]: row["value"] for row in map(ensure_dict, ensure_list(state.get("properties")))
            if isinstance(row.get("name"), str) and type(row.get("value")) in (float, int)}


def _probe(row):
    data, outcome = _data(row), ensure_dict(row.get("outcome"))
    if not (_success(row) and row.get("tool") in PROBES and row.get("actionId")
            and outcome.get("committed", data.get("committed")) is True):
        return None
    trial = {"tool": row["tool"], "actionId": row["actionId"],
             "checkpointId": outcome.get("checkpointId") or data.get("checkpointId") or ""}
    if row["tool"] == MATERIAL:
        before = ensure_dict(ensure_dict(data.get("before")).get("state"))
        old, new = _queue(before), _queue(ensure_dict(data.get("after")))
        if not (type(old) is int and type(new) is int and old != new and data.get("materialAssetPath")):
            return None
        trial.update(materialAssetPath=data["materialAssetPath"], originalQueue=old)
        names = [ensure_dict(change).get("propertyName") for change in ensure_list(data.get("propertyChanges"))]
        values = _scalars(before)
        if names and all(isinstance(name, str) and name in values for name in names):
            trial["originalProperties"] = [{"propertyName": name, "value": values[name]} for name in names]
    return trial


def bind_attempt(entry, turn, scope):
    """A lastAttempt may cite the verification screenshot, not the mutation."""
    attempt = ensure_dict(ensure_dict(entry.get("investigation")).get("lastAttempt"))
    ref, verdict = attempt.get("actionRef"), str(attempt.get("disposition") or "").strip().lower()
    if not turn or not ref or not verdict:
        return
    turn.binding_for(*(scope or (entry["sessionId"], entry["projectRoot"])))
    steps = turn.steps
    index = next((i for i in reversed(range(len(steps))) if steps[i].get("actionId") == ref
                  and _success(steps[i])), None)
    if index is None:
        return
    observed = steps[index].get("tool") in _OBSERVATIONS
    if not observed and steps[index].get("tool") not in PROBES:
        return
    pending = entry.get("pendingTrial")
    if observed and verdict == "effective":
        at = steps[index].get("harnessObservedAt") or ""
        if (pending and not pending["failed"] and ref != pending["observationRef"]
                and at and at > pending.get("observedAt", "")):
            entry["pendingTrial"] = None
        return
    if pending:
        return
    for position in range(index, -1, -1):
        row = steps[position]
        if row.get("tool") == "vrcforge_progress_update" and ensure_dict(
                ensure_dict(row.get("result")).get("progress")).get("progressId") == entry["progressId"]:
            return
        if trial := _probe(row):
            if not any(restored(trial, step) for step in steps[position + 1:]):
                entry["pendingTrial"] = {**trial, "observationRef": ref,
                                         "observedAt": steps[index].get("harnessObservedAt") or "",
                                         "failed": verdict in ("ineffective", "failed", "rejected")}
            return


def exact_queue_restore(trial, tool, arguments):
    return (tool == MATERIAL and bool(trial.get("originalProperties"))
            and arguments.get("materialAssetPath") == trial["materialAssetPath"]
            and arguments.get("renderQueue") == trial["originalQueue"]
            and arguments.get("propertyChanges") == trial["originalProperties"]
            and not arguments.keys() - {"materialAssetPath", "renderQueue", "propertyChanges", "projectPath", "project_path",
                                        "preview", "userInstruction", "userInstructionQuote", "reason"})


def restored(trial, receipt):
    if not _success(receipt):
        return False
    data, tool = _data(receipt), receipt.get("tool")
    if tool == RESTORE:
        return (bool(trial.get("checkpointId")) and data.get("checkpointId") == trial["checkpointId"]
                and data.get("restored") is True and not data.get("replayed")
                and data.get("status") not in ("failed", "partial"))
    if tool != MATERIAL or not trial.get("originalProperties"):
        return False
    after = ensure_dict(data.get("after"))
    scalars = _scalars(after)
    return (data.get("verified") is True and data.get("materialAssetPath") == trial["materialAssetPath"]
            and _queue(after) == trial["originalQueue"]
            and all(scalars.get(row["propertyName"]) == row["value"] for row in trial["originalProperties"]))


def require_retained(trial, progress_id):
    if trial:
        raise AgentGatewayError(f"TODO {progress_id} has an unresolved asset trial. Restore the original values "
                                f"or checkpoint {trial['checkpointId']} before closing it.", status_code=409)


def before_probe(progress, session, project, tool, arguments):
    if not (session and project and tool in PROBES) or arguments.get("preview") is True:
        return None
    for item in progress.scoped_todos(session, project):
        trial = item.get("pendingTrial")
        requested_project = arguments.get("projectPath") or arguments.get("project_path") or project
        if not trial or (ntpath.normcase(ntpath.normpath(str(requested_project))) == ntpath.normcase(ntpath.normpath(project))
                         and exact_queue_restore(trial, tool, arguments)):
            continue
        summary = (f"Trial {trial['actionId']} ({trial['tool']}) has no confirmed fix. Before another experiment, "
                   f"obtain approval to restore checkpoint {trial['checkpointId']} or restore the recorded original value.")
        if "originalQueue" in trial:
            summary += f" Original renderQueue for {trial['materialAssetPath']} was {trial['originalQueue']}."
        if not trial["failed"]:
            summary += " If verification succeeded, cite a fresh observation with lastAttempt.disposition=effective."
        code = "trial_rollback_required"
        result = {"code": code, "summary": summary, "progressId": item["progressId"],
                  "checkpointId": trial["checkpointId"], "trialActionId": trial["actionId"],
                  "mutationStarted": False, "toolRoutingStarted": False}
        if trial.get("originalProperties"):
            result["originalValues"] = {"projectPath": project, "materialAssetPath": trial["materialAssetPath"],
                                        "renderQueue": trial["originalQueue"],
                                        "propertyChanges": trial["originalProperties"]}
        outcome = {"status": "not_executed", "reason": code, "summary": summary,
                   "error": {"code": code, "message": summary, "retryable": True},
                   "mutationStarted": False, "toolRoutingStarted": False, "committed": False,
                   "checkpointRecoveryRequired": False, "safeToRetry": True}
        return {"status": "not_executed", "result": result, "outcome": outcome}
    return None
