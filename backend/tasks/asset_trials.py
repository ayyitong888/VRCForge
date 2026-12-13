"""Bind a recorded fitting experiment to its actual write and recovery receipt."""
from __future__ import annotations

import ntpath

from agent_investigation_context import investigation_focus
from backend.common.values import ensure_dict, ensure_list, parse_iso_datetime
from backend.tasks.todo_wardrobe_evidence import has_verified_capture, named_paths, rows
from backend.tools.contracts import AgentGatewayError
from credential_redaction import redact_credential_text


MATERIAL = "vrcforge_set_material_shader"
CURVE = "vrcforge_write_animation_curve"
SHAPES = "vrcforge_apply_blendshapes"
RESTORE = "vrcforge_restore_checkpoint"
PROBES = frozenset((MATERIAL, CURVE, SHAPES))
MATERIAL_READ = "vrcforge_inspect_material_properties"
_CAPTURES = {"vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot", "vrcforge_capture_multi_view"}
_OBSERVATIONS = _CAPTURES | {
    MATERIAL_READ, "vrcforge_gesture_manager_status",
    "vrcforge_inspect_skinned_mesh_deformation", "vrcforge_scan_blendshapes",
    "vrcforge_scan_animation_bindings", "vrcforge_read_material", "vrcforge_inspect_material",
}


def _data(row):
    data = ensure_dict(row.get("result"))
    bridge = ensure_dict(data.get("result"))
    payload = ensure_dict(bridge.get("payload"))
    if row.get("tool") == SHAPES and "structuredContent" in payload:
        structured = ensure_dict(payload["structuredContent"])
        edit = ensure_dict(structured.get("data"))
        if (data.get("ok") is not True or bridge.get("exitCode") != 0 or structured.get("success") is not True
                or edit.get("readbackVerified") is not True or data.get("skippedAdjustments") or any(
                    part.get("ok") is False or part.get("success") is False or part.get("isError") is True
                    or part.get("preview") is True or part.get("resultType") in ("partial", "failed", "error")
                    or part.get("pending") is True or part.get("status") in ("partial", "failed")
                    for part in (data, bridge, payload, structured, edit))):
            return {}
        return {**edit, "editReceipt": edit}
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
             "checkpointId": outcome.get("checkpointId") or data.get("checkpointId") or "",
             "observedAt": row.get("harnessObservedAt") or ""}
    if row["tool"] == MATERIAL:
        evidence = ensure_dict(data.get("before"))
        before, after = ensure_dict(evidence.get("state")), ensure_dict(data.get("after"))
        old, new = _queue(before), _queue(after)
        names = [change.get("propertyName") for change in rows(data, "propertyChanges")]
        values, current = _scalars(before), _scalars(after)
        changed_queue = type(old) is int and type(new) is int and old != new
        if not data.get("materialAssetPath") or not (changed_queue or any(
                name in current and current[name] != values.get(name) for name in names)):
            return None
        trial["materialAssetPath"] = data["materialAssetPath"]
        if changed_queue:
            trial["originalQueue"] = old
        if names and all(name in values for name in names):
            trial["originalProperties"] = [{"propertyName": name, "value": values[name]} for name in names]
        targets = {path for slot in rows(ensure_dict(evidence.get("sharedImpact")), "loadedRendererSlots")
                   for path in named_paths(slot, "rendererPath")}
    elif row["tool"] == SHAPES:
        applied = list(rows(ensure_dict(data.get("editReceipt")), "applied"))
        if not applied and "applied" in data:
            return None
        before = {(edit.get("rendererPath"), edit.get("blendshapeName")): edit.get("weight")
                  for edit in rows(ensure_dict(data.get("editReceipt")), "before")}
        originals = [{"renderer_path": edit.get("rendererPath"), "blendshape_name": edit.get("blendshapeName"),
                      "target_weight": before.get((edit.get("rendererPath"), edit.get("blendshapeName")),
                                                  edit.get("previousWeight"))} for edit in applied]
        if originals and all(type(original["target_weight"]) in (int, float)
                             and original["target_weight"] == edit.get("currentWeight")
                             for original, edit in zip(originals, applied)):
            return None
        targets = {path for edit in (*applied, *rows(data, "appliedAdjustments"))
                   for path in named_paths(edit, "rendererPath")}
        if data.get("avatarPath"):
            trial["avatarPath"] = data["avatarPath"]
            if originals and all(original["renderer_path"] and original["blendshape_name"]
                                 and type(original["target_weight"]) in (int, float)
                                 and 0 <= original["target_weight"] <= 100 for original in originals):
                trial["originalAdjustments"] = originals
    else:
        root = data.get("animatorRootPath") or ensure_dict(row.get("harnessArguments")).get("animatorRootPath")
        targets = {f"{root}/{path}" for path in named_paths(data, "bindingPath") if root}
        if data.get("clipPath"):
            trial["clipPath"] = data["clipPath"]
    trial["targets"] = sorted(targets)
    return trial


def _members(trial):
    return [*trial.get("earlierWrites", []), trial]


def _trial_write_view(write):
    # The owning progressId resolves the full write and any omitted target paths.
    def excerpt(text):
        text = redact_credential_text(text)
        return text if len(text) <= 200 else text[:199] + "…"

    view = {key: excerpt(write[key]) for key in (
        "actionId", "tool", "checkpointId", "materialAssetPath", "clipPath", "avatarPath",
        "observedAt", "observationReceipt", "observationRef",
    ) if isinstance(write.get(key), str) and write[key]}
    if isinstance(write.get("failed"), bool):
        view["failed"] = write["failed"]
    if targets := ensure_list(write.get("targets")):
        view["targets"] = [excerpt(path) for path in targets[:4] if isinstance(path, str)]
        if len(targets) > 4:
            view["targetCount"] = len(targets)
    return view


def investigation_observations(item, *, active):
    """Read the current comparison and outstanding writes from their scoped TODO."""
    view = {}
    if active and (focus := investigation_focus(item.get("investigation"), bound_references=True)):
        view["investigation"] = focus
    if trial := ensure_dict(item.get("pendingTrial")):
        current = _trial_write_view(trial)
        if earlier := ensure_list(trial.get("earlierWrites")):
            current["earlierWrites"] = [_trial_write_view(write) for write in earlier[-3:]]
            if len(earlier) > 3:
                current["earlierWriteCount"] = len(earlier)
        view["pendingTrial"] = current
    return view


def _camera_views(data):
    if not has_verified_capture(data):
        return
    for row in (data, *rows(data, "captures")):
        capture = ensure_dict(row.get("capture"))
        camera = ensure_dict(row.get("cameraEvidence") or capture.get("cameraEvidence"))
        target = (row.get("focusRendererPath") or capture.get("focusRendererPath")
                  or camera.get("targetPath") or capture.get("resolvedAvatarPath"))
        if target:
            yield {"path": target, "region": row.get("focusRegion") or capture.get("focusRegion") or ""}


def _matches(trial, step):
    """Only observed targets can settle a trial. A whole-avatar photo needs the same close-up."""
    data = _data(step)
    if step["tool"] in _CAPTURES:
        for view in _camera_views(data):
            path = view["path"]
            region = ensure_dict(trial.get("view")).get("region")
            if region and view["region"] != region:
                continue
            if all(path in part.get("targets", ()) or (
                    view["region"] and view == trial.get("view")
                    and any(target.startswith(path + "/") for target in part.get("targets", ())))
                   for part in _members(trial)):
                return True
        return False
    observed = named_paths(data, "rendererPath", "gameObjectPath", "materialAssetPath", "clipPath")
    for row in rows(data, "renderers", "blendshapes", "nonZeroByRenderer", "clips"):
        observed.update(named_paths(row, "rendererPath", "clipPath"))
    return all(observed.intersection(part.get("targets", ())) or part.get("materialAssetPath") in observed
               or part.get("clipPath") in observed for part in _members(trial))


def _newer(at, previous):
    observed = parse_iso_datetime(at)
    since = parse_iso_datetime(previous)
    return observed is not None and (not previous or since is not None and observed > since)


def bind_attempt(entry, turn, scope):
    """Bind an investigation to the writes since its last progress report, in commit order."""
    investigation = ensure_dict(entry.get("investigation"))
    attempt = ensure_dict(investigation.get("lastAttempt"))
    ref, verdict = attempt.get("actionRef"), str(attempt.get("disposition") or "").strip().lower()
    if not turn or not ref or not verdict:
        return
    turn.binding_for(*(scope or (entry["sessionId"], entry["projectRoot"])))
    steps = turn.steps
    index = next((i for i in reversed(range(len(steps))) if steps[i].get("actionId") == ref
                  and _success(steps[i])), None)
    if index is None:
        return
    step = steps[index]
    observed = step.get("tool") in _OBSERVATIONS
    if not observed and step.get("tool") not in PROBES:
        return
    pending = entry.get("pendingTrial")
    at = step.get("harnessObservedAt") or ""
    receipt = step.get("receiptId") or ref
    question = str(investigation.get("currentQuestion") or "").strip()
    if not pending:
        writes = []
        for position in range(index, -1, -1):
            row = steps[position]
            if row.get("tool") in ("vrcforge_progress_update", "vrcforge_progress_replace") and _success(row):
                break
            if (write := _probe(row)) and not any(restored(write, later) for later in steps[position + 1:]):
                writes.append(write)
        if not writes:
            return
        pending = {**writes[0], "earlierWrites": writes[:0:-1], "hypothesis": question}
        if observed and step["tool"] in _CAPTURES:
            pending["view"] = next(_camera_views(_data(step)), None)
    if observed and verdict == "effective":
        if (_newer(at, pending.get("observedAt")) and receipt != pending.get("observationReceipt")
                and _matches(pending, step)):
            entry["pendingTrial"] = None
            return
        if entry.get("pendingTrial"):
            return
    elif entry.get("pendingTrial") and ref != pending["actionId"] and not (observed and _matches(pending, step)):
        return
    failed = pending.get("failed") or verdict in ("ineffective", "failed", "rejected")
    entry["pendingTrial"] = {
        **pending, "failed": failed, "observationRef": ref, "observationReceipt": receipt,
        "observedAt": at if _newer(at, pending.get("observedAt")) else pending.get("observedAt", ""),
        "combining": bool(not failed and verdict == "combining" and ref == pending["actionId"]
                          and question and question == pending.get("hypothesis")),
    }


def _original(trial):
    if trial.get("originalProperties"):
        return {"materialAssetPath": trial["materialAssetPath"], "propertyChanges": trial["originalProperties"],
                **({"renderQueue": trial["originalQueue"]} if "originalQueue" in trial else {})}
    if trial.get("originalAdjustments"):
        return {"avatarPath": trial["avatarPath"], "adjustments": trial["originalAdjustments"]}
    return None


def _continuation(item, trial, tool, args):
    investigation = ensure_dict(item.get("investigation"))
    if (not trial.get("combining") or trial.get("failed") or item.get("status") not in ("in_progress", "running")
            or investigation.get("currentQuestion") != trial["hypothesis"]):
        return False
    targets = {path for member in _members(trial) for path in member.get("targets", ())}
    if tool == SHAPES:
        edits = ensure_list(args.get("adjustments"))
        return bool(edits) and all(ensure_dict(edit).get("renderer_path") in targets for edit in edits)
    if tool == MATERIAL:
        return bool(args.get("propertyChanges") and args.get("materialAssetPath") and any(
            part.get("materialAssetPath") == args["materialAssetPath"] for part in _members(trial)))
    return (tool == CURVE and not args.keys() & {"clips", "curves", "curveSets"}
            and f"{args.get('animatorRootPath')}/{args.get('bindingPath')}" in targets)


def restored(trial, receipt):
    if not _success(receipt):
        return False
    data, tool = _data(receipt), receipt.get("tool")
    if tool == RESTORE:
        return (bool(trial.get("checkpointId")) and data.get("checkpointId") == trial["checkpointId"]
                and data.get("restored") is True and not data.get("replayed")
                and data.get("status") not in ("failed", "partial"))
    if (tool != trial["tool"] or ensure_dict(receipt.get("outcome")).get("committed", data.get("committed")) is not True):
        return False
    if tool == SHAPES and trial.get("originalAdjustments"):
        after = {(edit.get("rendererPath"), edit.get("blendshapeName")): edit.get("weight")
                 for edit in rows(ensure_dict(data.get("editReceipt")), "after")}
        return (data.get("readbackVerified") is True and data.get("avatarPath") == trial["avatarPath"]
                and after == {(row["renderer_path"], row["blendshape_name"]): row["target_weight"]
                              for row in trial["originalAdjustments"]})
    if tool != MATERIAL or not trial.get("originalProperties"):
        return False
    after = ensure_dict(data.get("after"))
    scalars = _scalars(after)
    return (data.get("verified") is True and data.get("materialAssetPath") == trial["materialAssetPath"]
            and ("originalQueue" not in trial or _queue(after) == trial["originalQueue"])
            and all(scalars.get(row["propertyName"]) == row["value"] for row in trial["originalProperties"]))


def settle(item, trial, receipt, question):
    """Authenticated feedback accepts the cited group. Recovery unwinds one confirmed write at a time."""
    if question:
        if (question.get("kind") == "visual_checkpoint" and question.get("status") == "answered"
                and question.get("resolution") == "pass" and question.get("selectedOptionId") != "skip"
                and item["progressId"] in question.get("reviewedTodoIds", ())
                and all(part["actionId"] in question.get("reviewedActionIds", ()) for part in _members(trial))
                and _newer(question.get("createdAt"), trial.get("observedAt"))):
            return None
        return trial
    earlier = trial.get("earlierWrites", [])
    if restored(trial, receipt):
        if not earlier:
            return None
        return {**earlier[-1], "earlierWrites": earlier[:-1], "failed": True, "combining": False,
                "view": trial.get("view"), "observedAt": receipt.get("harnessObservedAt") or trial["observedAt"]}
    if _continuation(item, trial, receipt.get("tool"), ensure_dict(receipt.get("arguments"))) and (write := _probe(receipt)):
        previous = {key: value for key, value in trial.items() if key != "earlierWrites"}
        return {**write, "earlierWrites": [*earlier, previous], "failed": False, "combining": False,
                "hypothesis": trial["hypothesis"], "view": trial.get("view")}
    return trial


def _exits(trial):
    exits = []
    if trial["checkpointId"]:
        exits.append(f"restore checkpoint {trial['checkpointId']} with approval")
    if _original(trial):
        exits.append("restore originalValues and verify readback")
    exits.extend(("cite a fresh observation of the same target with lastAttempt.disposition=effective",
                  "ask for visual_checkpoint(resolution=pass) with reviewedTodoIds and all trial reviewedActionIds"))
    return ", or ".join(exits) + "."


def require_retained(trial, progress_id):
    if trial:
        raise AgentGatewayError(f"TODO {progress_id} has an unresolved asset trial. Please {_exits(trial)}", status_code=409)


def before_probe(progress, session, project, tool, arguments):
    if not (session and project and tool in PROBES) or arguments.get("preview") is True:
        return None
    for item in progress.scoped_todos(session, project):
        if not (trial := item.get("pendingTrial")):
            continue
        requested_project = arguments.get("projectPath") or arguments.get("project_path") or project
        same_project = ntpath.normcase(ntpath.normpath(str(requested_project))) == ntpath.normcase(ntpath.normpath(project))
        original = _original(trial)
        edits = {k: v for k, v in arguments.items() if k not in {
            "projectPath", "project_path", "preview", "userInstruction", "userInstructionQuote", "reason"}}
        if same_project and (tool == trial["tool"] and original == edits or _continuation(item, trial, tool, arguments)):
            continue
        summary = f"Trial {trial['actionId']} ({trial['tool']}) is unresolved. Please {_exits(trial)}"
        if not trial.get("failed") and trial.get("hypothesis"):
            summary += " For one more step on the same target keep currentQuestion and cite the write with disposition=combining."
        code = "trial_rollback_required"
        result = {"code": code, "summary": summary, "progressId": item["progressId"],
                  "checkpointId": trial["checkpointId"], "trialActionId": trial["actionId"],
                  "reviewedActionIds": [part["actionId"] for part in _members(trial)],
                  "mutationStarted": False, "toolRoutingStarted": False}
        if original:
            result["originalValues"] = {"projectPath": project, **original}
        outcome = {"status": "not_executed", "reason": code, "summary": summary,
                   "error": {"code": code, "message": summary, "retryable": True},
                   "mutationStarted": False, "toolRoutingStarted": False, "committed": False,
                   "checkpointRecoveryRequired": False, "safeToRetry": True}
        return {"status": "not_executed", "result": result, "outcome": outcome}
    return None
