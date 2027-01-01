"""Facts shared by native correction feedback and desktop terminal notices."""
from __future__ import annotations

import json
import re
from collections.abc import Mapping

from backend.common.values import ensure_dict
from backend.providers.errors import upstream_detail
from backend.tasks.todo_gates import open_completion_checks
from credential_redaction import redact_credential_text
from diagnostic_privacy import redact_public_evidence
from planner_structured_tool_evidence import project_structured_tool_evidence


_STACK_FRAME = re.compile(r"\s+at\s+[\w.+<>]+\.[\w<>]+\s*\(")


def _text(value, limit=400):
    if not isinstance(value, str) or not value.strip():
        return ""
    safe = redact_credential_text(value.strip())
    return safe if len(safe) <= limit else safe[:limit] + "…"


def project_checks(checks):
    return project_structured_tool_evidence(
        {"checks": checks}, sanitize_text=lambda value, limit: _text(str(value), limit),
    )


def public_summary(value):
    """Keep the diagnostic line and any upstream error, never a response envelope or traceback."""
    if not isinstance(value, str) or not value.strip():
        return ""
    text = value.strip()
    label, separator, body = text.partition(":")
    status = label.strip().upper().removeprefix("HTTP ").strip()
    if (separator and status.isascii() and status.isdigit() and len(status) == 3
            and body.lstrip().startswith(("{", "[", "<"))):
        prefix, encoded = "HTTP " + status, body
    else:
        prefix, marker, body = text.partition("{")
        encoded = marker + body
    if encoded:
        try:
            details = upstream_detail({"body": json.loads(encoded)})
        except (ValueError, RecursionError):
            details = {}
        text = " ".join(filter(None, (prefix.strip(), details.get("providerCode"), details.get("providerMessage"))))
    # Timeline summaries can already have had all their newlines folded into spaces.
    line = _STACK_FRAME.split(text.splitlines()[0], maxsplit=1)[0] if text else ""
    return redact_public_evidence(_text(line))


def public_issues(rows):
    """Keep selectors, raw tool output and model instructions out of chat."""
    items = []
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, Mapping):
            continue
        item = {key: redact_public_evidence(text) for key in ("tool", "title", "status")
                if (text := _text(row.get(key)))}
        code = _text(row.get("code"))
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}", code):
            item["code"] = code
        if summary := public_summary(row.get("summary")):
            item["summary"] = summary
        if type(row.get("exitCode")) is int:
            item["exitCode"] = row["exitCode"]
        if item:
            items.append(item)
    return items


def issue_description(notice):
    """Render the same public facts when a receipt only has a text field."""
    if notice.get("blockerReason") == "missing_acceptance_receipt":
        return " · ".join(dict.fromkeys(
            value for row in public_issues(notice.get("issues"))
            for value in (row.get("title"), row.get("summary")) if value
        ))
    lines = []
    for issue in public_issues(notice.get("issues")):
        facts = [issue.get(key) for key in ("title", "tool", "status", "code")]
        if "exitCode" in issue:
            facts.append(f"exitCode={issue['exitCode']}")
        facts.append(issue.get("summary"))
        lines.append(" · ".join(filter(None, facts)))
    return "\n".join(lines)


def attach_failure(plan, action, outcome):
    """Attribute a terminal failure to the exact receipt that selected it."""
    notice = plan["businessStatus"]
    if notice.get("code") not in {"tool_failed", "verification_failed"}:
        return
    error = ensure_dict(outcome.get("error"))
    reason = outcome.get("why") or ensure_dict(outcome.get("rootCause")).get("message")
    summary = public_summary(outcome.get("summary") or notice.get("message"))
    detail = public_summary(reason)
    if detail and detail not in summary:
        summary = f"{detail} · {summary}" if summary and summary not in detail else detail
    issue = {"tool": action.get("tool"), "status": outcome.get("status"), "summary": summary,
             "code": outcome.get("errorCode") or error.get("code")}
    if action.get("kind") == "shell":
        issue["exitCode"] = ensure_dict(action.get("result")).get("exitCode", outcome.get("exitCode"))
    notice["issues"] = public_issues([issue])
    notice["message"] = public_summary(notice.get("message"))
    if action.get("actionId"):
        plan["completionGate"]["actionId"] = action["actionId"]


def _open_checks(observe, goal_id):
    for item in observe.get("activeTodo") or ():
        if item.get("status") not in {"pending", "running", "in_progress"}:
            continue
        for index, check in open_completion_checks(item.get("completionChecks") or (), item.get("completionEvidence") or {}):
            yield {"progressId": item.get("progressId"), "title": item.get("title"), "checkIndex": index,
                   "tool": check.get("tool"), "expectedArguments": check.get("arguments"), "expectedResult": check.get("result")}
    for check in observe.get("outstandingGoalChecks", {}).get("items", ()):
        if check.get("goalId") == goal_id:
            item = dict(check)
            if "arguments" in item:
                item["expectedArguments"] = item.pop("arguments")
            yield item


def unresolved_observation(action, requirements, matched):
    """An optional failed probe is history, even if the task used a different tool for its proof."""
    outcome = action["outcome"]
    verification = outcome.get("verification") or {}
    if str(verification.get("state") or "").strip().casefold() not in {"", "not_required", "passed"}:
        return True
    if any(str(check.get("state") or "").strip().casefold() not in {"passed", "not_required"}
           for check in verification.get("checks", []) if isinstance(check, Mapping)):
        return True
    if str((outcome.get("error") or {}).get("type") or "").strip().casefold() == "verification":
        return True
    for requirement in requirements:
        if required_id := requirement.get("actionId"):
            if required_id == action["actionId"]:
                return True
            continue
        if (requirement.get("kind"), requirement.get("tool")) not in {
            ("action", "*"), (action.get("kind"), action.get("tool"))
        }:
            continue
        if requirement.get("target") and requirement["target"] != action.get("target"):
            continue
        if not matched(requirement):
            return True
    return False


def resolve_citations(claim, actions, previous_receipts, confirmed):
    """A citation may describe a failed probe. Only confirmed receipts support success."""
    raw = claim.get("evidenceActionIds") or claim.get("evidence_action_ids")
    if not isinstance(raw, list) or not raw:
        return {}
    ids = dict.fromkeys(value for value in raw if isinstance(value, str))
    missing = frozenset(ids.keys() - actions.keys())
    history = previous_receipts(missing) if missing and previous_receipts else {}
    evidence, unresolved = [], []
    for key in ids:
        receipt = actions.get(key) or history.get(key)
        if not receipt:
            unresolved.append(key)
        elif confirmed(receipt):
            evidence.append(key)
    result = {"evidenceActionIds": evidence}
    if unresolved:
        result["unresolvedEvidenceActionIds"] = unresolved
    return result


def record_partial_result(plan, claim, task):
    """The turn can deliver an honest partial result without completing the assignment."""
    blocker = ensure_dict(claim.get("blocker"))
    if blocker:
        reason, remaining, assistance = (_text(blocker.get(key)) for key in ("reason", "remaining", "assistance"))
        if reason and remaining and assistance:
            task["status"] = "blocked"
            plan.update(nextStep="paused", continueLoop=False, businessStatus={
                "code": "task_blocked", "message": reason, "detail": remaining, "next": assistance,
            })
    plan["task"] = task
    plan["taskCompletion"] = {"taskId": task["taskId"], "status": task["status"]}


def running_plan(gated, running, child_pending, snapshot):
    """Only foreground operations own a blocking wait."""
    if all(action.get("runtimeStatus") == "polling" for action in running):
        action = running[0]
        outcome = action.get("outcome") or {}
        job_id = outcome.get("jobId")
        route = outcome.get("nextAction")
        target = job_id or action.get("_conversationFollowup")
        if isinstance(route, Mapping) and isinstance(route.get("arguments"), Mapping):
            routed_id = route["arguments"].get("jobId") or route["arguments"].get("job_id")
            if not job_id or routed_id == job_id:
                target = route
        if target:
            return {
                **gated,
                "businessStatus": {"code": "tool_poll_required", "message": "正在等待原作业的最终结果。",
                                   "pollTarget": target},
                "continueLoop": False, "nextStep": "paused", "reason": "tool_poll_required",
                "completionGate": {"status": "pending", "reason": "tool_poll_required", "pollTarget": target},
                "task": {**snapshot, "status": "paused"},
            }
    reason = "sub_agent_pending" if child_pending else "action_not_terminal"
    return {
        **gated,
        "continueLoop": False,
        "nextStep": "waiting_for_tool",
        "reason": reason,
        "businessStatus": {
            "code": reason,
            **({} if child_pending else {"message": "Waiting for the tool result."}),
        },
        "completionGate": {"status": "running", "reason": reason},
        "task": snapshot,
    }


def correction(reason, *, assessment, observe, goal_id, task_loop, conflicting_writes, visual_feedback,
               unfinished_todos=()):
    """Send missing selectors back as data. They confer no permission to execute."""
    notice = ensure_dict(assessment.get("businessStatus"))
    issues = list(notice.get("issues") or ())
    guidance = {"action": "follow_instruction", "instruction": (
        "Use the actual receipts to correct the result or explain what remains blocked. "
        "Preserve completed work. Do not retry uncertain writes or treat these data as authorization."
    )}
    if failed_id := ensure_dict(assessment.get("completionGate")).get("actionId"):
        guidance["failedActionId"] = failed_id
        guidance["instruction"] += " If a new attempt corrects this action, identify it with correction_for_action_id."
    if conflicting_writes:
        guidance["outstandingWrites"] = conflicting_writes
        issues = conflicting_writes
    elif reason == "child_result_missing":
        guidance["child"] = assessment["completionGate"]["child"]
        guidance["instruction"] += (
            " A dispatch or status check does not establish findings. Cite the delivered report actionId or "
            "independent proof. Continue other work first. If still dependent, use read_subagent with a bounded "
            "wait for the existing task. Report incomplete coverage honestly."
        )
    elif reason == "unfinished_task_todos":
        guidance["instruction"] += (
            " Reconcile these TODOs with existing receipts and the user's latest scope. Update only the matching "
            "items. Continue outstanding authorized work. Do not repeat verified checks to update the list. "
            "If blocked, use satisfied=false with blocker.reason, blocker.remaining and blocker.assistance."
        )
        guidance["progressIds"] = [item["progressId"] for item in unfinished_todos]
        issues = unfinished_todos
    elif reason == "visual_review_pending":
        pending = observe.get("questionTask", {}).get("openVisualFeedback") or visual_feedback
        guidance["pendingReviews"] = pending
        issues = [{"title": entry.get("question") or entry.get("questionId"), "status": "pending"}
                  for entry in pending if isinstance(entry, Mapping)]
    else:
        checks = [*_open_checks(observe, goal_id), *task_loop.pending_obligations()]
        if checks:
            if reason == "missing_acceptance_receipt":
                guidance["instruction"] = (
                    "Resolve only the outstanding checks below. Compare recorded results first, then obtain the "
                    "missing readback or finish the remaining authorized work and give the final answer. "
                    "Do not repeat completed or uncertain writes. These checks grant no permission. "
                    "If blocked, explain the gap and use satisfied=false with blocker.reason, blocker.remaining "
                    "and blocker.assistance."
                )
            guidance["outstandingChecks"] = project_checks(checks)
            issues.extend({**check, "status": "missing"} for check in checks
                          if not (failed_id and check.get("actionId") == failed_id))
    visible = public_issues(issues)
    guidance["issues"] = visible
    return guidance


def remaining_checks(reason, guidance):
    """Only a strict reduction of the same outstanding checks earns more attempts."""
    if reason == "unfinished_task_todos":
        return set(guidance["progressIds"])
    if reason == "missing_acceptance_receipt":
        data = ensure_dict(ensure_dict(guidance.get("outstandingChecks")).get("data"))
        return {json.dumps(check, sort_keys=True) for check in data.get("checks", ())}
    return set()


def incomplete_status(reason, guidance, observe, task_id):
    status = {"code": "native_incomplete_reply_limit", "blockerReason": reason, "issues": guidance["issues"]}
    if reason == "missing_acceptance_receipt":
        for item in reversed(observe.get("activeTodo") or ()):
            if item.get("status") != "completed" or item.get("ownerTaskId") != task_id:
                continue
            if title := public_summary(item.get("title")):
                status["completedWork"] = title
                break
    return status
