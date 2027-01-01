"""Bind continuity graph nodes to the records that own their meaning."""

from collections import Counter
from collections.abc import Mapping
import ntpath
from hashlib import sha256

from backend.compaction.operation_sources import correction_pairs, node_identity, operation_key, source_tasks


HOST_NODE_OWNERSHIP = {
    "operationRef", "attemptReceiptId", "packagePreflight", "toolTask", "toolAttempt", "goalSourceId", "goalAcceptance",
    "hostCorrection",
    "archivedOperation", "settledOperationIndex", "archivedWorkingSet", "milestone", "verifiedReceiptFacts",
}
HOST_NODE_FIELDS = HOST_NODE_OWNERSHIP | {
    "userReplyId", "attemptActionId", "correctionOriginCallId", "correctionReceiptId",
    "correctionResult", "requestedSelector", "resultPage", "resultRef", "reportedStatus",
    "settledIndexed", "settledPage", "settledIndexVersion", "keyOutputs",
}
_OPERATION_HANDLES = ("callId", "id", "jobId", "executionId", "checkpointId", "approvalId")
_OPERATION_FIELDS = (*_OPERATION_HANDLES, "kind", "tool", "state", "stepId", "stepIds")


def handoff_job_status(operations, session_id, project_root):
    """Expose the task's read route only when the host receipt belongs to this handoff."""
    jobs = {}
    key = ntpath.normcase(ntpath.normpath(project_root)) if project_root else ""
    for op in operations:
        job_id = op.get("jobId")
        status = op.get("jobStatusReceipt")
        if not job_id or op.get("operationKind") != "write" or not status:
            continue
        source = op.get("callId")
        row = jobs.setdefault((source, job_id), {
            "jobId": job_id, "producer": op.get("tool"), "sourceCallId": source, "status": "unconfirmed",
        })
        args = status.get("arguments") or {}
        path = args.get("projectPath")
        if (not session_id or status.get("sessionId") != session_id or not key or not path
                or ntpath.normcase(ntpath.normpath(path)) != key or args.get("jobId") != job_id):
            continue
        if status.get("status") == "unconfirmed":
            row["query"] = {"tool": status["tool"], "arguments": dict(args)}
            row.update({name: status[name] for name in ("lastObservedPhase", "lastObservedCallId") if status.get(name)})
        else:
            row.update({name: status[name] for name in ("status", "statusCallId", "failureReason") if status.get(name)})
            for name in ("query", "lastObservedPhase", "lastObservedCallId"):
                row.pop(name, None)
    return list(jobs.values())


def retire_historical_next_actions(operations, job_readbacks):
    """Hide an old suggestion when the same job has an observed terminal receipt."""
    terminal_routes = {identity[1:] for identity in job_readbacks}
    for row in operations:
        if not (action := row.get("nextAction")):
            continue
        if row.get("settlementCallId") or (row.get("jobStatusReceipt") or {}).get("statusCallId"):
            row.pop("nextAction")
            continue
        args = action.get("arguments")
        project = (row.get("selectors") or {}).get("projectPath") or (row.get("selectors") or {}).get("project_path")
        if isinstance(args, Mapping) and project and isinstance(args.get("projectPath"), str):
            requested = ntpath.normcase(ntpath.normpath(args["projectPath"]))
            if (requested == ntpath.normcase(ntpath.normpath(project))
                    and args.get("jobId") == row.get("jobId") and isinstance(action.get("tool"), str)
                    and isinstance(args.get("jobId"), str) and (requested, action["tool"], args["jobId"]) in terminal_routes):
                row.pop("nextAction")


def index_todos(items):
    return {item.get("progressId") or item.get("id"): item for item in items
            if isinstance(item, Mapping) and isinstance(item.get("progressId") or item.get("id"), str)}


def handoff_todo_source(todos, *, native_narrative):
    """Keep ledger status independent of the receipt references available to the reader."""
    from agent_investigation_context import compact_investigation
    from backend.tasks.todo_gates import UNCHECKED_TODO_STATUSES, project_lean_active_todo

    entries = todos.items()
    if native_narrative and len(todos) > 16:
        entries = sorted(entries, key=lambda pair: pair[1].get("status") not in UNCHECKED_TODO_STATUSES)[:16]
    for todo_id, item in entries:
        row = {"id": todo_id, "title": item.get("title") or item.get("text"), "status": item.get("status")}
        if isinstance(item.get("requirementIds"), list):
            row["requirementIds"] = item["requirementIds"]
        if item.get("userAcceptance") or row["status"] == "completed" or item.get("todoLinks"):
            # An older host snapshot can already contain the lean projection.
            view = project_lean_active_todo([item])[0]
            for key in ("userAcceptance", "todoLinks"):
                if key in view:
                    row[key] = view[key]
            if native_narrative and row["status"] == "completed" and view.get("investigation"):
                row["investigation"] = view["investigation"]
            if row["status"] == "completed":
                row["evidence"] = item.get("evidence", view["evidence"])
        if not native_narrative or row["status"] in UNCHECKED_TODO_STATUSES:
            if view := compact_investigation(item.get("investigation")):
                row["investigation"] = view
        yield row


def _node_id(prefix, identity):
    return prefix + "-" + sha256(identity.encode("utf-8")).hexdigest()[:32]


def _tool_states(row):
    """Classify the exact operation and its invocation separately."""
    state = row.get("state")
    read = row.get("sourceRead") or {}
    outcome = row.get("outcomeStatus")
    if row.get("settlementCallId"):
        return "verified", "interrupted" if row.get("interrupted") else "readback_pending"
    operation = row.get("operationStatus")
    if operation in {"partial", "unknown"}:
        return operation, operation
    if outcome in {"partial", "unknown"} or state in {"partial", "unknown"}:
        resolved = outcome if outcome in {"partial", "unknown"} else state
        return resolved, resolved
    if operation in {"cancelled", "interrupted", "rolled_back"} or outcome == "rolled_back" or state == "rolled_back":
        return "interrupted", "interrupted"
    if row.get("interrupted") or state == "interrupted" or outcome in {"interrupted", "cancelled", "canceled"}:
        return "interrupted", "interrupted"
    if state == "awaiting_approval" or outcome == "awaiting_approval":
        return "awaiting_approval", "awaiting_approval"
    if state == "readback_pending" and row.get("jobId"):
        return state, state
    if outcome in {"failed", "not_executed", "denied", "rollback_failed"} or state in {"failed", "not_executed", "denied", "rollback_failed"}:
        return "failed", "failure"
    if state in {"executing", "readback_pending"}:
        return state, state
    if outcome == "truncated" or read.get("status") in {"partial", "unknown"}:
        return (read["status"], read["status"]) if read.get("status") in {"partial", "unknown"} else ("partial", "partial")
    if row.get("operationKind") == "write" and row.get("kind") != "preview":
        if outcome == "done":
            return "verified", "success"
        if row.get("targetEffectVerified") is True or (
            "targetEffectVerified" not in row and row.get("commitState") in {"complete", "committed"}
            and row.get("readbackState") in {"verified", "complete"}
        ):
            return "verified", "success"
        return "unverified", "unverified"
    if outcome in {"ok", "done", "empty"} or (
        state == "done" and (read.get("status") == "complete" or row.get("readbackState") == "verified" or row.get("kind") == "preview")
    ):
        return "verified", "success"
    return "unknown", "unknown"


def _tool_evidence(row):
    pointers = [{"type": "receipt", "id": row["callId"]}]
    if settlement := row.get("settlementCallId"):
        pointers.append({"type": "receipt", "id": settlement})
    if result_ref := row.get("resultRef"):
        pointers.append({"type": "scan", "id": result_ref})
    return pointers


def _tool_fields(row):
    return {key: row[key] for key in (
        "callId", "stepId", "stepIds", "actionId", "tool", "scopeId", "selectors", "sourceRead", "sourceOrigin",
        "operationKind",
        "resultRef", "persistenceState", "outcomeStatus", "settlementCallId", "failureReason",
        "executionId", "checkpointId", "jobId",
    ) if row.get(key)}


def _scoped_tool_row(row):
    return bool(row.get("scopeId") and row.get("callId") and row.get("tool") and (
        row.get("sourceRead") or row.get("persistenceState") or row.get("outcomeStatus")
        or row.get("commitState") or row.get("readbackState")
        or row.get("operationKind") in {"write", "preview"} or row.get("kind") in {"execution", "preview"}
    ))


def _tool_task(row):
    task_state, _ = _tool_states(row)
    label = row.get("text") or row["tool"]
    if selectors := row.get("selectors"):
        label += " (" + ", ".join(f"{key}={value}" for key, value in selectors.items()) + ")"
    proof = {**_tool_fields(row), "state": task_state}
    evidence = _tool_evidence(row)
    if row.get("settlementCallId"):
        proof.update(outcomeStatus="done", persistenceState="persisted")
        proof.pop("resultRef", None)
        if settlement_ref := row.get("settlementResultRef"):
            proof["resultRef"] = settlement_ref
            evidence.append({"type": "scan", "id": settlement_ref})
    terminal_failure = task_state == "failed"
    task = {
        "kind": "task", "text": label, "toolTask": proof,
        "status": "done" if task_state == "verified" else "abandoned" if terminal_failure else "pending", "evidence": evidence,
        "operationRef": None,
    }
    if (row["state"] in {"awaiting_approval", "executing", "readback_pending", "receipt_pending"}
            and task_state not in {"verified", "failed"}):
        task.update(status="in_progress", operationRef={key: row[key] for key in _OPERATION_FIELDS if row.get(key)})
    return task


def bind_goal_acceptance(graph, records, *, todo_items=None):
    """Apply receipts already validated and scoped by the goal owner."""
    from agent_handoff_graph import handoff_view, project_requirement_tasks

    acceptance = {row["goalId"]: dict(row) for row in records if isinstance(row.get("goalId"), str)
                  and isinstance(row.get("messageId"), str) and isinstance(row.get("receiptId"), str)}
    nodes = graph["nodes"]
    if any(node.get("userRequirement") for node in nodes.values()) and handoff_view(
        project_requirement_tasks(graph, todo_items), todo_items,
    ).get("uncoveredRequirementIds"):
        for node_id, node in nodes.items():
            if "goalAcceptance" in node:
                nodes[node_id] = {key: value for key, value in node.items() if key != "goalAcceptance"}
        return graph
    for node_id, node in nodes.items():
        record = acceptance.get(node_id)
        if (node["kind"] != "goal" or node.get("userRequirement") or not record
                or {"type": "message", "id": record["messageId"]} not in node.get("evidence", ())):
            continue
        nodes[node_id] = {**node, "goalAcceptance": record}
    return graph


def registered_goal_nodes(task_inputs, bindings):
    sources = {row["id"]: row for row in task_inputs if row["source"] == "user"}
    return {row["goalId"]: {"kind": "goal", "text": source.get("sourceText", source["text"]),
                            "goalSourceId": source["id"],
                            "evidence": [{"type": "message", "id": source["id"]}]}
            for row in bindings if (source := sources.get(row.get("messageId")))}


def _correction_task(failure, correction, previous):
    page = correction.get("resultPage") or {}
    status = page.get("status") or correction.get("resultStatus")
    reason = page.get("reason")
    scope_tool = (page.get("rescanScope") or {}).get("tool")
    if status == "needs_rescan":
        text = "Refresh the expired retained result" + (f" using {scope_tool}" if scope_tool else "")
    elif status == "replaced":
        text = "Read the replacement reference returned by the corrected result reader"
    elif correction.get("outcomeStatus") == "failed" or page.get("ok") is False:
        text = "Resolve the returned failure from the corrective tool call"
    else:
        text = "Corrected tool call completed"
    if reason:
        text += f" ({reason})"
    evidence = [{"type": "receipt", "id": row["callId"]} for row in (failure, correction)]
    if correction.get("resultRef"):
        evidence.append({"type": "scan", "id": correction["resultRef"]})
    selector = correction.get("correctedSelector") or {}
    if selector.get("messageId"):
        evidence.append({"type": "message", "id": selector["messageId"]})
    ready = (status in {"needs_rescan", "replaced"} or correction.get("outcomeStatus") == "failed" or page.get("ok") is False
             or bool(correction.get("scopeId") and _tool_states(correction)[0] != "verified"))
    same_receipt = previous.get("correctionReceiptId") == correction["callId"]
    scoped = _tool_task(correction) if _scoped_tool_row(correction) else {}
    return {
        **scoped,
        "kind": "task", "status": "in_progress" if scoped.get("operationRef") else "pending" if ready else "done",
        "text": previous["text"] if same_receipt else text,
        "correctionOriginCallId": failure["callId"],
        "correctionReceiptId": correction["callId"],
        "hostCorrection": True,
        **({"operationRef": scoped.get("operationRef")} if previous.get("operationRef") or scoped else {}),
        "correctionResult": page or correction.get("correctiveReadback") or None,
        **({"requestedSelector": selector} if selector else {}),
        "evidence": evidence,
    }


def _short_user_reply(text, limit=200):
    if len(text) <= limit:
        return text
    return text[:limit - 1] + "…"


def _user_reply_text(question, answer):
    answer = _short_user_reply(" ".join(answer.split()), 100)
    question = _short_user_reply(" ".join(question.split()), 181 - len(answer))
    return f"Question: {question}\nAnswer: {answer}"


def source_nodes(task_inputs, operations, prior=None, *, live_call_ids=None):
    nodes = {}
    prior = prior or {}
    old_nodes = prior.get("nodes", {})
    previous_operations = source_tasks(prior)
    scope_tasks = {proof["scopeId"]: node_id for node_id, node in old_nodes.items()
                   if (proof := node.get("toolTask")) and proof.get("scopeId")}
    for row in task_inputs:
        if row["source"] != "user":
            continue
        references = [ref for ref in row.get("references", ()) if isinstance(ref, Mapping)
                      and isinstance(ref.get("id"), str) and isinstance(ref.get("text"), str) and ref["text"].strip()]
        if not references:
            continue
        reply_id = row["id"]
        # Keep the graph readable and bounded.  The message ID and archive
        # evidence remain exact, so the full question/answer is still
        # recoverable from the existing message archive.
        reply_text = _user_reply_text(" ".join(ref["text"] for ref in references), row.get("verbatimText", row["text"]))
        nodes[_node_id("user-reply", reply_id)] = {
            "kind": "decision", "text": reply_text,
            "userReplyId": reply_id,
            "evidence": [{"type": "message", "id": reply_id},
                         *({"type": "message", "id": ref["id"]} for ref in references)],
        }
    for node_id, old in old_nodes.items():
        if old.get("userReplyId") and node_id not in nodes and len(old["text"]) > 200:
            question, _, answer = old["text"].partition("\nUser answer:\n")
            nodes[node_id] = {**old, "text": _user_reply_text(
                question.removeprefix("Referenced question or proposal:\n"), answer)}
    paired_calls = set()
    for failure, correction in correction_pairs(operations):
        failure_call, corrected_call = operation_key(failure), operation_key(correction)
        node_id = (previous_operations.get(failure_call) or previous_operations.get(corrected_call)
                   or _node_id("correction", node_identity(failure, failure["callId"])))
        previous = nodes.get(node_id, old_nodes.get(node_id, {}))
        nodes[node_id] = _correction_task(failure, correction, previous)
        previous_operations.update({failure_call: node_id, corrected_call: node_id})
        paired_calls.update((failure_call, corrected_call))
    siblings = Counter((row["callId"], row["scopeId"]) for row in operations
                       if row.get("stepId") and row.get("scopeId") and not row.get("sourceOrigin"))
    for row in operations:
        kind, identity = row.get("kind"), row.get("id")
        key = operation_key(row)
        if (key in paired_calls or kind not in {"execution", "preview", "receipt"}
                or not isinstance(identity, str) or not identity):
            continue
        if _scoped_tool_row(row):
            scope = row["scopeId"]
            node_id = previous_operations.get(operation_key(row.get("sourceOrigin") or row))
            if not node_id and siblings[row["callId"], scope] > 1:
                node_id = _node_id("tool-task", node_identity(row, scope))
            if not node_id:
                node_id = scope_tasks.get(scope) or _node_id("tool-task", scope)
            scope_tasks[scope] = node_id
            previous_operations[key] = node_id
            previous = nodes.get(node_id, old_nodes.get(node_id, {}))
            task = _tool_task(row)
            # An unsuccessful repeat does not undo an already verified outcome.
            fresh_coverage = row.get("sourceRead") and row.get("outcomeStatus") == "ok"
            if fresh_coverage or task["status"] == "done" or previous.get("toolTask", {}).get("state") != "verified":
                nodes[node_id] = task
            continue
        node_id = previous_operations.get(key) or _node_id("operation", node_identity(row, f"{kind}:{identity}"))
        state = row.get("state")
        task_state, _ = _tool_states(row)
        if task_state == "failed":
            state = "failed"
        elif task_state == "interrupted" and not any(row.get(key) in (live_call_ids or ()) for key in _OPERATION_HANDLES):
            state = "failed"
        elif node_id in old_nodes and state == "receipt_pending" and task_state == "verified":
            state = "done"
        if state == "done" and node_id not in old_nodes and task_state != "verified":
            continue
        operation = {key: row[key] for key in _OPERATION_FIELDS if key in row}
        operation["state"] = state
        operation = {key: value for key, value in operation.items() if isinstance(value, str) or key == "stepIds"}
        evidence = [{"type": kind, "id": identity}]
        if row.get("settlementCallId"):
            evidence.append({"type": "receipt", "id": row["settlementCallId"]})
        status = {"done": "done", "failed": "abandoned"}.get(state, "in_progress")
        if status == "done" and row.get("operationKind") and task_state != "verified":
            status = "pending"
        nodes[node_id] = {
            "kind": "task", "status": status,
            "text": row.get("text") or row.get("tool") or "Recover outstanding tool operation",
            "operationRef": operation, "evidence": evidence,
        }
    if live_call_ids is not None and old_nodes:
        live = set(live_call_ids)
        for node_id, old in old_nodes.items():
            if node_id in nodes or not node_id.startswith(("operation-", "tool-task-")):
                continue
            operation, tool_task = old.get("operationRef") or {}, old.get("toolTask") or {}
            if not (old.get("status") == "in_progress"
                    or old.get("status") == "pending" and tool_task.get("state") == "failed"):
                continue
            if any(source.get(key) in live for source in (operation, tool_task) for key in _OPERATION_HANDLES):
                continue
            nodes[node_id] = {**old, "status": "abandoned", "operationRef": None}
    return nodes


def source_attempt_edits(nodes, operations):
    task_by_call = source_tasks({"nodes": nodes})
    scope_tasks = {proof["scopeId"]: node_id for node_id, node in nodes.items()
                   if (proof := node.get("toolTask")) and proof.get("scopeId")}
    attempts = {}
    edges = []

    def add_attempt(row, task_id, status, reason):
        call_id = row["callId"]
        node_id = _node_id("attempt", node_identity(row, call_id))
        evidence = [{"type": "receipt", "id": call_id}]
        if row.get("resultRef"):
            evidence.append({"type": "scan", "id": row["resultRef"]})
        selector = row.get("correctedSelector") or {}
        if selector.get("messageId"):
            evidence.append({"type": "message", "id": selector["messageId"]})
        scoped = _scoped_tool_row(row) or row.get("stepId") or row.get("stepIds")
        attempts[node_id] = {"kind": "attempt", "status": status, "reason": reason,
                             "text": row.get("tool") or "Tool call", "evidence": evidence,
                             "attemptReceiptId": call_id,
                             **({"toolAttempt": _tool_fields(row)} if scoped else {}),
                             **({"attemptActionId": row["actionId"]} if row.get("actionId") else {}),
                             **({"requestedSelector": selector} if selector else {}),
                             **({"resultPage": row["resultPage"]} if row.get("resultPage") else {})}
        edges.append([node_id, "attempt_of", task_id])
        return node_id

    for failure, correction in correction_pairs(operations):
        failed_call, corrected_call = operation_key(failure), operation_key(correction)
        task_id = task_by_call.get(failed_call) or task_by_call.get(corrected_call)
        if not task_id:
            continue
        task_by_call.update({failed_call: task_id, corrected_call: task_id})
        failure_reason = failure.get("failureReason") or "The executor returned a failed outcome."
        failed_id = add_attempt(failure, task_id, "failure", failure_reason)
        page = correction.get("resultPage") or {}
        returned = page.get("status") or correction.get("resultStatus")
        failed = correction.get("outcomeStatus") == "failed" or page.get("ok") is False
        note = (f"The corrected call returned {returned}." if returned
                else "The corrected call failed." if failed else "The corrected call completed.")
        corrected_status = _tool_states(correction)[1] if correction.get("scopeId") else "failure" if failed else "success"
        corrected_id = add_attempt(correction, task_id, corrected_status, note)
        edges.append([failed_id, "replaced_by", corrected_id, "Corrected the reported tool call failure: " + failure_reason])
    for row in operations:
        if _scoped_tool_row(row):
            call_id = row["callId"]
            task_id = task_by_call.get(operation_key(row)) or scope_tasks.get(row["scopeId"])
            attempt_id = _node_id("attempt", node_identity(row, call_id))
            if task_id in nodes and attempt_id not in attempts:
                task_state, attempt_state = _tool_states(row)
                attempts[attempt_id] = {
                    "kind": "attempt", "text": row["tool"], "status": attempt_state,
                    "reason": row.get("failureReason") or task_state.replace("_", " "),
                    "toolAttempt": {key: value for key, value in _tool_fields(row).items()
                                    if key not in {"callId", "scopeId", "selectors", "tool", "operationKind"}},
                    "attemptReceiptId": call_id, "evidence": _tool_evidence(row),
                }
                edges.append([attempt_id, "attempt_of", task_id])
            continue
        if (row.get("outcomeStatus") == "failed" and row.get("failureReason") and operation_key(row) in task_by_call
                and _node_id("attempt", node_identity(row, row["callId"])) not in attempts):
            add_attempt(row, task_by_call[operation_key(row)], "failure", row["failureReason"])
    return {"nodes": attempts, "edges": edges}


def package_preflight_edits(rows):
    nodes = {}
    for row in rows:
        proof = row.get("packagePreflight")
        if not isinstance(proof, Mapping) or not proof.get("scopeKey") or not row.get("callId"):
            continue
        label = proof["packageName"]
        if proof.get("selectedPrefab"):
            label += " / " + proof["selectedPrefab"]
        state = "ready for import" if proof["ready"] else "blocking import issues found"
        evidence = [{"type": "receipt", "id": row["callId"]}]
        if proof.get("resultRef"):
            evidence.append({"type": "scan", "id": proof["resultRef"]})
        nodes[_node_id("package-preflight", proof["scopeKey"])] = {
            "kind": "task", "status": "done", "text": f"Import preflight: {label} ({state}).",
            "packagePreflight": dict(proof), "evidence": evidence,
        }
    return {"nodes": nodes, "edges": []}
