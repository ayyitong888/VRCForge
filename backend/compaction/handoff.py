from __future__ import annotations
import json
import ntpath
import re
from typing import Mapping, Sequence
from backend.common import values
from backend.common.values import ensure_dict
from backend.compaction.batch_history import iter_history
from backend.context import observations
from backend.providers.errors import upstream_detail
from agent_runtime_input import RuntimeInputSource
from agent_runtime_session_state import model_handoff_payload


def native_turn_state(snapshot, origin, blocks, *, administrative):
    """An idle history can have a latest user message but no active input."""
    closed = bool(snapshot.get("turnClosed"))
    state = {"closed": closed, "currentInputIds": []}
    if administrative:
        state["administrative"] = True
    if closed or administrative:
        return state
    # Use the very same owner IDs as USER_SOURCES, including projected legacy IDs.
    humans = set(blocks["humanUserMessageIndices"])
    state["currentInputIds"] = [blocks["messages"][dst]["messageId"]
                                for src, dst in blocks["sourceIndices"].items()
                                if src >= snapshot["activeTurnStart"] and dst in humans]
    if origin.get("handoffTaskChecks"):
        state["currentTaskChecks"] = origin["handoffTaskChecks"]
    return state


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
    # A mixed batch is a single wire transaction. Keep it intact for exact recovery.
    ids = {row.call_id for row in iter_history(group[:1]) if not _handoff_excludes_tool(row.tool)}
    kept = [call for call in group[0]["tool_calls"] if call["id"] in ids]
    if not kept:
        return []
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


def native_handoff_retained_evidence(messages, *, history=None):
    """Keep each settled result with its own request, including older verified package plans."""
    from agent_handoff_package_preflight import package_preflights

    history = tuple(iter_history(messages)) if history is None else history
    preflights = package_preflights(history)
    calls = {}
    narrated = set()
    for item in history:
        if not item.call or _handoff_excludes_tool(item.tool):
            continue
        if item.key not in calls:
            selectors = {}
            for key, value in (item.arguments or {}).items():
                if (len(selectors) < 6 and isinstance(value, str)
                        and re.fullmatch(r"[A-Za-z]+(?:Path|Name|Guid|Id|Package|Prefab|Mode|Target)", key)
                        and not re.search(r"(?:auth|secret|token|session|credential|password|projectPath)", key, re.I)):
                    if ntpath.isabs(value):
                        value = ntpath.basename(value)
                    selectors[key] = observations.sanitize_planner_observation_text(value, 160)
            name = item.tool or ensure_dict(item.call.get("function")).get("name")
            row = {"callId": item.call_id, **item.selector, "tool": name, "selectors": selectors}
            assistant_text = messages[item.assistant_index].get("content")
            if item.assistant_index not in narrated and isinstance(assistant_text, str) and assistant_text.strip():
                row["assistantText"] = assistant_text
                narrated.add(item.assistant_index)
            calls[item.key] = row
        row = calls[item.key]
        if item.pending or item.not_executed:
            row["status"] = "pending" if item.pending else "not_executed"
            continue
        observation = item.observation
        outcome = ensure_dict(observation.get("outcome"))
        fields = {key: str(value)[:160] for key, value in {
            "tool": observation.get("runtimeTool"), "actionId": observation.get("actionId"),
            "status": outcome.get("status") or observation.get("status"), "persistenceState": outcome.get("persistenceState"),
            "reason": outcome.get("reason"), "errorCode": outcome.get("errorCode"),
            "resultRef": ensure_dict(observation.get("resultRead")).get("resultRef")
                         or ensure_dict(observation.get("result")).get("resultRef"),
        }.items() if value}
        if fields and len(row.get("outcomes", ())) < 6:
            row.setdefault("outcomes", []).append(fields)
        elif not fields and isinstance(item.receipt.get("status"), str):
            row["status"] = observations.sanitize_planner_observation_text(item.receipt["status"], 80)
    latest = set(list(calls)[-16:])
    return [{**row, **preflights.get(key, {})} for key, row in calls.items()
            if key in latest or key in preflights]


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
