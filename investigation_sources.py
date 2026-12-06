"""Collect current-project investigations from their original work items and immutable receipts."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from urllib.parse import urlsplit

from atomic_file_replace import iter_jsonl_generations
from agent_question_service import AgentQuestionServiceError
from execution_target import project_root_key
from external_tool_result_contract import INCOMPLETE_OPERATION_STATES, is_mcp_error_status, receipt_operation_status
from memory_consolidation_sources import project_observation, project_scope_key
from memory_review_host import yield_project_scan_if_requested
from mcp_resource_registry import McpResourceError
from agent_investigation_context import compact_investigation


def _rows(path):
    """Read the retained journal generations, oldest first; a damaged inventory cannot prove deletion."""
    for part in reversed(iter_jsonl_generations(path)):
        if not part.exists():
            continue
        with part.open(encoding="utf-8") as stream:
            for line in stream:
                yield_project_scan_if_requested()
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
                    or status in {"blocked", "pending", "running", "queued"}
                    or (status and receipt_operation_status(data, write=True) == "awaiting_approval")):
                return True
    return False


def attribute_uses(gateway, investigation, project, work_item, actions, observations):
    """Keep unlinked reports on their owner; only attributed reports can inform another work item."""
    experiences = {row["memoryId"] for row in gateway.agent_memory_store.list_diagnostic_records(project)}
    for use in investigation["useOutcomes"]:
        action = actions.get(use.get("actionRef"))
        observation = observations.get(use.get("observationRef"))
        if (use.get("workItemRef") != work_item or use.get("experienceId") not in experiences
                or use.get("outcome") not in {"effective", "ineffective", "unconfirmed"}
                or action is None or observation is None):
            use["attribution"] = "unresolved"
            continue
        measured = (observation.get("resolution") in {"pass", "fail"}
                    or project_observation(observation.get("result") or observation.get("outcome") or {}))
        if _unsuccessful(action) or _unsuccessful(observation) or not measured:
            use["outcome"] = "unconfirmed"


def cited_todo_steps(gateway, params, progress_id=""):
    """Resolve immutable receipt references before the progress writer takes its lock."""
    params = params or {}
    updates = params.get("items") or params.get("plan") or [params]
    cited = {use[key] for update in updates if isinstance(update, Mapping) and isinstance(update.get("investigation"), Mapping)
             for use in (update["investigation"].get("useOutcomes") or ()) if isinstance(use, Mapping)
             for key in ("actionRef", "observationRef") if isinstance(use.get(key), str)}
    if not cited:
        return []
    previous = gateway._find_agent_progress(progress_id, params) if progress_id else {}
    session = params.get("sessionId") or params.get("session_id") or previous.get("sessionId") or ""
    project = params.get("projectRoot") or params.get("projectPath") or params.get("project_root") or previous.get("projectRoot") or ""
    loop = gateway._runtime_skill_scope.get()
    steps = ([s for s in loop.historical_steps() if s["actionId"] in cited]
             if loop and loop.session_id == session and _same_project(loop.project_root, project) else [])
    if not session:
        return steps
    needles = tuple(json.dumps(ref, ensure_ascii=False) for ref in cited)
    for row in gateway.runtime_runs._exact_run_events(session, "", contains=needles):
        if _same_project(row.get("projectRoot"), project):
            steps.extend(step for step in row.get("steps", ()) if not step.get("historical") and cited.intersection(_step_refs(step)))
    return steps


def _step_refs(step):
    return {step.get("actionId"), step.get("receiptId"), step.get("operationResource"),
            (step.get("resultRead") or {}).get("resultRef"), (step.get("modelInformationRead") or {}).get("resultRef")} - {None}


def attribute_todo_uses(gateway, investigation, project, session, item, steps, previous):
    links, feedback = set(), set()
    def link(summary):
        links.update(summary.get("deliveryRefs", ()))
        links.add((summary.get("lastAttempt") or {}).get("actionRef"))
        feedback.update(summary.get("feedbackRefs", ()))
    link(investigation)
    link(previous.get("investigation") or {})
    links.update((previous.get("completionEvidence") or {}).values())
    feedback.update(previous.get("pendingVisualReviewIds") or [])
    actions, observations = {}, {}
    for step in steps:
        action = step.get("actionId")
        refs = _step_refs(step)
        if action and not refs.isdisjoint(links):
            actions[action] = step
            observations.update(dict.fromkeys(refs, step))
    for use in investigation["useOutcomes"]:
        ref = use.get("observationRef")
        if ref and ref not in observations and ref in feedback:
            try:
                question = gateway.questions.get_scoped(ref, session_id=session, project_root=project)
            except AgentQuestionServiceError:
                continue
            if question.get("status") == "answered" and (not question.get("reviewedTodoIds") or item in question["reviewedTodoIds"]):
                observations[ref] = question
    attribute_uses(gateway, investigation, project, item, actions, observations)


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
    observation = project_observation(result)
    return {"actionId": action, "resultRef": ref, "tool": tool if registered or tool in gateway._write_handlers else "", "effect": effect, "status": step.get("status", ""),
            **({"deliveryRefs": deliveries} if deliveries else {}),
            "observation": observation, **({"failure": True} if _unsuccessful(step) else {})}


def _work(key, group, ref):
    return {"sourceId": key, "originGroup": group, "workItemRef": ref, "investigation": {}, "attempts": [],
            "feedback": [], "receipts": [], "sources": [], "useOutcomes": [], "links": set()}


def _update(work, investigation):
    work["investigation"] = investigation
    if not work.get("issue"):
        work["issue"] = investigation.get("observed") or investigation.get("currentQuestion")
    if attempt := investigation.get("lastAttempt"):
        _append(work["attempts"], attempt)
        if attempt.get("actionRef"):
            work["links"].add(attempt["actionRef"])
    for field in ("deliveryRefs", "feedbackRefs"):
        for ref in investigation.get(field, ()):
            work["links"].add(ref)
    for use in investigation.get("useOutcomes", ()):
        if use.get("attribution") == "unresolved":
            continue
        _append(work["useOutcomes"], use)
        work["links"].update((use["actionRef"], use["observationRef"]))


def _record(work, project, producer):
    scope_key = project_scope_key(project)
    evidence = {key: work[key] for key in ("workItemRef", "feedback", "sources", "useOutcomes")}
    owner = ({"sessionId": work["originGroup"], "progressId": work["workItemRef"]} if producer == "internal"
             else {"topicRevisionUri": work["topicRevisionUri"]})
    claims = {row["actionRef"]: row for row in work["attempts"] if row.get("actionRef")}
    attempts = []
    for receipt in work["receipts"]:
        ref = receipt["resultRef"]
        claim = claims.get(ref) or claims.get(receipt["actionId"]) or {}
        observed = {"status": receipt["status"], "domainValues": receipt["observation"]}
        if receipt.get("failure"):
            observed["failure"] = True
        if claim.get("effect"):
            observed["effectReport"] = claim["effect"]
        deliveries = list(dict.fromkeys([*receipt.get("deliveryRefs", ()), *claim.get("deliveryRefs", ())]))
        attempts.append({"actionRef": receipt["actionId"], "evidenceRef": ref, "observed": observed,
                         "tool": receipt["tool"], "operationEffect": receipt["effect"],
                         **({"deliveryRefs": deliveries} if deliveries else {}),
                         "expected": claim.get("expected", ""), **{k: claim[k] for k in ("change", "disposition") if k in claim}})
    summary = compact_investigation(work["investigation"])
    issue = work.get("issue") or ""
    evidence.update(scopeKey=scope_key, ownerRef=owner, issue=issue[:300], attempts=attempts)
    if summary.get("observed") and work["investigation"]["observed"] != issue:
        evidence["observed"] = summary["observed"]
    evidence.update({key: summary[key] for key in ("currentQuestion", "next", "remaining") if summary.get(key)})
    missing = claims.keys() - {ref for row in attempts for ref in (row["actionRef"], row["evidenceRef"])}
    if missing:
        evidence["unavailableActionRefs"] = sorted(missing)
    revision = ("|".join(f"{last}/{count}" for last, count in work["journalRevisions"].values())
                if producer == "internal" else work["revision"])
    return {"sourceType": "investigation_record", "producer": producer, "originGroup": work["originGroup"],
            "sourceId": work["sourceId"], "sourceRevision": revision, "observedAt": work.get("at", ""),
            "projectRoot": project, "scopeKey": scope_key, "ownerRef": owner, "evidence": evidence}


def _touch(work, row, journal):
    when = str(row.get("updatedAt") or row.get("createdAt") or "")
    work["at"] = max(work.get("at", ""), when)
    revisions = work.setdefault("journalRevisions", {})
    revisions[journal] = (row["id"], revisions.get(journal, ("", 0))[1] + 1)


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
        for row in items:
            if not (ref := row.get("progressId")):
                continue
            if row.get("status") == "deleted":
                group.pop(ref, None)
                continue
            work = group.get(ref)
            birth = row.get("instanceId") or (f'todo:{event["id"]}:0' if event.get("event") == "progress_created" else None)
            if work is None or (birth and birth != work["sourceId"]):
                work = group[ref] = _work(birth, session, ref)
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
            _touch(work, event, "progress")
    by_session = {session: working for session, group in active.items()
                  if (working := [work for work in group.values() if work["investigation"]])}
    if not by_session:
        return [], True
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
                _touch(work, row, "questions")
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
                _touch(work, event, "runtime")
    active = [work for group in by_session.values() for work in group]
    return ([_record(work, project, "internal") for work in active
             if work["sourceId"] and (work["receipts"] or work["feedback"])], all(work["sourceId"] for work in active))


def _external(gateway, project):
    registry = gateway._mcp_resources
    if registry is None:
        raise McpResourceError("Resource inventory unavailable.")
    records = []
    for revisions in registry.investigation_topic_histories(project):
        work = None
        previous_kind = None
        seen_sources, seen_operations = set(), set()
        for uri, context, revision, captured, bound, raw_sources, operation_uri, kind, details, has_intent in revisions:
            yield_project_scan_if_requested()
            if work is None:
                topic = urlsplit(uri).path.rsplit("/", 1)[-1]
                work = _work("topic:" + topic, topic, uri)
            changed = False
            cited = json.loads(raw_sources or "[]")
            # A clear empties the operation marker. Older snapshots carried the prior
            # operation across the transition to null. Subsequent reads can still occur.
            cleared = kind == "null" and (not operation_uri or previous_kind != "null")
            previous_kind = kind
            if cleared:
                seen_sources.update(cited)
                if operation_uri:
                    seen_operations.add(operation_uri)
                work = _work(work["sourceId"], topic, work["workItemRef"])
                continue
            for source in cited:
                if source not in seen_sources:
                    seen_sources.add(source)
                    _append(work["sources"], source)
                    changed = True
            if operation_uri and operation_uri not in seen_operations:
                # The immutable revision that first recorded execution owns its project binding.
                # Older revisions with references alone can supply pointers, but cannot attest execution.
                seen_operations.add(operation_uri)
                if _same_project(bound, project):
                    operation = registry.validate_reference(operation_uri, expected_type="operation_receipt",
                                                            context_id=context, allow_stale=True)
                    data = operation["data"]
                    root = (operation.get("identity") or {}).get("projectRoot") or data["result"].get("projectPath")
                    if (not root or _same_project(root, project)) and data["tool"] != "vrcforge_get_knowledge_context":
                        receipt = _receipt(gateway, {**data["result"], "tool": data["tool"]}, data["operationId"], operation_uri)
                        _append(work["receipts"], receipt)
                        changed = True
            investigation = json.loads(details) if details else {}
            if investigation != work["investigation"]:
                _update(work, investigation)
                changed = True
            if changed:
                work.update(revision=str(revision), at=captured, topicRevisionUri=uri)
        if work and work["receipts"] and (work["investigation"] or (kind is None and has_intent)):
            _append(work["sources"], work["topicRevisionUri"])
            records.append(_record(work, project, "external"))
    return records


def collect_investigation_records(gateway, project_root):
    records, complete = [], set()
    for producer, collect in (("internal", _internal), ("external", _external)):
        try:
            rows, available = collect(gateway, project_root) if producer == "internal" else (collect(gateway, project_root), True)
            records.extend(rows)
        except (OSError, ValueError, sqlite3.Error):
            continue
        if available:
            complete.add(producer)
    return records, complete
