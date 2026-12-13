from __future__ import annotations
import json
import ntpath
import re
from typing import Mapping, Sequence
from backend.common import values
from backend.common.values import ensure_dict
from backend.context import observations
from backend.providers.errors import upstream_detail
from agent_runtime_input import RuntimeInputSource
from agent_runtime_session_state import model_handoff_payload


def _handoff_excludes_tool(name: object) -> bool:
    return str(name or "").removeprefix("vrcforge_").removeprefix("unity_") in {"progress_list", "progress_replace", "progress_update"}


def runtime_handoff_source(history: Sequence[Mapping[str, object]]) -> tuple[list[Mapping[str, object]], list[int], str | None]:
    entries = []
    archive_indices = []
    prior_handoff = None
    for index, entry in enumerate(history):
        if (payload := model_handoff_payload(entry)) is not None:
            prior_handoff = payload
        else:
            entries.append(entry)
            archive_indices.append(index)
    return entries, archive_indices, prior_handoff


def _handoff_task_inputs(entries: Sequence[tuple[RuntimeInputSource, str, object]]) -> list[dict[str, str]]:
    """Return the recorded task inputs in arrival order, including intermediate decisions."""
    inputs = [{"id": message_id, "source": source.value, "text": value} for source, message_id, value in entries
              if source is not RuntimeInputSource.RUNTIME and isinstance(value, str) and value.strip()]
    return inputs


def _handoff_tool_group(group: list[dict[str, object]]) -> list[dict[str, object]]:
    """The authoritative TODO list is supplied verbatim outside the handoff."""
    calls = group[0]["tool_calls"]
    kept = []
    for call in calls:
        function = call["function"]
        name = function["name"]
        if name == "call_tool":
            try:
                requested = json.loads(function["arguments"])
            except (TypeError, ValueError):
                requested = {}
            if isinstance(requested, dict):
                name = requested.get("tool", name)
        if not _handoff_excludes_tool(name):
            kept.append(call)
    if not kept:
        return []
    ids = {call["id"] for call in kept}
    return [{**group[0], "tool_calls": kept}, *[item for item in group[1:] if item.get("tool_call_id") in ids]]


def removal_handoff_entry(summary, receipt_id):
    # Current-turn paging handles expire; the full original transaction remains in the recovery archive.
    data = {k: v for k, v in summary.items() if k != "currentTurnRead"}
    return {"role": "tool", "text": "Removed TODO completion checks (historical tool data): "
            + json.dumps({"receiptId": receipt_id, **data}, ensure_ascii=False, separators=(",", ":"))}


def native_removed_check_entries(group):
    from agent_handoff_legacy_receipt import projected_object

    for message in group[1:]:
        content = message.get("content")
        if not isinstance(content, str) or "removalReceipt=" not in content:
            continue
        try:
            payload = json.loads(content)
        except (TypeError, ValueError):
            continue
        for row in values.ensure_list(ensure_dict(payload).get("observations")):
            item = ensure_dict(row)
            if item.get("runtimeTool") not in ("vrcforge_progress_replace", "vrcforge_progress_update", "vrcforge_progress_delete"):
                continue
            if summary := projected_object(str(item.get("observation") or ""), "removalReceipt"):
                yield summary, message.get("tool_call_id")


def native_handoff_retained_evidence(messages: list[dict[str, object]]) -> list[dict[str, object]]:
    """Project tool-owned scope and outcome without copying the recent transcript."""
    from agent_handoff_package_preflight import native_package_preflight_evidence

    calls = {}
    for entry in messages:
        assistant_text = entry.get("content") if entry.get("role") == "assistant" else None
        for call in values.ensure_list(entry.get("tool_calls")):
            function = ensure_dict(call.get("function"))
            name = str(function.get("name") or "")
            try:
                request = ensure_dict(json.loads(str(function.get("arguments") or "{}")))
            except ValueError:
                request = {}
            if name == "call_tool":
                name = str(request.get("tool") or name)
                request = ensure_dict(request.get("arguments"))
            if not name or _handoff_excludes_tool(name):
                continue
            selectors = {}
            for key, value in request.items():
                if (len(selectors) < 6 and isinstance(value, str)
                        and re.fullmatch(r"[A-Za-z]+(?:Path|Name|Guid|Id|Package|Prefab|Mode|Target)", key)
                        and not re.search(r"(?:auth|secret|token|session|credential|password|projectPath)", key, re.I)):
                    if ntpath.isabs(value):
                        value = ntpath.basename(value)
                    selectors[key] = observations.sanitize_planner_observation_text(value, 160)
            row = {"callId": str(call.get("id")), "tool": name, "selectors": selectors}
            if isinstance(assistant_text, str) and assistant_text.strip():
                row["assistantText"] = assistant_text
                assistant_text = None  # One narration for the whole parallel call group.
            calls[str(call.get("id"))] = row
        if entry.get("role") != "tool" or str(entry.get("tool_call_id")) not in calls:
            continue
        row = calls[str(entry["tool_call_id"])]
        try:
            result = ensure_dict(json.loads(str(entry.get("content") or "{}")))
        except ValueError:
            continue
        outcomes = []
        for observation in values.ensure_list(result.get("observations")):
            item = ensure_dict(observation)
            outcome = ensure_dict(item.get("outcome"))
            fields = {key: str(value)[:160] for key, value in {
                "tool": item.get("runtimeTool"), "actionId": item.get("actionId"),
                "status": outcome.get("status") or item.get("status"), "persistenceState": outcome.get("persistenceState"),
                "reason": outcome.get("reason"), "errorCode": outcome.get("errorCode"),
                "resultRef": ensure_dict(item.get("resultRead")).get("resultRef") or ensure_dict(item.get("result")).get("resultRef"),
            }.items() if value}
            if fields:
                outcomes.append(fields)
        if outcomes:
            row["outcomes"] = outcomes[:6]
        elif isinstance(result.get("status"), str):
            row["status"] = observations.sanitize_planner_observation_text(result["status"], 80)
    preflights = {row["callId"]: row for row in native_package_preflight_evidence(messages)}
    latest = set(list(calls)[-16:])
    return [{**row, **preflights.get(call_id, {})} for call_id, row in calls.items()
            if call_id in latest or call_id in preflights]


def runtime_compaction_failure(result: Mapping[str, object]) -> dict[str, object]:
    return runtime_compaction_audit_view({
        "failureClass": result.get("fallbackReason"),
        "providerError": result.get("providerError"),
    })


def runtime_compaction_audit_view(value: dict[str, object] | None) -> dict[str, object]:
    source = ensure_dict(value)
    audit = {
        key: source.get(key)
        for key in (
            "schema",
            "target",
            "applied",
            "trigger",
            "phase",
            "beforeTokens",
            "afterTokens",
            "contextLimit",
            "workBudgetTokens",
            "triggerTokens",
            "hardLimitTokens",
            "targetAfterTokens",
            "pressure",
            "entryCount",
            "retainedEntryCount",
            "summaryDigest",
            "fidelity",
            "summarizerInputComplete",
            "completionFactCount",
            "completionFactsVerified",
            "attempts",
            "latencyMs",
            "retainedSummaryCharacters",
            "retainedGraphCharacters",
            "retainedGraphOverflowCharacters",
            "failureClass",
            "suppressionReason",
            "blocked",
        )
        if source.get(key) not in (None, "")
    }
    error = ensure_dict(source.get("providerError"))
    if error and audit.get("failureClass") and audit["failureClass"] != "cancelled":
        # A compactor port can supply an arbitrary dictionary. Only reproject public facts.
        detail = upstream_detail({
            "statusCode": error.get("statusCode"), "streamErrorStatusCode": error.get("streamStatusCode"),
            "streamErrorCode": error.get("providerCode"), "streamErrorMessage": error.get("providerMessage"),
            "responseFormat": error.get("responseFormat"), "retryAfter": error.get("retryAfter"),
        })
        if detail:
            audit["providerError"] = detail
    return audit


def runtime_compaction_cancelled_view(value: dict[str, object] | None) -> dict[str, object]:
    source = ensure_dict(value)
    return {
        **{key: item for key, item in source.items() if key not in {"summary", "suppressionReason", "pressure", "providerError"}},
        "applied": False,
        "failureClass": "cancelled",
        "blocked": False,
    }
