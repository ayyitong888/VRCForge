"""Goal and TODO acceptance checks over complete, same-scope tool receipts."""
from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import hashlib
from typing import Any

from backend.tasks.driver_scan_evidence import DRIVER_SCAN, record_driver_page, validate_driver_selector
from backend.tasks.evidence_matching import contains, explicit_counterevidence
from backend.unity.capture_angles import normalize_capture_angles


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
        validate_driver_selector(tool, **selectors)
        checks.append({"tool": tool, **selectors})
    return checks


def _matches_selector(check, receipt):
    if receipt.get("kind") == "preview" and not (
            receipt.get("dedicatedPreview") and check["tool"] == receipt["tool"]
            or check["arguments"].get("mode") == "preview" or check["arguments"].get("preview") is True
            or check["result"].get("preview") is True):
        return False
    if receipt.get("outcome", {}).get("status") == "truncated" and "status" not in check["result"]:
        return False
    return (check["tool"] in receipt.get("completionTools", (receipt["tool"],))
            and contains(receipt["arguments"], check["arguments"])
            and contains(receipt["result"], check["result"]))


def _unlinked_card(check, receipt):
    return bool(receipt.get("visualAcceptance")) and not receipt.get("reviewedTodoIds") and not (
        {"questionId", "question", "visualEvidenceTarget", "reviewedCaptureIds", "reviewedActionIds"}
        & (check["arguments"].keys() | check["result"].keys()))


def selects_receipt(check, receipt):
    if "subtaskId" in check:
        return any(fact.get("receiptId") == receipt["id"] and fact.get("target") == check["target"]
                   and fact.get("capability") == check["capability"] for fact in receipt.get("milestones", ()))
    if receipt["tool"] == DRIVER_SCAN:
        return (check["tool"] in receipt.get("completionTools", (DRIVER_SCAN,))
                and contains(receipt["arguments"], {k: v for k, v in check["arguments"].items() if k != "fxClipOffset"})
                and contains(receipt["result"], {k: v for k, v in check["result"].items()
                                                  if k in ("avatarPath", "scenePath", "observationMode", "clipPaths", "blendshapeNames")}))
    return not _unlinked_card(check, receipt) and _matches_selector(check, receipt)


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
            if not rechecked_questions and _unlinked_card(check, receipt):
                continue
            if receipt["tool"] == DRIVER_SCAN:
                if (check["tool"] in receipt.get("completionTools", (DRIVER_SCAN,))
                        and record_driver_page(receipt, check, page_coverage, key, contains)):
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
    identity = {"question": original["question"], "questionId": original["questionId"]}
    return (original["tool"] == check["tool"]
            and contains({**receipt["arguments"], **identity}, check["arguments"])
            and contains({**receipt["result"], **identity}, check["result"]))


def _complete_read(receipt):
    outcome = receipt.get("outcome", {})
    result = receipt.get("result", {})
    return (receipt.get("kind") in {"read", "skill"} and outcome.get("status") in {None, "", "ok", "done"}
            and result.get("ok") is not False
            and not any(part.get(flag) is True for part in (result, outcome) for flag in ("hasMore", "truncated")))


def invalidates_acceptance(check, receipt, action_target):
    # A completed write or an authenticated answer documents an event. A read measures current state.
    if (check.get("toolEffect") != "read" or not _complete_read(receipt)
            or check["tool"] not in receipt.get("completionTools", (receipt.get("tool"),))):
        return False
    result = receipt.get("result", {})
    if (check.get("tool") == DRIVER_SCAN and receipt.get("tool") == DRIVER_SCAN
            and (result.get("driverScanComplete") is not True or result.get("fxClipDriversTruncated") is not False)):
        return False
    if check.get("kind") == "visual_audit":
        identity = {field: check.get("result", {}).get(field)
                    for field in ("avatarDigest", "angles") if field in check.get("result", {})}
        if (not isinstance(check.get("avatarPath"), str) or not check["avatarPath"].strip()
                or not identity or not contains(result, identity)):
            return False
    return (contains(receipt.get("arguments", {}), check.get("arguments", {}))
            and explicit_counterevidence(result, check.get("result", {}), action_target=action_target))


def goal_acceptance_checks(value: Any, *, tool_effect=None) -> list[dict[str, Any]]:
    """Validate registered criteria against the owning tool registry."""
    checks = completion_checks(deepcopy(value))
    for source, check in zip(value, checks, strict=True):
        kind = source.get("kind")
        tool = check["tool"]
        effect = tool_effect(tool) if callable(tool_effect) else None
        if kind == "gesture_manager":
            valid = (effect == "read" and tool == "vrcforge_gesture_manager_status"
                     and bool(check["arguments"].get("avatarPath")) and bool(check["result"].get("managers")))
            if valid:
                avatar = check["arguments"]["avatarPath"]
                managers = [manager for manager in check["result"]["managers"]
                            if isinstance(manager, dict) and manager.get("avatarPath") == avatar]
                valid = bool(managers)
                if valid:
                    check["result"]["isPlayMode"] = True
                    managers[0]["moduleConnected"] = True
        elif kind == "visual_audit":
            avatar = source.get("avatarPath")
            valid = (effect == "read" and tool == "vrcforge_vision_audit_multi"
                     and isinstance(avatar, str) and bool(avatar.strip()))
            if valid:
                try:
                    normalize_capture_angles(check["result"].get("angles"))
                except RuntimeError as exc:
                    raise ValueError(str(exc)) from exc
                avatar = avatar.strip()
                check["avatarPath"] = avatar
                check["result"]["avatarDigest"] = hashlib.sha256(
                    avatar.encode("utf-8", errors="surrogatepass")
                ).hexdigest()
                check["result"].update(
                    visualVerified=True, coverageComplete=True, captureEvidenceVerified=True,
                )
        elif kind == "subjective":
            valid = (effect == "session" and tool in {"vrcforge_ask_user", "vrcforge_call_user"}
                     and bool(check["result"].get("question")))
            if valid:
                check["result"]["resolution"] = "pass"
        elif kind == "readback":
            valid = bool(check["arguments"]) and bool(check["result"]) and effect in {"read", "write"}
        else:
            valid = False
        if not valid:
            raise ValueError("Each Goal acceptance criterion needs an exact supported tool and target selectors.")
        check["kind"] = kind
        check["toolEffect"] = effect
    return checks


def goal_acceptance_receipt(check: Mapping[str, Any], receipt: Mapping[str, Any], *, page_coverage: dict | None = None) -> bool:
    if check.get("toolEffect") == "read" and not _complete_read(receipt):
        return False
    if not matched_checks([dict(check)], {}, [dict(receipt)], page_coverage=page_coverage):
        return False
    outcome = receipt.get("outcome", {})
    result = receipt["result"]
    kind = check.get("kind")
    if kind == "gesture_manager":
        return result.get("isPlayMode") is True and any(
            manager.get("moduleConnected") is True and manager.get("avatarPath") == check["arguments"]["avatarPath"]
            for manager in result.get("managers", []) if isinstance(manager, Mapping)
        )
    if kind == "visual_audit":
        return (outcome.get("verification", {}).get("state") == "passed"
                and all(result.get(key) is True for key in ("visualVerified", "coverageComplete", "captureEvidenceVerified"))
                and isinstance(result.get("captureEvidenceId"), str) and bool(result["captureEvidenceId"])
                and isinstance(check.get("avatarPath"), str) and bool(check["avatarPath"].strip())
                and bool(check.get("result", {}).get("avatarDigest"))
                and all(part.get("avatarPath", check["avatarPath"]) == check["avatarPath"]
                        for part in (receipt["arguments"], result)))
    if kind == "subjective":
        return receipt.get("source") == "authenticated_question_answer" and result.get("resolution") == "pass"
    if kind == "readback":
        effect = check.get("toolEffect")
        if effect == "write" and receipt.get("kind") == "write":
            return outcome.get("status") == "done" or result.get("status") == "done"
        return effect == "read"
    return False


def record_goal_acceptance(checks, current_receipts, current_steps, current_pages, receipt_id, receipt, action_target):
    receipts = dict(current_receipts)
    steps = dict(current_steps)
    pages = dict(current_pages)
    selector = {field: receipt[field] for field in ("stepId", "stepIds") if receipt.get(field)}
    for index, check in enumerate(checks):
        key = str(index)
        if key in receipts:
            if (receipt_id != receipts[key] or selector != steps.get(key, {})) and invalidates_acceptance(check, receipt, action_target):
                receipts.pop(key)
                steps.pop(key, None)
                pages.pop(key, None)
            continue
        coverage = {"0": pages[key]} if key in pages else {}
        if goal_acceptance_receipt(check, receipt, page_coverage=coverage):
            receipts[key] = receipt_id
            if selector:
                steps[key] = selector
        if coverage:
            pages[key] = coverage["0"]
    return receipts, steps, pages
