"""Receipt-backed TODO milestones."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime
from typing import Any

from agent_progress_evidence import investigation_refs
from backend.compaction.completion_facts import tracking_stage_supported
from backend.tasks import todo_pointer


def cited_refs(values: Mapping[str, Any]) -> set[str]:
    rows = values.get("items") or values.get("plan") or [values]
    if not isinstance(rows, list):
        return set()
    return {ref for row in rows if isinstance(row, Mapping)
            for ref in investigation_refs(row.get("investigation") or {})}


def _fact(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping) or value.get("kind") != "completion" or not tracking_stage_supported(value):
        return None
    capability, status = value.get("capability"), value.get("status")
    receipt_id, source, observed_at = value.get("receiptId"), value.get("source"), value.get("observedAt")
    if (not isinstance(capability, str) or not capability.strip()
            or status not in {"completed", "invalidated"}
            or not isinstance(receipt_id, str) or not receipt_id.strip()
            or not isinstance(source, str) or not source.strip()
            or not isinstance(observed_at, str) or not observed_at.strip()):
        return None
    target = value.get("target")
    if target is not None and (not isinstance(target, str) or not target.strip()):
        return None
    return deepcopy(dict(value))


def append_receipt_facts(previous: Any, candidates: Sequence[Any], refs: set[str]) -> list[dict[str, Any]]:
    rows = [fact for row in previous if (fact := _fact(row))] if isinstance(previous, list) else []
    known = {(row.get("receiptId"), row.get("target"), row.get("property"), row["capability"], row["status"])
             for row in rows}
    for candidate in candidates:
        fact = _fact(candidate)
        if not fact or fact["receiptId"] not in refs:
            continue
        key = (fact["receiptId"], fact.get("target"), fact.get("property"), fact["capability"], fact["status"])
        if key not in known:
            rows.append(fact)
            known.add(key)
    return rows


def _slots(checks):
    return {(check["target"], check["capability"]): str(index)
            for index, check in enumerate(checks) if "subtaskId" in check}


def open_subtasks(checks, evidence):
    return [check for index, check in enumerate(checks)
            if "subtaskId" in check and not evidence.get(str(index))]


def merge(previous, candidates, refs, checks, completion_checks) -> list[dict[str, Any]]:
    rows = append_receipt_facts(previous, candidates, refs)
    bindings = _slots(completion_checks)
    known = {(row.get("receiptId"), row.get("target"), row["capability"], row["status"]) for row in rows}
    for check in checks if isinstance(checks, list) else ():
        if not isinstance(check, Mapping) or check.get("origin") != "harness" or check.get("status") != "verified":
            continue
        receipt_id, observed_at = check.get("evidenceRef"), check.get("verifiedAt") or check.get("observedAfter")
        kind = check.get("requiredEvidenceKind")
        if not all(isinstance(value, str) and value.strip() for value in (receipt_id, observed_at, kind)):
            continue
        capability = f"harness:{check.get('region') or check.get('category')}:{kind}"
        if not check.get("observedAfter") and (check.get("avatarPath"), capability) not in bindings:
            continue
        row = {"kind": "completion", "capability": capability, "status": "completed",
               "observedAt": observed_at, "receiptId": receipt_id, "source": "verified_harness_check"}
        if isinstance(check.get("avatarPath"), str) and check["avatarPath"].strip():
            row["target"] = check["avatarPath"]
        key = (receipt_id, row.get("target"), capability, "completed")
        if key not in known:
            rows.append(row)
            known.add(key)
    return rows


def latest_facts(facts: Any) -> list[dict[str, Any]]:
    rows = [fact for row in facts if (fact := _fact(row))] if isinstance(facts, list) else []
    latest = {}
    for row in rows:
        key = row.get("target"), row["capability"]
        if prior := latest.get(key):
            try:
                if datetime.fromisoformat(row["observedAt"]) < datetime.fromisoformat(prior["observedAt"]):
                    continue
            except (TypeError, ValueError):
                pass  # Older journal entries can lack a comparable timestamp. Retain journal order.
        latest[key] = row
    return list(latest.values())


def settle_checks(checks, evidence, milestones, *, received=()) -> None:
    """Rebuild only milestone-backed slots. A newer invalidation reopens its own blocker."""
    bindings = _slots(checks)
    if not bindings:
        return
    prior = {slot: evidence.pop(slot, None) for slot in bindings.values()}
    for fact in latest_facts(milestones):
        slot = bindings.get((fact.get("target"), fact["capability"]))
        if slot is not None and fact["status"] == "completed":
            if (fact.get("source") == "authenticated_question_answer"
                    and fact["receiptId"] != prior[slot] and fact["receiptId"] not in received):
                continue
            evidence[slot] = fact["receiptId"]


def matching_receipt_facts(checks, receipts):
    bindings = _slots(checks)
    return [fact for receipt in receipts for fact in receipt.get("milestones", ())
            if fact.get("receiptId") == receipt["id"] and (fact.get("target"), fact.get("capability")) in bindings]


def visual_review_fact(*, todo_id: str, target: str = "", question_id: str, status: str,
                       observed_at: str, source: str = "authenticated_question_answer",
                       rechecks_question_id: str = "") -> dict[str, Any] | None:
    if status not in {"completed", "invalidated"} or not todo_id or not question_id or not observed_at:
        return None
    try:
        datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    row = {"kind": "completion", "capability": f"visual_review:{todo_id}", "status": status,
           "observedAt": observed_at, "receiptId": question_id, "source": source}
    if target.strip():
        row["target"] = target.strip()
    if rechecks_question_id:
        row["rechecksQuestionId"] = rechecks_question_id
    return row


def invalidate_visual_reviews(previous: Any, question_id: str, item: Mapping[str, Any],
                              question: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = [fact for row in previous if (fact := _fact(row))] if isinstance(previous, list) else []
    capability = f"visual_review:{item.get('progressId')}"
    accepted = [row for row in rows if row.get("capability") == capability
                and row.get("source") == "authenticated_question_answer" and row.get("status") == "completed"]
    if not accepted:
        return rows
    prior_id = str(question.get("rechecksQuestionId") or question_id)
    if not any(row.get("receiptId") == prior_id or row.get("rechecksQuestionId") == prior_id for row in accepted):
        return rows
    invalidated = visual_review_fact(todo_id=str(item.get("progressId") or ""),
                                     target=target_for_todo(item), question_id=question_id, status="invalidated",
                                     observed_at=str(question.get("answeredAt") or question.get("observedAt") or ""))
    if invalidated and not any(row == invalidated for row in rows):
        rows.append(invalidated)
    return rows


def target_for_todo(item: Mapping[str, Any]) -> str:
    if item.get("pointerId") == todo_pointer.WARDROBE_POINTER_ID and (target := todo_pointer.todo_avatar_path(item)):
        return target
    investigation = item.get("investigation")
    if isinstance(investigation, Mapping):
        for key in ("avatarPath", "targetAvatar"):
            value = investigation.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    targets = {check.get("avatarPath") for check in item.get("harnessChecks", ())
               if isinstance(check, Mapping) and isinstance(check.get("avatarPath"), str)
               and check["avatarPath"].strip()}
    return next(iter(targets)) if len(targets) == 1 else ""
