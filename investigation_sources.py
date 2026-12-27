"""Collect current-project investigations from their original work items and immutable receipts."""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from urllib.parse import urlsplit

from backend.reflection.investigation_cache import InvestigationJournalCache, iter_jsonl_rows
from backend.tasks.progress import _unsuccessful, _use_attribution
from agent_runtime_input import chat_input_source, legacy_goal_input_ids
from execution_target import project_root_key
from memory_consolidation_sources import project_observation, project_scope_key
from memory_review_host import yield_project_scan_if_requested
from backend.external.resource_contract import McpResourceError
from agent_investigation_context import compact_investigation, investigation_receipt
from agent_progress_evidence import investigation_refs


_INTERNAL_CACHE = InvestigationJournalCache()
_QUESTION_CREATED_FIELDS = ("question", "reviewedTodoIds", "rechecksQuestionId", "reviewedActionIds", "createdAt")


def _rows(path, *, resume_offset: int | None = None, boundary_out: dict | None = None):
    """Read the retained journal generations, oldest first; a damaged inventory cannot prove deletion."""
    return iter_jsonl_rows(
        path,
        yield_check=yield_project_scan_if_requested,
        resume_offset=resume_offset,
        boundary_out=boundary_out,
    )


def _same_project(value, project):
    return bool(value) and project_root_key(value) == project_root_key(project)


def _append(items, value):
    if value and value not in items:
        items.append(value)


def attribute_uses(gateway, investigation, project, work_item, actions, observations):
    """Resolve any available references without rewriting the reported outcome."""
    try:
        experiences = {row["memoryId"] for row in gateway.memory.store.list_diagnostic_records(project)}
    except (OSError, ValueError):
        experiences = set()
    for use in investigation["useOutcomes"]:
        use["reportKnown"] = bool(use.get("outcome"))
        _use_attribution(use, experiences, {work_item}, actions, observations)


def _raw_receipt(step, action, ref, *, projection=None):
    fields, aliases, result = projection or investigation_receipt(step)
    observation = project_observation(result)
    return {"actionId": action, "resultRef": ref, "_rawTool": step.get("tool", ""), "status": step.get("status", ""),
            "aliases": sorted(alias for alias in aliases if isinstance(alias, str)),
            **({"deliveryRefs": fields["deliveryRefs"]} if "deliveryRefs" in fields else {}),
            "observation": observation, **({"failure": True} if _unsuccessful(step) else {})}


def _resolve_receipt(raw, *, lookup_tool, is_write_tool):
    tool = raw.get("_rawTool", "")
    registered = lookup_tool(tool)
    writes = is_write_tool(tool)
    effect = "write" if writes else registered.effective_effect.value if registered else "unknown"
    resolved = {key: value for key, value in raw.items() if key != "_rawTool"}
    resolved["tool"] = tool if registered or writes else ""
    resolved["effect"] = effect
    return resolved


def _receipt(step, action, ref, *, lookup_tool, is_write_tool, projection=None):
    return _resolve_receipt(
        _raw_receipt(step, action, ref, projection=projection),
        lookup_tool=lookup_tool,
        is_write_tool=is_write_tool,
    )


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
    work["links"].update(investigation_refs(investigation))
    work["links"].update(investigation.get("feedbackRefs", ()))
    work["feedbackRefs"].update(investigation.get("feedbackRefs", ()))
    for use in investigation.get("useOutcomes", ()):
        _append(work["useOutcomes"], use)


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
                         **({"runStatus": receipt["runStatus"]} if "runStatus" in receipt else {}),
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


def _apply_question_row(row, project, by_session, questions) -> bool:
    if not _same_project(row.get("projectRoot"), project) or row.get("sessionId") not in by_session:
        return False
    qid = row.get("questionId")
    if row.get("event") == "question_created":
        questions[qid] = {key: row[key] for key in _QUESTION_CREATED_FIELDS if key in row}
        return False
    if row.get("event") != "question_answered" or qid not in questions:
        return False
    question = questions[qid]
    added_links = False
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
        for action_id in question.get("reviewedActionIds") or ():
            if action_id not in work["links"]:
                work["links"].add(action_id)
                added_links = True
        _touch(work, row, "questions")
    return added_links


def _apply_run_row(event, project, by_session, consumed_inputs, linked_inputs) -> None:
    if event.get("sessionId") not in by_session or not _same_project(event.get("projectRoot"), project):
        return
    session = event["sessionId"]
    consumed_inputs[session].update(linked_inputs[session].intersection(event.get("consumedSteerInputIds") or ()))
    for step in event.get("steps", ()):
        if step.get("historical") or not (action := step.get("actionId")):
            continue
        projection = investigation_receipt(step)
        fields, aliases, _ = projection
        result_ref = fields.get("resultRef") or fields.get("operationResource") or action
        for work in by_session[session]:
            if work["links"].isdisjoint(aliases):
                continue
            receipt = _raw_receipt(step, action, result_ref, projection=projection)
            # A tool can finish successfully in a turn that subsequently times out.
            receipt["runStatus"] = event.get("status", "")
            _append(work["receipts"], receipt)
            _append(work["sources"], result_ref)
            _append(work["sources"], step.get("skillActivationReceiptId"))
            _touch(work, event, "runtime")


def _load_progress_sessions(events, project):
    active = {}
    for event in events:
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
    return {session: working for session, group in active.items()
            if (working := [work for work in group.values() if work["investigation"]])}


def _internal(project, chats, experiences, *, progress, questions_store, runtime_runs, lookup_tool, is_write_tool):
    by_session, consumed_inputs = _INTERNAL_CACHE.load_or_scan(
        project_key=project_root_key(project),
        progress_path=progress.log_path,
        questions_path=questions_store.log_path,
        runs_path=runtime_runs.log_path,
        yield_check=yield_project_scan_if_requested,
        load_progress=lambda events: _load_progress_sessions(events, project),
        apply_question=lambda row, sessions, questions: _apply_question_row(row, project, sessions, questions),
        apply_run=lambda event, sessions, consumed, linked: _apply_run_row(event, project, sessions, consumed, linked),
    )
    if not by_session:
        return [], True
    for works in by_session.values():
        for work in works:
            resolved = []
            for raw in work["receipts"]:
                _append(resolved, _resolve_receipt(raw, lookup_tool=lookup_tool, is_write_tool=is_write_tool))
            work["receipts"] = resolved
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


def _external(registry, project, experiences):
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


def collect_investigation_records(
    project_root, chats=(), *, list_diagnostics, progress, questions_store, runtime_runs,
    lookup_tool, is_write_tool, resources,
):
    experiences = {row["memoryId"] for row in list_diagnostics(project_root)}
    records, complete = [], set()
    try:
        rows, available = _internal(
            project_root, chats, experiences, progress=progress, questions_store=questions_store,
            runtime_runs=runtime_runs, lookup_tool=lookup_tool, is_write_tool=is_write_tool,
        )
        records.extend(rows)
        if available:
            complete.add("internal")
    except (OSError, ValueError, sqlite3.Error):
        pass
    try:
        records.extend(_external(resources.registry, project_root, experiences))
        complete.add("external")
    except (OSError, ValueError, sqlite3.Error):
        pass
    return records, complete
