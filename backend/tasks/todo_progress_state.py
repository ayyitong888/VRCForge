"""Binding and validating TODO requirements and completion state."""

from __future__ import annotations

import json
import re
from collections import Counter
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
        unchanged = checks == prior
        old_evidence = previous.get("completionEvidence") or {}
        evidence = dict(old_evidence) if unchanged else {}
        if not unchanged and any("subtaskId" in check for check in checks):
            for index, check in enumerate(checks):
                if "tool" in check and check in prior and (ref := old_evidence.get(str(prior.index(check)))):
                    evidence[str(index)] = ref
        if receipts and "completionChecks" in values and entry["status"] not in {"cancelled", "deleted"}:
            scoped = scoped_completion_receipts(receipts, entry["progressId"])
            eligible = todo_gates.eligible_completion_receipts(
                scoped, set(ensure_list(previous.get("rejectedVisualActionIds"))), pending_reviews,
            )
            evidence = matched_checks(checks, evidence, eligible)
        todo_milestones.settle_checks(checks, evidence, entry.get("milestones"))
        entry.update(completionChecks=checks, completionEvidence=evidence)
        if previous.get("completionPages"):
            entry["completionPages"] = previous["completionPages"] if unchanged else {}
        if (previous.get("status") == "blocked" and entry["status"] in (*todo_gates.ACTIVE_STATUSES, "completed")
                and set(evidence.values()) - set(old_evidence.values())
                and (remaining := todo_milestones.open_subtasks(checks, evidence))):
            entry["status"] = "blocked"
            return {"progressId": entry["progressId"],
                    "reason": "Unresolved subtasks: " + ", ".join(check["subtaskId"] for check in remaining)}
        if (not pending_reviews and entry["status"] != "deleted"
                and not todo_gates.has_open_checks(entry)
                and all(evidence.get(str(index)) for index in range(len(checks)))):
            entry["status"] = "completed"
            return None
    if pending_reviews and entry["status"] == "completed":
        entry["status"] = "in_progress"
        return {"progressId": entry["progressId"], "questionId": pending_reviews[-1],
                "reason": "The user's visual feedback is still open. Obtain a fresh, linked visual acceptance."}
    return None


def removed_completion_checks(previous_items, current_items):
    """Compare scoped journal snapshots before applying receipt redaction."""
    current = {(item["progressId"], item.get("instanceId")): item for item in current_items
               if item.get("status") != "deleted"}
    removed = []
    for old in previous_items:
        if old.get("status") == "deleted" or not old.get("completionChecks"):
            continue
        remaining = current.get((old["progressId"], old.get("instanceId")), {}).get("completionChecks") or ()
        counts = Counter(json.dumps(check, sort_keys=True) for check in remaining)
        evidence = old.get("completionEvidence") or {}
        for index, check in enumerate(old["completionChecks"]):
            key = json.dumps(check, sort_keys=True)
            if counts[key]:
                counts[key] -= 1
            else:
                removed.append({"progressId": old["progressId"], "instanceId": old.get("instanceId"),
                                "title": old["title"], "checkIndex": index, "check": check,
                                "evidenceRef": evidence.get(str(index))})
    return {"removedCompletionChecks": redact_sensitive(removed)} if removed else {}
