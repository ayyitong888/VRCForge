"""Project corrected calls and pending archive reads from the owner's operation records."""

import json

from credential_redaction import redact_credential_text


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


def _correction_records(nodes, recent, archive):
    # A terminal task can be folded out of the graph. Its exact record remains
    # reachable through the bounded settled index (including revisioned IDs).
    for node in reversed(nodes.values()):
        if node.get("hostCorrection") and node.get("correctionReceiptId"):
            yield node
    for row in reversed(recent):
        node = archived_operation(archive, row["id"], row["messageId"])
        if node.get("hostCorrection"):
            yield node


def handoff_read_facts(graph, view, recent, archive, read_tail_operations):
    nodes = graph["nodes"]
    reads = {key: nodes[key]["toolTask"] for key in view.get("resumeReads", {})}
    corrections = {}
    for node in _correction_records(nodes, recent, archive):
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
        if len(corrections) == 4:
            break

    # A page read after the handoff supersedes exactly the cursor it consumed.
    # A fresh inspection of the same scope can also establish new coverage.
    if (reads or any(scope for scope, _ in corrections.values())) and (live_operations := read_tail_operations()):
        for row in live_operations:
            if row.get("outcomeStatus") not in {"ok", "done"}:
                continue
            for origin, (scope, fact) in list(corrections.items()):
                if scope and scope == row.get("scopeId") and row.get("callId") != fact["correctedCallId"]:
                    del corrections[origin]
            if coverage := row.get("sourceRead"):
                for key, task in list(reads.items()):
                    request = task["sourceRead"]["nextRequest"]
                    consumed = (row["tool"] == request["tool"] and
                                row.get("sourceCursor") == request["arguments"]["archiveCursor"])
                    if not consumed and row.get("scopeId") != task["scopeId"]:
                        continue
                    if coverage.get("status") == "partial" and coverage.get("nextRequest"):
                        reads[key] = {**task, "tool": row["tool"], "callId": row["callId"], "sourceRead": coverage}
                    else:
                        del reads[key]
        if "resumeReads" in view:
            view["resumeReads"] = {key: task["sourceRead"]["nextRequest"] for key, task in reads.items()}
    pages = []
    for task in list(reads.values())[-4:]:
        coverage = task["sourceRead"]
        selectors = task.get("selectors") or {}
        package = selectors.get("packagePath") or selectors.get("package_path")
        pages.append({"sourceCallId": task["callId"], "sourceTool": task["tool"],
                      **({"packagePath": package} if isinstance(package, str) and len(package) <= 320 else {}),
                      **{k: coverage[k] for k in ("status", "countUnit", "processedCount", "totalCount",
                                                  "remainingCount", "remainingAtLeast", "nextRequest") if k in coverage}})
    return {**({"correctedAttempts": [fact for _, fact in corrections.values()]} if corrections else {}),
            **({"unfinishedSourceReads": pages} if pages else {})}
