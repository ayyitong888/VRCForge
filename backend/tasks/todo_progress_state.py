"""Binding and validating TODO requirements and completion state."""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from typing import Any

from agent_progress_evidence import completion_checks, investigation_refs, matched_checks, selects_receipt
from backend.common.redaction import redact_sensitive
from backend.common.values import ensure_list
from backend.tasks import todo_gates, todo_milestones
from backend.tasks.todo_progress_schema import TODO_LINKS
from backend.tools.contracts import AgentGatewayError
from credential_redaction import redact_credential_text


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


def _quote_source(quote, inputs):
    if isinstance(quote, str) and quote.strip() and len(quote) <= 600:
        for input_id, text in inputs:
            if input_id and quote in text:
                return {"inputId": input_id, "quote": redact_credential_text(quote)}
    raise AgentGatewayError("Cite up to 600 verbatim characters from the user's instruction.", status_code=400)


def _requirement_sources(turn, values, graph):
    if turn:
        yield from reversed(turn.user_inputs)
    # Compaction has already checked these exact excerpts against their user messages.
    nodes = (graph or {}).get("nodes", {})
    for node_id in ensure_list(values.get("requirementIds")):
        node = nodes.get(node_id, {}) if isinstance(node_id, str) else {}
        if node.get("userRequirement") is True and node.get("kind") in {"goal", "decision"}:
            for ref in node.get("evidence", ()):
                if ref.get("type") == "message":
                    yield ref["id"], node["text"]


def _bind_sources(entry, previous, slots, values, turn, graph):
    prior = previous.get("completionCheckSources", {})
    sources = {str(new): prior[str(old)] for new, old in slots.items() if str(old) in prior}
    for index, check in enumerate(values.get("completionChecks", ())):
        if "userQuote" in check:
            quote = check["userQuote"]
            if str(index) in sources:
                if sources[str(index)]["quote"] != quote:
                    raise AgentGatewayError("Keep the original source of a retained user check.", status_code=400)
            else:
                sources[str(index)] = _quote_source(quote, _requirement_sources(turn, values, graph))
    if sources or prior:
        entry["completionCheckSources"] = sources


def scoped_completion_receipts(receipts, items):
    """Route to named owners or an unambiguous registered check, independent of card order."""
    routed = {item["progressId"]: [] for item in items}
    if not receipts:
        return routed
    owners = {}
    for item in items:
        refs = investigation_refs(item.get("investigation") or {})
        refs.update((item.get("completionEvidence") or {}).values())
        for ref in refs:
            owners.setdefault(ref, set()).add(item["progressId"])
    for receipt in receipts:
        targets = receipt.get("reviewedTodoIds") or owners.get(receipt["id"])
        if receipt.get("visualAcceptance") and not targets:
            continue
        if not targets:
            matches, registered = set(), set()
            for item in items:
                if item.get("status") in {"completed", "deleted", "cancelled"}:
                    continue
                for index, check in enumerate(item.get("completionChecks", ())):
                    if selects_receipt(check, receipt):
                        matches.add(item["progressId"])
                        if str(index) in item.get("completionCheckSources", {}):
                            registered.add(item["progressId"])
            # Each user-sourced check is independently binding. Do not guess among
            # otherwise indistinguishable cards from the order of the list.
            targets = registered or (matches if len(matches) == 1 else ())
        for target in targets:
            if target in routed:
                routed[target].append(receipt)
    return routed


def bind_reopened_owner(entry, previous, turn):
    """An explicit repair belongs to the new assignment, not to an unrelated progress inquiry."""
    if (turn and turn.task_id and previous.get("status") in {"completed", "cancelled"}
            and entry["status"] in todo_gates.UNCHECKED_TODO_STATUSES):
        entry["ownerTaskId"] = turn.task_id


def bind_links(entry, values, targets):
    """Resolve names once. A replacement with the same display ID is not the same work."""
    if "todoLinks" not in values:
        return
    links = values["todoLinks"]
    allowed = TODO_LINKS["items"]["properties"]["relation"]["enum"]
    if not isinstance(links, list):
        raise AgentGatewayError("todoLinks must be an array.", status_code=400)
    entry["todoLinks"] = []
    for link in links:
        target = link.get("progressId") if isinstance(link, dict) else None
        row = targets.get(target) if isinstance(target, str) else None
        if (not row or row.get("status") == "deleted" or target == entry["progressId"]
                or link.get("relation") not in allowed):
            raise AgentGatewayError("Link to a different TODO in this scope using a valid relation.", status_code=400)
        entry["todoLinks"].append({"relation": link["relation"], "progressId": target, "instanceId": row.get("instanceId")})


def bind_acceptance(entry, values, turn, questions):
    """Keep the human source separate from the model's interpretation and from receipt evidence."""
    if "acceptanceQuote" not in values:
        if "acceptanceScope" in values or "acceptanceInputId" in values:
            raise AgentGatewayError("Include the original acceptanceQuote with its attribution.", status_code=400)
        return
    quote = values["acceptanceQuote"]
    if quote is None:
        entry["userAcceptance"] = None
        return
    if "completionChecks" in values or values.get("scopeChanges"):
        raise AgentGatewayError("Record acceptance separately from changes to the checks.", status_code=400)
    inputs = turn.user_inputs if turn else ()
    source_id = values.get("acceptanceInputId") or (inputs[-1][0] if inputs else "")
    if not isinstance(source_id, str) or not turn:
        raise AgentGatewayError("Quote an authenticated user input verbatim.", status_code=400)
    question = questions.get(source_id) or {}
    text = next((value for key, value in reversed(inputs) if key == source_id), None)
    answered = question.get("status") == "answered" and question.get("questionId") == source_id
    if answered:
        text = question.get("answer")
    if not isinstance(text, str) or quote not in (text, "user: " + text):
        raise AgentGatewayError("Quote the full acceptance message verbatim, including its target and qualifications.", status_code=400)
    source = _quote_source(text, [(source_id, text)])
    if answered:
        source.update(questionId=source_id, question=redact_credential_text(str(question.get("question") or "")))
    if scope := values.get("acceptanceScope"):
        if not isinstance(scope, str) or len(scope) > 300:
            raise AgentGatewayError("Describe the scope of the choice in at most 300 characters.", status_code=400)
        source["scope"] = redact_credential_text(scope)
    entry["userAcceptance"] = source
    if entry["status"] == "completed" and todo_gates.open_completion_checks(
            entry.get("completionChecks", ()), entry.get("completionEvidence", {})):
        entry["status"] = "in_progress"


def bind_checks(entry, values, previous, turn, graph):
    checks = previous.get("completionChecks")
    if "completionChecks" in values:
        try:
            raw = values["completionChecks"]
            if isinstance(raw, list):
                raw = [{k: v for k, v in item.items() if k != "userQuote"} if isinstance(item, dict) else item
                       for item in raw]
            checks = [] if raw == [] else completion_checks(raw, allow_milestones=True)
        except ValueError as exc:
            raise AgentGatewayError(str(exc), status_code=400) from exc
    if checks is not None:
        prior = previous.get("completionChecks") or []
        slots = _retained_check_slots(prior, checks)
        _bind_sources(entry, previous, slots, values, turn, graph)
        old_evidence = previous.get("completionEvidence") or {}
        evidence = {str(new): old_evidence[str(old)] for new, old in slots.items() if str(old) in old_evidence}
        old_pages = previous.get("completionPages") or {}
        pages = {str(new): old_pages[str(old)] for new, old in slots.items() if str(old) in old_pages}
        entry.update(completionChecks=checks, completionEvidence=evidence)
        if ("status" not in values and previous.get("status") == "completed"
                and len(slots) < len(checks)):
            entry["status"] = "in_progress"
        if old_pages or pages:
            entry["completionPages"] = pages


def bind_completion(entry: dict[str, Any], values: dict[str, Any], previous: dict[str, Any],
                    facts, receipts) -> dict[str, str] | None:
    defer_save = values.get("deferSceneSave")
    if defer_save is not None and not isinstance(defer_save, bool):
        raise AgentGatewayError("deferSceneSave must be a boolean.", status_code=400)
    if defer_save is None:
        defer_save = (previous.get("deferSceneSave") is True
                      and previous.get("status") not in {"completed", "cancelled", "deleted"})
    if "deferSceneSave" in values or previous.get("deferSceneSave"):
        entry["deferSceneSave"] = defer_save
    pending_reviews = ensure_list(previous.get("pendingVisualReviewIds"))
    if pending_reviews and entry["status"] == "completed":
        # The question journal still owns these issues. A TODO decision does not resolve a review.
        entry["pendingVisualReviewIds"] = []
    checks = entry.get("completionChecks")
    entry["milestones"] = todo_milestones.merge(
        previous.get("milestones"), facts.receipt_facts,
        todo_milestones.cited_refs({"investigation": entry.get("investigation") or previous.get("investigation") or {}}),
        entry.get("harnessChecks"), checks or (),
    )
    if checks is not None:
        old_evidence = previous.get("completionEvidence") or {}
        evidence = entry["completionEvidence"]
        pages = entry.get("completionPages", {})
        if receipts and "completionChecks" in values and entry["status"] not in {"cancelled", "deleted"}:
            eligible = todo_gates.eligible_completion_receipts(
                receipts, set(ensure_list(previous.get("rejectedVisualActionIds"))), pending_reviews,
            )
            evidence = matched_checks(checks, evidence, eligible, page_coverage=pages)
        todo_milestones.settle_checks(checks, evidence, entry.get("milestones"))
        entry["completionEvidence"] = evidence
        if pages:
            entry["completionPages"] = pages
        # A previously closed slot can lose its only proof on re-evaluation.
        # Do not carry the old completed state into the new TODO projection.
        if (previous.get("status") == entry["status"] == "completed"
                and todo_milestones.open_subtasks(checks, evidence)):
            entry["status"] = "in_progress"
        if (previous.get("status") == "blocked" and entry["status"] in (*todo_gates.ACTIVE_STATUSES, "completed")
                and set(evidence.values()) - set(old_evidence.values())
                and (remaining := todo_milestones.open_subtasks(checks, evidence))):
            entry["status"] = "blocked"
            return {"progressId": entry["progressId"],
                    "reason": "Unresolved subtasks: " + ", ".join(check["subtaskId"] for check in remaining)}
        if (checks and not pending_reviews and entry["status"] not in {"cancelled", "deleted"}
                and set(evidence.values()) - set(old_evidence.values())
                and not any(receipt.get("visualAcceptance") for receipt in receipts)
                and all(evidence.get(str(index)) for index in range(len(checks)))):
            entry["status"] = "completed"
            return None
    return None


def _check_changes(previous_items, current_items):
    previous = {(row["progressId"], row.get("instanceId")): row for row in previous_items}
    current = {(row["progressId"], row.get("instanceId")): row for row in current_items}
    removed = []
    destinations = defaultdict(deque)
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
            for index, check in enumerate(checks):
                if index not in slots and not (new.get("completionEvidence") or {}).get(str(index)):
                    destinations[_completion_check_key(check)].append((new, str(index)))
    return removed, destinations


def _scope_changes(params, progress_id, turn, removed, previous, proposed):
    changes = params.get("scopeChanges", [])
    if not isinstance(changes, list):
        raise AgentGatewayError("scopeChanges must be an array.", status_code=400)
    if turn and turn.decision_work and not changes:
        # The cancelled entry cites the chosen option verbatim. Only the open
        # review on that same TODO instance is withdrawn, never a technical receipt.
        for pid, instance in turn.decision_work:
            old, target = previous.get(pid, {}), proposed.get(pid, {})
            pending = old.get("pendingVisualReviewIds") or ()
            if (len(pending) == 1 and old.get("instanceId") == instance == target.get("instanceId")
                    and old.get("status") in todo_gates.UNCHECKED_TODO_STATUSES and target.get("status") == "cancelled"
                    and target.get("title") == turn.user_inputs[-1][1]):
                changes = [*changes, {"progressId": pid, "questionId": pending[0], "quote": target["title"]}]
    if not changes:
        return {}
    available = {(row["progressId"], row["checkIndex"]) for row in removed}
    citations = {}
    for change in changes:
        if not isinstance(change, dict):
            raise AgentGatewayError("Each scope change must name a removed check and quote the user.", status_code=400)
        pid, index = change.get("progressId", progress_id), change.get("checkIndex")
        if "questionId" in change:
            question_id = change["questionId"]
            target = proposed.get(pid) if isinstance(pid, str) else None
            if not target or target["status"] != "cancelled" or "checkIndex" in change or "replacementIndex" in change:
                raise AgentGatewayError("Identify one open review on its original TODO.", status_code=400)
            pending = target.setdefault("pendingVisualReviewIds", list(previous.get(pid, {}).get("pendingVisualReviewIds", ())))
            source = _quote_source(change.get("quote"), turn.user_inputs[-1:] if turn else ())
            if question_id not in pending or source["inputId"] == question_id:
                raise AgentGatewayError("Quote a new user instruction withdrawing that open review.", status_code=409)
            pending.remove(question_id)
            target.setdefault("withdrawnVisualReviews", []).append({"questionId": question_id, **source})
            continue
        if not isinstance(pid, str) or type(index) is not int or (pid, index) not in available:
            raise AgentGatewayError("Identify each removed check once by its original progressId and checkIndex.", status_code=400)
        available.remove((pid, index))
        source = _quote_source(change.get("quote"), turn.user_inputs[-1:] if turn else ())
        if "replacementIndex" in change:
            target, slot = proposed.get(pid, {}), change["replacementIndex"]
            if (type(slot) is not int or not 0 <= slot < len(target.get("completionChecks", ()))
                    or target["status"] in {"cancelled", "deleted"}):
                raise AgentGatewayError("replacementIndex must identify the revised check on the same TODO.", status_code=400)
            sources = target.setdefault("completionCheckSources", {})
            if str(slot) in sources and sources[str(slot)] != source:
                raise AgentGatewayError("The replacement already has a different user requirement.", status_code=400)
            sources[str(slot)] = source
            source = {**source, "replacementIndex": slot}
        citations[pid, index] = source
    return citations


def require_retained_completion_checks(previous_items, proposed_items, params, turn, progress_id=None):
    removed, destinations = _check_changes(previous_items, proposed_items)
    previous = {row["progressId"]: row for row in previous_items}
    proposed = {row["progressId"]: row for row in proposed_items}
    changes = _scope_changes(params, progress_id, turn, removed, previous, proposed)
    for row in removed:
        pid, index = row["progressId"], row["checkIndex"]
        source = previous[pid].get("completionCheckSources", {}).get(str(index))
        if not source or row["evidenceRef"]:
            continue
        if change := changes.get((pid, index)):
            if change["inputId"] == source["inputId"]:
                raise AgentGatewayError("Quote a new user instruction changing this requirement.", status_code=409)
            continue
        targets = destinations[_completion_check_key(row["check"])]
        while targets:
            target, slot = targets.popleft()
            sources = target.setdefault("completionCheckSources", {})
            if slot not in sources or sources[slot] == source:
                sources[slot] = source
                break
        else:
            raise AgentGatewayError(
                f"TODO {pid} has an unverified completionChecks[{index}]. Keep it, move it to an open TODO "
                "or quote the user's change in scopeChanges.", status_code=409)
    return changes


def removed_completion_checks(previous_items, current_items, changes):
    removed, _ = _check_changes(previous_items, current_items)
    for row in removed:
        if change := changes.get((row["progressId"], row["checkIndex"])):
            row["scopeChange"] = change
    return {"removedCompletionChecks": redact_sensitive(removed)} if removed else {}
