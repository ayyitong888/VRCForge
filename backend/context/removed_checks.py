"""Model-facing projection of removed, explicitly registered TODO checks."""
import json

from backend.common.values import ensure_dict
from credential_redaction import redact_credential_text
from planner_structured_tool_evidence import project_structured_tool_evidence


REMOVAL_RECEIPT_PREFIX = "removedChecks:"
_PROGRESS_WRITES = {"vrcforge_progress_update", "vrcforge_progress_replace", "vrcforge_progress_delete"}


def removed_check_page_root(step, pointer):
    root = step["result"]
    if (step.get("tool") not in _PROGRESS_WRITES or not isinstance(pointer, str)
            or pointer.split("/", 2)[:2] != ["", "removedCompletionChecks"]
            or not isinstance(root.get("removedCompletionChecks"), list)):
        return root
    # Only registered selectors receive a public paging name. Nested values still use the ordinary reader filters.
    rows = []
    for row in root["removedCompletionChecks"]:
        check = row["check"]
        if "arguments" in check:
            check = {**check, "expectedArguments": check["arguments"]}
            row = {**row, "check": check}
        rows.append(row)
    return {**root, "removedCompletionChecks": rows}


def historical_removed_check_text(step):
    result = ensure_dict(step.get("result"))
    if step.get("tool") not in _PROGRESS_WRITES or result.get("ok") is not True or not result.get("removedCompletionChecks"):
        return None
    rows = removed_check_page_root(step, "/removedCompletionChecks")["removedCompletionChecks"]
    # The generic projector hides raw tool arguments. Here expectedArguments holds the registered selectors.
    projection = project_structured_tool_evidence({"removedCompletionChecks": rows}, mode="runtimecomplete",
        sanitize_text=lambda value, limit, **kw: redact_credential_text(value))
    return json.dumps(projection["data"], ensure_ascii=False, separators=(",", ":"))


def removed_check_receipt(step):
    """Show old check identities and matched receipts even when the TODO table is gone."""
    result = ensure_dict(step.get("result"))
    removed = result.get("removedCompletionChecks")
    if (step.get("tool") not in _PROGRESS_WRITES
            or result.get("ok") is not True or not isinstance(removed, list) or not removed):
        return {}
    rows = []
    for row in removed[:4]:
        check = row["check"]
        shown = {k: row.get(k) for k in ("progressId", "instanceId", "title", "checkIndex", "evidenceRef")}
        truncated = False
        for k, v in shown.items():
            if isinstance(v, str):
                safe = redact_credential_text(v)
                shown[k] = safe[:120]
                truncated |= len(safe) > 120
        detail = {}
        for key, value in check.items():
            if isinstance(value, dict):
                projected = project_structured_tool_evidence(value, sanitize_text=lambda v, n:
                    redact_credential_text(str(v))[:n], max_chars=1500)
                visible = projected.get("data", {})
                encoded = json.dumps(visible, ensure_ascii=False, separators=(",", ":"))
                if len(encoded) > 320:
                    detail[key + "Preview"] = encoded[:320]
                    truncated = True
                else:
                    detail[key] = visible
                truncated |= bool(projected.get("truncated") or projected.get("redactedFields"))
            elif isinstance(value, str):
                detail[key] = redact_credential_text(value)[:160]
                truncated |= len(value) > 160
        shown["check"] = detail
        if change := row.get("scopeChange"):
            shown["scopeChange"] = {**change, "quote": redact_credential_text(change["quote"])}
        if truncated:
            shown["detailLimited"] = True
        rows.append(shown)
    summary = {"removedCompletionChecks": rows, "totalCount": len(removed), "omittedCount": len(removed) - len(rows)}
    if action := step.get("actionId"):
        summary["actionId"] = action
    if ref := ensure_dict(step.get("resultRead")).get("resultRef"):
        summary["currentTurnRead"] = {"resultRef": ref, "jsonPointer": "/removedCompletionChecks", "offset": 0}
        summary["selectorPageField"] = "check/expectedArguments"
        if action:
            summary["historyRead"] = {"receiptId": f"{REMOVAL_RECEIPT_PREFIX}{action}:{ref}"}
    return summary


def removal_control_text(step):
    receipt = removed_check_receipt(step)
    return "; removalReceipt=" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":")) if receipt else ""

def remember_removal(history, receipt):
    """Keep at most three historical read handles, without replaying their check details."""
    read = receipt.get("historyRead")
    if not read:
        return
    events = history.setdefault("events", [])
    if any(event["historyRead"] == read for event in events):
        return
    events.append({"removedCount": receipt["totalCount"], "historyRead": read})
    if len(events) > 3:
        del events[0]
        history["olderReceipts"] = {"historyQuery": "removedCompletionChecks"}
