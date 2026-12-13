"""Binding and validating TODO requirements and completion state."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict, deque
from typing import Any

from agent_progress_evidence import completion_checks, matched_checks, scoped_completion_receipts
from backend.common.redaction import redact_sensitive
from backend.common.values import ensure_list
from backend.tasks import todo_gates, todo_milestones
from backend.tools.contracts import AgentGatewayError


def bind_requirements(entry: dict[str, Any], values: dict[str, Any], previous: dict[str, Any]) -> set[str]:
    if "requirementIds" not in values:
        if (previous and "requirementIds" not in previous and not previous.get("investigation")
                and "investigation" not in values and entry["title"] != previous["title"]):
            entry["requirementIds"] = []
        elif isinstance(previous.get("requirementIds"), list):
            entry["requirementIds"] = list(previous["requirementIds"])
        return set()
    links = values["requirementIds"]
    if (not isinstance(links, list) or any(not isinstance(node_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", node_id) for node_id in links)
            or len(links) != len(set(links))):
        raise AgentGatewayError("requirementIds must be an array of unique handoff graph node IDs.", status_code=400)
    entry["requirementIds"] = list(links)
    return set(links)


def validate_requirements(requested: dict[str, set[str]], session_id: str, graph: dict[str, Any] | None) -> None:
    if not requested:
        return
    if not session_id:
        raise AgentGatewayError("requirementIds requires a conversation sessionId.", status_code=400)
    graph = graph or {}
    nodes = graph.get("nodes", {})
    allowed = {node_id for node_id, node in nodes.items()
               if node.get("userRequirement") is True and node.get("kind") in {"goal", "decision"}}
    if set().union(*requested.values()) - allowed:
        raise AgentGatewayError("requirementIds must name explicit user requirements in this session and project's current handoff graph.",
                                status_code=400)
    parents = {edge[2] for edge in graph.get("edges", ()) if edge[1] == "belongs_to"}
    if any(node.get("todoId") in requested and (node_id in parents or node.get("group"))
           for node_id, node in nodes.items()):
        raise AgentGatewayError("Link requirements to a concrete TODO item, not a group of tasks.", status_code=400)


def _completion_check_key(check):
    return json.dumps(check, sort_keys=True)


def _retained_check_slots(prior, checks):
    """Pair identical occurrences once, preserving the old positional evidence."""
    available = defaultdict(deque)
    for index, check in enumerate(prior):
        available[_completion_check_key(check)].append(index)
    matched = {}
    for index, check in enumerate(checks):
        if candidates := available.get(_completion_check_key(check)):
            matched[index] = candidates.popleft()
    return matched


def project_legacy_visual_feedback(item: dict[str, Any]) -> None:
    """Recover uncontested slots on TODOs reopened by the old all-or-nothing veto."""
    history = item.pop("visualFeedbackHistory", ())
    if not history or not item.get("pendingVisualReviewIds") or "rejectedVisualActionIds" in item:
        return
    checks = item.get("completionChecks", [])
    evidence = dict(item.get("completionEvidence", {}))
    rejected = set()
    for review in history:
        old_checks = review.get("previousCompletionChecks", [])
        reviewed = set(review.get("reviewedActionIds", ()))
        for index, prior in _retained_check_slots(old_checks, checks).items():
            slot = str(index)
            old = old_checks[prior]
            action = review.get("previousCompletionEvidence", {}).get(str(prior))
            if not action or "subtaskId" in old:
                continue
            if action in reviewed or any(
                selector.get("question") == review.get("question") or selector.get("questionId") == review["questionId"]
                for selector in (old["arguments"], old["result"])
            ):
                rejected.add(action)
            else:
                evidence.setdefault(slot, action)
    item["completionEvidence"] = {k: v for k, v in evidence.items() if v not in rejected}
    item["rejectedVisualActionIds"] = sorted(rejected)


def bind_completion(entry: dict[str, Any], values: dict[str, Any], previous: dict[str, Any],
                    receipt_facts: list[dict[str, Any]], receipts=()) -> dict[str, str] | None:
    defer_save = values.get("deferSceneSave")
    if defer_save is not None and not isinstance(defer_save, bool):
        raise AgentGatewayError("deferSceneSave must be a boolean.", status_code=400)
    if defer_save is None:
        defer_save = (previous.get("deferSceneSave") is True
                      and previous.get("status") not in {"completed", "cancelled", "deleted"})
    if "deferSceneSave" in values or previous.get("deferSceneSave"):
        entry["deferSceneSave"] = defer_save
    pending_reviews = ensure_list(previous.get("pendingVisualReviewIds"))
    checks = previous.get("completionChecks")
    if "completionChecks" in values:
        try:
            checks = completion_checks(values["completionChecks"], allow_milestones=True)
        except ValueError as exc:
            raise AgentGatewayError(str(exc), status_code=400) from exc
    entry["milestones"] = todo_milestones.merge(
        previous.get("milestones"), receipt_facts,
        todo_milestones.cited_refs({"investigation": entry.get("investigation") or previous.get("investigation") or {}}),
        entry.get("harnessChecks"), checks or (),
    )
    if checks:
        prior = previous.get("completionChecks") or []
        slots = _retained_check_slots(prior, checks)
        old_evidence = previous.get("completionEvidence") or {}
        evidence = {str(new): old_evidence[str(old)] for new, old in slots.items() if str(old) in old_evidence}
        old_pages = previous.get("completionPages") or {}
        pages = {str(new): old_pages[str(old)] for new, old in slots.items() if str(old) in old_pages}
        if receipts and "completionChecks" in values and entry["status"] not in {"cancelled", "deleted"}:
            scoped = scoped_completion_receipts(receipts, entry["progressId"])
            eligible = todo_gates.eligible_completion_receipts(
                scoped, set(ensure_list(previous.get("rejectedVisualActionIds"))), pending_reviews,
            )
            evidence = matched_checks(checks, evidence, eligible)
        todo_milestones.settle_checks(checks, evidence, entry.get("milestones"))
        entry.update(completionChecks=checks, completionEvidence=evidence)
        if old_pages or pages:
            entry["completionPages"] = pages
        if (previous.get("status") == "blocked" and entry["status"] in (*todo_gates.ACTIVE_STATUSES, "completed")
                and set(evidence.values()) - set(old_evidence.values())
                and (remaining := todo_milestones.open_subtasks(checks, evidence))):
            entry["status"] = "blocked"
            return {"progressId": entry["progressId"],
                    "reason": "Unresolved subtasks: " + ", ".join(check["subtaskId"] for check in remaining)}
        if (not pending_reviews and entry["status"] not in {"cancelled", "deleted"}
                and not todo_gates.has_open_checks(entry)
                and all(evidence.get(str(index)) for index in range(len(checks)))):
            entry["status"] = "completed"
            return None
    if pending_reviews and entry["status"] == "completed":
        entry["status"] = "in_progress"
        return {"progressId": entry["progressId"], "questionId": pending_reviews[-1],
                "reason": "The user's visual feedback is still open. Obtain a fresh, linked visual acceptance."}
    return None


def _check_changes(previous_items, current_items):
    previous = {(row["progressId"], row.get("instanceId")): row for row in previous_items}
    current = {(row["progressId"], row.get("instanceId")): row for row in current_items}
    removed = []
    destinations = Counter()
    for identity in dict.fromkeys((*previous, *current)):
        old, new = previous.get(identity, {}), current.get(identity, {})
        prior = () if old.get("status") in {"deleted", "cancelled"} else old.get("completionChecks") or ()
        checks = () if new.get("status") in {"deleted", "cancelled"} else new.get("completionChecks") or ()
        slots = _retained_check_slots(prior, checks)
        evidence = old.get("completionEvidence") or {}
        for index, check in enumerate(prior):
            if index not in slots.values():
                removed.append({"progressId": old["progressId"], "instanceId": old.get("instanceId"),
                                "title": old["title"], "checkIndex": index, "check": check,
                                "evidenceRef": evidence.get(str(index))})
        if new.get("status") in todo_gates.UNCHECKED_TODO_STATUSES and old.get("status") != "completed":
            destinations.update(_completion_check_key(check) for index, check in enumerate(checks)
                                if index not in slots and not (new.get("completionEvidence") or {}).get(str(index)))
    return removed, destinations


def require_retained_completion_checks(previous_items, proposed_items):
    removed, destinations = _check_changes(previous_items, proposed_items)
    for row in removed:
        if row["evidenceRef"]:
            continue
        key = _completion_check_key(row["check"])
        if not destinations[key]:
            raise AgentGatewayError(
                f"TODO {row['progressId']} has an unverified completionChecks[{row['checkIndex']}]. "
                "Keep this check on the card or move it to an open TODO in the same replacement.", status_code=409)
        destinations[key] -= 1


def removed_completion_checks(previous_items, current_items):
    removed, _ = _check_changes(previous_items, current_items)
    return {"removedCompletionChecks": redact_sensitive(removed)} if removed else {}
