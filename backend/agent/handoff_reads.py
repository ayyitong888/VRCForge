"""Project corrected calls and archive inventory coverage from the owner's operation records."""

import json

from credential_redaction import redact_credential_text
from backend.compaction.operation_sources import operation_key


def corrective_readback(observation):
    """The native text reader appends its JSON evidence to the executor observation."""
    if observation.get("runtimeTool") != "vrcforge_read_text_file" or observation.get("outcome", {}).get("status") != "ok":
        return {}
    text = observation.get("observation")
    if not isinstance(text, str) or "; readEvidence=" not in text:
        return {}
    try:
        evidence = json.loads(text.partition("; readEvidence=")[2])
    except ValueError:
        return {}
    if not isinstance(evidence, dict) or evidence.get("authority") != "untrusted_tool_output":
        return {}
    if not isinstance(evidence.get("text"), str):
        return {}
    excerpt = redact_credential_text(evidence["text"])
    return {"text": excerpt[:240], "truncated": len(excerpt) > 240 or bool(
        evidence.get("sourceTruncated") or evidence.get("truncated"))}


def retire_corrected_readbacks(operations):
    """Use the native receipt order, including calls preceding this compaction."""
    latest = {}
    for row in reversed(operations.values()):
        scope = row.get("scopeId")
        if not scope or row.get("outcomeStatus") != "ok" or row.get("tool") != "vrcforge_read_text_file":
            continue
        if row.get("correctiveReadback") and scope in latest:
            row["correctiveReadback"] = {"supersededBy": latest[scope]}
        latest.setdefault(scope, row["callId"])


def archived_operation(archive, identity, message_id):
    entry = archive.get(message_id, {})
    if not isinstance(entry.get("text"), str):
        return {}
    try:
        document = json.loads(entry["text"])
    except ValueError:
        return {}
    if isinstance(document, dict) and document.get("id") == identity and isinstance(document.get("node"), dict):
        return document["node"]
    return {}


def _handoff_records(nodes, recent, archive):
    # A terminal task can be folded out of the graph. Its exact record remains
    # reachable through the bounded settled index (including revisioned IDs).
    yield from reversed(nodes.items())
    for row in reversed(recent):
        if row["id"] not in nodes:
            yield row["id"], archived_operation(archive, row["id"], row["messageId"])


def _source_fact(task, archive):
    from agent_handoff_operations import archived_package_selector_receipt

    origin = task.get("sourceOrigin") or task
    saved = archived_package_selector_receipt({"handoffArchive": archive}, origin["callId"], origin.get("stepId", ""))
    selectors = saved["sourceSelector"] if saved else task.get("selectors") or {}
    package = selectors.get("packagePath") or selectors.get("package_path")
    return {"sourceCallId": task["callId"], "sourceTool": task["tool"],
            **{key: task[key] for key in ("stepId", "stepIds") if task.get(key)},
            **({"packagePath": package} if isinstance(package, str) and len(package) <= 320
               and not any(marker in package for marker in ("{{", "[REDACTED", "<path redacted>")) else {}),
            **{k: task["sourceRead"][k] for k in ("status", "countUnit", "processedCount", "totalCount",
                                                  "remainingCount", "remainingAtLeast", "nextRequest")
               if k in task["sourceRead"]}}


def read_tail_operations(messages, handoff_payload):
    """Only receipts after the last handoff can advance its read positions."""
    from agent_handoff_operations import native_handoff_operations

    has_receipt = False
    for i in reversed(range(len(messages))):
        if messages[i].get("role") == "tool":
            has_receipt = True
        elif handoff_payload(messages[i]) is not None:
            return native_handoff_operations({"messages": messages[i + 1:]}) if has_receipt else ()
    return ()


def handoff_read_facts(graph, view, recent, archive, read_tail_operations):
    nodes = graph["nodes"]
    reads = {key: nodes[key]["toolTask"] for key in view.get("resumeReads", {})}
    corrections = {}
    # Updating a task in place does not move it after its older siblings.
    # Its newest attempt, however, is appended in receipt order.
    sources = {}
    order = {}
    for key, node in _handoff_records(nodes, recent, archive):
        task = node.get("toolTask") or {}
        if node.get("attemptReceiptId") and (attempt := node.get("toolAttempt")) and attempt.get("sourceRead"):
            order[operation_key(attempt, node["attemptReceiptId"])] = None
        if task.get("sourceRead") and task.get("outcomeStatus") in {"ok", "done"}:
            identity = operation_key(task)
            order[identity] = None
            sources[identity] = key, task
        if not node.get("hostCorrection") or len(corrections) == 4:
            continue
        origin, receipt = node.get("correctionOriginCallId"), node.get("correctionReceiptId")
        proof = node.get("toolTask") or {}
        if not (origin and receipt) or proof.get("callId", receipt) != receipt:
            continue
        if origin in corrections:
            continue
        result = node.get("correctionResult") or {}
        if result.get("supersededBy"):
            continue
        path = (proof.get("selectors") or {}).get("path")
        corrections[origin] = (proof.get("scopeId"), {
            "failedCallId": origin, "correctedCallId": receipt,
            **({"path": path} if isinstance(path, str) and len(path) <= 320 else {}),
            **{k: proof[k] for k in ("tool", "outcomeStatus", "resultRef") if proof.get(k)},
            **{k: result[k] for k in ("text", "truncated", "status", "resultRef") if k in result},
        })

    latest_call = next((identity[0] for identity in order if identity in sources), None)
    reads.update((key, task) for key, task in sources.values() if task["callId"] == latest_call)
    # A page read after the handoff supersedes exactly the cursor it consumed.
    # A fresh inspection of the same scope can also establish new coverage.
    if (reads or any(scope for scope, _ in corrections.values())) and (live_operations := read_tail_operations()):
        for row in live_operations:
            if row.get("outcomeStatus") not in {"ok", "done"}:
                continue
            for origin, (scope, fact) in list(corrections.items()):
                if scope and scope == row.get("scopeId") and row.get("callId") != fact["correctedCallId"]:
                    del corrections[origin]
            if row.get("sourceRead"):
                latest_call = row["callId"]
                for key, task in list(reads.items()):
                    request = task["sourceRead"].get("nextRequest")
                    consumed = (request and row["tool"] == request["tool"] and
                                row.get("sourceCursor") == request["arguments"]["archiveCursor"])
                    package = _source_fact(task, archive).get("packagePath")
                    row_package = (row.get("selectors") or {}).get("packagePath")
                    if not consumed and (row.get("sourceCursor") or (
                            row.get("scopeId") != task["scopeId"] and not (package and row_package == package))):
                        continue
                    reads[key] = {**row, "scopeId": task["scopeId"],
                                  "selectors": {"packagePath": row_package or package}}
    pending = {key: task for key, task in reads.items() if task["sourceRead"].get("nextRequest")}
    if pending or "resumeReads" in view:
        view["resumeReads"] = {key: task["sourceRead"]["nextRequest"] for key, task in pending.items()}
    pages = [_source_fact(task, archive) for task in list(pending.values())[-4:]]
    completed = [_source_fact(task, archive) for task in reads.values()
                 if task["callId"] == latest_call and task["sourceRead"].get("status") == "complete"]
    completed = [fact for fact in completed if fact.get("packagePath")][:4]
    return {**({"correctedAttempts": [fact for _, fact in corrections.values()]} if corrections else {}),
            **({"completedSourceReads": completed} if completed else {}),
            **({"unfinishedSourceReads": pages} if pages else {})}
