"""Resolve review references against the originating chat and its delegated turns."""
from __future__ import annotations

from agent_command_safety import normalize_filesystem_path
from agent_general_no_progress import reviewed_visual_observations, visual_review_objection, visual_review_observations
from agent_runtime_turn_identity import root_client_turn_id
from agent_task_loop import SUB_AGENT_TASK_TOOLS
from backend.agent import wardrobe_coverage
from backend.common.values import ensure_dict, ensure_list
from chat_resource_image import public_capture_previews


def _history(ledger, session_id, project_root, chat_id, child_turn_sessions):
    owners = child_turn_sessions(chat_id, session_id, project_root) if child_turn_sessions and chat_id else {}
    history = []
    project = normalize_filesystem_path(project_root)
    for source in dict.fromkeys([session_id, *owners.values()]):
        rows = ledger.read_events(
            session_id=source, contains='"steps"', limit=0,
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
    for row in shown:
        if not (uri := row.get("resourceUri")):
            continue
        owner = current[row["occurrence"]].get("captureSessionId")
        frames[row["captureId"]] = {
            "resourceUri": uri, "label": row["angle"], "clientTurnId": row.get("clientTurnId") or client_turn_id,
            **({"sessionId": owner} if owner and owner != session_id else {}),
        }
    # The question's comparisons refer to its own order, not the ledger's chronology.
    images = {"reviewedCaptures": [frames[key] for key in order or frames if key in frames]}
    if missing_frames := [key for key in order if key not in frames]:
        images["unavailableCaptureIds"] = missing_frames
    return selected, shown, images


def prepare(arguments, session_id, project_root, steps, feedback, client_turn_id, chat_id, ledger, child_turn_sessions):
    history = _history(ledger, session_id, project_root, chat_id, child_turn_sessions)
    selected, shown, images = resolve(arguments, session_id, project_root, steps, client_turn_id, chat_id,
                                      ledger, child_turn_sessions, history=history)
    ordered = _ordered_steps(steps, session_id, client_turn_id, history)
    if evidence := wardrobe_coverage.reviewed_visual_evidence(ordered, selected, shown):
        images["visualReview"] = evidence
    if rechecks := arguments.get("rechecksQuestionId"):
        issue = next((item for item in feedback if item.get("questionId") == rechecks), None)
    else:
        issue = visual_review_objection(arguments, feedback, shown)
    if issue:
        arguments["rechecksQuestionId"] = issue["questionId"]
    target = str(arguments.get("visualEvidenceTarget") or "").strip()
    if not any(row.get("targetPath") == target and row.get("previewAvailable") for row in shown):
        target = (issue or {}).get("visualEvidenceTarget", "")
    arguments["_validatedVisualEvidence"] = {
        "reviewedActionIds": list(dict.fromkeys(row["actionId"] for row in selected)),
        "reviewedVisualActionIds": list(dict.fromkeys(row["actionId"] for row in selected + shown
                                                      if row.get("previewAvailable") or row.get("auditQuestion"))),
        "reviewedVisualReceiptIds": list(dict.fromkeys(row["receiptId"] for row in shown)),
        **images,
        **({"visualEvidenceTarget": target} if target else {}),
    }


def delivery_evidence(steps, session_id, project_root, client_turn_id, chat_id, ledger, child_turn_sessions):
    history = _history(ledger, session_id, project_root, chat_id, child_turn_sessions)
    ordered = _ordered_steps(steps, session_id, client_turn_id, history)
    root = root_client_turn_id(client_turn_id or "")
    turns = {client_turn_id}
    children = {}
    for step in ordered:
        turn = step["clientTurnId"]
        if root and turn and root_client_turn_id(turn) == root:
            turns.add(turn)
        if step.get("tool") in SUB_AGENT_TASK_TOOLS:
            if task := ensure_dict(step.get("result")).get("taskId"):
                children.setdefault(turn, set()).add(task)
    pending = list(turns)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in turns:
                turns.add(child)
                pending.append(child)
    # Every committed write can invalidate an earlier observation, regardless of its author.
    return wardrobe_coverage.visual_review(wardrobe_coverage.build(ordered, delivery_turns=turns))
