from __future__ import annotations

import json
import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from typing import Mapping

from agent_completion_verifier import _normalize_diagnostics
from agent_tool_result_contract import _views
from backend.agent import contracts as turn_contracts
from backend.common import redaction, values
from backend.common.values import ensure_dict
from backend.context.removed_checks import removal_control_text
from backend.tools import contracts as tool_contracts
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING
from external_tool_result_contract import OPERATION_PROGRESS_FIELDS
from tool_usage_contract import tool_usage_description


@dataclass(frozen=True)
class RuntimePlannerDesktopObservation:
    summarize_action_result: Callable[[object], str]


def model_source_completeness(step: Mapping[str, object]) -> list[dict[str, object]]:
    """Keep producer coverage facts ahead of data, separate from page cursors.

    Missing flags are unknown, not evidence of completeness. Only declared
    boolean/integer control fields and explicit null next offsets leave this boundary; arbitrary summary
    content still goes through the ordinary owner projection and reader.
    """
    result = step.get("result")
    if not isinstance(result, Mapping):
        return []
    if step.get("tool") == "vrcforge_read_tool_result" and "lookup" in result:
        return []  # Match pagination does not describe source completeness.
    scopes = [("", result)] + [
        ("/" + name, result[name])
        for name in ("summary", "recognitionCoverage", "coverage", "paging")
        if isinstance(result.get(name), Mapping)
    ]
    keys = ("truncated", "captureComplete", "menuTraversalComplete",
            "candidateEnumerationComplete", "generalTopologyComplete",
            "missingMatchProvesAbsence", "hasMore", "itemCount", "totalItems",
            "skipped_resource_limit", "totalDiscoveredClips", "scannedClipCount",
            "totalBindingCount", "matchedBindingCount", "returnedBindingCount",
            "returnedKeyCount", "keyDetailsOmitted", "allSelectedDetailsReturned",
            "clipOffset", "bindingOffset", "nextBindingOffset", "nextClipOffset")
    nullable_offsets = ("nextBindingOffset", "nextClipOffset")
    return [{"jsonPointer": pointer, "facts": facts}
            for pointer, fields in scopes
            if (facts := {key: fields[key] for key in keys
                          if type(fields.get(key)) in (bool, int)
                          or (key in nullable_offsets and key in fields and fields[key] is None)})]


def runtime_operation_state(observe: Mapping[str, object]) -> dict[str, object]:
    from agent_general_no_progress import LOOP_REMINDER

    mode = ensure_dict(observe.get("runtime")).get("executionMode")
    choice = ensure_dict(observe.get("checkpointChoice")).get("mode")
    pending = ensure_dict(observe.get("approvalQueue")).get("ownedPending")
    return {
        "checkpointChoice": {"mode": choice if choice in ("skip", "require") else "require"},
        **({"executionMode": mode} if mode in ("approval", "auto", "roslyn_full_auto") else {}),
        **({"toolLoopReminder": LOOP_REMINDER} if observe.get("toolLoopDetected") is True else {}),
        **({"pendingApprovals": pending} if isinstance(pending, list) and pending else {}),
    }


RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_FIELDS = 8


# Planner observations are a compact semantic hand-off, not a raw tool dump.
# Keep the complete model-visible observation under the contract's 600-char
# ceiling; individual fields use the same ceiling so one oversized summary
# cannot consume the entire prompt budget before the final join/truncation.
RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_CHARS = 600
RUNTIME_PLANNER_CAUSAL_OBSERVATION_MAX_CHARS = 6_000
RUNTIME_PLANNER_TOOL_INDEX_OBSERVATION_MAX_CHARS = 8_000
RUNTIME_PLANNER_TOOL_OBSERVATION_TEXT_MAX_CHARS = 600
RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_DEPTH = 2
RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_ITEMS = 12
RUNTIME_VISION_ANALYSIS_MAX_CHARS = 4_000
_PLANNER_TOOL_OBSERVATION_TEXT_FIELDS = {
    "summary",
    "resultsummary",
    "stdoutsummary",
    "stderrsummary",
    "summarytext",
    "message",
    "notice",
}
_PLANNER_TOOL_OBSERVATION_SCALAR_FIELDS = {
    "status",
    "code",
    "schema",
    "success",
    "warnings",
    "actionid",
    "taskid",
    "runid",
    "operationid",
    "jobid",
}
_PLANNER_TOOL_OBSERVATION_FIELD_ORDER = (
    "notice",
    "warnings",
    "stderrsummary",
    "stdoutsummary",
    "resultsummary",
    "summary",
    "summarytext",
    "message",
    "success",
    "status",
    "code",
    "schema",
    "actionid",
    "taskid",
    "runid",
    "operationid",
    "jobid",
)
_PLANNER_TOOL_OBSERVATION_DISPLAY_KEYS = {
    "summary": "summary",
    "resultsummary": "resultSummary",
    "summarytext": "summaryText",
    "stdoutsummary": "stdoutSummary",
    "stderrsummary": "stderrSummary",
    "message": "message",
    "notice": "notice",
    "warnings": "warnings",
    "success": "success",
    "status": "status",
    "code": "code",
    "schema": "schema",
    "actionid": "actionId",
    "taskid": "taskId",
    "runid": "runId",
    "operationid": "operationId",
    "jobid": "jobId",
}
_PLANNER_TOOL_OBSERVATION_EXCLUDED_FIELDS = {
    "payload",
    "data",
    "result",
    "raw",
    "stdout",
    "stderr",
    "output",
    "outputs",
    "content",
    "body",
    "details",
    "traceback",
    "stack",
    "arguments",
    "params",
    "parameters",
    "attachments",
}


def model_object_field(
    payload: Mapping[str, object],
    *names: str,
) -> tuple[dict[str, object], bool]:
    """Read an optional JSON object field without coercing invalid model output."""

    selected: dict[str, object] | None = None
    for name in names:
        if name not in payload:
            continue
        value = payload[name]
        if not isinstance(value, dict):
            return {}, False
        if selected is None:
            selected = dict(value)
    return selected or {}, True


def latest_loop_step_needs_model_correction(
    loop_state: list[dict[str, object]],
) -> bool:
    """Return whether any observed failure still lacks a matching correction."""

    resolved_action_ids: set[str] = set()
    for step in reversed(loop_state):
        if not isinstance(step, dict) or not str(step.get("tool") or "").strip():
            continue
        outcome = ensure_dict(step.get("outcome"))
        status = str(outcome.get("status") or step.get("status") or "").strip().lower()
        action_id = str(step.get("actionId") or "").strip()
        if status in {
            "failed",
            "needs_user_action",
            "awaiting_approval",
            "not_executed",
            "denied",
            "partial",
            "unknown",
            "rollback_failed",
        }:
            if not action_id or action_id not in resolved_action_ids:
                return True
            continue
        if status in {"ok", "done", "empty", "truncated", "completed", "executed", "applied"} and action_id:
            resolved_action_ids.add(action_id)
            corrected_action_id = str(step.get("correctionForActionId") or "").strip()
            if corrected_action_id:
                resolved_action_ids.add(corrected_action_id)
    return False


def managed_multi_capture_receipt(
    loop_state: list[dict[str, object]],
) -> str:
    """Read only a Runtime-owned capture or exact transient retry capability."""

    successful_statuses = {"applied", "completed", "executed", "ok", "done", "pass"}
    for step in reversed(loop_state):
        if not isinstance(step, Mapping):
            continue
        tool = str(step.get("tool") or "").strip()
        result = ensure_dict(step.get("result"))
        if tool == "vrcforge_vision_audit_multi":
            if (str(step.get("actionId") or "").startswith("planner_validation_")
                    and result.get("code") == "planner_invalid_response"):
                # Host schema validation rejected this proposal before dispatch.
                continue
            if (result.get("captureReceiptConsumed") is False
                    and result.get("failurePhase") == "argument_validation"):
                # The owning handler rejected arguments before consuming evidence.
                continue
            retry_receipt = str(result.get("captureReceipt") or "").strip()
            if (
                retry_receipt
                and len(retry_receipt) <= 256
                and result.get("retryable") is True
                and result.get("retainImages") is True
            ):
                return retry_receipt
            # The prior capture receipt was already consumed by this audit.
            # A permanent rejection or malformed result must not fall through
            # and replay that stale one-time capability.
            return ""
        if tool != "vrcforge_capture_multi_screenshot":
            continue
        outcome = ensure_dict(step.get("outcome"))
        status = str(outcome.get("status") or step.get("status") or "").strip().lower()
        if status not in successful_statuses:
            continue
        receipt = str(result.get("captureReceipt") or "").strip()
        if receipt and len(receipt) <= 256:
            return receipt
    return ""


def managed_multi_visual_audit_consumed_without_retry(
    loop_state: list[dict[str, object]],
) -> bool:
    """Return true after an audit consumed the capture without a retry receipt."""

    for step in reversed(loop_state):
        if not isinstance(step, Mapping):
            continue
        tool = str(step.get("tool") or "").strip()
        if tool == "vrcforge_vision_audit_multi":
            result = ensure_dict(step.get("result"))
            if result.get("overallStatus") == "inconclusive":
                return False
            if (str(step.get("actionId") or "").startswith("planner_validation_")
                    and result.get("code") == "planner_invalid_response"):
                continue
            if (result.get("captureReceiptConsumed") is False
                    and result.get("failurePhase") == "argument_validation"):
                continue
            return not bool(
                str(result.get("captureReceipt") or "").strip()
                and result.get("retryable") is True
                and result.get("retainImages") is True
            )
        if tool == "vrcforge_capture_multi_screenshot":
            return False
    return False


def normalize_skill_id(value: str) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9_.-]+", "-", text)
    text = re.sub(r"-+", "-", text).strip("-._")
    return text


def normalize_exposure_layer(value: object) -> str:
    layer = str(value or EXPOSURE_LAYER_PLANNING).strip().lower()
    if layer not in {EXPOSURE_LAYER_PLANNING, EXPOSURE_LAYER_EXECUTION}:
        raise turn_contracts.RuntimePlannerError("exposureLayer must be planning or execution.", status_code=400)
    return layer


def planner_tool_usage_description(name: str, summary: str, *, write: bool) -> str:
    """Preserve the complete registered usage contract in every planner lane."""

    return tool_usage_description(name, summary, write=write)


def summarize_params(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(key): summarize_value(key, item) for key, item in value.items()}
    return {"value": summarize_value("value", value)}


def summarize_value(key: object, value: object) -> object:
    if isinstance(value, dict):
        return {"type": "object", "keys": sorted(str(item) for item in value.keys())[:20], "keyCount": len(value)}
    if isinstance(value, list):
        return {"type": "list", "count": len(value)}
    if isinstance(value, str):
        if len(value) > 140:
            return value[:137] + "..."
        return value
    return value


def _normalize_planner_tool_observation_key(key: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).strip().lower())


def _planner_tool_observation_count_key_allowed(key: str) -> bool:
    text = str(key).strip()
    return bool(
        text.lower() == "count"
        or re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,58}Count", text)
        or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,58}(?:_count|-count)", text, re.IGNORECASE)
    )


def _planner_tool_observation_candidates(value: dict[object, object]) -> list[tuple[str, object]]:
    """Return preferred semantic fields first without retaining arbitrary keys."""
    preferred: dict[str, tuple[str, object]] = {}
    counts: list[tuple[str, object]] = []
    for raw_key, raw_value in value.items():
        key = str(raw_key)
        lowered = _normalize_planner_tool_observation_key(key)
        if lowered in _PLANNER_TOOL_OBSERVATION_EXCLUDED_FIELDS:
            continue
        if lowered in _PLANNER_TOOL_OBSERVATION_TEXT_FIELDS or lowered in _PLANNER_TOOL_OBSERVATION_SCALAR_FIELDS:
            preferred.setdefault(
                lowered,
                (_PLANNER_TOOL_OBSERVATION_DISPLAY_KEYS[lowered], raw_value),
            )
        elif _planner_tool_observation_count_key_allowed(key) and len(counts) < RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_ITEMS:
            counts.append((key, raw_value))
    ordered = [preferred[key] for key in _PLANNER_TOOL_OBSERVATION_FIELD_ORDER if key in preferred]
    return ordered + counts


def sanitize_planner_observation_text(value: object, limit: int | None = RUNTIME_PLANNER_TOOL_OBSERVATION_TEXT_MAX_CHARS, *, preserve_whitespace: bool = False, preserve_urls: bool = False, preserve_paths: bool = False) -> str:
    """Format local observations without redacting paths or executable values."""
    text = "" if value is None else str(value)
    if limit is None:
        return text if preserve_whitespace else " ".join(text.split())
    return text[:limit] if preserve_whitespace else values.summarize_text(text, limit)


def runtime_attachment_context_lines(attachments: object) -> list[str]:
    lines = []
    for attachment in values.ensure_list(attachments):
        if not isinstance(attachment, dict):
            continue
        name = sanitize_planner_observation_text(attachment.get("name") or "attachment", None)
        kind = str(attachment.get("payloadKind") or "metadata")
        if attachment.get("text"):
            text = sanitize_planner_observation_text(attachment["text"], None, preserve_whitespace=True)
            lines.append(f"- {name} (text): {text}")
        elif kind == "vault_file":
            lines.append(
                f"- {name} (vault_file, {attachment.get('type') or 'file'}, {attachment.get('size') or 0} bytes, "
                f"payloadHash {attachment.get('payloadHash') or 'unknown'}): stored locally, never sent to the model. "
                "Use inspect_chat_attachment to list or read it."
            )
        else:
            vault_copy = str(attachment.get("vaultPayloadHash") or "").strip()
            vault_note = (
                f", vault copy payloadHash {vault_copy}; use inspect_chat_attachment"
                if vault_copy else ""
            )
            lines.append(f"- {name} ({kind}, {attachment.get('type') or 'file'}, {attachment.get('size') or 0} bytes{vault_note})")
    return lines


def _sanitize_complete_planner_value(value: object) -> object:
    """Serialize complete local causal evidence without rewriting its values."""
    if isinstance(value, tuple):
        value = redaction.copy_planner_value(list(value))
    if isinstance(value, dict):
        return {sanitize_planner_observation_text(key, None): _sanitize_complete_planner_value(item)
                for key, item in value.items()}
    if isinstance(value, list):
        return [_sanitize_complete_planner_value(item) for item in value]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return sanitize_planner_observation_text(value, None, preserve_whitespace=True)


def planner_read_output_evidence(tool: str, result: dict[str, object]) -> dict[str, object]:
    """Bound actual read data separately from short status prose; never grant authority."""
    evidence: dict[str, object] = {
        "authority": "untrusted_tool_output",
        "sourceTruncated": result.get("truncated") is True,
        "truncated": result.get("truncated") is True,
    }
    omitted_chars = 0
    web_evidence = tool in {"vrcforge_web_fetch", "vrcforge_web_search", "vrcforge_browser"}

    def content(value: object, limit: int = 4000) -> str:
        original = str(value or "")
        return sanitize_planner_observation_text(original, None, preserve_whitespace=True, preserve_urls=web_evidence)

    def source(value: object, root: object = "") -> str:
        # A local path is an executable selector, not an export-safe label.
        return str(value or "")

    def web_url(value: object) -> str:
        nonlocal omitted_chars
        original = str(value or "")
        safe = sanitize_planner_observation_text(original, None, preserve_whitespace=True, preserve_urls=True)
        if not re.fullmatch(r'https?://[^\s<>"\']+', safe, flags=re.IGNORECASE):
            omitted_chars += len(original)
            return ""
        return safe

    if result.get("documentType") == "pdf" and tool in {
        "vrcforge_web_fetch", "vrcforge_read_text_file", "vrcforge_inspect_chat_attachment",
    }:
        evidence.update({
            "documentType": "pdf",
            "source": web_url(result.get("source")) if web_evidence else source(result.get("source")),
            "pageCount": result.get("pageCount"),
            "hasMore": result.get("hasMore") is True,
        })
        request = ensure_dict(result.get("nextRequest"))
        if request.get("tool") == tool:
            arguments = ensure_dict(request.get("arguments"))
            evidence["nextRequest"] = {"tool": tool, "arguments": {
                key: web_url(value) if key == "url" else value
                for key, value in arguments.items() if key in {
                    "path", "projectPath", "url", "payloadHash", "timeout", "maxBytes", "maxPages",
                    "startPage", "pageTextOffset", "renderScannedPages",
                } and type(value) in {int, float, str, bool}
            }}
        evidence["pages"] = [
            {**{key: page[key] for key in (
                "page", "needsVisual", "textOffset", "textContinues", "imageUri", "visualUnavailable",
            ) if key in page}, "text": content(page.get("text"))}
            for page in values.ensure_list(result.get("pages")) if isinstance(page, dict)
        ]
        return evidence

    if tool == "vrcforge_browser" and isinstance(result.get("snapshot"), str):
        evidence["snapshot"] = content(result["snapshot"])
        if type(result.get("nextOffset")) is int:
            evidence["nextOffset"] = result["nextOffset"]
            evidence["truncated"] = True
        return evidence
    if tool == "vrcforge_web_fetch" and isinstance(result.get("text"), str):
        evidence.update({"url": web_url(result.get("url")), "title": content(result.get("title"), 240),
                         "text": content(result["text"]),
                         "continuation": "The page evidence is truncated; web_fetch has no offset parameter. Use web_search with the page URL/domain and a specific question to locate a narrower source, or state that the missing section remains unverified. Repeating the same fetch will not reveal the omitted tail."})
        for field in ("links", "controls", "forms"):
            if isinstance(result.get(field), list):
                evidence[field] = json.loads(content(json.dumps(result[field], ensure_ascii=False)))
        for field in ("sourceKind", "javascriptExecuted"):
            if field in result:
                evidence[field] = result[field]
    elif tool == "vrcforge_web_search" and isinstance(result.get("results"), list):
        rows = result["results"]
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            items.append({"url": web_url(row.get("url")), "title": content(row.get("title"), 200),
                          "snippet": content(row.get("snippet"), 500)})
        evidence.update({"results": items, "returnedItems": len(rows), "omittedItems": len(rows) - len(items),
                         "continuation": "Follow nextRequest for the current result page. Use web_fetch on an intact returned URL to inspect the source. Snippets alone may not support the requested conclusion."})
        for field in ("offset", "nextOffset", "totalCount"):
            if type(result.get(field)) is int and result[field] >= 0:
                evidence[field] = result[field]
            elif field == "nextOffset" and field in result and result[field] is None:
                evidence[field] = None
        if isinstance(result.get("hasMore"), bool):
            evidence["hasMore"] = result["hasMore"]
        request = result.get("nextRequest")
        if evidence.get("hasMore") is True and isinstance(request, dict):
            query = request.get("query")
            max_results = request.get("maxResults")
            offset = request.get("offset")
            safe_query = sanitize_planner_observation_text(query, None, preserve_urls=True) if isinstance(query, str) else ""
            if (safe_query == query and type(max_results) is int and 1 <= max_results <= 10
                    and type(offset) is int and offset >= 0):
                evidence["nextRequest"] = {"tool": tool, "arguments": {
                    "query": safe_query, "maxResults": max_results,
                    "offset": offset}}
    elif tool == "vrcforge_read_text_file" and isinstance(result.get("text"), str):
        evidence.update({"source": source(result.get("path")), "text": content(result["text"]),
                         "continuation": "Follow nextRequest for remaining source text. The current-turn result reader recovers the current page without rerunning its tool. Each page reads the current file at the requested offset. startLine/endLine are original 1-based inclusive line numbers. Do not widen to the parent directory."})
        for field in ("startLine", "endLine", "textOffset", "nextTextOffset", "totalChars"):
            if type(result.get(field)) is int:
                evidence[field] = result[field]
        if isinstance(result.get("hasMore"), bool):
            evidence["hasMore"] = result["hasMore"]
        request = result.get("nextRequest")
        if isinstance(request, dict) and request.get("tool") == tool and isinstance(request.get("arguments"), dict):
            evidence["nextRequest"] = {"tool": tool, "arguments": {
                key: value for key, value in request["arguments"].items() if key in {
                    "path", "projectPath", "startLine", "endLine", "maxBytes", "pageChars", "textOffset",
                }
            }}
    elif tool in {"vrcforge_search_text", "vrcforge_find_files", "vrcforge_list_directory"}:
        key = {"vrcforge_search_text": "matches", "vrcforge_find_files": "files", "vrcforge_list_directory": "entries"}[tool]
        rows = result.get(key)
        if not isinstance(rows, list):
            return {}
        items = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item: dict[str, object] = {"source": source(row.get("path") or row.get("name"), result.get("path"))}
            if isinstance(row.get("line"), int):
                item["line"] = row["line"]
            if isinstance(row.get("text"), str):
                item["text"] = content(row["text"], 600)
            if row.get("type") in {"file", "directory"}:
                item["type"] = row["type"]
            items.append(item)
        evidence.update({"source": source(result.get("path")), "items": items,
                         "relativeTo": "exact_tool_call_path",
                         "locatorInstructions": "Use absolute item.source paths unchanged. Resolve a relative item.source against the exact tool call path, never against the display source basename. Empty source means the locator was omitted; do not guess it.",
                         "returnedItems": len(rows), "omittedItems": len(rows) - len(items),
                         "continuation": "Follow nextRequest to continue source results. Resource-limit skips remain unverified even after the final page."})
        for field in ("offset", "nextOffset", "totalCount"):
            if type(result.get(field)) is int or (field == "nextOffset" and field in result and result[field] is None):
                evidence[field] = result[field]
        if isinstance(result.get("hasMore"), bool):
            evidence["hasMore"] = result["hasMore"]
        request = result.get("nextRequest")
        if isinstance(request, dict) and request.get("tool") == tool and isinstance(request.get("arguments"), dict):
            allowed = {"path", "projectPath", "pattern", "query", "maxDepth", "max_depth", "maxCount", "max_count",
                       "maxFileBytes", "max_file_bytes", "caseSensitive", "case_sensitive", "offset"}
            evidence["nextRequest"] = {"tool": tool, "arguments": {
                key: value for key, value in request["arguments"].items()
                if key in allowed and isinstance(value, (str, int, bool))}}
        for field in ("skipped_binary", "skipped_resource_limit"):
            if type(result.get(field)) is int:
                evidence[field] = result[field]
    elif (tool == "vrcforge_shell_process" and result.get("action") in ("poll", "log")
          and isinstance(result.get("output"), str)):
        action = result["action"]
        session = ensure_dict(result.get("session"))
        source_truncated = result.get("sourceTruncated") is True or session.get("sourceTruncated") is True
        evidence.update({"source": "shell_process_output", "action": action,
                         "sourceTruncated": source_truncated,
                         "truncated": source_truncated or result.get("truncated") is True})
        evidence["session"] = {
            key: session[key] for key, expected_type in (
                ("sessionId", str), ("status", str), ("exitCode", int), ("waitingForInput", bool),
                ("timedOut", bool), ("killed", bool), ("terminationFailed", bool),
                ("cursorStart", int), ("cursorEnd", int),
            ) if type(session.get(key)) is expected_type
        }
        for key in ("cursor", "fromCursor", "sourceCursorEnd", "lineOffset", "nextLineOffset", "lineCount"):
            if type(result.get(key)) is int:
                evidence[key] = result[key]
        for key in ("hasMore", "cursorExpired"):
            if type(result.get(key)) is bool:
                evidence[key] = result[key]
        if evidence.get("hasMore") is True:
            request = ensure_dict(result.get("nextRequest"))
            if (action == "poll" and request.get("action") == "poll"
                    and isinstance(session.get("sessionId"), str) and request.get("sessionId") == session["sessionId"]
                    and type(request.get("cursor")) is int and request["cursor"] == evidence.get("cursor")
                    and type(request.get("limit")) is int and request["limit"] > 0):
                evidence["nextRequest"] = {"tool": tool, "arguments": {
                    key: request[key] for key in ("action", "sessionId", "cursor", "limit")}}
            if action == "log":
                evidence["continuation"] = "Read more lines from this session with log, nextLineOffset as lineOffset, and a bounded lineLimit."
        # Keep source coordinates ahead of the body in the first retained page.
        evidence["output"] = content(result["output"])
        return evidence
    elif tool in {"shell", "unity_shell", "vrcforge_execute_shell"}:
        if isinstance(result.get("readEvidence"), dict):
            # The gateway assembles this from raw output before its durable
            # legacy summary discards the rest. Reapply bounds and redaction;
            # a nested result never becomes an unrestricted prompt payload.
            cached = result["readEvidence"]
            result = {"stdout": cached.get("stdout"), "stderr": cached.get("stderr"),
                      "truncated": cached.get("truncated") is True}
        has_raw = "stdout" in result or "stderr" in result
        if not has_raw and not any(key in result for key in ("stdoutSummary", "stderrSummary")):
            return {}
        evidence.update({"source": "shell_output" if has_raw else "shell_summary",
                         "stdout": content(result.get("stdout" if has_raw else "stdoutSummary"), 3000),
                         "stderr": content(result.get("stderr" if has_raw else "stderrSummary"), 1000),
                         "continuation": "If truncated, inspect the owned shell session output with shell_process when available, or run a narrower read-only diagnostic; do not replay a mutating command merely to recover output."})
        evidence["sourceTruncated"] = bool(
            result.get("truncated") or result.get("outputTruncated")
            or result.get("stdoutTruncated") or result.get("stderrTruncated") or not has_raw
            or any(str(result.get(key) or "").endswith("[truncated]") for key in ("stdout", "stderr"))
        )
    else:
        return {}
    evidence["omittedChars"] = omitted_chars
    evidence["truncated"] = bool(evidence["sourceTruncated"] or omitted_chars or evidence.get("omittedItems"))
    if not evidence["truncated"]:
        evidence["continuation"] = ""
    return evidence


def _planner_safe_tool_observation_value(value: object, *, depth: int = 0) -> object | None:
    if isinstance(value, bool) or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return sanitize_planner_observation_text(redaction.copy_planner_value(value))
    if isinstance(value, list):
        if depth >= RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_DEPTH:
            return None
        projected_list = [
            sanitize_planner_observation_text(redaction.copy_planner_value(item))
            for item in value[:RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_ITEMS]
            if isinstance(item, str)
        ]
        return projected_list or None
    if not isinstance(value, dict) or depth >= RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_DEPTH:
        return None

    projected: dict[str, object] = {}
    for key, raw_value in _planner_tool_observation_candidates(value):
        safe_value = _planner_safe_tool_observation_value(raw_value, depth=depth + 1)
        if safe_value is not None:
            projected[key] = safe_value
        if len(projected) >= RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_ITEMS:
            break
    return redaction.copy_planner_value(projected) if projected else None


def planner_safe_tool_result_fields(result: dict[str, object]) -> dict[str, object]:
    """Project a bounded semantic summary for the next planning iteration.

    Raw tool payloads are deliberately not traversed.  Only explicitly named
    summary/message fields and numeric count fields can cross this boundary.
    """
    projected: dict[str, object] = {}
    already_observed = {
        "ok", "status", "code", "exitcode", "timedout", "cancelled",
        "approvalid", "checkpointid", "schema",
        "error", "reason",
    }
    for key, raw_value in _planner_tool_observation_candidates(result):
        lowered = _normalize_planner_tool_observation_key(key)
        if lowered in already_observed:
            continue
        safe_value = _planner_safe_tool_observation_value(raw_value)
        if safe_value is not None:
            projected[key] = safe_value
        if len(projected) >= RUNTIME_PLANNER_TOOL_OBSERVATION_MAX_FIELDS:
            break
    return projected


_SKILL_PACKAGE_LIST_TOOLS = frozenset({"list_skill_packages", "vrcforge_list_skill_packages"})
_PLANNER_COMPILE_FACT_KEYS = (
    "isCompiling",
    "captureComplete",
    "errorCount",
    "warningCount",
    "hasErrors",
    "hasWarnings",
    "capturedAt",
)


def _planner_compile_facts(result: object) -> dict[str, object]:
    """Expose only the compile tool's bounded structured snapshot.

    Retain old structured envelopes as well as the canonical unwrapped result.
    Raw stdout remains excluded; completion semantics stay downstream.
    """
    if not isinstance(result, dict):
        return {}
    views = _views(result)
    # The internal-agent envelope places the MCP response under one explicit
    # payload wrapper, which is intentionally excluded from generic projection.
    payload_views = [
        payload for item in views
        if isinstance((payload := item.get("payload")), Mapping)
    ]
    candidates = [result]
    for view in [*views, *payload_views]:
        structured = view.get("structuredContent")
        if isinstance(structured, Mapping) and isinstance(structured.get("data"), Mapping):
            candidates.append(structured["data"])
    for data in candidates:
        facts: dict[str, object] = {}
        for key in _PLANNER_COMPILE_FACT_KEYS:
            value = data.get(key)
            if key in ("errorCount", "warningCount"):
                if type(value) is int and value >= 0:
                    facts[key] = value
            elif key == "capturedAt":
                if isinstance(value, str):
                    facts[key] = sanitize_planner_observation_text(value, None)
            elif isinstance(value, bool):
                facts[key] = value
        if facts:
            try:
                diagnostics = []
                for severity, collection in (("error", "errors"), ("warning", "warnings")):
                    rows = data.get(collection)
                    for row in rows if isinstance(rows, list) else []:
                        if not isinstance(row, Mapping):
                            continue
                        # Keep verifier IDs unchanged, while exposing the full
                        # same approved fields through the model page outlet.
                        normalized = _normalize_diagnostics({collection: [row]})
                        if normalized:
                            diagnostic = normalized[0]
                            for field in ("assembly", "file", "message"):
                                diagnostic[field] = sanitize_planner_observation_text(row.get(field) or "", None)
                            diagnostics.append(diagnostic)
            except (TypeError, ValueError, OverflowError):
                diagnostics = []
            if diagnostics:
                facts["diagnostics"] = diagnostics
            return facts
    return {}


def format_planner_tool_observation(value: object, limit: int = 130) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    else:
        text = str(value)
    return sanitize_planner_observation_text(text, limit)


def planner_log_read_evidence(result: dict[str, object]) -> dict[str, object]:
    """Validate complete log evidence before the common model page outlet."""
    source = result.get("source")
    if source not in ("disk", "memory"):
        return {}
    evidence: dict[str, object] = {"source": source}
    for key in ("offset", "nextOffset", "availableEntryCount", "truncated", "bytesRead"):
        value = result.get(key)
        if key in result and (value is None or type(value) in (int, bool)):
            evidence[key] = value

    def retained_name(value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(
            r"vrcforge_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_\d+\.log", value
        ) is not None

    filename = result.get("file")
    if retained_name(filename):
        evidence["file"] = filename
    files = result.get("files")
    if isinstance(files, list):
        selected_files: list[str] = []
        evidence["files"] = selected_files
        for name in reversed(files):
            if not retained_name(name):
                continue
            selected_files.insert(0, name)
        evidence["omittedFileCount"] = len(files) - len(selected_files)
        evidence["observationTruncated"] = len(selected_files) != len(files)

    logs = result.get("logs")
    if isinstance(logs, list):
        selected_logs: list[dict[str, object]] = []
        evidence["logs"] = selected_logs
        offset = result.get("offset")
        disk_offset = offset if type(offset) is int and offset >= 0 else None
        for index, entry in enumerate(logs):
            raw = json.dumps(redaction.copy_planner_value(entry), ensure_ascii=False, default=str)
            safe = sanitize_planner_observation_text(raw, None)
            selected_logs.append({
                "index": (disk_offset or 0) + index,
                "text": safe,
                "textTruncated": False,
            })
        omitted = len(logs) - len(selected_logs)
        evidence["omittedLogCount"] = omitted
        evidence["observationTruncated"] = bool(omitted) or any(
            entry["textTruncated"] for entry in selected_logs
        )
        next_offset = disk_offset + len(selected_logs) if omitted and disk_offset is not None else result.get("nextOffset")
        if source == "disk" and retained_name(filename) and type(next_offset) is int:
            evidence["nextRead"] = {"source": "disk", "file": filename, "offset": next_offset, "limit": 5}
    return evidence


RECURSIVE_SENSITIVE_FIELDS = frozenset(
    {
        "token",
        "app_token",
        "artifact_sig",
        "artifact_signature",
        "artifact_token",
        "authorization",
        "api_key",
        "apikey",
        "access_token",
        "approval_token",
        "control_token",
        "controltoken",
        "refresh_token",
        "password",
        "client_secret",
        "clientsecret",
        "secret",
        "user_constraints",
        "userconstraints",
        "_vrcforge_user_constraints",
        "_nativeconversation",
    }
)


def tool_diagnostic_receipt(result: object) -> dict:
    for view in _views(result):
        if isinstance(view.get("facts"), Mapping) and isinstance(view.get("decision"), Mapping):
            receipt = {key: view[key] for key in ("facts", "decision", "fullOutputPath", "archiveError") if key in view}
            return _sanitize_complete_planner_value(redaction.copy_planner_value(receipt))
    return {}


def native_result_observation(render_information, inputs, step: Mapping[str, object], *, project_context_active: bool = False, retained_tool_definitions: Mapping[str, Mapping[str, object]] | None = None) -> dict[str, object]:
    """Use the established bounded, trust-labelled observation/readback projection."""
    from agent_handoff_operations import native_handoff_receipt_fields
    from agent_tool_result_contract import native_success_receipt

    result = ensure_dict(step.get("result"))
    outcome = ensure_dict(step.get("outcome"))
    structured_fields: dict[str, object] = {}
    message = llm_loop_step_observation(render_information,
        inputs, dict(step), native_contract=True, native_fields=structured_fields,
    )
    observation = {**{key: sanitize_planner_observation_text(step[key], 180) for key in ("kind", "status", "actionId") if key in step},
            **({"runtimeTool": sanitize_planner_observation_text(step.get("tool"), 180)}
               if step.get("tool") != "native_batch" else {}),
            **({"admissionError": sanitize_planner_observation_text(result.get("summary"), 600),
                "code": "planner_invalid_response", "toolRoutingStarted": False}
               if result.get("code") == "planner_invalid_response" else {}),
            **{key: redaction.copy_planner_value(outcome[key]) for key in ("what", "why", "next") if key in outcome},
            "outcome": {key: sanitize_planner_observation_text(outcome[key], 80)
                        for key in ("status", "persistenceState", "reason") if key in outcome},
            "observation": message,
            **structured_fields}
    if receipt := tool_diagnostic_receipt(result):
        observation["toolReceipt"] = receipt
    observation.update(redaction.copy_planner_value(native_success_receipt(step)))
    if task := ensure_dict(step.get("taskCompletion")):
        observation["taskCompletion"] = {key: task[key] for key in ("taskId", "status") if key in task}
    # The activation reader retains the installed main file itself in /text.
    # Ordinary owner-model pages address a serialized tool projection instead.
    if (step.get("status") == "loaded" and not result.get("instructionsParameterized")
            and (source := ensure_dict(ensure_dict(step.get("skillContext")).get("source"))).get("file")):
        page = ensure_dict(ensure_dict(step.get("modelInformationRead")).get("page"))
        if page.get("ok") and page.get("source") == "owner_model" and page.get("jsonPointer") == "/text":
            observation["skillActivationSource"] = {**{key: source[key] for key in ("name", "file", "version") if key in source},
                                                   "paged": page.get("hasMore") is True}
    if step.get("tool") == "vrcforge_agent_desktop_action":
        from desktop_computer_use_service import DesktopComputerUseService

        desktop = DesktopComputerUseService.desktop_action_result_payload(result)
        if desktop.get("operation") == "sequence" and (steps := values.ensure_list(desktop.get("steps"))):
            desktop = ensure_dict(ensure_dict(steps[-1]).get("result"))
        if desktop.get("operation") == "window_state":
            desktop = ensure_dict(desktop.get("screenshot"))
        if desktop.get("operation") == "screenshot" and desktop.get("inputReady") is True:
            handle, screenshot = desktop.get("windowHandle"), desktop.get("id")
            if (type(handle) is int and handle > 0 and isinstance(screenshot, str) and screenshot
                    and result.get("ok") is not False and outcome.get("status") not in {"failed", "partial", "unknown", "denied"}):
                observation["desktopWindowObservation"] = {"windowHandle": handle, "screenshotId": screenshot}
    if recovery_receipt := native_handoff_receipt_fields(step):
        observation["handoffReceipt"] = recovery_receipt
    if step.get("tool") == "vrcforge_gesture_manager_status":
        from agent_receipt_facts import extract_receipt_facts
        from backend.compaction.completion_facts import compact_facts

        read = {**step, "harnessObservedAt": step.get("harnessObservedAt") or values.utc_now_iso()}
        if facts := compact_facts(extract_receipt_facts([read])):
            observation.setdefault("handoffReceipt", {})["capabilityFacts"] = facts
    if step.get("tool") == "vrcforge_import_outfit_package":
        from agent_receipt_facts import verified_import_sources

        if paths := verified_import_sources(step):
            observation.setdefault("handoffReceipt", {})["installedPackageSources"] = paths
    if (step.get("tool") == "vrcforge_read_installed_skill" and result.get("ok") is True
            and isinstance(result.get("name"), str) and "installedSkillRead" not in observation
            and ensure_dict(ensure_dict(step.get("modelInformationRead")).get("page")).get("hasMore") is True):
        observation["installedSkillSource"] = _sanitize_complete_planner_value(redaction.copy_planner_value({
            key: result[key] for key in ("name", "file", "version") if key in result
        }))
    if step.get("tool") == "vrcforge_plan_outfit_import":
        from agent_handoff_package_preflight import native_package_preflight_record

        preflight_record = native_package_preflight_record(result, ensure_dict(step.get("resultRead")).get("resultRef"))
        if preflight_record is not None:
            observation["packageImportPreflight"] = preflight_record
    if step.get("tool") == "vrcforge_load_internal_tool_block" and isinstance(result.get("legalBlocks"), list):
        observation["legalBlocks"] = [x for x in result["legalBlocks"] if isinstance(x, str)]
    if step.get("tool") == "vrcforge_load_internal_tool_block":
        for key in ("loadCalls", "alreadyAvailableTools", "unavailableTools"):
            if isinstance(result.get(key), list):
                observation[key] = deepcopy(result[key])
    if step.get("tool") == "vrcforge_load_internal_tool_block" and result.get("schema") == "vrcforge.internal_tool_search.v1":
        search = deepcopy(result)
        observation["toolSearch"] = search
        if search.get("ok") is True and isinstance(search.get("matches"), list):
            rows = [m for m in search["matches"] if isinstance(m, dict) and isinstance(m.get("requiredTools"), list)]
            for row in rows:
                if not row["requiredTools"]:
                    row.pop("companionScope", None)
            pairs = [row for row in rows if row["requiredTools"]]
            if len(pairs) > 1 and "companionScope" not in search:
                scope = pairs[0].get("companionScope")
                if isinstance(scope, str) and scope and all(row.get("companionScope") == scope for row in pairs):
                    search["companionScope"] = scope
                    for row in pairs:
                        del row["companionScope"]
    if step.get("tool") == "vrcforge_load_internal_tool_block" and result.get("status") == "reused":
        observation["reuseLoadedTools"] = {"block": result.get("block"), "selectedTools": result.get("selectedTools"), "definitionSource": "existing_session_history"}
    if (step.get("tool") == "vrcforge_load_internal_tool_block" and result.get("ok") is True
            and result.get("status") in {"loaded", "reused"}
            and step.get("status") not in {"failed", "error", "rejected"}
            and ensure_dict(step.get("outcome")).get("status") not in {"failed", "error", "denied"}):
        catalog = inputs.catalog.read(normalize_exposure_layer(result.get("exposureLayer")),
                                     project_context_active=project_context_active)
        names = result.get("selectedTools")
        retained_definitions = retained_tool_definitions or {}
        loaded_definitions = []
        for tool in catalog.visible_tools:
            if tool.block != result.get("block"):
                continue
            if names is not None and (not isinstance(names, list) or tool.name not in names):
                continue
            if tool.requires_user_activation and not catalog.computer_use_model_invocable:
                continue
            definition = {
                "name": tool.name,
                "description": planner_tool_usage_description(tool.name, tool.description, write=tool.write),
                "parameters": deepcopy(dict(tool.input_schema)),
            }
            # Only an exact retained definition is omitted;
            # a same-name schema/description change is re-projected.
            if retained_definitions.get(tool.name) == definition:
                continue
            loaded_definitions.append(definition)
        observation["loadedToolDefinitions"] = loaded_definitions
        if not observation["loadedToolDefinitions"]:
            observation.pop("loadedToolDefinitions")
        observation["dispatchPolicy"] = (
            "Use call_tool for ordinary tools. Put the loaded definition's exact name in call_tool.tool "
            "and its parameters in call_tool.arguments. Availability is set by the current runtime scope.")
    if (step.get("tool") == "vrcforge_read_installed_skill" and result.get("ok") is True
            and result.get("schema") == "vrcforge.installed_skill.v1"
            and step.get("status") not in {"failed", "error", "rejected"}
            and ensure_dict(step.get("outcome")).get("status") not in {"failed", "error", "denied"}):
        from skill_tool_load_plan import skill_read_loads
        loads = skill_read_loads(result, inputs.catalog.read(
            EXPOSURE_LAYER_PLANNING, project_context_active=project_context_active),
            retained_tool_definitions=retained_tool_definitions)
        if loads:
            observation["skillReadLoads"] = loads
            observation["skillReadLoadPolicy"] = (
                "Select only task-relevant read tools, including foreseeable verification; "
                "batch independent leaf loads before detailed inspection. These are optional "
                "recipes, not executed loads or permission grants. Discover additional tools if evidence requires them."
            )
    return observation


def planner_result_read_step(inputs, step: dict[str, object]) -> dict[str, object]:
    """Use the catalog's common read-tool name only in continuation hints."""
    from agent_tool_result_reader import PAGE_SCHEMA, TOOL_NAME

    containers = {"resultRead": step.get("resultRead"), "modelInformationRead": step.get("modelInformationRead")}
    result = step.get("result")
    if isinstance(result, Mapping) and result.get("schema") == PAGE_SCHEMA:
        containers["result"] = result
    continuations = {
        key: value for key, value in containers.items()
        if isinstance(value, Mapping) and isinstance(value.get("nextRequest"), Mapping)
        and value["nextRequest"].get("tool") == TOOL_NAME
    }
    if not continuations:
        return step
    # The result reader belongs to the common read-only catalog in both
    # project profiles and exposure layers; this does not load any tool.
    tool = tool_contracts.resolve_catalog_tool(inputs.catalog.read(EXPOSURE_LAYER_PLANNING).visible_tools, TOOL_NAME)
    if tool is None or tool.name == TOOL_NAME:
        return step
    projected = dict(step)
    for key, value in continuations.items():
        projected[key] = {**value, "nextRequest": {**value["nextRequest"], "tool": tool.name}}
        page = value.get("page")
        if isinstance(page, Mapping) and isinstance(page.get("nextRequest"), Mapping):
            projected[key]["page"] = {**page, "nextRequest": {**page["nextRequest"], "tool": tool.name}}
    return projected


def llm_loop_step_observation(render_information, inputs, step: dict[str, object], *,
                               allowed_multi_capture_receipt: str | None = None,
                               native_contract: bool = False,
                               native_fields: dict[str, object] | None = None) -> str:
    if inputs is not None:
        step = planner_result_read_step(inputs, step)
    from agent_tool_result_reader import (
        ndmf_merged_parameter_budget_summary,
        observation_result_continuation,
        scan_result_summary,
    )
    scan_summary = scan_result_summary(step, sanitize_planner_observation_text)
    if scan_summary is not None:
        scan_summary["fields"], scan_continuation = observation_result_continuation(
            step, scan_summary["fields"], sanitize_planner_observation_text)
        source_facts, old_facts = model_source_completeness(step), scan_summary["sourceCompleteness"]
        if source_facts and json.dumps(source_facts, sort_keys=True) == json.dumps(old_facts, sort_keys=True):
            if isinstance(scan_continuation.get("collections"), list):
                from agent_tool_result_reader import nested_collection_manifest
                scan_continuation["collections"] = nested_collection_manifest(
                    step.get("result"), sanitize_planner_observation_text, scan_continuation["collections"], old_facts)
            scan_summary["sourceCompleteness"] = source_facts
        else:
            scan_summary["sourceCompleteness"] = source_facts + old_facts
        control = {key: step[key] for key in ("kind", "status", "actionId") if key in step}
        if facts := _planner_operation_facts(ensure_dict(step.get("outcome"))):
            control["outcome"] = facts
        return (json.dumps(control, ensure_ascii=False, separators=(",", ":"))
                + "; scanSummary=" + json.dumps(scan_summary, ensure_ascii=False, separators=(",", ":"))
                + "; resultContinuation=" + json.dumps(scan_continuation, ensure_ascii=False, separators=(",", ":")))
    parameter_budget = ndmf_merged_parameter_budget_summary(step)
    budget_prefix = (
        "scanSummary=" + json.dumps(parameter_budget, ensure_ascii=False, separators=(",", ":")) + "; "
        if parameter_budget else ""
    )
    retained = ensure_dict(step.get("modelInformation"))
    descriptor = ensure_dict(step.get("modelInformationRead"))
    page = ensure_dict(descriptor.get("page"))
    payload = ensure_dict(retained.get("payload"))
    if (retained.get("retainedBy") == "agent_tool_result_reader"
            and step.get("tool") != "vrcforge_capture_multi_screenshot"
            and descriptor.get("source") == "owner_model"
            and isinstance(payload.get("text"), str)
            and page.get("ok") is True):
        if page.get("hasMore") is not True:
            return budget_prefix + payload["text"]
        # Control facts remain directly available, independent of paging
        # supporting evidence. Raw/private result fields are not promoted.
        control_step = {key: step[key] for key in ("kind", "status", "actionId", "checkpointId", "supersededBy", "outcome") if key in step}
        control_step["outcome"] = {
            key: value for key, value in ensure_dict(step.get("outcome")).items()
            if key not in {"observed", "expected", "delta", "evidence", "causeChain"}
        }
        control_step["tool"] = "model_information_control"
        control = render_information(inputs, control_step, native_contract=native_contract) + removal_control_text(step)
        if native_fields is None and (receipt := tool_diagnostic_receipt(step.get("result"))):
            control += "; toolReceipt=" + json.dumps(receipt, ensure_ascii=False, separators=(",", ":"))
        if not native_contract:
            from agent_handoff_operations import archive_source_read_for_step

            if archive_source_read := archive_source_read_for_step(step):
                control += "; archiveSourceRead=" + json.dumps(archive_source_read, ensure_ascii=False, separators=(",", ":"))
        # Structured navigation must not be buried at the tail of the
        # serialized text it is meant to avoid reading sequentially.
        from agent_tool_result_reader import eligible_result
        result_read = step.get("resultRead")
        if (eligible_result(str(step.get("tool") or ""), step.get("result"))
                and isinstance(result_read, dict) and isinstance(result_read.get("resultRef"), str)):
            _, result_read = observation_result_continuation(step, {}, sanitize_planner_observation_text)
            control += "; resultContinuation=" + json.dumps(result_read, ensure_ascii=False, separators=(",", ":"))
        continuation = {key: value for key, value in descriptor.items() if key != "page"}
        if isinstance(page.get("nextRequest"), dict):
            continuation["nextRequest"] = page["nextRequest"]
        visibility = (
            "Only part of the result is visible on this page, even if the source scan is complete. "
            "For an inventory or total, read the remaining relevant entries using nextRequest, "
            "or describe the count as partial. "
        )
        return visibility + budget_prefix + control + "; modelInformationPage=" + json.dumps(page, ensure_ascii=False, separators=(",", ":")) + "; modelInformationContinuation=" + json.dumps(continuation, ensure_ascii=False, separators=(",", ":"))
    return budget_prefix + render_information(
        inputs, step, allowed_multi_capture_receipt=allowed_multi_capture_receipt,
        native_contract=native_contract, native_fields=native_fields,
    )


def _planner_operation_facts(outcome):
    facts = {}
    for key in (
        "what", "why", "next",
        "status",
        *OPERATION_PROGRESS_FIELDS,
        "verification",
        "ready",
        "blockingReasons",
        "errorCode",
        "failureLayer",
        "failurePhase",
        "failureCause",
        "rootCause",
        "observed",
        "expected",
        "delta",
        "evidence",
        "causeChain",
        "nextAction",
        "recoveryAction",
        "recoveryToolCall",
        "recoveryBindingTool",
        "recovery",
        "reason",
        "changed",
        "readback",
        "readbackEvidence",
        "affectedFiles",
        "consoleErrors",
        "toolRoutingStarted",
        "mutationStarted",
        "committed",
        "retryable",
        "safeToRetry",
        "checkpointRecoveryRequired",
        "temporaryCleanupRequired",
    ):
        if key in outcome:
            facts[key] = _sanitize_complete_planner_value(redaction.copy_planner_value(outcome[key]))
    return facts
