"""Bind a recorded fitting experiment to its actual write and recovery receipt."""
from __future__ import annotations

from collections import Counter

from agent_investigation_context import investigation_focus
from execution_target import project_root_key
from backend.common.values import ensure_dict, ensure_list, parse_iso_datetime
from backend.tasks.todo_wardrobe_evidence import has_verified_capture, named_paths, rows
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
    trial = {"tool": row["tool"], "actionId": row["actionId"], "recoveryStatus": "no_verified_restore",
             "currentState": "unknown",
             "checkpointId": outcome.get("checkpointId") or data.get("checkpointId") or "",
             "observedAt": row.get("harnessObservedAt") or ""}
    if ref := row.get("receiptId") or row.get("id"):
        trial["receiptId"] = ref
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
    return [*(dict(w) for w in trial.get("earlierWrites", [])), {k: v for k, v in trial.items() if k != "earlierWrites"}]


def _trial_write_view(write):
    # The owning progressId resolves the full write and any omitted target paths.
    def excerpt(text):
        text = redact_credential_text(text)
        return text if len(text) <= 200 else text[:199] + "…"

    view = {key: excerpt(write[key]) for key in (
        "actionId", "tool", "checkpointId", "materialAssetPath", "clipPath", "avatarPath",
        "observedAt", "observationReceipt", "observationRef", "receiptId", "effectStatus", "acceptanceReceipt",
    ) if isinstance(write.get(key), str) and write[key]}
    view["recoveryStatus"] = "no_verified_restore"
    view["currentState"] = "unknown"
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
    summary = ensure_dict(item.get("investigation"))
    if not active:
        # Keep recorded limits visible without suggesting an obsolete next action.
        summary = {key: summary[key] for key in ("remaining", "refTotals") if key in summary}
    if focus := investigation_focus(summary, bound_references=True):
        view["investigation"] = focus
    if item.get("status") == "completed":
        return view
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
    for part in _members(trial):
        if part.get("materialAssetPath") and data.get("materialAssetPath"):
            if part["materialAssetPath"] != data["materialAssetPath"]:
                return False
        elif not (observed.intersection(part.get("targets", ())) or part.get("materialAssetPath") in observed
                  or part.get("clipPath") in observed):
            return False
    return True


def _newer(at, previous):
    observed = parse_iso_datetime(at)
    since = parse_iso_datetime(previous)
    return observed is not None and (not previous or since is not None and observed > since)


def _reported_writes(steps):
    """A verified progress mutation can assign a write. Merely listing TODOs cannot."""
    for row in steps:
        data = ensure_dict(row.get("result"))
        if data.get("readbackVerified") is not True or not _success(row):
            continue
        for item in (data.get("progress"), *ensure_list(data.get("items"))):
            if trial := ensure_dict(ensure_dict(item).get("pendingTrial")):
                yield from _members(trial)


def bind_attempt(entry, turn, scope):
    """Bind an investigation to unassigned writes evidenced by its observation, in commit order."""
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
    pending = entry.get("pendingTrial") or {}
    members = _members(pending) if pending else []
    reported = list(_reported_writes(steps))
    later_writes = [write for row in steps[index + 1:] if (write := _probe(row))]
    # Only writes cited by this attempt or evidenced by its observation belong to it.
    candidates = []
    for position in range(index, -1, -1):
        row = steps[position]
        write = _probe(row)
        if write and observed and step["tool"] in _CAPTURES:
            write["view"] = next(_camera_views(_data(step)), None)
        if write and (position == index or observed and _matches(write, step)):
            if (not any(_same_write(write, prior) for prior in reported)
                    and not any(_same_trial_target(write, newer) for newer in later_writes)
                    and not any(restored(write, later) for later in steps[position + 1:])):
                candidates.append(write)
    for write in reversed(candidates):
        if not any(_same_write(write, member) for member in members):
            members.append(write)
    at = step.get("harnessObservedAt") or ""
    observation = step.get("receiptId") or ref
    for member in members:
        if any(_same_trial_target(member, newer) for newer in later_writes):
            continue
        if observed:
            if not _matches(member, step) or not _newer(at, member.get("observedAt")):
                continue
            if step["tool"] in _CAPTURES:
                member["view"] = next(_camera_views(_data(step)), None)
        elif not candidates or not _same_write(member, candidates[0]):
            continue
        member.update(observationRef=ref, observationReceipt=observation, observedAt=at or member.get("observedAt", ""))
        if verdict in ("ineffective", "failed", "rejected"):
            member.update(failed=True, effectStatus=verdict)
        elif observed and verdict == "effective":
            member.update(failed=False, effectStatus="observed_effective")
        else:
            member.setdefault("failed", False)
    if members:
        entry["pendingTrial"] = {**members[-1], "earlierWrites": members[:-1]}


def _same_write(left, right):
    return (left["actionId"], left.get("checkpointId")) == (right["actionId"], right.get("checkpointId")) and (
        not left.get("receiptId") or not right.get("receiptId") or left["receiptId"] == right["receiptId"])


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


def settle(item, trial, receipt, question, ambiguous_actions):
    members = _members(trial)
    changes = []
    kept = []
    for write in members:
        if question:
            if (question.get("kind") == "visual_checkpoint" and question.get("status") == "answered"
                    and question.get("resolution") == "pass" and not (question.get("reviewFacts") or {}).get("status")
                    and question.get("answerAction") != "skip"
                    and item["progressId"] in question.get("reviewedTodoIds", ())
                    and write["actionId"] in question.get("reviewedActionIds", ())
                    and write["actionId"] not in ambiguous_actions and write.get("acceptanceReceipt") != question.get("questionId")
                    and _newer(question.get("createdAt"), write.get("observedAt")) and question.get("questionId")):
                write = {**write, "acceptanceReceipt": question["questionId"]}
                changes.append(_trial_write_view(write))
        elif restored(write, receipt):
            changes.append({**_trial_write_view(write), "recoveryStatus": "verified_restored",
                            "currentState": "restored_at_receipt",
                            "recoveryReceipt": receipt.get("id") or receipt.get("actionId") or write["checkpointId"]})
            continue
        kept.append(write)
    if not changes:
        return trial, []
    return ({**kept[-1], "earlierWrites": kept[:-1]} if kept else None), changes


def scoped_projection(progress, session_id, project_root, *, tombstones=False):
    omitted = {}
    current = progress.project(include_replacement_tombstones=tombstones,
                               omitted_trials=omitted)
    return (progress.scoped_todos(session_id, project_root, projected=list(current.values())),
            progress.scoped_todos(session_id, project_root, projected=list(omitted.values())))


def owner_facts(item, trial):
    return {"progressId": item["progressId"], "instanceId": item.get("instanceId"),
            **investigation_observations({"pendingTrial": trial}, active=False)}


def report_detached(page, current, omitted):
    detached = [*omitted, *(r for r in current if r["status"] in ("completed", "cancelled"))]
    if facts := [owner_facts(item, item["pendingTrial"]) for item in detached if item.get("pendingTrial")]:
        bounded_facts(page, facts)


def bounded_facts(view, facts):
    view["trialFacts"] = facts[-8:]
    if len(facts) > 8:
        view["trialFactsOmittedCount"] = len(facts) - 8


def receipt_warning(facts):
    rows = []
    omitted = 0
    for fact in facts:
        if trial := fact.get("pendingTrial"):
            earlier = len(trial.get("earlierWrites", ()))
            omitted += trial.get("earlierWriteCount", earlier) - earlier
            rows.extend((w, "no verified restore") for w in _members(trial))
        rows.extend((w, "restored at " + str(w["recoveryReceipt"])) for w in fact.get("restoredWrites", ()))
    omitted += max(len(rows) - 3, 0)
    return "Asset trial receipts: " + "; ".join(
        f"{w['actionId']} ({', '.join(w.get('targets', ())) or w.get('materialAssetPath') or w.get('clipPath') or 'target unknown'}, "
        f"checkpoint {w.get('checkpointId') or 'unknown'}): {status}" for w, status in rows[-3:]) + (
            f"; {omitted} earlier records omitted" if omitted else "")


def _same_trial_target(previous, write):
    if previous["tool"] != write["tool"]:
        return False
    if write["tool"] == MATERIAL:
        return write.get("materialAssetPath") == previous.get("materialAssetPath")
    if write["tool"] == CURVE:
        return (bool(write.get("clipPath")) and write["clipPath"] == previous.get("clipPath")
                and bool(set(write["targets"]).intersection(previous.get("targets", ()))))
    old_shapes = {(edit["renderer_path"], edit["blendshape_name"]) for edit in previous.get("originalAdjustments", ())}
    return any((edit["renderer_path"], edit["blendshape_name"]) in old_shapes for edit in write.get("originalAdjustments", ()))


def settle_scoped(progress, session_id, project_root, receipt, question):
    current, omitted = scoped_projection(progress, session_id, project_root)
    facts = []
    owners = [item for item in (*omitted, *current) if item.get("pendingTrial")]
    ambiguous_actions = set()
    if question:
        counts = Counter(write["actionId"] for item in owners if item["progressId"] in question.get("reviewedTodoIds", ())
                         for write in _members(item["pendingTrial"]) if _newer(question.get("createdAt"), write.get("observedAt")))
        ambiguous_actions = {action for action, count in counts.items() if count > 1}
    elif receipt:
        args = ensure_dict(receipt.get("arguments"))
        requested_root = args.get("projectPath") or args.get("project_path")
        if requested_root and project_root_key(requested_root) != project_root_key(project_root):
            receipt = {}
        # An ordinary value readback cannot identify which past write was undone when several match.
        if receipt.get("tool") != RESTORE and sum(restored(write, receipt) for item in owners
                                                  for write in _members(item["pendingTrial"])) > 1:
            receipt = {}
    new_write = _probe(receipt or {})
    # A subsequent write is attributable by target alone only for a unique active trial.
    candidates = [item for item in current if item.get("pendingTrial") and item.get("investigation")
                  and item.get("status") in ("in_progress", "running")
                  and any(_same_trial_target(w, new_write) for w in _members(item["pendingTrial"]))] if new_write else []
    for item in owners:
        trial = item["pendingTrial"]
        updated, changes = settle(item, trial, receipt, question, ambiguous_actions)
        if (len(candidates) == 1 and item is candidates[0] and not changes
                and not any(_same_write(w, new_write) for w in _members(trial))):
            updated = {**new_write, "failed": False, "earlierWrites": _members(trial)}
            changes = [_trial_write_view(new_write)]
        if changes:
            progress.journal.append(progress.log_path, "vrcforge.agent_progress.v1", {
                "event": "trial_updated", "progressId": item["progressId"], "instanceId": item.get("instanceId"),
                "sessionId": session_id, "projectRoot": item["projectRoot"], "pendingTrial": updated,
                "trialChanges": changes})
        if updated:
            facts.append(owner_facts(item, updated))
        if restored_facts := [fact for fact in changes if fact["recoveryStatus"] == "verified_restored"]:
            facts.append({"progressId": item["progressId"], "instanceId": item.get("instanceId"),
                          "restoredWrites": restored_facts})
    return facts
