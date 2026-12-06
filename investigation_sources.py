"""Collect current-project investigations from their original work items and immutable receipts."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from urllib.parse import urlsplit

from atomic_file_replace import iter_jsonl_generations
from execution_target import project_root_key
from external_tool_result_contract import INCOMPLETE_OPERATION_STATES, is_mcp_error_status
from memory_consolidation_sources import project_scope_key
from mcp_resource_registry import McpResourceError
from agent_investigation_context import USE_OUTCOME_FIELDS


def _rows(path):
    """Read the retained journal generations, oldest first; a damaged inventory cannot prove deletion."""
    for part in reversed(iter_jsonl_generations(path)):
        if not part.exists():
            continue
        with part.open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    row = json.loads(line)
                    if isinstance(row, dict):
                        yield row


def _same_project(value, project):
    return bool(value) and project_root_key(value) == project_root_key(project)


def _append(items, value):
    if value and value not in items:
        items.append(value)


def _unsuccessful(receipt):
    for data in (receipt, receipt.get("outcome"), receipt.get("result")):
        if isinstance(data, Mapping):
            status = data.get("status")
            if (data.get("ok") is False or data.get("error") or data.get("isError") is True
                    or is_mcp_error_status(status) or status in INCOMPLETE_OPERATION_STATES
                    or status in {"blocked", "awaiting_approval", "pending", "running", "queued"}):
                return True
    return False


def validate_uses(gateway, investigation, project, work_item, actions, observations):
    uses = investigation.get("useOutcomes") or []
    if not uses:
        return
    experiences = {row["memoryId"] for row in gateway.agent_memory_store.list_diagnostic_records(project)}
    for use in uses:
        if not all(isinstance(use.get(key), str) and use[key] for key in USE_OUTCOME_FIELDS):
            raise ValueError("Experience feedback requires its experience, work item, action, outcome and observation.")
        if use["outcome"] not in {"effective", "ineffective", "unconfirmed"}:
            raise ValueError("Unknown experience use outcome.")
        if use["workItemRef"] != work_item or use["experienceId"] not in experiences:
            raise ValueError("Experience feedback must refer to this work item and a clue in its project.")
        if use["actionRef"] not in actions or use["observationRef"] not in observations:
            raise ValueError("Experience feedback must cite an action and observation from this investigation.")
        if _unsuccessful(actions[use["actionRef"]]) or _unsuccessful(observations[use["observationRef"]]):
            use["outcome"] = "unconfirmed"


def validate_todo_uses(gateway, investigation, project, session, item):
    if not investigation.get("useOutcomes"):
        return
    loop = gateway._runtime_skill_scope.get()
    steps = list(loop.historical_steps()) if loop and loop.session_id == session and _same_project(loop.project_root, project) else []
    for row in gateway.runtime_runs.read_events(session_id=session, contains='"steps"', limit=0):
        if _same_project(row.get("projectRoot"), project):
            steps.extend(step for step in row.get("steps", ()) if not step.get("historical"))
    links, feedback = set(), set()
    def link(summary):
        links.update(summary.get("deliveryRefs", ()))
        links.add((summary.get("lastAttempt") or {}).get("actionRef"))
        feedback.update(summary.get("feedbackRefs", ()))
    link(investigation)
    for row in gateway.list_agent_progress(session_id=session, project_root=project, limit=None, exact_scope=True)["items"]:
        if row["progressId"] == item:
            link(row.get("investigation") or {})
            links.update((row.get("completionEvidence") or {}).values())
            feedback.update(row.get("pendingVisualReviewIds") or [])
    actions, observations = {}, {}
    for step in steps:
        action = step.get("actionId")
        refs = {action, step.get("receiptId"), step.get("operationResource")}
        refs.update(reader.get("resultRef") for reader in (step.get("resultRead") or {}, step.get("modelInformationRead") or {}))
        refs.discard(None)
        if action and not refs.isdisjoint(links):
            actions[action] = step
            observations.update(dict.fromkeys(refs, step))
    for use in investigation["useOutcomes"]:
        ref = use.get("observationRef")
        if ref and ref not in observations and ref in feedback:
            question = gateway.questions.get_scoped(ref, session_id=session, project_root=project)
            if question.get("status") == "answered" and (not question.get("reviewedTodoIds") or item in question["reviewedTodoIds"]):
                observations[ref] = question
    validate_uses(gateway, investigation, project, item, actions, observations)


def _observed(value, depth=0, budget=None):
    """Keep a bounded private view of domain fields; the exact receipt stays addressable."""
    if budget is None:
        budget = [80]
    budget[0] -= 1
    if isinstance(value, Mapping):
        if depth >= 4 or budget[0] <= 0:
            return {"truncated": True}
        kept = {}
        for key, item in value.items():
            if key in {"stdout", "stderr", "instructions", "executionTarget", "attachments", "base64", "imageData"}:
                continue
            if len(kept) == 24 or budget[0] <= 0:
                kept["truncated"] = True
                break
            kept[key] = _observed(item, depth + 1, budget)
        return kept
    if isinstance(value, list):
        if depth >= 4 or budget[0] <= 0:
            return {"itemCount": len(value), "truncated": True}
        rows = [_observed(item, depth + 1, budget) for item in value[:6] if budget[0] > 0]
        return rows + ([{"truncated": True}] if len(value) > len(rows) else [])
    if isinstance(value, str) and len(value) > 320:
        return value[:319] + "…"
    return value


def _receipt(gateway, step, action, ref):
    tool = step.get("tool", "")
    registered = gateway._tools.get(tool)
    effect = "write" if tool in gateway._write_handlers else registered.effective_effect.value if registered else "unknown"
    result = step.get("result")
    deliveries = []
    while isinstance(result, dict):
        if isinstance(result.get("deliveryRefs"), list):
            for item in result["deliveryRefs"]:
                if isinstance(item, str):
                    _append(deliveries, item)
        if isinstance(result.get("artifactPath"), str):
            _append(deliveries, result["artifactPath"])
        nested = next((result[key] for key in ("result", "payload", "structuredContent", "data")
                       if isinstance(result.get(key), dict)), None)
        if nested is None:
            break
        result = nested
    observation = _observed(result) if result is not None else {}
    return {"actionId": action, "resultRef": ref, "tool": tool, "effect": effect, "status": step.get("status", ""),
            **({"deliveryRefs": deliveries} if deliveries else {}),
            "observation": observation, **({"error": _observed(step["error"])} if step.get("error") else {})}


def _work(key, group, ref):
    return {"sourceId": key, "originGroup": group, "workItemRef": ref, "investigation": {}, "attempts": [],
            "feedback": [], "receipts": [], "sources": [], "useOutcomes": [], "links": set()}


def _update(work, investigation):
    work["investigation"] = investigation
    if attempt := investigation.get("lastAttempt"):
        _append(work["attempts"], attempt)
        if attempt.get("actionRef"):
            work["links"].add(attempt["actionRef"])
    for field in ("deliveryRefs", "feedbackRefs"):
        for ref in investigation.get(field, ()):
            work["links"].add(ref)
    for use in investigation.get("useOutcomes", ()):
        _append(work["useOutcomes"], use)
        work["links"].update((use["actionRef"], use["observationRef"]))


def _record(work, project, producer):
    scope_key = project_scope_key(project)
    evidence = {key: work[key] for key in ("workItemRef", "feedback", "receipts", "sources", "useOutcomes")}
    owner = ({"sessionId": work["originGroup"], "progressId": work["workItemRef"]} if producer == "internal"
             else {"topicRevisionUri": work["topicRevisionUri"]})
    claims = {row["actionRef"]: row for row in work["attempts"] if row.get("actionRef")}
    attempts = []
    for receipt in work["receipts"]:
        ref = receipt["resultRef"]
        claim = claims.get(ref) or claims.get(receipt["actionId"]) or {}
        observed = {"status": receipt["status"], "observation": receipt["observation"]}
        if receipt.get("error"):
            observed["error"] = receipt["error"]
        deliveries = list(dict.fromkeys([*receipt.get("deliveryRefs", ()), *claim.get("deliveryRefs", ())]))
        attempts.append({"actionRef": receipt["actionId"], "evidenceRef": ref, "observed": observed,
                         **({"deliveryRefs": deliveries} if deliveries else {}),
                         "expected": claim.get("expected", ""), **{k: claim[k] for k in ("change", "disposition") if k in claim}})
    issue = work["investigation"].get("currentQuestion") or ", ".join(dict.fromkeys(
        f'{r["tool"]} ({r["status"]})' for r in work["receipts"]))
    evidence.update(scopeKey=scope_key, ownerRef=owner, issue=issue, attempts=attempts)
    return {"sourceType": "investigation_record", "producer": producer, "originGroup": work["originGroup"],
            "sourceId": work["sourceId"], "sourceRevision": work["revision"], "observedAt": work.get("at", ""),
            "projectRoot": project, "scopeKey": scope_key, "ownerRef": owner, "evidence": evidence}


def _touch(work, row):
    when = str(row.get("updatedAt") or row.get("createdAt") or "")
    if when >= work.get("at", ""):
        work["at"] = when
        work["revision"] = row["id"]


def _internal(gateway, project):
    active = {}
    for event in _rows(gateway.agent_progress_log_path):
        if not _same_project(event.get("projectRoot"), project) or not (session := event.get("sessionId")):
            continue
        group = active.setdefault(session, {})
        items = event.get("items") if event.get("event") == "progress_replaced" else [event]
        if event.get("event") == "progress_replaced":
            present = {row.get("progressId") for row in items}
            for removed in group.keys() - present:
                del group[removed]
        for index, row in enumerate(items):
            if not (ref := row.get("progressId")):
                continue
            if row.get("status") == "deleted":
                group.pop(ref, None)
                continue
            work = group.get(ref)
            if work is None:
                work = group[ref] = _work("todo:" + event["id"] + ":" + str(index), session, ref)
            if "investigation" in row and not row["investigation"]:
                # The TODO survives clearing its investigation, including its source identity.
                group[ref] = _work(work["sourceId"], session, ref)
                continue
            if not work["investigation"] and row.get("investigation"):
                work["createdAt"] = event.get("createdAt") or ""
            if row.get("investigation"):
                _update(work, row["investigation"])
            if not work["investigation"]:
                continue
            work["links"].update((row.get("completionEvidence") or {}).values())
            work["links"].update(row.get("pendingVisualReviewIds") or [])
            _touch(work, event)
    by_session = {session: working for session, group in active.items()
                  if (working := [work for work in group.values() if work["investigation"]])}
    if not by_session:
        return []
    questions = {}
    for row in _rows(gateway.questions._persistence.log_path):
        if not _same_project(row.get("projectRoot"), project) or row.get("sessionId") not in by_session:
            continue
        qid = row.get("questionId")
        if row.get("event") == "question_created":
            questions[qid] = row
        elif row.get("event") == "question_answered" and qid in questions:
            question = questions[qid]
            for work in by_session[row["sessionId"]]:
                reviewed = question.get("reviewedTodoIds") or ()
                if reviewed and work["workItemRef"] not in reviewed:
                    continue
                if (qid not in work["links"] and question.get("rechecksQuestionId") not in work["links"]
                        and (not reviewed or question.get("createdAt", "") < work["createdAt"])):
                    continue
                feedback = {key: row[key] for key in ("questionId", "resolution", "questionFeedbackRevision") if key in row}
                _append(work["feedback"], feedback)
                _append(work["sources"], qid)
                work["links"].update(question.get("reviewedActionIds") or [])
                _touch(work, row)
    for event in _rows(gateway.runtime_runs.log_path):
        if event.get("sessionId") not in by_session or not _same_project(event.get("projectRoot"), project):
            continue
        for step in event.get("steps", ()):
            if step.get("historical") or not (action := step.get("actionId")):
                continue
            reader = step.get("resultRead") or step.get("modelInformationRead") or {}
            result_ref = reader.get("resultRef") or step.get("operationResource") or action
            for work in by_session[event["sessionId"]]:
                if work["links"].isdisjoint((action, result_ref, step.get("receiptId"))):
                    continue
                _append(work["receipts"], _receipt(gateway, step, action, result_ref))
                _append(work["sources"], result_ref)
                _append(work["sources"], step.get("skillActivationReceiptId"))
                _touch(work, event)
    return [_record(work, project, "internal") for group in by_session.values() for work in group
            if work["receipts"] or work["feedback"]]


def _external(gateway, project):
    registry = gateway._mcp_resources
    if registry is None:
        raise McpResourceError("Resource inventory unavailable.")
    records = []
    for revisions in registry.investigation_topic_histories(project):
        work = None
        seen = set()
        for row in revisions:
            state = row["data"]
            if not work:
                topic = urlsplit(row["uri"]).path.rsplit("/", 1)[-1]
                work = _work("topic:" + topic, topic, revisions[0]["uri"])
            changed = False
            for uri in state.get("sourceUris", ()):
                if uri not in work["sources"]:
                    _append(work["sources"], uri)
                    changed = True
            # Older revisions kept domain operations in sourceUris. New revisions distinguish
            # a caller-cited reference from the operation actually performed in this topic.
            operations = ([state["lastOperationResource"]] if "lastOperationResource" in state else state.get("sourceUris", ()))
            for uri in operations:
                if not uri or uri in seen or urlsplit(uri).netloc != "operation":
                    continue
                seen.add(uri)
                operation = registry.validate_reference(uri, expected_type="operation_receipt",
                    context_id=row["contextId"], allow_stale=True)
                body = operation["data"]["result"]
                root = (operation.get("identity") or {}).get("projectRoot") or body.get("projectPath")
                if root and not _same_project(root, project):
                    continue
                tool = operation["data"]["tool"]
                if tool == "vrcforge_get_knowledge_context":
                    continue
                receipt = _receipt(gateway, {**body, "tool": tool}, operation["data"]["operationId"], uri)
                _append(work["receipts"], receipt)
                _append(work["sources"], uri)
                changed = True
            investigation = state.get("investigation") or {}
            if investigation != work["investigation"]:
                _update(work, investigation)
                changed = True
            if changed:
                work["revision"] = str(row["revision"])
                work["at"] = row["capturedAt"]
                work["topicRevisionUri"] = row["uri"]
        if work and work["receipts"] and (work["investigation"] or ("investigation" not in state and state.get("userIntent"))):
            _append(work["sources"], work["topicRevisionUri"])
            if not work["investigation"]:
                work["investigation"] = {"desired": state["userIntent"]}
            records.append(_record(work, project, "external"))
    return records


def collect_investigation_records(gateway, project_root):
    records, complete = [], set()
    for producer, collect in (("internal", _internal), ("external", _external)):
        try:
            records.extend(collect(gateway, project_root))
        except (OSError, ValueError, sqlite3.Error):
            continue
        complete.add(producer)
    return records, complete
