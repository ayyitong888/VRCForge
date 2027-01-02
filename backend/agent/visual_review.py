"""Resolve review references against the originating chat and its delegated turns."""
from __future__ import annotations

from agent_command_safety import normalize_filesystem_path
from agent_general_no_progress import reviewed_visual_observations, visual_review_observations
from backend.agent.runtime_review import (
    START, diagnostic, observation_evidence, observation_index, original_observation, record_seen,
)
from backend.tasks.todo_gates import CAPTURE_TOOLS
from backend.unity.observation_series import sample_position
from backend.common.values import ensure_dict, ensure_list, parse_iso_datetime
from chat_resource_image import public_capture_previews


def _history(ledger, session_id, project_root, chat_id, child_turn_sessions, *, client_turn_id=""):
    owners = child_turn_sessions(chat_id, session_id, project_root) if child_turn_sessions and chat_id else {}
    history = []
    project = normalize_filesystem_path(project_root)
    for source in dict.fromkeys([session_id, *owners.values()]):
        rows = ledger.read_events(
            session_id=source, client_turn_id=client_turn_id, contains='"steps"', limit=0,
            predicate=lambda row: row.get("event") in {
                "runtime_turn_completed", "runtime_turn_parked", "runtime_turn_waiting_user",
            } and row.get("projectRoot") and normalize_filesystem_path(str(row["projectRoot"])) == project,
        )
        for row in rows:
            turn = row.get("clientTurnId")
            if source != session_id and owners.get(turn) != source:
                continue
            for step in ensure_list(row.get("steps")):
                if not isinstance(step, dict) or (step.get("historical") and not (
                    step.get("visualObservedAt") or step.get("harnessObservedAt")
                )):
                    continue
                stamp = step.get("harnessObservedAt") or step.get("visualObservedAt") or row.get("createdAt") or ""
                history.append({**step, "clientTurnId": turn, "captureSessionId": source, "observedAt": stamp})
    return history


def retained_observation(ledger, session_id, project_root, steps, receipt_id, capture_id):
    """Read original observations in this session only, without widening to delegated chats."""
    history = _history(ledger, session_id, project_root, "", None)
    ordered = _ordered_steps(steps, session_id, "", history)
    page = observation_index(ordered, receipt_id, capture_id)
    since = page.get("startObservedAt") or page.get("receiptObservedAt")
    if since:
        transient_cleanups = _transient_observation_manager_cleanup_ids(ordered)
        writes = {step["actionId"]: step["tool"] for step in ordered
                  if step.get("actionId") and _changed(step, transient_cleanups)
                  and (step.get("observedAt") or step.get("harnessObservedAt") or "latest") > since}
        page["subsequentWriteCount"] = len(writes)
        page["recentWrites"] = [{"receiptId": action, "tool": tool} for action, tool in list(writes.items())[-6:]]
    return page


def _transient_observation_manager_cleanup_ids(steps):
    """Match a scene-local creation, its use by a sampler and removal of the same instance."""
    created, observed, cleanups = {}, set(), set()
    for step in steps:
        result = ensure_dict(step.get("result"))
        scene = result.get("scenePath")
        if step.get("tool") == START:
            if manager := created.get((scene, result.get("managerPath"))):
                observed.add(manager)
            continue
        object_id = result.get("globalObjectId")
        if (step.get("kind") != "write" or not scene or not object_id
                or result.get("persistenceState") != "in_memory" or not result.get("readbackVerified")):
            continue
        readback = ensure_dict(result.get("readback"))
        if readback.get("deleted"):
            key = scene, readback.get("gameObjectPath")
            if created.get(key) == object_id:
                del created[key]
                if object_id in observed and result.get("childCount") == 0:
                    # Repeated actions can share a canonical actionId across distinct scene instances.
                    cleanups.add(id(step))
                observed.discard(object_id)
        elif (ensure_dict(result.get("before")).get("exists") is False
              and result.get("parentGlobalObjectId") == "" and result.get("gameObjectPath")
              and ensure_dict(readback.get("data")).get("exists") is True):
            created[scene, result["gameObjectPath"]] = object_id
    return cleanups


def _changed(step, transient_cleanups=frozenset()):
    if step.get("kind") != "write" or step.get("tool") in CAPTURE_TOOLS or step.get("tool") == START:
        return False
    result = ensure_dict(step.get("result"))
    if id(step) in transient_cleanups:
        return False
    # Persisting the open scene records a disk write. The actual edits, if any,
    # retain their own timestamps and are still considered independently.
    if (result.get("operation") == "scene_save_save" and result.get("sceneVerified") is True
            and result.get("readbackVerified") is True and result.get("savedAssets") == []
            and not result.get("destinationScenePath") and not result.get("assetSaveErrors")):
        return False
    committed = result.get("committed", ensure_dict(step.get("outcome")).get("committed",
                           result.get("commitState") == "committed"))
    return (result.get("persistent") is not False and result.get("preview") is not True
            and (committed is True or result.get("mutationApplied") is True or result.get("restored") is True))


def frame_requests(ledger, question):
    """Map displayed positions to retained observations without reading image bytes."""
    session = question["sessionId"]
    frames = question.get("reviewedCaptures", ())
    refs = set(question.get("reviewedVisualReceiptIds") or question.get("reviewedActionIds") or ())
    turns = dict.fromkeys(frame.get("clientTurnId") for frame in frames if frame.get("sessionId", session) == session)
    by_uri = {}
    for turn in filter(None, turns):
        for step in _history(ledger, session, question["projectRoot"], "", None, client_turn_id=turn):
            if not original_observation(step):
                continue
            receipt = step.get("receiptId") or step.get("actionId")
            if receipt not in refs and step.get("actionId") not in refs:
                continue
            for row in public_capture_previews(step.get("result")):
                preview = row["preview"]
                key = turn, preview["resourceUri"]
                # The same immutable frame can appear in more than one receipt.
                by_uri.setdefault(key, {}).setdefault(preview["captureId"], {})[receipt] = None
    reads = []
    for index, frame in enumerate(frames, 1):
        matches = by_uri.get((frame.get("clientTurnId"), frame.get("resourceUri")))
        if frame.get("sessionId", session) != session or not matches or len(matches) != 1:
            reads.append({"imageIndex": index, "reason": "No unique original capture in this session."})
            continue
        capture, receipts = next(iter(matches.items()))
        reads.append({"imageIndex": index, **({"matchingReceiptIds": list(receipts)} if len(receipts) > 1 else {}),
                      "nextRequest": {"tool": "vrcforge_read_tool_result", "arguments": {
                          "source": "observation", "receiptId": next(iter(receipts)), "captureId": capture,
                      }}})
    return reads


def current(question, ledger, child_turn_sessions):
    chat_id = ensure_dict(question.get("runtimeTaskSeed")).get("parentChatId")
    history = _history(ledger, question["sessionId"], question["projectRoot"], chat_id, child_turn_sessions)
    ordered = _ordered_steps((), question["sessionId"], "", history)
    transient_cleanups = _transient_observation_manager_cleanup_ids(ordered)
    return not any(step["observedAt"] > question["createdAt"] and _changed(step, transient_cleanups)
                   for step in ordered)


def _ordered_steps(steps, session_id, client_turn_id, history):
    current = [{**step, "clientTurnId": client_turn_id, "captureSessionId": session_id} for step in steps
               if not step.get("historical") or step.get("harnessObservedAt")]
    return sorted([*history, *current], key=lambda step: step.get("observedAt") or step.get("harnessObservedAt")
                  or step.get("visualObservedAt") or "latest")


def resolve(arguments, session_id, project_root, steps, client_turn_id, chat_id, ledger, child_turn_sessions, *, history=None):
    current = [step for step in steps if not step.get("historical") or step.get("visualObservedAt")]
    observations = visual_review_observations(current)
    requested_ids = {value for value in ensure_list(arguments.get("reviewedActionIds")) if isinstance(value, str)}
    order = dict.fromkeys(value for value in ensure_list(arguments.get("reviewedCaptureIds")) if isinstance(value, str))
    missing = requested_ids - {step.get("actionId") for step in current}
    missing_captures = order.keys() - {row.get("captureId") for row in observations}
    if session_id and (missing or missing_captures):
        if history is None:
            history = _history(ledger, session_id, project_root, chat_id, child_turn_sessions)
        related = []
        for step in history:
            previews = public_capture_previews(step.get("result"))
            # A child can supply requested frames, never unrelated task or write receipts.
            if step["captureSessionId"] != session_id and not previews:
                continue
            if step.get("actionId") in missing or any(
                item["preview"]["captureId"] in missing_captures for item in previews
            ):
                related.append(step)
        current = [*related, *current]
        observations = visual_review_observations(current)
    shown = reviewed_visual_observations(current, observations, requested_ids, order)
    selected = [row for row in observations if row["actionId"] in requested_ids]
    frames = {}
    positions = {}
    for row in shown:
        if not (uri := row.get("resourceUri")):
            continue
        step = current[row["occurrence"]]
        owner = step.get("captureSessionId")
        if row.get("runtimeObservation") and row["occurrence"] not in positions:
            result = step["result"]
            source = {key: result[key] for key in ("avatarPath", "avatarInstanceId", "observationRunId", "taskIndex")
                      if key in result}
            positions[row["occurrence"]] = {
                view["resourceUri"]: {**source, **sample_position(result, frame, view)}
                for frame in ensure_list(result.get("frames")) if isinstance(frame, dict)
                for view in (frame, *ensure_list(frame.get("additionalViews")))
                if isinstance(view, dict) and view.get("resourceUri")
            }
        observed = positions.get(row["occurrence"], {}).get(uri)
        frames[row["captureId"]] = {
            "resourceUri": uri, "label": row["angle"], "clientTurnId": row.get("clientTurnId") or client_turn_id,
            **({"sessionId": owner} if owner and owner != session_id else {}),
            **({"observation": observed} if observed else {}),
        }
    # The question's comparisons refer to its own order, not the ledger's chronology.
    images = {"reviewedCaptures": [frames[key] for key in order or frames if key in frames]}
    if missing_frames := [key for key in order if key not in frames]:
        images["unavailableCaptureIds"] = missing_frames
    return selected, shown, images


def _review_facts(ordered, shown, images, issue):
    """A real image remains viewable even if its evidence no longer establishes the current result."""
    facts = {}
    uris = {image["resourceUri"] for image in images["reviewedCaptures"]}
    runtime_ids = {row["captureId"] for row in shown if row.get("runtimeObservation") and row.get("resourceUri")}
    for flag in ("temporaryHidden", "incomplete"):
        if any(row.get(flag) for row in shown):
            facts[flag] = True
    if issue and any(image.get("resourceUri") in uris for image in issue.get("reviewedCaptures", ())):
        facts["predatesFeedback"] = True
    transient_cleanups = _transient_observation_manager_cleanup_ids(ordered)
    last_write = max((i for i, step in enumerate(ordered) if _changed(step, transient_cleanups)), default=-1)
    for index, step in enumerate(ordered):
        result = ensure_dict(step.get("result"))
        if not uris or not any(p["preview"]["resourceUri"] in uris for p in public_capture_previews(result)):
            continue
        if index < last_write:
            facts["changedSinceCapture"] = True
        if result.get("poseStable") is False or diagnostic(result):
            facts["diagnostic"] = True
    if runtime_ids:
        groups = [group for group in observation_evidence(ordered)
                  if runtime_ids.intersection(group["captureIds"])]
        runs = {group["observationRunId"] for group in groups}
        if len(runs) == 1:
            images["observationRunId"] = next(iter(runs))
        if last_write > 0 and any(step.get("tool") == START and ensure_dict(step.get("result")).get("jobId") in runs
                                  for step in ordered[:last_write]):
            facts["changedSinceCapture"] = True
        answered = parse_iso_datetime(issue.get("answeredAt")) if issue else None
        seen = set()
        for group in groups:
            seen.update(group["modelSeenCaptureIds"])
            if runtime_ids.intersection(group["temporaryHiddenCaptureIds"]):
                facts["temporaryHidden"] = True
            if runtime_ids.intersection(group["diagnosticCaptureIds"]):
                facts["diagnostic"] = True
            if answered:
                stamp = parse_iso_datetime(group.get("startedAt"))
                if not stamp or stamp <= answered:
                    facts["predatesFeedback"] = True
        if len(runs) != 1 or runtime_ids - seen or any(not group["coverageComplete"] for group in groups):
            facts["incomplete"] = True
        facts["observations"] = [{key: group[key] for key in (
            "observationRunId", "avatarPath", "stateIndex", "coverageComplete",
            "confirmedFindings", "transientFindings", "unreadTaskIndices", "uncoveredRegions",
        )} for group in groups]
    if any(row.get("clipping") for row in shown) or any(
            group["confirmedFindings"] for group in facts.get("observations", ())):
        facts["status"] = "clipping"
    elif any(facts.get(key) for key in ("incomplete", "diagnostic", "temporaryHidden", "changedSinceCapture", "predatesFeedback")):
        facts["status"] = "inconclusive"
    return facts


def prepare(arguments, session_id, project_root, steps, feedback, client_turn_id, chat_id, ledger, child_turn_sessions):
    history = _history(ledger, session_id, project_root, chat_id, child_turn_sessions)
    selected, shown, images = resolve(arguments, session_id, project_root, steps, client_turn_id, chat_id,
                                      ledger, child_turn_sessions, history=history)
    ordered = _ordered_steps(steps, session_id, client_turn_id, history)
    rechecks = arguments.get("rechecksQuestionId")
    issue = next((item for item in feedback if item.get("questionId") == rechecks), None) if rechecks else None
    target = str(arguments.get("visualEvidenceTarget") or "").strip()
    targets = {row["targetPath"] for row in shown if row.get("targetPath") and row.get("previewAvailable")}
    if target and targets and targets != {target}:
        images["ownershipError"] = "The cited capture target does not match the reviewed object."
    if not target and len(targets) == 1:
        target = next(iter(targets))
    if rechecks and issue and target != (issue.get("visualEvidenceTarget") or ""):
        images["ownershipError"] = "The cited issue belongs to a different target."
    if images["reviewedCaptures"] or images.get("unavailableCaptureIds"):
        images["requiresCaptureDisplay"] = True
    if facts := _review_facts(ordered, shown, images, issue):
        images["reviewFacts"] = facts
    if any(row.get("runtimeObservation") for row in shown):
        selected = [row for row in selected if not row.get("runtimeObservation")] + shown
    arguments["_validatedVisualEvidence"] = {
        "reviewedActionIds": list(dict.fromkeys(row["actionId"] for row in selected)),
        "reviewedVisualActionIds": list(dict.fromkeys(row["actionId"] for row in selected + shown
                                                      if row.get("previewAvailable") or row.get("verifiedAudit"))),
        "reviewedVisualReceiptIds": list(dict.fromkeys(row["receiptId"] for row in shown)),
        **images,
        **({"visualEvidenceTarget": target} if target else {}),
    }
