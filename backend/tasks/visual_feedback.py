"""Project authenticated visual verdicts onto the reviewed TODOs and unresolved questions."""
from __future__ import annotations

from collections.abc import Mapping

from agent_progress_evidence import matched_checks
from backend.common.values import ensure_dict, ensure_list
from backend.tasks import todo_gates, todo_milestones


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


def recheck_matches(question, issue):
    if not issue or question.get("kind") != "visual_checkpoint":
        return False
    target = question.get("visualEvidenceTarget") or ""
    todos = set(question.get("reviewedTodoIds") or ())
    pending = set(issue.get("reviewedTodoIds") or ())
    return (target == (issue.get("visualEvidenceTarget") or "")
            and bool(target or todos) and bool(todos) == bool(pending) and todos <= pending)


def open_issues_for(questions, session_id, project_root, normalize_path, withdrawn_reviews):
    project = normalize_path(project_root)
    answers = sorted((question for question in questions
                      if question.get("sessionId") == session_id
                      and question.get("kind") == "visual_checkpoint"
                      and question.get("status") == "answered"
                      and bool(question.get("projectRoot")) == bool(project_root)
                      and normalize_path(str(question.get("projectRoot") or "")) == project),
                     key=lambda question: str(question.get("answeredAt") or ""))
    open_issues = {}
    for answer in answers:
        if answer_action(answer) == "skip" or preference_only(answer):
            continue
        question_id = str(answer["questionId"])
        prior_id = answer.get("rechecksQuestionId")
        prior = open_issues.get(prior_id)
        if recheck_matches(answer, prior):
            remaining = [owner for owner in prior.get("reviewedTodoIds", ())
                         if owner not in answer.get("reviewedTodoIds", ())]
            if remaining:
                prior["reviewedTodoIds"] = remaining
            else:
                del open_issues[prior_id]
        if answer.get("resolution") != "pass":
            open_issues[question_id] = {key: answer[key] for key in (
                "questionId", "question", "answer", "resolution", "answeredAt",
                "originTurnId", "originClientTurnId", "visualEvidenceTarget", "reviewedActionIds", "reviewedTodoIds",
                "reviewedVisualReceiptIds", "reviewedCaptures", "reviewFacts",
            ) if key in answer}
    if open_issues and withdrawn_reviews:
        withdrawn = withdrawn_reviews(session_id, project_root)
        for key, issue in list(open_issues.items()):
            owners = issue.get("reviewedTodoIds") or ()
            if owners:
                remaining = [owner for owner in owners if (issue["questionId"], owner) not in withdrawn]
                if not remaining:
                    del open_issues[key]
                else:
                    issue["reviewedTodoIds"] = remaining
            elif any(qid == issue["questionId"] for qid, _ in withdrawn):
                del open_issues[key]
    return list(open_issues.values())


def reopen_updates(items, question):
    session_id = question["sessionId"]
    question_id = question["questionId"]
    seed = ensure_dict(question.get("runtimeTaskSeed"))
    reviewed_action_ids = ensure_list(question.get("reviewedActionIds"))
    visual_actions = set(question.get("reviewedVisualReceiptIds", (
        question.get("reviewedVisualActionIds") if reviewed_action_ids else seed.get("managedVisualCaptureActionIds")
    )) or ())
    review_todos = set(ensure_list(question.get("reviewedTodoIds")))
    rechecks = question.get("rechecksQuestionId")
    unassessed = question.get("resolution") in {"later", "uncertain"}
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
        if question_id in pending_reviews:
            continue
        # A matching phrase can select a check within an explicitly owned TODO,
        # but cannot establish who owns that TODO.
        selectors = question_ref.keys() if review_todos or rechecks in pending_reviews else {"questionId"}
        question_checks = {
            str(index) for index, check in enumerate(checks)
            if "tool" in check and selectors & (check["arguments"].keys() | check["result"].keys())
            and matched_checks([check], {}, [asked])
        }
        visual_refs = visual_actions | set(reviewed_action_ids)
        harness = None if unassessed else todo_gates.revoke_harness_visual_checks(item, visual_refs)
        if not (
            item["progressId"] in review_todos
            or rechecks in pending_reviews
            or (question_checks and item.get("status") == "completed")
            or question_checks.intersection(evidence)
            or visual_refs.intersection(evidence.values()) or harness is not None
        ):
            continue
        revoked = set() if unassessed else question_checks | {slot for slot, action in evidence.items() if action in visual_actions}
        if item.get("status") == "completed" and (unassessed or checks and not revoked and harness is None
                                                  and not item.get("userAcceptance")):
            # This answer raises a new discrepancy. The receipts that
            # completed the original operation still stand.
            continue
        stale = set(ensure_list(item.get("rejectedVisualActionIds")))
        if not unassessed:
            stale.update(visual_refs if item.get("harnessChecks") else visual_actions)
            stale.update(action for slot, action in evidence.items() if slot in revoked)
        status = item["status"] if unassessed else "in_progress"
        yield {
            "event": "progress_updated", "progressId": item["progressId"],
            "instanceId": item.get("instanceId"),
            "sessionId": session_id, "projectRoot": item["projectRoot"],
            **({"userAcceptance": None} if not unassessed and item.get("userAcceptance") else {}),
            "status": status, "completionEvidence": {k: v for k, v in evidence.items() if k not in revoked},
            "completionPages": {k: v for k, v in ensure_dict(item.get("completionPages")).items() if k not in revoked},
            "pendingVisualReviewIds": [review for review in (*pending_reviews, question_id) if review != rechecks],
            "rejectedVisualActionIds": sorted(stale),
            "milestones": todo_milestones.invalidate_visual_reviews(
                item.get("milestones"), question_id, item, question,
            ) if not unassessed else item.get("milestones", []),
            **({"harnessChecks": harness} if harness is not None else {}),
        }
