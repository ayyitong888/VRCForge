"""Compact settled receipts while retaining the original scoped reader."""
from __future__ import annotations

import json

from backend.common.values import ensure_dict
from credential_redaction import redact_credential_text
from unity_read_input_schemas import PROGRESS_MUTATION_SCHEMAS


def source_page_extent(progress):
    """Keep source coordinates ahead of large bodies. The callable route stays in the receipt."""
    if type(progress.get("hasMore")) is not bool:
        return {}
    return {key: value for key, value in progress.items()
            if key not in {"nextRequest", "nextCursor"} and type(value) is int and value >= 0}


def native_metadata(step, sanitize):
    result = ensure_dict(step.get("result"))
    if result.get("code") == "planner_invalid_response":
        fields = {"isError": True, "admissionError": sanitize(result.get("summary"), 600),
                  "code": result["code"], "toolRoutingStarted": False}
        if step.get("argumentValidation") and "inputSchema" in result:
            fields["inputSchema"] = result["inputSchema"]
        return fields
    return {"progressDelta": step["progressDelta"]} if "progressDelta" in step else {}


def progress_summary(step):
    result = ensure_dict(step.get("result"))
    if (step.get("tool") not in PROGRESS_MUTATION_SCHEMAS
            or result.get("readbackVerified") is not True or result.get("ok") is not True
            or result.get("completionPending") or result.get("removedCompletionChecks")
            or ensure_dict(step.get("outcome")).get("status") != "ok"):
        return None
    if result.get("schema") == "vrcforge.agent_progress.v1":
        items = result["items"]
    elif isinstance(result.get("progress"), dict) and "progressId" in result["progress"]:
        items = [result["progress"]]
    else:
        return None
    descriptor = ensure_dict(step.get("modelInformationRead"))
    request = ensure_dict(descriptor.get("nextRequest"))
    if descriptor.get("source") != "owner_model" or not request:
        return None
    summary = {"readbackVerified": True, "todos": [
        {k: item[k] for k in ("progressId", "status", "title") if k in item} for item in items],
        "truncated": True, "scope": descriptor["scope"], "nextRequest": request}
    return redact_credential_text(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
