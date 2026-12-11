"""Binding and validating TODO requirements and completion state."""

from __future__ import annotations

import re
from typing import Any

from agent_progress_evidence import completion_checks
from backend.common.values import ensure_list
from backend.tasks import todo_gates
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


def bind_completion(entry: dict[str, Any], values: dict[str, Any], previous: dict[str, Any]) -> dict[str, str] | None:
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
            checks = completion_checks(values["completionChecks"])
        except ValueError as exc:
            raise AgentGatewayError(str(exc), status_code=400) from exc
    if checks:
        unchanged = checks == previous.get("completionChecks")
        evidence = dict(previous.get("completionEvidence") or {}) if unchanged else {}
        entry.update(completionChecks=checks, completionEvidence=evidence)
        if previous.get("completionPages"):
            entry["completionPages"] = previous["completionPages"] if unchanged else {}
        if (not pending_reviews and entry["status"] != "deleted" and not todo_gates.has_open_checks(entry)
                and all(evidence.get(str(index)) for index in range(len(checks)))):
            entry["status"] = "completed"
            return None
    if pending_reviews and entry["status"] == "completed":
        entry["status"] = "in_progress"
        return {"progressId": entry["progressId"], "questionId": pending_reviews[-1],
                "reason": "The user's visual feedback is still open. Obtain a fresh, linked visual acceptance."}
    return None
