"""Bind handoff tasks and attempts to the exact observation that produced them."""

import json

from backend.compaction.batch_history import history_key


def settled_receipts(history):
    for row in history:
        if row.observation:
            yield row, row.observation
        elif not row.batch and isinstance(row.receipt.get("status"), str):
            yield row, {key: row.receipt[key] for key in ("status", "outcome", "reason") if key in row.receipt}


def operation_key(row, call_id=None):
    return history_key(call_id or row.get("callId"), row.get("stepId", ""), row.get("stepIds", ()))


def node_identity(row, default):
    """Keep single-call node IDs stable. Only internal node keys need disambiguation."""
    if row.get("stepId") or row.get("stepIds"):
        return json.dumps([default, operation_key(row)], separators=(",", ":"))
    return default


def source_tasks(graph):
    nodes = graph.get("nodes", {})
    by_call = {}
    for node_id, node in nodes.items():
        if node.get("kind") != "task":
            continue
        for proof in (node.get("operationRef"), node.get("toolTask")):
            if proof and proof.get("callId"):
                by_call[operation_key(proof)] = node_id
                if proof.get("sourceOrigin"):
                    by_call[operation_key(proof["sourceOrigin"])] = node_id
        for name in ("correctionOriginCallId", "correctionReceiptId"):
            if call_id := node.get(name):
                by_call[history_key(call_id)] = node_id
    for source, relation, target, *_ in graph.get("edges", ()):
        attempt = nodes.get(source, {})
        if relation == "attempt_of" and (call_id := attempt.get("attemptReceiptId")):
            by_call.setdefault(operation_key(attempt.get("toolAttempt") or {}, call_id), target)
    return by_call


def correction_pairs(operations):
    """Pair an explicit correction with a unique earlier failed action."""
    seen = {}
    for row in operations:
        call_id, action_id = row.get("callId"), row.get("actionId")
        if not call_id or not action_id:
            continue
        candidates = seen.get(row.get("correctsActionId"), {})
        if len(candidates) == 1 and row.get("outcomeStatus") in {"ok", "failed"}:
            failure = next(iter(candidates.values()))
            if failure.get("outcomeStatus") == "failed" and failure["callId"] != call_id:
                yield failure, row
        seen.setdefault(action_id, {})[operation_key(row)] = row


def cursor_scope(request, call_id):
    """A cursor-only page still belongs to the request that named the source file."""
    origin = request.get("sourceOrigin") or {
        "callId": call_id, **({"stepId": request["stepId"]} if request.get("stepId") else {}),
    }
    return {"sourceOrigin": origin, **{key: request[key] for key in ("scopeId", "selectors") if key in request}}


def archive_scopes(prior_graph):
    """A compacted partial task may outlive the request that created its cursor."""
    scopes = {}
    for node in (prior_graph or {}).get("nodes", {}).values():
        task = node.get("toolTask") or {}
        request = (task.get("sourceRead") or {}).get("nextRequest") or {}
        cursor = (request.get("arguments") or {}).get("archiveCursor")
        if cursor and task.get("scopeId"):
            scopes[cursor] = cursor_scope(task, task["callId"])
    return scopes


def current_operations(operations, live_calls, prior_graph):
    """Archived inputs may settle a current job or provide the scope for a resumed page."""
    live_calls.update(row["callId"] for row in operations
                      if (row.get("correctiveReadback") or {}).get("supersededBy") in live_calls)
    prior = {operation_key(proof) for key, node in (prior_graph or {}).get("nodes", {}).items()
             if key.startswith(("operation-", "tool-task-")) and node.get("status") == "in_progress"
             for proof in (node.get("operationRef") or {}, node.get("toolTask") or {}) if proof.get("callId")}
    corrections = {row["correctsActionId"] for row in operations
                   if row.get("correctsActionId") and row["callId"] in live_calls}
    current = [row for row in operations if row["callId"] in live_calls
               or (row.get("operationKind") == "write" and row.get("jobStatusReceipt") and (
                   row["state"] in {"executing", "readback_pending"}
                   or row["jobStatusReceipt"].get("statusCallId") in live_calls
               ))
               or row.get("settlementCallId") in live_calls
               or (operation_key(row) in prior and row["state"] in {"done", "failed"})
               or row.get("actionId") in corrections
               or any(row.get(key) in live_calls for key in ("jobId", "executionId", "checkpointId", "approvalId"))]
    updated = {operation_key(row) for row in current}
    for row in operations:
        if row.get("nextAction") and operation_key(row) not in updated and row["state"] in {
            "executing", "readback_pending", "receipt_pending", "unknown", "partial",
        }:
            current.append({key: row[key] for key in ("callId", "stepId", "stepIds", "tool", "state", "nextAction")
                            if key in row})
    return current
