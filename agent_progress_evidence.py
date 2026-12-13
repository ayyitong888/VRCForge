"""Match explicit TODO/Goal acceptance checks against runtime-owned receipts."""

from collections.abc import Mapping
from typing import Any

from agent_tool_result_contract import paged_observation_status
from backend.tasks.driver_scan_evidence import DRIVER_SCAN, record_driver_page


def investigation_refs(investigation):
    attempt = investigation.get("lastAttempt") or {}
    refs = set(investigation.get("deliveryRefs", ())) | set(attempt.get("deliveryRefs", ()))
    if action := attempt.get("actionRef"):
        refs.add(action)
    for use in investigation.get("useOutcomes", ()):
        if use.get("attribution") != "unresolved":
            refs.update(use[key] for key in ("actionRef", "observationRef") if use.get(key))
    return refs


def step_refs(step):
    return {step.get("actionId"), step.get("receiptId"), step.get("operationResource"),
            (step.get("resultRead") or {}).get("resultRef"), (step.get("modelInformationRead") or {}).get("resultRef")} - {None}


def completion_checks(value: Any, *, allow_milestones: bool = False) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= 16:
        raise ValueError("completionChecks must contain 1 to 16 receipt checks.")
    checks = []
    ids, bindings = set(), set()
    milestone_fields = {"subtaskId", "target", "capability"}
    for check in value:
        if not isinstance(check, dict):
            raise ValueError("Each completion check must name a tool and its expected arguments or result.")
        if allow_milestones and milestone_fields.intersection(check):
            if check.keys() != milestone_fields or not all(isinstance(v, str) and v.strip() for v in check.values()):
                raise ValueError("A milestone check requires exactly subtaskId, target and capability.")
            check = {key: value.strip() for key, value in check.items()}
            binding = check["target"], check["capability"]
            if check["subtaskId"] in ids or binding in bindings:
                raise ValueError("Each subtaskId and target/capability pair must be unique within the TODO.")
            ids.add(check["subtaskId"])
            bindings.add(binding)
            checks.append(check)
            continue
        tool = str(check.get("tool") or "").strip()
        selectors = {key: check.get(key, {}) for key in ("arguments", "result")}
        if (not tool or len(tool) > 160 or not all(isinstance(part, dict) for part in selectors.values())
                or not any(selectors.values())):
            raise ValueError("Each completion check requires a tool and nonempty arguments or result selectors.")
        checks.append({"tool": tool, **selectors})
    return checks


def _contains(actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, Mapping) and all(
            key in actual and _contains(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            _contains(left, right) for left, right in zip(actual, expected)
        )
    return type(actual) is type(expected) and actual == expected


def visual_receipt_id(result: Any, turn_id: str, call_id: str) -> str:
    """A new capture or audit is evidence of this occurrence, even for repeated arguments."""
    if not turn_id or not call_id or not isinstance(result, Mapping):
        return ""
    has_preview = result.get("readbackVerified") and (result.get("captures") or result.get("preview") or result.get("imageUrl"))
    return f"{turn_id}:{call_id}" if has_preview or result.get("captureEvidenceVerified") else ""


def accepted_receipt(
    tool: str, kind: str, receipt_id: str, arguments: Mapping[str, Any], result: Any,
    outcome: Mapping[str, Any], *, status: str,
) -> dict[str, Any] | None:
    if (not receipt_id or status not in {"executed", "applied", "done"}
            or not isinstance(result, Mapping) or tool.startswith("vrcforge_progress_")
            or "preview" in tool.split("_") or "plan" in tool.split("_")):
        return None
    if any(facts.get(key) is True for facts in (arguments, result, outcome)
           for key in ("preview", "mock", "mock_execute", "mockExecute")):
        return None
    if any(facts.get("status") in (
               "incomplete", "preview", "planned", "pending",
               "needs_user_action", "awaiting_approval", "running", "failed",
               "unknown", "not_executed", "denied", "rolled_back", "rollback_failed",
           )
           for facts in (result, outcome)):
        return None
    if kind == "write":
        outcome_status = str(outcome.get("status") or result.get("status") or "").strip().casefold()
        if outcome_status not in {"done", "ok"}:
            return None
    elif kind in {"read", "skill"}:
        outcome_status = str(outcome.get("status") or "").strip().casefold()
        if outcome_status == "truncated":
            if not (result := paged_observation_status(arguments, result)):
                return None
        elif outcome_status not in {"", "done", "ok", "partial"}:
            return None
    else:
        return None
    receipt = {"id": receipt_id, "kind": kind, "tool": tool, "arguments": arguments,
               "result": result, "outcome": outcome}
    question = result.get("question")
    if isinstance(question, Mapping) and question.get("kind") == "visual_checkpoint" and question.get("reviewedTodoIds"):
        receipt["reviewedTodoIds"] = question["reviewedTodoIds"]
    return receipt


def _matches_selector(check, receipt):
    if receipt.get("outcome", {}).get("status") == "truncated" and "status" not in check["result"]:
        return False
    return (check["tool"] in receipt.get("completionTools", (receipt["tool"],))
            and _contains(receipt["arguments"], check["arguments"])
            and _contains(receipt["result"], check["result"]))


def selects_receipt(check, receipt):
    if "subtaskId" in check:
        return any(fact.get("receiptId") == receipt["id"] and fact.get("target") == check["target"]
                   and fact.get("capability") == check["capability"] for fact in receipt.get("milestones", ()))
    if receipt["tool"] == DRIVER_SCAN:
        # A continuation cannot satisfy the aggregate result until all pages have been joined.
        return (check["tool"] in receipt.get("completionTools", (DRIVER_SCAN,))
                and _contains(receipt["arguments"], {k: v for k, v in check["arguments"].items() if k != "fxClipOffset"})
                and _contains(receipt["result"], {k: v for k, v in check["result"].items()
                                                  if k in ("avatarPath", "scenePath", "observationMode", "clipPaths", "blendshapeNames")}))
    return _matches_selector(check, receipt)


def matched_checks(checks: list[dict[str, Any]], evidence: dict[str, str],
                   receipts: list[dict[str, Any]], *, page_coverage: dict | None = None,
                   rechecked_questions: tuple[dict[str, str], ...] = ()) -> dict[str, str]:
    if page_coverage is None:
        page_coverage = {}
    matched = dict(evidence)
    for index, check in enumerate(checks):
        key = str(index)
        if key in matched or "subtaskId" in check:
            continue
        for receipt in receipts:
            if (receipt.get("visualAcceptance") and not (receipt.get("reviewedTodoIds") or rechecked_questions)
                    and not {"questionId", "question", "visualEvidenceTarget", "reviewedCaptureIds", "reviewedActionIds"} &
                    (check["arguments"].keys() | check["result"].keys())):
                # An unlinked card cannot satisfy an unrelated TODO's bare pass selector.
                continue
            if receipt["tool"] == DRIVER_SCAN:
                if (check["tool"] in receipt.get("completionTools", (DRIVER_SCAN,))
                        and record_driver_page(receipt, check, page_coverage, key, _contains)):
                    matched[key] = receipt["id"]
                    break
                continue
            if _matches_selector(check, receipt):
                matched[key] = receipt["id"]
                break
            if (receipt.get("visualAcceptance") and rechecked_questions
                    and {"question", "questionId"} & (check["arguments"].keys() | check["result"].keys())
                    and any(_matches_rechecked_question(original, check, receipt) for original in rechecked_questions)):
                matched[key] = receipt["id"]
                break
    return matched


def _matches_rechecked_question(original, check, receipt) -> bool:
    # Only the question identity comes from the linked card. Other selectors,
    # including the verdict, are evaluated on the actual human answer.
    identity = {"question": original["question"], "questionId": original["questionId"]}
    return (original["tool"] == check["tool"]
            and _contains({**receipt["arguments"], **identity}, check["arguments"])
            and _contains({**receipt["result"], **identity}, check["result"]))


def goal_acceptance_checks(value: Any) -> list[dict[str, Any]]:
    """Validate the structured criteria the goal owner registered before execution."""
    checks = completion_checks(value)
    for source, check in zip(value, checks, strict=True):
        kind = source.get("kind")
        tool = check["tool"]
        if kind == "gesture_manager":
            valid = (tool == "vrcforge_gesture_manager_status" and bool(check["arguments"].get("avatarPath"))
                     and bool(check["result"].get("managers")))
        elif kind == "visual_audit":
            avatar = source.get("avatarPath")
            valid = (tool == "vrcforge_vision_audit_multi" and isinstance(avatar, str) and bool(avatar.strip())
                     and bool(check["result"].get("angles")))
        elif kind == "subjective":
            valid = tool in {"vrcforge_ask_user", "vrcforge_call_user"} and bool(check["result"].get("question"))
        elif kind == "readback":
            valid = (bool(check["arguments"]) and bool(check["result"])
                     and tool not in {"vrcforge_vision_audit_multi", "vrcforge_gesture_manager_status",
                                      "vrcforge_ask_user", "vrcforge_call_user"})
        else:
            valid = False
        if not valid:
            raise ValueError("Each Goal acceptance criterion needs an exact supported tool and target selectors.")
        check["kind"] = kind
    return checks


def goal_acceptance_receipt(check: Mapping[str, Any], receipt: Mapping[str, Any], *, page_coverage: dict | None = None) -> bool:
    if not matched_checks([dict(check)], {}, [dict(receipt)], page_coverage=page_coverage):
        return False
    outcome = receipt.get("outcome", {})
    result = receipt["result"]
    tool = receipt["tool"]
    kind = check.get("kind")
    if kind == "gesture_manager":
        return result.get("isPlayMode") is True and any(
            manager.get("moduleConnected") is True and manager.get("avatarPath") == check["arguments"]["avatarPath"]
            for manager in result.get("managers", []) if isinstance(manager, Mapping)
        )
    if kind == "visual_audit":
        return (outcome.get("verification", {}).get("state") == "passed"
                and all(result.get(key) is True for key in ("visualVerified", "coverageComplete", "captureEvidenceVerified"))
                and isinstance(result.get("captureEvidenceId"), str) and bool(result["captureEvidenceId"]))
    if kind == "subjective":
        return receipt.get("source") == "authenticated_question_answer" and result.get("resolution") == "pass"
    if kind == "readback":
        if tool == DRIVER_SCAN:
            return True
        if receipt.get("kind") == "write":
            return outcome.get("status") == "done" or result.get("status") == "done"
        return (tool.startswith(("vrcforge_get_", "vrcforge_read_"))
                and not tool.startswith(("vrcforge_get_goal", "vrcforge_read_conversation", "vrcforge_read_tool_result")))
    return False
