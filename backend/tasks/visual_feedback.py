"""Keep visual feedback decisions separate from user answers and technical receipts."""
from __future__ import annotations

from collections.abc import Mapping

from agent_progress_evidence import matched_checks
from backend.common.values import ensure_dict, ensure_list
from backend.tasks import todo_gates, todo_milestones, todo_pointer


VISUAL_RESOLUTIONS = frozenset({"pass", "fail", "uncertain", "later"})
DEFAULT_REVIEW_CHOICES = (
    {"id": "pass", "label": "Pass", "resolution": "pass"},
    {"id": "fail", "label": "Needs adjustment", "resolution": "fail"},
)


def option_resolution(option):
    """Use the declared verdict or a consistent, unambiguous legacy choice."""
    if not isinstance(option, Mapping):
        return ""
    declared = str(option.get("resolution") or "").strip().lower()
    if declared:
        return declared if declared in VISUAL_RESOLUTIONS else "uncertain"
    labels = {str(option.get(key) or "").strip() for key in ("label", "value")} - {""}
    verdicts = {_legacy_verdict(label.partition(":")[0].partition("：")[0]) for label in labels}
    identifier = str(option.get("id") or "").strip().casefold()
    if identifier in VISUAL_RESOLUTIONS:
        verdicts.add(identifier)
    return verdicts.pop() if len(verdicts) == 1 and "" not in verdicts else "uncertain"


def answer_action(question):
    """Read the operation on current answers and the source recorded by older journals."""
    return question.get("answerAction") or (
        "skip" if question.get("selectedOptionId") == "skip" else
        "custom" if question.get("selectedOptionId") in (None, "", "custom") else "option"
    )


def selected_choice(options, option_id, action):
    matches = [option for option in options if isinstance(option, Mapping) and option.get("id") == option_id]
    if not action:
        if option_id in {"custom", "skip"} and matches:
            raise ValueError("An explicit answerAction is required for this legacy Question option.")
        action = answer_action({"selectedOptionId": option_id})
        if action != "option":
            option_id = ""
    if action not in {"option", "custom", "skip"} or (action != "option" and option_id):
        raise ValueError("Only an option answer can include a selectedOptionId.")
    if action == "option" and (not option_id or len(matches) != 1):
        raise ValueError("Selected Question option does not belong to this Question or is ambiguous.")
    return action, matches[0] if action == "option" else None


def answer_resolution(option, action, resolution, *, explicit_action):
    if resolution and resolution not in VISUAL_RESOLUTIONS:
        raise ValueError("Unsupported visual checkpoint resolution.")
    if action == "skip" and resolution:
        raise ValueError("Skipping a Question cannot record a visual resolution.")
    if option is not None:
        verdict = option_resolution(option)
        if resolution and resolution != verdict:
            raise ValueError("Selected Question option does not match the visual resolution.")
        return verdict
    if explicit_action and action == "custom" and resolution:
        raise ValueError("A custom reply cannot declare a visual verdict.")
    return resolution


def _legacy_verdict(label):
    prefix = label.strip().casefold()
    if prefix in {"pass", "通过"}:
        return "pass"
    if prefix in {"fail", "不通过"}:
        return "fail"
    if prefix in {"uncertain", "不确定", "看不清／不确定", "看不清/不确定"}:
        return "uncertain"
    if prefix in {"later", "稍后确认", "稍后处理"}:
        return "later"
    return ""


def needs_clarification(question):
    """Distinguish a verdict button from an added comment or an annotated image."""
    if question.get("resolution") != "fail" or question.get("attachments"):
        return False
    answer = str(question.get("answer") or "").strip()
    if not answer or _legacy_verdict(answer) == "fail":
        return True
    selected = question.get("selectedOptionId")
    return any(answer in (choice.get("id"), choice.get("label"), choice.get("value"))
               for choice in ensure_list(question.get("options"))
               if isinstance(choice, Mapping) and selected and choice.get("id") == selected)


def already_reviewed(question, questions, normalize_path):
    for prior in questions:
        if (prior.get("observationRunId") == question["observationRunId"]
                and prior.get("sessionId") == question.get("sessionId") and prior.get("status") in {"pending", "answered"}
                and {c["resourceUri"] for c in prior["reviewedCaptures"]} == {c["resourceUri"] for c in question["reviewedCaptures"]}
                and normalize_path(prior.get("projectRoot") or "") == normalize_path(question.get("projectRoot") or "")
                and set(prior.get("reviewedTodoIds", ())).intersection(question.get("reviewedTodoIds", ()))):
            return True
    return False


def acceptance_error(question, displayed, questions, normalize_path, runtime):
    expected = {frame["resourceUri"] for frame in question.get("reviewedCaptures", ())}
    if (not expected or question.get("unavailableCaptureIds")
            or expected != {uri for uri in ensure_list(displayed) if isinstance(uri, str)}):
        return "All reviewed images must display on this card before acceptance."
    for other in questions:
        if (other.get("sessionId") == question.get("sessionId")
                and normalize_path(other.get("projectRoot") or "") == normalize_path(question.get("projectRoot") or "")
                and other.get("kind") == "visual_checkpoint" and other.get("status") == "answered"
                and other.get("answeredAt", "") > question.get("createdAt", "")
                and set(other.get("reviewedTodoIds", ())).intersection(question.get("reviewedTodoIds", ()))):
            return "A newer visual answer superseded this card."
    if runtime and runtime.review_current and not runtime.review_current(question):
        return "The project changed after these images were captured. Review current images before acceptance."
    return ""


def preference_only(question):
    return question.get("resolution") == "pass" and bool(ensure_dict(question.get("reviewFacts")).get("status"))


def feedback_state(question, withdrawn=()):
    history = question.get("feedbackHistory") or ()
    if history:
        return history[-1]
    if question.get("resolution") == "pass":
        return {"status": "resolved"}
    question_id = question["questionId"]
    owners = question.get("reviewedTodoIds") or ()
    if withdrawn and any(qid == question_id for qid, _ in withdrawn):
        remaining = [owner for owner in owners if (question_id, owner) not in withdrawn]
        return {"status": "open", "reviewedTodoIds": remaining} if remaining else {"status": "resolved"}
    return {"status": "open"}


def feedback_update(values, question, get_question):
    if question.get("kind") != "visual_checkpoint" or question.get("status") != "answered" or answer_action(question) == "skip":
        raise ValueError("Use an answered visual checkpoint with a user response.")
    if "status" not in values:
        if any(key in values for key in ("summary", "remaining", "evidenceQuestionIds")):
            raise ValueError("Supply status to update feedback.")
        return None
    status = values["status"]
    if status not in ("open", "partial", "resolved"):
        raise ValueError("Unsupported visual feedback status.")
    update = {"status": status}
    if ("remaining" in values) != (status == "partial"):
        raise ValueError("Only partial feedback requires remaining.")
    for field in ("summary", "remaining") if status == "partial" else ("summary",):
        value = values.get(field)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2000:
            raise ValueError(f"Provide {field} for the feedback decision (1–2000 characters).")
        update[field] = value.strip()
    refs = values.get("evidenceQuestionIds", [])
    if not isinstance(refs, list) or not all(isinstance(ref, str) and ref for ref in refs):
        raise ValueError("evidenceQuestionIds must contain question IDs.")
    for ref in refs:
        source = get_question(ref)
        if (source.get("kind") != "visual_checkpoint" or source.get("status") != "answered"
                or answer_action(source) == "skip" or source.get("visualEvidenceTarget") != question.get("visualEvidenceTarget")):
            raise ValueError("Cite answered visual reviews of the same target.")
    if refs:
        update["evidenceQuestionIds"] = refs
    return update


def recheck_matches(question, issue, scoped_todos=None):
    if not issue or question.get("kind") != "visual_checkpoint":
        return False
    target = question.get("visualEvidenceTarget") or ""
    if target != (issue.get("visualEvidenceTarget") or ""):
        return False
    todos = set(question.get("reviewedTodoIds") or ())
    pending = set(issue.get("reviewedTodoIds") or ())
    added = todos - pending
    if not added:
        return bool(todos or (target and not pending))
    if not target or scoped_todos is None:
        return False
    # A later repair can belong to a review that had no TODO at the time.
    for item in scoped_todos(question["sessionId"], question["projectRoot"]):
        if item["progressId"] not in added or item.get("status") in {"cancelled", "deleted"}:
            continue
        avatar = todo_pointer.todo_avatar_path(item)
        if avatar and target != avatar and not target.startswith(avatar + "/"):
            continue
        if issue["questionId"] in ensure_dict(item.get("investigation")).get("feedbackRefs", ()):
            added.remove(item["progressId"])
    return not added


def open_issues_for(questions, session_id, project_root, normalize_path, withdrawn_reviews):
    project = normalize_path(project_root)
    answers = sorted((question for question in questions
                      if question.get("sessionId") == session_id
                      and question.get("kind") == "visual_checkpoint"
                      and question.get("status") == "answered"
                      and bool(question.get("projectRoot")) == bool(project_root)
                      and normalize_path(str(question.get("projectRoot") or "")) == project),
                     key=lambda question: str(question.get("answeredAt") or ""))
    withdrawn = withdrawn_reviews(session_id, project_root) if withdrawn_reviews and answers else ()
    open_issues = []
    for answer in answers:
        state = feedback_state(answer, withdrawn)
        if answer_action(answer) == "skip" or state["status"] == "resolved":
            continue
        issue = {key: answer[key] for key in (
            "questionId", "question", "answer", "resolution", "answeredAt", "rechecksQuestionId",
            "originTurnId", "originClientTurnId", "visualEvidenceTarget", "reviewedActionIds", "reviewedTodoIds",
            "reviewedVisualReceiptIds", "reviewedCaptures", "reviewFacts",
        ) if key in answer}
        issue["feedbackStatus"] = state["status"]
        issue.update({key: state[key] for key in ("remaining", "reviewedTodoIds") if key in state})
        open_issues.append(issue)
    return open_issues


def rejection_updates(items, question):
    if question.get("resolution") != "fail":
        return
    session_id = question["sessionId"]
    question_id = question["questionId"]
    seed = ensure_dict(question.get("runtimeTaskSeed"))
    reviewed_action_ids = ensure_list(question.get("reviewedActionIds"))
    visual_actions = set(question.get("reviewedVisualReceiptIds", (
        question.get("reviewedVisualActionIds") if reviewed_action_ids else seed.get("managedVisualCaptureActionIds")
    )) or ())
    review_todos = set(ensure_list(question.get("reviewedTodoIds")))
    rechecks = question.get("rechecksQuestionId")
    question_ref = {"question": question.get("question"), "questionId": question_id}
    # Select the checks that this question actually requested. The hypothetical
    # pass is used solely for selector matching and cannot complete a TODO.
    asked = {"id": question_id, "tool": seed.get("requestedTool"),
             "arguments": {**ensure_dict(seed.get("requestedArguments")), **question_ref},
             "result": {**question_ref, "resolution": "pass"}}
    for item in items:
        if item.get("status") in {"cancelled", "deleted"} or (review_todos and item["progressId"] not in review_todos):
            continue
        checks = item.get("completionChecks") or []
        evidence = ensure_dict(item.get("completionEvidence"))
        pending_reviews = ensure_list(item.get("pendingVisualReviewIds"))
        # A matching phrase can select a check within an explicitly owned TODO,
        # but cannot establish who owns that TODO.
        selectors = question_ref.keys() if review_todos or rechecks in pending_reviews else {"questionId"}
        question_checks = {
            str(index) for index, check in enumerate(checks)
            if "tool" in check and selectors & (check["arguments"].keys() | check["result"].keys())
            and matched_checks([check], {}, [asked])
        }
        visual_refs = visual_actions | set(reviewed_action_ids)
        harness = todo_gates.revoke_harness_visual_checks(item, visual_refs)
        revoked = question_checks.intersection(evidence) | {slot for slot, action in evidence.items() if action in visual_actions}
        milestones = todo_milestones.invalidate_visual_reviews(item.get("milestones"), question_id, item, question)
        if not revoked and harness is None and milestones == item.get("milestones", []):
            continue
        stale = set(ensure_list(item.get("rejectedVisualActionIds")))
        stale.update(visual_refs if harness is not None else visual_actions)
        stale.update(evidence[slot] for slot in revoked)
        yield {
            "event": "progress_updated", "progressId": item["progressId"],
            "instanceId": item.get("instanceId"),
            "sessionId": session_id, "projectRoot": item["projectRoot"],
            "completionEvidence": {k: v for k, v in evidence.items() if k not in revoked},
            "completionPages": {k: v for k, v in ensure_dict(item.get("completionPages")).items() if k not in revoked},
            "rejectedVisualActionIds": sorted(stale),
            "milestones": milestones,
            **({"harnessChecks": harness} if harness is not None else {}),
        }
