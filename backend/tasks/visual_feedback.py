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


def option_resolution(option: Mapping[str, object] | None, answer: str) -> str:
    """Resolve only a selected option with an explicit or legacy structured result."""
    if not isinstance(option, Mapping):
        return ""
    declared = str(option.get("resolution") or "").strip().lower()
    if declared in VISUAL_RESOLUTIONS:
        return declared
    label = str(option.get("label") or "").strip()
    value = str(option.get("value") or "").strip()
    # Legacy persisted questions omit the structured resolution field. Their
    # full selected label remains valid when its leading token is explicit.
    if not answer or answer not in {label, value}:
        return ""
    return _legacy_verdict(answer.partition(":")[0].partition("：")[0])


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
                and set(prior.get("reviewedTodoIds", ())).intersection(question["reviewedTodoIds"])):
            return True
    return False


def acceptance_error(question, displayed, questions, normalize_path, runtime):
    expected = {frame["resourceUri"] for frame in question["reviewedCaptures"]}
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


def latest_passes(answers, normalize_path):
    latest = {}
    for answer in answers:
        if (answer.get("kind") != "visual_checkpoint" or answer.get("status") != "answered"
                or answer.get("selectedOptionId") == "skip"):
            continue
        for todo_id in answer.get("reviewedTodoIds", ()):
            key = (answer.get("sessionId"), normalize_path(answer.get("projectRoot") or ""), todo_id)
            if answer.get("answeredAt", "") > latest.get(key, {}).get("answeredAt", ""):
                latest[key] = answer
    for (_, _, todo_id), answer in latest.items():
        if answer.get("resolution") == "pass":
            yield todo_id, answer


def open_issues_for(questions, session_id, project_root, normalize_path, accepted_reviews):
    project = normalize_path(project_root)
    answers = sorted((question for question in questions
                      if question.get("sessionId") == session_id
                      and question.get("kind") == "visual_checkpoint"
                      and question.get("status") == "answered"
                      and bool(question.get("projectRoot")) == bool(project_root)
                      and normalize_path(str(question.get("projectRoot") or "")) == project),
                     key=lambda question: str(question.get("answeredAt") or ""))
    open_issues: dict[str, dict[str, object]] = {}
    issue_ids: dict[str, str] = {}
    for answer in answers:
        question_id = str(answer["questionId"])
        issue_id = issue_ids.get(str(answer.get("rechecksQuestionId") or ""), question_id)
        issue_ids[question_id] = issue_id
        if answer.get("selectedOptionId") == "skip":
            continue
        if answer.get("resolution") == "pass":
            issue = open_issues.get(issue_id, {})
            targets = answer.get("reviewedTodoIds")
            remaining = [owner for owner in issue.get("reviewedTodoIds", ()) if targets and owner not in targets]
            if remaining:
                issue["reviewedTodoIds"] = remaining
            else:
                open_issues.pop(issue_id, None)
        else:
            open_issues[issue_id] = {key: answer[key] for key in (
                "questionId", "question", "answer", "resolution", "answeredAt",
                "originTurnId", "originClientTurnId", "visualEvidenceTarget", "reviewedActionIds", "reviewedTodoIds",
                "reviewedVisualReceiptIds", "reviewedCaptures",
            ) if key in answer}
    if open_issues and accepted_reviews:
        accepted = accepted_reviews(session_id, project_root)
        for key, issue in list(open_issues.items()):
            owners = issue.get("reviewedTodoIds") or ()
            if owners:
                remaining = [owner for owner in owners if (issue["questionId"], owner) not in accepted]
                if not remaining:
                    del open_issues[key]
                else:
                    issue["reviewedTodoIds"] = remaining
            elif any(qid == issue["questionId"] for qid, _ in accepted):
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
        question_checks = {
            str(index) for index, check in enumerate(checks)
            if "tool" in check and (set(question_ref) & (check["arguments"].keys() | check["result"].keys()))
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
        if not unassessed and item.get("userAcceptance"):
            revoked.update(slot for slot, ref in evidence.items() if ref.startswith("user-acceptance:"))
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
