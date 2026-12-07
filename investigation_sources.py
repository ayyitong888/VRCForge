"""Collect current-project investigations from their original work items and immutable receipts."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from urllib.parse import urlsplit

from atomic_file_replace import iter_jsonl_generations
from agent_question_service import AgentQuestionServiceError
from agent_runtime_input import chat_input_source, legacy_goal_input_ids
from execution_target import project_root_key
from external_tool_result_contract import INCOMPLETE_OPERATION_STATES, is_mcp_error_status, receipt_operation_status
from memory_consolidation_sources import project_observation, project_scope_key
from memory_review_host import yield_project_scan_if_requested
from backend.external.resource_contract import McpResourceError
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
    if receipt.get("failure"):
        return True
    for data in (receipt, receipt.get("outcome"), receipt.get("result")):
        if isinstance(data, Mapping):
            status = data.get("status")
            if (data.get("ok") is False or data.get("error") or data.get("isError") is True
                    or is_mcp_error_status(status) or status in INCOMPLETE_OPERATION_STATES
                    or status in {"blocked", "pending", "running", "queued"}
                    or (status and receipt_operation_status(data, write=True) == "awaiting_approval")):
                return True
    return False


def _use_attribution(use, experiences, work_refs, actions, observations):
    action = actions.get(use.get("actionRef"))
    observation = observations.get(use.get("observationRef"))
    if action is not None:
        outcome = action.get("outcome")
        outcome = outcome if isinstance(outcome, Mapping) else {}
        use["actionStatus"] = outcome.get("status") or action.get("status") or ("failed" if _unsuccessful(action) else "unknown")
    if observation is not None:
        use["observationStatus"] = observation.get("resolution") or observation.get("status") or "unknown"
    linked = use.get("workItemRef") in work_refs and use.get("experienceId") in experiences
    if linked and ((action is not None and observation is not None) or use.get("attribution") == "attributed"):
        use["attribution"] = "attributed"
    else:
        use["attribution"] = "unresolved"


def attribute_uses(gateway, investigation, project, work_item, actions, observations):
    """Resolve any available references without rewriting the reported outcome."""
    try:
        experiences = {row["memoryId"] for row in gateway.agent_memory_store.list_diagnostic_records(project)}
    except (OSError, ValueError):
        experiences = set()
    for use in investigation["useOutcomes"]:
        use["reportKnown"] = bool(use.get("outcome"))
        _use_attribution(use, experiences, {work_item}, actions, observations)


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
    try:
        for row in gateway.runtime_runs._exact_run_events(session, "", contains=needles, translate_io_error=False):
            if _same_project(row.get("projectRoot"), project):
                steps.extend(step for step in row.get("steps", ()) if not step.get("historical") and cited.intersection(_step_refs(step)))
    except OSError:
        # Cited evidence may be unavailable while the underlying work item changes.
        pass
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
            except (AgentQuestionServiceError, OSError):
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
            "feedback": [], "receipts": [], "sources": [], "useOutcomes": [], "links": set(), "feedbackRefs": set(),
            "workRefs": {ref}}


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
    work["feedbackRefs"].update(investigation.get("feedbackRefs", ()))
    for use in investigation.get("useOutcomes", ()):
        _append(work["useOutcomes"], use)
        if use.get("attribution") != "unresolved":
            work["links"].update(use[key] for key in ("actionRef", "observationRef") if use.get(key))


def _record(work, project, producer, experiences):
    scope_key = project_scope_key(project)
    evidence = {key: work[key] for key in ("workItemRef", "feedback", "sources", "useOutcomes")}
    owner = ({"sessionId": work["originGroup"], "progressId": work["workItemRef"]} if producer == "internal"
             else {"topicRevisionUri": work["topicRevisionUri"]})
    claims = {row["actionRef"]: row for row in work["attempts"] if row.get("actionRef")}
    attempts = []
    observations = {row[key]: row for row in work["feedback"] for key in ("questionId", "inputId", "clientTurnId") if row.get(key)}
    actions = {}
    for receipt in work["receipts"]:
        ref = receipt["resultRef"]
        aliases = (ref, receipt["actionId"], *receipt.get("aliases", ()))
        claim = next((claims[alias] for alias in aliases if alias in claims), {})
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
        actions.update(dict.fromkeys(aliases, receipt))
    observations.update(actions)
    uses = []
    for report in work["useOutcomes"]:
        use = dict(report)
        if "reportKnown" not in use and use.get("outcome") == "unconfirmed":
            # Earlier records may already have overwritten the report. The original is unknown.
            use["reportKnown"] = False
        _use_attribution(use, experiences, work["workRefs"], actions, observations)
        _append(uses, use)
    evidence["useOutcomes"] = uses
    known_feedback = {row.get(key) for row in work["feedback"] for key in ("questionId", "inputId", "clientTurnId")}
    work["feedback"].sort(key=lambda row: row.get("at") or "")
    for ref in sorted(work["feedbackRefs"] - known_feedback):
        _append(work["feedback"], {"ref": ref, "unavailable": True})
    summary = compact_investigation(work["investigation"])
    issue = work.get("issue") or work.get("userIntent") or ""
    evidence.update(scopeKey=scope_key, ownerRef=owner, issue=issue[:300], attempts=attempts)
    if summary.get("observed") and work["investigation"]["observed"] != issue:
        evidence["observed"] = summary["observed"]
    evidence.update({key: summary[key] for key in ("desired", "currentQuestion", "next", "remaining") if summary.get(key)})
    if work.get("userIntent"):
        evidence["userIntent"] = work["userIntent"][:600]
    missing = claims.keys() - actions.keys()
    if missing:
        evidence["unavailableActionRefs"] = sorted(missing)
        evidence["unavailableAttempts"] = [claims[ref] for ref in claims if ref in missing]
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


def _internal(gateway, project, chats, experiences):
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
                feedback = {key: row[key] for key in ("questionId", "answer", "resolution", "questionFeedbackRevision") if key in row}
                feedback.update(question=question.get("question", ""), status="answered", at=row.get("createdAt"))
                _append(work["feedback"], feedback)
                _append(work["sources"], qid)
                work["links"].update(question.get("reviewedActionIds") or [])
                _touch(work, row, "questions")
    consumed_inputs = {session: set() for session in by_session}
    linked_inputs = {session: set().union(*(work["feedbackRefs"] for work in works)) for session, works in by_session.items()}
    for event in _rows(gateway.runtime_runs.log_path):
        if event.get("sessionId") not in by_session or not _same_project(event.get("projectRoot"), project):
            continue
        session = event["sessionId"]
        consumed_inputs[session].update(linked_inputs[session].intersection(event.get("consumedSteerInputIds") or ()))
        for step in event.get("steps", ()):
            if step.get("historical") or not (action := step.get("actionId")):
                continue
            reader = step.get("resultRead") or step.get("modelInformationRead") or {}
            result_ref = reader.get("resultRef") or step.get("operationResource") or action
            for work in by_session[event["sessionId"]]:
                if work["links"].isdisjoint((action, result_ref, step.get("receiptId"))):
                    continue
                receipt = _receipt(gateway, step, action, result_ref)
                receipt["aliases"] = sorted(ref for ref in _step_refs(step) if isinstance(ref, str))
                _append(work["receipts"], receipt)
                _append(work["sources"], result_ref)
                _append(work["sources"], step.get("skillActivationReceiptId"))
                _touch(work, event, "runtime")
    for chat in chats:
        yield_project_scan_if_requested()
        session = chat.get("sessionId") or chat.get("session_id")
        if session not in by_session or not _same_project(chat.get("projectPath") or chat.get("projectRoot"), project):
            continue
        items = chat.get("items", ())
        goal_inputs = legacy_goal_input_ids(items)
        for item in items:
            if item.get("type") != "user" or not chat_input_source(item, goal_inputs).is_human:
                continue
            turn = item.get("clientTurnId")
            inputs = {ref for ref in (turn, item.get("inputId")) if ref}
            consumed = inputs & consumed_inputs[session]
            if (item.get("forkInherited") or not inputs
                    or (not consumed and (item.get("composerQueued") or item.get("queueStatus")))):
                continue
            for work in by_session[session]:
                matched = work["feedbackRefs"] & inputs
                if not matched or not item.get("text"):
                    continue
                feedback = {"clientTurnId": turn, "answer": item["text"], "status": "received", "at": item.get("createdAt")}
                if ref := next(iter(sorted(matched & consumed)), item.get("inputId")):
                    feedback["inputId"] = ref
                _append(work["feedback"], feedback)
                for ref in sorted(matched):
                    _append(work["sources"], ref)
    active = [work for group in by_session.values() for work in group]
    return ([_record(work, project, "internal", experiences) for work in active if work["sourceId"]],
            all(work["sourceId"] for work in active))


def _external(gateway, project, experiences):
    registry = gateway.resources.registry
    if registry is None:
        raise McpResourceError("Resource inventory unavailable.")
    records = []
    for revisions in registry.investigation_topic_histories(project):
        work = None
        previous_kind = None
        seen_sources, seen_operations = set(), set()
        for uri, context, revision, captured, bound, raw_sources, operation_uri, kind, details, user_intent in revisions:
            yield_project_scan_if_requested()
            if work is None:
                topic = urlsplit(uri).path.rsplit("/", 1)[-1]
                work = _work("topic:" + topic, topic, uri)
            work["workRefs"].add(uri)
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
                work = {**_work(work["sourceId"], topic, work["workItemRef"]), "workRefs": work["workRefs"]}
                continue
            if isinstance(user_intent, str) and user_intent != work.get("userIntent"):
                if user_intent:
                    work.setdefault("issue", user_intent)
                work["userIntent"] = user_intent
                changed = True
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
                    try:
                        operation = registry.validate_reference(operation_uri, expected_type="operation_receipt",
                                                                context_id=context, allow_stale=True)
                    except McpResourceError:
                        _append(work["sources"], operation_uri)
                    else:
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
        if work and (work["investigation"] or (kind is None and work.get("userIntent"))) and work.get("revision"):
            _append(work["sources"], work["topicRevisionUri"])
            records.append(_record(work, project, "external", experiences))
    return records


def collect_investigation_records(gateway, project_root, chats=()):
    records, complete = [], set()
    experiences = {row["memoryId"] for row in gateway.agent_memory_store.list_diagnostic_records(project_root)}
    for producer, collect in (("internal", _internal), ("external", _external)):
        try:
            rows, available = (collect(gateway, project_root, chats, experiences) if producer == "internal"
                               else (collect(gateway, project_root, experiences), True))
            records.extend(rows)
        except (OSError, ValueError, sqlite3.Error):
            continue
        if available:
            complete.add(producer)
    return records, complete
