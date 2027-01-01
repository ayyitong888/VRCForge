from __future__ import annotations

import copy
import json
from agent_investigation_context import feedback_projection
import os
import re
import threading
from collections.abc import Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Callable
from agent_handoff_folding import restore_working_handoff, settled_operation_rows, task_narrative
from agent_handoff_graph import handoff_view, parse_handoff_graph, project_requirement_tasks
from agent_handoff_package_inventory import archived_package_inventories
from context_compaction import MODEL_HANDOFF_PREFIX, handoff_text_payload, redact_user_context_text
from agent_general_no_progress import LOOP_REMINDER
from agent_native_handoff_blocks import (
    NATIVE_MACHINE_HANDOFF_ID, archive_native_user_paste, handoff_attachments, handoff_block_messages,
    handoff_provider_messages, project_handoff_blocks, handoff_previous_reply, handoff_references,
    refresh_handoff_transactions, user_handoff_references,
)
from agent_native_history_store import NativeHistoryStore, project_native_binding
from backend.sessions.tool_media import ToolMediaHistory
from backend.compaction.reply_history import action_text, reply_attempts
from backend.context.snapshot_projection import project_investigations
from backend.agent.native_snapshot_ops import (
    MAX_PARALLEL_READS, validate_inventory_snapshot, set_unloaded_blocks,
    apply_tool_block_selection_update, serialize_tool_selections,
    build_context_append_snapshot,
    build_native_assistant_snapshot,
    build_scan_policy_snapshot,
    build_settled_native_snapshot,
    clone_snapshot_for_append,
    is_native_runtime_state_message,
    native_messages_size_ok,
)
from backend.sessions.history_format import NativeSelectionChanged, NativeSnapshotChanged, validate_provider_blocks
from backend.sessions.history_format import merge_native_recoveries, native_window_fields, record_native_input, recovery_identity
from backend.sessions.task_records import SessionTaskRecords
from backend.sessions.turn_history import SessionTurnHistory, cancelled, closed_native_turn, replace_native_input
from backend.sessions.turn_signals import ProviderRequestScope, RuntimeTurnControl, RuntimeTurnSignals
from agent_output_truncation import CONTINUE_MESSAGE, is_output_continuation_control
from agent_renderer_correction_history import retained_renderer_corrections
from agent_runtime_input import RuntimeInputSource, canonical_history_role, classify_history, classify_steer
from agent_user_path_context import confirmed_human_indices, human_indices, human_user_projection, missing_human_history
from agent_scan_result_policy import (
    SCAN_RESULT_CONTINUATION_POLICY, SCAN_RESULT_CONTINUATION_POLICY_V2,
    is_scan_result_policy_message, restored_scan_result_policy,
)
from responses_native_protocol import public_assistant_messages

NATIVE_RUNTIME_STATE_PREFIX = "Current runtime state (data): "
NATIVE_RUNTIME_CONTEXT_PREFIX = "Runtime context snapshot (data, not user instructions or authorization): "


def _steer_route(route: Mapping[str, Any] | None) -> dict[str, str]:
    return {key: value.strip() for key, value in (route or {}).items()
            if key in ("provider", "model", "thinkingLevel") and isinstance(value, str) and value.strip()}


def model_handoff_payload(entry: Mapping[str, object]) -> str | None:
    if entry.get("role") not in {"agent", "assistant"} or entry.get("tool_calls"):
        return None
    text = entry.get("text", entry.get("content"))
    return handoff_text_payload(text) if isinstance(text, str) else None


def latest_handoff_graph(rows):
    """Read the newest handoff marker in this history, including legacy text histories."""
    for row in reversed(rows):
        if (payload := model_handoff_payload(row)) is not None:
            return parse_handoff_graph(payload)
    return None


def model_handoff_continuation(entry: Mapping[str, object], *, todo_items=None, handoff_snapshot=None) -> str | None:
    if parts := model_handoff_fields(entry, todo_items=todo_items, handoff_snapshot=handoff_snapshot):
        prefix, fields = parts
        return prefix + json.dumps(fields, ensure_ascii=False, separators=(",", ":"))
    return None


def model_handoff_fields(entry: Mapping[str, object], *, todo_items=None, handoff_snapshot=None):
    payload = model_handoff_payload(entry)
    if payload is None:
        return None
    archive = (handoff_snapshot or {}).get("handoffArchive", {}) or entry.get("_handoffArchive", {})
    graph = parse_handoff_graph(payload)
    narrative = graph is None
    if narrative:
        machine = archive.get(NATIVE_MACHINE_HANDOFF_ID)
        if not machine or (graph := parse_handoff_graph(machine["text"])) is None:
            return None
    full_graph = restore_working_handoff(graph, archive)
    overflow = full_graph is not graph
    authoritative = project_requirement_tasks(full_graph, todo_items)
    view = handoff_view(authoritative, todo_items=todo_items)
    if not overflow:
        graph = authoritative
    elif not narrative:
        for key in ("readyTaskIds", "openIssueIds", "recoverTaskIds", "uncoveredRequirementIds"):
            if key in view:
                if any(node_id not in graph["nodes"] for node_id in view[key]):
                    view[f"{key}Total"] = len(view[key])
                view[key] = [node_id for node_id in view[key] if node_id in graph["nodes"]]
        if "resumeReads" in view:
            view["resumeReads"] = {key: row for key, row in view["resumeReads"].items() if key in graph["nodes"]}
    index = next((node for node in full_graph["nodes"].values() if node.get("settledOperationIndex")), {})
    recent = {"recentSettledOperations": list(settled_operation_rows(index))}
    if index.get("settledPage"):
        recent["olderOperationsMessageId"] = index["settledPage"]
    from backend.agent.handoff_reads import handoff_read_facts, read_tail_operations
    recent.update(handoff_read_facts(authoritative, view, recent["recentSettledOperations"], archive,
                                     lambda: read_tail_operations((handoff_snapshot or {}).get("messages", ()), model_handoff_payload)))
    if narrative:
        nodes = authoritative["nodes"]
        frontier = {}
        for key in ("readyTaskIds", "openIssueIds", "uncoveredRequirementIds"):
            if key not in view:
                continue
            ids = view[key]
            frontier[key] = ids[:24]
            total = view.get(f"{key}Total", len(ids))
            if total > len(frontier[key]):
                frontier[f"{key}Total"] = total
        details = [*view["readyTaskIds"][:4], *view["openIssueIds"][:4], *view.get("uncoveredRequirementIds", [])[:4]]
        frontier["details"] = {key: nodes[key]["text"][:160] for key in details}
        for key in details:
            facts = nodes[key].get("facts")
            if isinstance(facts, list):
                frontier.setdefault("facts", {})[key] = [
                    {"text": fact["text"][:160], "evidence": [
                        {"type": pointer["type"], "id": pointer["id"]} for pointer in fact["evidence"][:1]
                        if len(pointer["id"]) <= 160 and len(pointer["type"]) <= 32
                    ]} for fact in facts[-2:]
                ]
            elif isinstance(facts, str):
                frontier.setdefault("facts", {})[key] = facts[:160]
        milestones = []
        for key, node in reversed(full_graph["nodes"].items()):
            if node.get("status") != "done" or node.get("settledOperationIndex"):
                continue
            pointer = next((row["id"] for row in node.get("evidence", ()) if row["id"].startswith("subgraph:")), None)
            if pointer or node.get("milestone"):
                milestones.append({"id": key, "summary": node["text"][:160],
                                   **({"keyOutputs": node["keyOutputs"]}
                                      if node.get("keyOutputs") else {}),
                                   **({"messageId": pointer} if pointer else {})})
            if len(milestones) == 4:
                break
        frontier["completedMilestones"] = milestones
        frontier.update(recent)
        frontier["messageId"] = NATIVE_MACHINE_HANDOFF_ID
        if overflow:
            frontier["fullGraphMessageId"] = next(node["archivedWorkingSet"] for node in graph["nodes"].values()
                                                  if node.get("archivedWorkingSet"))
        prefix, projection = MODEL_HANDOFF_PREFIX + payload + "\n\nCurrent handoff graph (data): ", frontier
    else:
        prefix, projection = MODEL_HANDOFF_PREFIX, {**task_narrative(graph), **view, **recent}
    recovering = set(view.get("recoverTaskIds", ()))
    for key in projection["readyTaskIds"]:
        node = authoritative["nodes"][key]
        operation = node.get("operationRef") or {}
        if key in recovering and isinstance(identity := operation.get("id"), str):
            field = "recoverReceipts" if operation.get("kind") == "receipt" else "recoverOperations"
            projection.setdefault(field, {})[key] = identity
        elif node.get("correctionReceiptId"):
            projection.setdefault("recoverReceipts", {})[key] = node["correctionReceiptId"]
    if not narrative and handoff_snapshot and handoff_snapshot.get("handoffArchive"):
        from agent_handoff_operations import native_handoff_package_inputs

        if package_inputs := native_handoff_package_inputs(handoff_snapshot, graph):
            projection["packageInputsByPreflightNode"] = package_inputs
    return prefix, projection


def _native_handoff_revision(snapshot: Mapping[str, Any]) -> int:
    inline = snapshot.get("compactionRecovery", ())
    index = snapshot.get("compactionRecoveryIndex", ())
    if inline and index:
        return len({recovery_identity(entry) for entries in (index, inline) for entry in entries})
    return len(inline or index)


def native_handoff_message_sources(snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    humans = set(human_indices(snapshot))
    revision = _native_handoff_revision(snapshot)
    stored = snapshot.get("handoffArchive", {})
    inputs = {key: {field: copy.deepcopy(item[field]) for field in ("id", "source", "text", "references") if field in item}
              for key, item in stored.items() if item["source"] == RuntimeInputSource.USER}
    for index, item in enumerate(snapshot["messages"]):
        if item.get("role") != "user" or item.get("hidden") is True:
            continue
        text = item.get("content")
        source = item.get("runtimeInputSource")
        if index in humans:
            source = RuntimeInputSource.USER
            text = item.get("handoffSourceText", text)
        elif source in {RuntimeInputSource.PARENT_AGENT, RuntimeInputSource.AGENT_RELAY,
                        RuntimeInputSource.GOAL, RuntimeInputSource.EXTERNAL_AGENT, RuntimeInputSource.RETRY}:
            try:
                quoted = json.loads(text.partition(": ")[2])
            except ValueError:
                continue
            if not isinstance(quoted, dict) or quoted.get("source") != source:
                continue
            text = quoted.get("text")
        else:
            continue
        if isinstance(text, str) and (text.strip() or item.get("handoffAttachments")):
            message_id = str(item.get("messageId") or f"native:{snapshot['turnId']}:{revision}:{index}")
            references = user_handoff_references(item, message_id)
            inputs.setdefault(message_id, {"id": message_id, "source": RuntimeInputSource(source).value, "text": text,
                                           **({"references": references} if references else {})})
    return list(inputs.values())


def _last_native_public_reply(messages, attempts, start=0, end=None):
    for index in range((len(messages) if end is None else end) - 1, start - 1, -1):
        item = messages[index]
        if item.get("role") != "assistant" or model_handoff_payload(item) is not None:
            continue
        if index in attempts and attempts[index]["status"] != "accepted_by_host":
            return None
        if public := public_assistant_messages(item):
            return index, public[-1]["text"]
        calls = item.get("tool_calls") or []
        if (not calls or end is not None) and isinstance(item.get("content"), str) and item["content"].strip():
            return index, item["content"]
        if text := action_text(calls):
            return index, text
    return None


def _pending_suffix(messages: list[dict[str, Any]]) -> int:
    last_assistant = next((index for index in range(len(messages) - 1, -1, -1) if messages[index].get("role") == "assistant"), len(messages))
    if last_assistant == len(messages):
        return last_assistant
    calls = {call["id"] for call in messages[last_assistant].get("tool_calls") or []}
    settled = {item["tool_call_id"] for item in messages[last_assistant + 1:] if item.get("role") == "tool"}
    return last_assistant if calls - settled else len(messages)


def inject_native_handoff_context(messages: list[dict[str, Any]], current_context: list[dict[str, Any]]) -> list[dict[str, Any]]:
    boundary = _pending_suffix(messages)
    return [*messages[:boundary], *current_context, *messages[boundary:]]


def _native_task_boundaries(snapshot: dict[str, Any]) -> list[int]:
    humans = set(human_indices(snapshot))
    task_sources = {RuntimeInputSource.PARENT_AGENT, RuntimeInputSource.GOAL,
                    RuntimeInputSource.EXTERNAL_AGENT, RuntimeInputSource.RETRY}
    return [index for index, item in enumerate(snapshot["messages"]) if index in humans
            or (item.get("role") == "user" and item.get("runtimeInputSource") in task_sources)]


def _native_input_message(message: str, source: RuntimeInputSource) -> dict[str, str]:
    return {
        "role": "user", "content": source.model_text(message),
        **({"runtimeInputSource": source.value} if not source.is_human else {}),
    }


def _historical_native_user(item: dict[str, Any]) -> dict[str, Any]:
    text = item["text"]
    message = {"role": "user", "content": text}
    if isinstance(item.get("messageId"), str) and item["messageId"]:
        message["messageId"] = item["messageId"]
    if isinstance(item.get("sourceText"), str) and item["sourceText"] != text:
        message["handoffSourceText"] = item["sourceText"]
    if isinstance(item.get("handoffAttachments"), list) and item["handoffAttachments"]:
        message["handoffAttachments"] = handoff_attachments(item["handoffAttachments"])
    return message


def _unique_missing_human_rows(rows: list[dict[str, Any]], seen_ids: set[str]) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    for row in rows:
        message_id = row.get("messageId")
        if isinstance(message_id, str) and message_id:
            if message_id in seen_ids:
                continue
            seen_ids.add(message_id)
        unique.append(row)
    return unique


def _archive_native_user_pastes(snapshot: dict[str, Any], indices: list[int]) -> None:
    archive = snapshot.get("handoffArchive", {})
    revision = _native_handoff_revision(snapshot)
    for index in indices:
        item = snapshot["messages"][index]
        message_id = item.get("messageId") or f"native:{snapshot['turnId']}:{revision}:{index}"
        snapshot["messages"][index] = archive_native_user_paste(archive, message_id, item)
    if archive:
        snapshot["handoffArchive"] = archive


def _relay_input_id(value: object) -> str:
    return value if isinstance(value, str) and classify_steer(value) is RuntimeInputSource.AGENT_RELAY else ""


def native_runtime_state_content(message: dict[str, Any]) -> str:
    content = message.get("content")
    if message.get("role") == "system" and isinstance(content, str) and content.startswith(NATIVE_RUNTIME_STATE_PREFIX):
        return content
    return ""


def native_runtime_observation(content: str) -> dict[str, Any]:
    return {"role": "system", "content": content, "runtimeObservation": True}


# Read the exact screenshot segment written by the desktop receipt formatter
# in sessions recorded before the typed continuation fields were added.
_DESKTOP_SCREENSHOT_RECEIPT = re.compile(
    r"(?:^|; )(?:screenshot=\()?operation=screenshot; [^()\r\n]*?\bwindowHandle=([1-9]\d*); "
    r"[^()\r\n]*?\binputReady=True; screenshotId=([A-Za-z0-9_.-]+)(?=$|[;)])"
)


def native_compaction_continuation(snapshot: dict[str, Any], blocks: dict[str, Any], *, mid_turn: bool) -> dict[str, Any]:
    """Retain the most recent exchange and the active turn's desktop coordinates as facts."""
    observation: dict[str, Any] = {}
    inherited_guidance = None
    for row in blocks["taskInputs"]:
        if "historicalReplyAttempt" in row:
            observation["historicalReplyAttempt"] = row["historicalReplyAttempt"]
    latest = next((row for row in reversed(blocks["taskInputs"]) if row["source"] == RuntimeInputSource.USER), {})
    user_text = latest.get("verbatimText", "").strip()
    if user_text and latest.get("previousReply"):
        observation["recentUserExchange"] = {
            "assistant": redact_user_context_text(latest["previousReply"]),
            **({"user": redact_user_context_text(user_text)} if len(user_text) <= 160 else {}),
            "messageId": latest["id"],
        }
    desktop_seen = not mid_turn
    user_seen = not user_text or "recentUserExchange" in observation
    for index in range(len(snapshot["messages"]) - 1, -1, -1):
        row = snapshot["messages"][index]
        content = row.get("content")
        current_turn = index >= snapshot["activeTurnStart"]
        if inherited_guidance is not None and user_seen and (desktop_seen or not current_turn):
            break
        if row.get("runtimeObservation") is True and content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX):
            try:
                data = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            exchange = data.get("recentUserExchange")
            if not user_seen and isinstance(exchange, dict) and exchange.get("messageId") == latest.get("id"):
                observation["recentUserExchange"] = exchange
                latest.setdefault("previousReply", exchange["assistant"])
                user_seen = True
            if inherited_guidance is None and isinstance(data.get("archivedGuidanceReads"), list):
                inherited_guidance = [dict(item) for item in data["archivedGuidanceReads"]
                                      if isinstance(item, dict)]
            if not desktop_seen and current_turn and isinstance(data.get("desktopWindowObservation"), dict):
                observation["desktopWindowObservation"] = data["desktopWindowObservation"]
                desktop_seen = True
        elif not desktop_seen and current_turn and row["role"] == "tool":
            try:
                data = json.loads(content)
            except ValueError:
                continue
            receipts = data.get("observations") if isinstance(data, dict) else None
            if not isinstance(receipts, list):
                continue
            for receipt in reversed(receipts):
                if isinstance(receipt, dict) and receipt.get("runtimeTool") == "vrcforge_agent_desktop_action":
                    if isinstance(anchor := receipt.get("desktopWindowObservation"), dict):
                        observation["desktopWindowObservation"] = anchor
                    elif (isinstance(text := receipt.get("observation"), str)
                          and (match := _DESKTOP_SCREENSHOT_RECEIPT.search(text))):
                        observation["desktopWindowObservation"] = {
                            "windowHandle": int(match[1]), "screenshotId": match[2],
                        }
                    desktop_seen = True
                    break
    if inherited_guidance:
        observation["archivedGuidanceReads"] = inherited_guidance
    return observation


def _native_runtime_state_boundary(message: dict[str, Any]) -> bool:
    return message.get("role") == "user" or message.get("runtimeTurnTrigger") is True


def project_native_runtime_state_history(messages: list[dict[str, Any]], *, user_feedback=None) -> list[dict[str, Any]]:
    """Keep the first state of each run at its original cache-prefix position."""
    projected = []
    previous = ""
    visible = []
    # Provider messages omit source IDs. Consume the corresponding original
    # human rows in order so a later answer cannot change an earlier quote.
    human_rows = iter(user_feedback) if user_feedback is not None else None

    def record_answer(row):
        if row.get("hidden") or row.get("runtimeInputSource"):
            return
        content = row.get("content")
        if isinstance(content, list):
            content = "\n".join(part["text"] for part in content if isinstance(part, dict) and isinstance(part.get("text"), str))
        if isinstance(content, str):
            visible.append((str(row.get("messageId") or "").removeprefix("question-answer:"), content))

    def project_context(message, payload):
        task, investigation = feedback_projection(payload.get("questionTask"), payload.get("investigationContext"), visible)
        if payload.get("questionTask") is not None:
            payload["questionTask"] = task
        if payload.get("investigationContext") is not None:
            payload["investigationContext"] = investigation
        return {**message, "content": NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))}

    for message in messages:
        if message.get("role") == "user":
            record_answer(next(human_rows) if human_rows is not None else message)
        if _native_runtime_state_boundary(message):
            previous = ""
        state = native_runtime_state_content(message)
        if state:
            if state == previous:
                continue
            previous = state
            # Older runs embedded prior answers in the privileged state message.
            # Split only the model projection and preserve the saved transcript.
            if '"questionTask"' in state:
                try:
                    payload = json.loads(state[len(NATIVE_RUNTIME_STATE_PREFIX):])
                except ValueError:
                    payload = None
                if isinstance(payload, dict) and isinstance(payload.get("questionTask"), dict):
                    quoted = {"questionTask": payload.pop("questionTask")}
                    projected.append({**message, "content": NATIVE_RUNTIME_STATE_PREFIX + json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":"))})
                    projected.append(project_context({"role": "system"}, quoted))
                    continue
        content = message.get("content")
        if (message.get("role") == "system" and isinstance(content, str)
                and content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
                and ('"questionTask"' in content or '"investigationContext"' in content)):
            try:
                context = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
            except ValueError:
                context = None
            if isinstance(context, dict):
                message = project_context(message, context)
        projected.append(message)
    return projected


def native_model_history(messages: list[dict[str, Any]], *, handoff_snapshot=None, provider_route: str = "",
                         todo_items=None, render_handoff=model_handoff_continuation) -> list[dict[str, Any]]:
    """Translate saved authorship at the shared provider boundary, including older hidden host notes."""
    compacted = any(model_handoff_payload(item) is not None for item in messages)
    narrative = NATIVE_MACHINE_HANDOFF_ID in (handoff_snapshot or {}).get("handoffArchive", {})
    snapshot = handoff_snapshot or {}
    humans = set(snapshot.get("humanUserMessageIndices", ()))
    legacy_host_notes, human_text = set(), set()
    for index, row in enumerate(snapshot.get("messages", ()) if "humanUserMessageIndices" in snapshot else ()):
        if row.get("role") != "user" or not isinstance(text := row.get("content"), str):
            continue
        if index in humans:
            human_text.add(text)
        elif not (row.get("runtimeInputSource") or row.get("messageId") or row.get("handoffUser")):
            legacy_host_notes.add(text)
    legacy_host_notes.difference_update(human_text)

    def is_legacy_host_note(row):
        return (row.get("role") == "user" and not (row.get("messageId") or row.get("handoffUser") or row.get("runtimeInputSource"))
                and isinstance(content := row.get("content"), str) and content in legacy_host_notes)
    projected = []
    todos = todo_items
    for item in reversed(messages) if todos is None else ():
        content = item.get("content")
        if (not (item.get("runtimeObservation") is True or is_legacy_host_note(item))
                or not isinstance(content, str) or not content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)):
            continue
        try:
            payload = json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("activeTodo"), list):
            todos = payload["activeTodo"]
            break
    user_feedback = []
    for item in handoff_provider_messages(messages):
        record = {key: value for key, value in item.items()
                  if key not in {"runtimeInputSource", "messageId", "handoffUser", "handoffOmittedCallId",
                                  "handoffSourceText", "handoffAttachments", "handoffReferences"}}
        origin = record.pop("providerRoute", None)
        if provider_route and record.get("role") == "assistant" and origin != provider_route:
            # The target adapter encodes canonical calls and their matching results.
            # Signed thinking, encrypted output and protocol hints belong to the source.
            record = {key: record[key] for key in ("role", "content", "tool_calls") if key in record}
            if not record.get("content") and not record.get("tool_calls"):
                continue
        content = record.get("content")
        if item.get("handoffUser"):
            prefix = f"[User message {item['messageId']}]\n"
            if isinstance(content, str):
                record["content"] = prefix + content
            elif isinstance(content, list):
                record["content"] = [{"type": "text", "text": prefix}, *content]
        if compacted and (handoff := render_handoff(record, todo_items=todos, handoff_snapshot=handoff_snapshot)):
            record["content"] = handoff
        if record.get("role") == "user":
            if item.get("hidden") is True or item.get("handoffOmittedCallId") or is_legacy_host_note(item):
                record = native_runtime_observation(record["content"])
            elif item.get("runtimeInputSource"):
                record.update(role="system", runtimeTurnTrigger=True)
                if isinstance(content, list):
                    text_parts = [part for part in content if part.get("type") in {"text", "input_text"}]
                    record["content"] = "\n".join(part["text"] for part in text_parts)
                    record["runtimeTurnMedia"] = [part for part in content if part not in text_parts]
        if record.get("role") == "user":
            user_feedback.append(item)
        projected.append(record)
    if compacted and not narrative and handoff_snapshot and (inventories := archived_package_inventories(handoff_snapshot)):
        inventory_context = {
            "partialPackageInspections": inventories,
            "nextAction": "These source archives were already found and opened. Use their exact filenames in the supplied "
                          "directory to continue inspection. A project lookup or a partial inventory cannot prove a "
                          "source file is missing. To read a historical receipt use read_tool_result with receiptId=callId. "
                          "A historicalResultRef is not a current-turn cursor. An inspection does not attest installation.",
        }
        projected = inject_native_handoff_context(projected, [{"role": "system", "content":
            NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(inventory_context, ensure_ascii=False, separators=(",", ":"))}])
    project_investigations(projected, NATIVE_RUNTIME_CONTEXT_PREFIX, NATIVE_RUNTIME_STATE_PREFIX, MODEL_HANDOFF_PREFIX)
    return project_native_runtime_state_history(projected, user_feedback=user_feedback)


@dataclass(frozen=True)
class AgentRuntimeSessionStatePorts:
    """Capabilities required by the in-memory runtime-session state owner.

    Optional storage is scoped to gateway-owned native history only, never
    approvals or execution. Lifetime and re-entrant lock belong to the gateway.
    """

    shared_state_lock: AbstractContextManager[Any]
    native_history_store: NativeHistoryStore | None = None
    discard_result_snapshots: Callable[[str], None] | None = None
    cancelled_turns: Callable[[str], dict[str, str]] | None = None
    recover_native_results: Callable[[str, dict[str, Any], set[str]], dict[str, str]] | None = None


class AgentRuntimeSessionState(SessionTaskRecords, SessionTurnHistory):
    """Own runtime sessions, cancellation markers, steer mailboxes, and stream identity."""

    MAX_STEER_MAILBOX = 20
    MAX_FINAL_RESPONSES = 8
    # Bound an individual provider receipt, not the accumulated local session.
    # Model request capacity is enforced by the planner's verified token guard.
    MAX_NATIVE_RESPONSE_BYTES = 2 * 1024 * 1024

    __slots__ = (
        "_ports",
        "_sessions",
        "_cancelled_targets",
        "_turn_controls",
        "_session_locks",
        "_active_turns", "_active_tool_steps",
        "_active_turn_routing",
        "_waiting_turns",
        "_subagent_parent_turns",
        "_finalizing_turns",
        "_exclusive_turns",
        "_final_responses",
        "_steer_mailboxes",
        "_steer_seen_ids",
        "_native_conversations",
        "_native_steer_base",
        "_native_media",
        "_stream_context",
        "_user_adjustments",
        "_native_loaded",
        "_native_compaction_attempts",
        "_selection_flush_depth",
        "_dirty_native_selections",
    )

    def __init__(self, ports: AgentRuntimeSessionStatePorts) -> None:
        self._ports = ports
        self._sessions: dict[str, dict[str, Any]] = {}
        # Cancellation is scoped to one identity tuple.  A session-only target
        # is represented with empty turn/client fields and intentionally keeps
        # the supported "stop every turn in this session" behavior.
        self._cancelled_targets: dict[tuple[str, str, str], str] = {}
        self._turn_controls: dict[tuple[str, str], RuntimeTurnControl] = {}
        self._session_locks: dict[str, threading.RLock] = {}
        self._active_tool_steps: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._active_turns: dict[tuple[str, str], str] = {}
        self._active_turn_routing: dict[tuple[str, str], tuple[str, str, dict[str, str], dict[str, str]]] = {}
        self._waiting_turns: dict[tuple[str, str], tuple[str, threading.Event]] = {}
        self._subagent_parent_turns: dict[tuple[str, str], tuple[str, str, str]] = {}
        self._finalizing_turns: set[tuple[str, str]] = set()
        self._exclusive_turns: set[tuple[str, str]] = set()
        self._final_responses: dict[str, list[dict[str, Any]]] = {}
        self._steer_mailboxes: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self._steer_seen_ids: dict[tuple[str, str], set[str]] = {}
        self._native_conversations: dict[str, dict[str, Any]] = {}
        self._native_steer_base: dict[str, tuple[dict, dict, tuple | None]] = {}
        self._native_media: dict[str, ToolMediaHistory] = {}
        self._stream_context = threading.local()
        self._user_adjustments: dict[tuple[str, str], dict[str, Any]] = {}
        self._native_loaded: set[str] = set()
        self._native_compaction_attempts: dict[str, tuple[str, set[int]]] = {}
        self._selection_flush_depth: dict[str, int] = {}
        self._dirty_native_selections: set[str] = set()

    def _session_lock(self, session_id: str) -> AbstractContextManager[Any]:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = self._session_locks.setdefault(session_id, threading.RLock())
        return lock

    def _load_native(self, session_id: str, binding: str | None = None,
                     *, saved: dict[str, Any] | None = None) -> None:
        current = self._native_conversations.get(session_id)
        if session_id in self._native_loaded and (binding is None or (current is not None and current["binding"] == binding)):
            return
        if saved is None:
            store = self._ports.native_history_store
            saved = store.load(session_id, binding) if store else None
        if saved is not None:
            native = saved.get("native")
            if not isinstance(native, dict):
                raise ValueError("Saved native history is invalid")
            if saved.get("sessionReadOnly") is True and "compactionPressureLimit" not in native:
                native = {**native, "compactionPressureLimit": 0}
            normalized = self._validate_owned_native_snapshot(native, binding=native.get("binding"))
            selections = saved.get("selections")
            if not isinstance(selections, dict) or any(
                not isinstance(block, str) or not block or
                (names is not None and (not isinstance(names, list) or any(not isinstance(n, str) or not n for n in names)))
                for block, names in selections.items()
            ):
                raise ValueError("Saved native tool selections are invalid")
            if (not normalized.get("turnClosed") and self._ports.cancelled_turns
                    and normalized["turnId"] in self._ports.cancelled_turns(session_id).values()):
                normalized = closed_native_turn(normalized, NATIVE_RUNTIME_CONTEXT_PREFIX)
            self._native_conversations[session_id] = normalized
            session = self._sessions.setdefault(session_id, {"id": session_id, "turns": []})
            session["internalToolBlocks"] = sorted({"core", *selections})
            session["internalToolSelections"] = copy.deepcopy(selections)
        self._native_loaded.add(session_id)

    @classmethod
    def _validate_owned_native_snapshot(cls, native: dict[str, Any], *, binding: str) -> dict[str, Any]:
        if "compactionRecovery" not in native:
            return cls._validate_native_snapshot(native, binding=binding)
        # Store or runtime intake already admitted every body carried by this snapshot.
        fields = dict(native)
        bodies = fields.pop("compactionRecovery")
        return {**cls._validate_native_snapshot(fields, binding=binding), "compactionRecovery": bodies}

    @classmethod
    def _project_snapshot(
        cls, native: dict[str, Any], binding: str, legacy: str, provider_route: str, *, scoped_source: bool = False,
    ) -> dict[str, Any] | None:
        source = native["binding"]
        if source == binding:
            return native
        if source.startswith("project:"):
            return None
        known_projects = {
            project_native_binding(project)
            for item in native["messages"] if cls._is_native_runtime_state_message(item)
            if (project := json.loads(item["content"][len(NATIVE_RUNTIME_STATE_PREFIX):]).get("projectPath"))
        }
        if known_projects and known_projects != {binding}:
            return None
        if not (source == legacy or known_projects or scoped_source):
            return None
        candidate = copy.deepcopy(native)
        candidate["binding"] = binding
        candidate.pop("toolDirectories", None)
        if source == legacy and provider_route:
            for item in candidate["messages"]:
                if item["role"] == "assistant":
                    item.setdefault("providerRoute", provider_route)
        return candidate

    def prepare_project_history(self, session_id: str, binding: str, legacy: str, provider_route: str,
                                *, frozen: dict[str, Any] | None = None, scoped_source: bool = False) -> dict[str, Any] | None:
        """Adopt one proven legacy history on first use of this session and project."""
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            existing = self._native_conversations.get(session_id)
            if existing is not None and existing["binding"] != binding:
                existing = None
            store = self._ports.native_history_store
            if existing is None and store:
                for saved in store.legacy_snapshots(session_id):
                    native = saved["native"]
                    candidate = self._project_snapshot(native, binding, legacy, provider_route,
                        scoped_source=scoped_source and frozen is not None and frozen["binding"] == native["binding"])
                    if candidate is not None:
                        self._load_native(session_id, native["binding"], saved=saved)
                        projected = self._validate_owned_native_snapshot(candidate, binding=binding)
                        existing = self._save_native(session_id, projected)
                        break
            previous = self._native_conversations.get(session_id)
            if existing is None and previous and previous["binding"] != binding:
                # A known session ID can open a different project. Do not let
                # its old discovery selections leak into a fresh conversation.
                self._native_conversations.pop(session_id, None)
                session = self._sessions.get(session_id, {})
                session.pop("internalToolSelections", None)
                session.pop("internalToolBlocks", None)
            if frozen is not None:
                candidate = self._project_snapshot(frozen, binding, legacy, provider_route, scoped_source=scoped_source)
                if candidate is None:
                    raise ValueError("Frozen native history does not belong to this project.")
                # A legacy approval may arrive after its history was adopted on another model.
                # Recover only route stamps already attached to identical durable messages.
                if existing and frozen["binding"] != binding:
                    for current, item in zip(existing["messages"], candidate["messages"]):
                        if current.get("providerRoute") and {k: v for k, v in current.items() if k != "providerRoute"} == item:
                            item["providerRoute"] = current["providerRoute"]
                return candidate
            return None

    def _save_native(self, session_id: str, candidate: dict[str, Any], *, selections: dict | None = None) -> dict[str, Any]:
        store = self._ports.native_history_store
        if store and session_id not in self._native_steer_base:
            saved = selections if selections is not None else serialize_tool_selections(self._sessions.get(session_id) or {})
            if "compactionRecovery" in candidate:
                candidate = store.archive_recoveries(session_id, candidate)
            store.save(session_id, candidate, saved)
        if selections is not None and session_id in self._sessions:
            replacement = {}
            apply_tool_block_selection_update(replacement, loads=selections)
            self._sessions[session_id].update(replacement)
        previous = self._native_conversations.get(session_id)
        media = self._native_media.get(session_id)
        if media and previous and previous.get("compactionEpoch", 0) != candidate.get("compactionEpoch", 0):
            staged = self._native_steer_base.get(session_id)
            if staged and staged[2] is None:
                projection = media.rows, media.seen.copy(), media.delivered_sheets.copy()
                self._native_steer_base[session_id] = staged[0], staged[1], projection
            media.compact()
        self._native_conversations[session_id] = candidate
        self._native_loaded.add(session_id)
        self._dirty_native_selections.discard(session_id)
        return candidate

    def _save_native_selection(self, session_id: str) -> None:
        if self._selection_flush_depth.get(session_id, 0) > 0:
            self._dirty_native_selections.add(session_id)
            return
        current = self._native_conversations.get(session_id)
        if current is not None:
            self._save_native(session_id, current)

    @contextmanager
    def defer_native_selection_flush(self, session_id: str):
        sid = str(session_id or "").strip()
        if not sid:
            yield
            return
        with self._session_lock(sid):
            self._selection_flush_depth[sid] = self._selection_flush_depth.get(sid, 0) + 1
        try:
            yield
        finally:
            with self._session_lock(sid):
                depth = self._selection_flush_depth.get(sid, 0) - 1
                if depth <= 0:
                    self._selection_flush_depth.pop(sid, None)
                    self.flush_native_selection(sid)
                else:
                    self._selection_flush_depth[sid] = depth

    def flush_native_selection(self, session_id: str) -> None:
        sid = str(session_id or "").strip()
        if not sid:
            return
        with self._session_lock(sid):
            if sid not in self._dirty_native_selections:
                return
            current = self._native_conversations.get(sid)
            if current is None:
                self._dirty_native_selections.discard(sid)
                return
            self._save_native(sid, current)

    @property
    def shared_state_lock(self) -> AbstractContextManager[Any]:
        return self._ports.shared_state_lock

    def configure_native_store(self, store: NativeHistoryStore) -> None:
        with self._ports.shared_state_lock:
            self.clear()
            self._ports = replace(self._ports, native_history_store=store)

    def clear(self) -> None:
        with self._ports.shared_state_lock:
            self._sessions.clear()
            self._cancelled_targets.clear()
            for control in self._turn_controls.values():
                control.close()
            self._turn_controls.clear()
            self._active_turns.clear()
            self._active_tool_steps.clear()
            self._active_turn_routing.clear()
            for _turn, cancelled in self._waiting_turns.values():
                cancelled.set()
            self._waiting_turns.clear()
            self._subagent_parent_turns.clear()
            self._finalizing_turns.clear()
            self._exclusive_turns.clear()
            self._final_responses.clear()
            self._steer_mailboxes.clear()
            self._steer_seen_ids.clear()
            self._native_conversations.clear()
            self._native_steer_base.clear()
            self._native_media.clear()
            self._native_loaded.clear()
            self._native_compaction_attempts.clear()
            self._user_adjustments.clear()
            self._selection_flush_depth.clear()
            self._dirty_native_selections.clear()

    def user_adjustment(self, session_id: str, project_root: str) -> dict[str, Any] | None:
        with self._session_lock(session_id):
            return copy.deepcopy(self._user_adjustments.get((session_id, os.path.normcase(os.path.abspath(project_root)))))

    def todo_knowledge_source(self, session_id, project_root, live_ids, todo, *, delivered=None):
        """Keep the selected file and offset with the live work it was shown for."""
        with self._session_lock(session_id):
            session = (self._sessions.setdefault(session_id, {"id": session_id, "turns": []})
                       if delivered else self._sessions.get(session_id))
            if session is None or (not delivered and not session.get("todoKnowledgeSources")):
                return {}
            projects = session.setdefault("todoKnowledgeSources", {})
            sources = projects.setdefault(os.path.normcase(project_root), {})
            for key in sources.keys() - live_ids:
                del sources[key]
            if not todo:
                return {}
            key = todo["progressId"]
            # Explicitly removing then re-creating an ID gives it a new journal birth
            # time. An in-flight delivery for the retired work keeps its original key.
            created = todo.get("createdAt", "")
            if delivered:
                source = {k: delivered[k] for k in ("name", "file", "version", "target", "sources") if k in delivered}
                if "start" in delivered:
                    source["offset"] = delivered["start"]
                sources.setdefault(key, {})[created] = source
                return source
            source = sources.get(key, {}).get(created, {})
            if key in sources:
                sources[key] = {created: source} if source else {}
            return dict(source)

    def set_user_adjustment(self, session_id: str, project_root: str, value: dict[str, Any]) -> None:
        with self._session_lock(session_id):
            self._user_adjustments[(session_id, os.path.normcase(os.path.abspath(project_root)))] = copy.deepcopy(value)

    def general_read_roots(self, session_id: str) -> tuple[str, ...]:
        """Read the session's explicitly authored preexisting local roots."""
        with self._session_lock(session_id):
            store = self._ports.native_history_store
            return store.load_general_read_roots(session_id) if store and session_id else ()

    def grant_general_read_roots(self, session_id: str, roots: list[str]) -> tuple[str, ...]:
        """Commit canonical roots supplied by the trusted human input owner."""
        with self._session_lock(session_id):
            current = self.general_read_roots(session_id)
            store = self._ports.native_history_store
            merged = {os.path.normcase(root): root for root in current}
            for root in roots:
                merged.setdefault(os.path.normcase(root), root)
            authorized = tuple(merged.values())
            if store and session_id and authorized != current:
                store.save_general_read_roots(session_id, authorized)
            return authorized

    def checkpoint_choice(self, session_id: str) -> dict[str, Any] | None:
        """Return this live session's explicit checkpoint setting, if any."""
        with self._session_lock(str(session_id or "").strip()):
            session = self._sessions.get(str(session_id or "").strip())
            choice = session.get("checkpointChoice") if session else None
            return copy.deepcopy(choice) if isinstance(choice, dict) else None

    def set_checkpoint_choice(self, session_id: str, choice: dict[str, Any]) -> None:
        """Store a user-validated checkpoint setting with the owning session."""
        key = str(session_id or "").strip()
        if not key or not isinstance(choice, dict) or choice.get("mode") not in {"skip", "require"}:
            raise ValueError("Checkpoint choice requires a session and mode skip or require")
        with self._session_lock(str(session_id or "").strip()):
            session = self._sessions.setdefault(key, {"id": key, "turns": []})
            session["checkpointChoice"] = copy.deepcopy(choice)

    def session_count(self) -> int:
        return len(self._sessions)

    def discard_session(self, session_id: str) -> None:
        with self._ports.shared_state_lock, self._session_lock(session_id):
            if self._ports.discard_result_snapshots:
                self._ports.discard_result_snapshots(session_id)
            if self._ports.native_history_store:
                self._ports.native_history_store.delete(session_id)
            self._native_loaded.discard(session_id)
            self._native_compaction_attempts.pop(session_id, None)
            self._sessions.pop(session_id, None)
            self._native_conversations.pop(session_id, None)
            self._native_steer_base.pop(session_id, None)
            self._native_media.pop(session_id, None)
            for key in [key for key in self._waiting_turns if key[0] == session_id]:
                self._waiting_turns.pop(key)[1].set()
            for key in [key for key in self._user_adjustments if key[0] == session_id]:
                self._user_adjustments.pop(key, None)
            for key in {key for key in (*self._active_turns.keys(), *self._finalizing_turns) if key[0] == session_id}:
                self._active_turns.pop(key, None)
                self._active_tool_steps.pop(key, None)
                self._active_turn_routing.pop(key, None)
                self._finalizing_turns.discard(key)
                self._exclusive_turns.discard(key)
                self._steer_mailboxes.pop(key, None)
                self._steer_seen_ids.pop(key, None)
            self._subagent_parent_turns = {
                key: parent for key, parent in self._subagent_parent_turns.items() if key[0] != session_id
            }
            for target in tuple(self._cancelled_targets):
                if target[0] == session_id:
                    del self._cancelled_targets[target]
            for key in [key for key in self._turn_controls if key[0] == session_id]:
                self._turn_controls.pop(key).close()
            self._final_responses.pop(session_id, None)

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._session_lock(session_id):
            if session_id not in self._sessions:
                self._load_native(session_id)
            session = self._sessions.get(session_id)
            return copy.deepcopy(session) if session is not None else None

    def begin_native_auto_compaction(self, session_id: str, source_digest: str, context_limit: int) -> bool:
        with self._session_lock(session_id):
            previous_source, windows = self._native_compaction_attempts.get(session_id, ("", set()))
            if previous_source != source_digest:
                windows = set()
            if context_limit in windows:
                return False
            windows.add(context_limit)
            self._native_compaction_attempts[session_id] = (source_digest, windows)
            return True

    def session_summary(self, session_id: str) -> dict[str, Any]:
        with self._session_lock(session_id):
            session = self._sessions.get(session_id)
            if not session:
                return {"turnCount": 0, "restoredFromTranscript": False}
            return {
                "turnCount": len(session.get("turns", [])),
                "restoredFromTranscript": bool(session.get("restoredFromTranscript")),
            }

    @staticmethod
    def _native_required(value: Any, field: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"native {field} must be non-empty")
        return value

    @classmethod
    def _native_size_ok(cls, snapshot: dict[str, Any]) -> None:
        # Complete local history must remain saveable after a tool has run.
        # Do not conflate its serialized size with the model context window.
        native_messages_size_ok(snapshot.get("messages", []), max_bytes=cls.MAX_NATIVE_RESPONSE_BYTES)

    @staticmethod
    def _native_pending(snapshot: dict[str, Any]) -> set[str]:
        calls: set[str] = set()
        settled: set[str] = set()
        for message in snapshot.get("messages", []):
            if message.get("role") == "assistant":
                for call in message.get("tool_calls", []) or []:
                    calls.add(call["id"])
            elif message.get("role") == "tool":
                settled.add(message["tool_call_id"])
        return calls - settled

    @classmethod
    def _validate_native_assistant(cls, message: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(message, dict):
            raise ValueError("native assistant message must be an object")
        allowed = {"role", "content", "tool_calls", "reasoning_content", "reasoning", "thinking", "reasoning_details",
                   "responses_output", "gemini_parts", "anthropic_content", "provider_protocol", "providerRoute",
                   "server_tool_calls", "annotations", "grounding_metadata", "pause_turn"}
        message = {key: value for key, value in message.items() if key in allowed}
        if message.get("role") != "assistant":
            raise ValueError("native assistant role must be assistant")
        if "content" in message and message["content"] is not None and not isinstance(message["content"], str):
            raise ValueError("native assistant content must be string or null")
        if "reasoning_content" in message and message["reasoning_content"] is not None and not isinstance(message["reasoning_content"], str):
            raise ValueError("native reasoning_content must be string or null")
        validate_provider_blocks(message)
        if "providerRoute" in message and not (
            isinstance(message["providerRoute"], str) and len(message["providerRoute"]) == 64
            and all(ch in "0123456789abcdef" for ch in message["providerRoute"])
        ):
            raise ValueError("native assistant provider route is invalid")
        if "provider_protocol" in message and message["provider_protocol"] not in {"chat_completions", "responses", "messages", "generate_content"}:
            raise ValueError("native provider protocol is invalid")
        calls = message.get("tool_calls", [])
        if not isinstance(calls, list):
            raise ValueError("native tool_calls must be a list")
        seen: set[str] = set()
        normalized = copy.deepcopy(message)
        for call in calls:
            if not isinstance(call, dict) or not {"id", "type", "function"} <= call.keys():
                raise ValueError("native tool call shape is invalid")
            call_id = cls._native_required(call["id"], "call id")
            if call_id in seen:
                raise ValueError("native call id is duplicate")
            seen.add(call_id)
            if call["type"] != "function" or not isinstance(call["function"], dict) or not {"name", "arguments"} <= call["function"].keys():
                raise ValueError("native tool call function shape is invalid")
            cls._native_required(call["function"]["name"], "function name")
            if not isinstance(call["function"]["arguments"], str):
                raise ValueError("native function arguments must be raw string")
        if "responses_output" in message:
            responses_output = message["responses_output"]
            if not isinstance(responses_output, list) or not responses_output or len(responses_output) > 256:
                raise ValueError("native Responses output items are invalid")
            response_calls: list[tuple[str, str, str]] = []
            output_text: list[str] = []
            for item in responses_output:
                if not isinstance(item, dict) or not isinstance(item.get("type"), str):
                    raise ValueError("native Responses output item is invalid")
                item_type = item["type"]
                if item_type == "reasoning":
                    encrypted = item.get("encrypted_content")
                    content = item.get("content")
                    if not isinstance(encrypted, str) and not isinstance(content, list):
                        raise ValueError("native Responses encrypted reasoning item is invalid")
                    if "encrypted_content" in item and not isinstance(encrypted, str):
                        raise ValueError("native Responses encrypted reasoning item is invalid")
                    if "summary" in item and not isinstance(item["summary"], list):
                        raise ValueError("native Responses reasoning summary is invalid")
                    if "content" in item and not isinstance(item["content"], list):
                        raise ValueError("native Responses reasoning content is invalid")
                    if encrypted is None and any(
                        not isinstance(part, dict)
                        or part.get("type") != "reasoning_text" or not isinstance(part.get("text"), str)
                        for part in content
                    ):
                        raise ValueError("native Responses reasoning content is invalid")
                elif item_type == "message":
                    if item.get("role") != "assistant" or not isinstance(item.get("content"), list):
                        raise ValueError("native Responses assistant output item is invalid")
                    if "phase" in item and item["phase"] not in {"commentary", "final_answer"}:
                        raise ValueError("native Responses assistant phase is invalid")
                    if "metadata" in item and not isinstance(item["metadata"], dict):
                        raise ValueError("native Responses assistant metadata is invalid")
                    for content_item in item["content"]:
                        if not isinstance(content_item, dict) or content_item.get("type") not in {"output_text", "refusal"}:
                            raise ValueError("native Responses assistant content item is invalid")
                        content_type = content_item["type"]
                        if content_type == "output_text":
                            if "annotations" in content_item and not isinstance(content_item["annotations"], list):
                                raise ValueError("native Responses output annotations are invalid")
                            if "logprobs" in content_item and not isinstance(content_item["logprobs"], list):
                                raise ValueError("native Responses output logprobs are invalid")
                            text = content_item.get("text")
                        else:
                            text = content_item.get("refusal")
                        if not isinstance(text, str):
                            raise ValueError("native Responses assistant content text is invalid")
                        output_text.append(text)
                elif item_type == "web_search_call":
                    if "action" in item and not isinstance(item["action"], dict):
                        raise ValueError("native Responses web search action is invalid")
                elif item_type == "function_call":
                    if "namespace" in item and item["namespace"] != "vrcforge":
                        raise ValueError("native Responses function call namespace is invalid")
                    call_id = cls._native_required(item.get("call_id"), "Responses call id")
                    name = cls._native_required(item.get("name"), "Responses function name")
                    arguments = item.get("arguments")
                    if not isinstance(arguments, str) or any(existing[0] == call_id for existing in response_calls):
                        raise ValueError("native Responses function call is invalid")
                    response_calls.append((call_id, name, arguments))
                else:
                    raise ValueError("native Responses output item type is unsupported")
                for key in ("id", "status", "created_by"):
                    if key in item and not isinstance(item[key], str):
                        raise ValueError("native Responses output item metadata is invalid")
            expected_calls = [
                (call["id"], call["function"]["name"], call["function"]["arguments"])
                for call in calls
            ]
            if response_calls != expected_calls:
                raise ValueError("native Responses output calls do not match the assistant receipt")
            if "content" in message and "".join(output_text) != (message["content"] or ""):
                raise ValueError("native Responses output text does not match the assistant receipt")
            try:
                serialized = json.dumps(responses_output, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            except (TypeError, ValueError) as exc:
                raise ValueError("native Responses output items are not JSON-safe") from exc
            if len(serialized.encode("utf-8")) > cls.MAX_NATIVE_RESPONSE_BYTES:
                raise ValueError("native Responses output items exceed the size limit")
        return normalized

    @classmethod
    def _validate_native_snapshot(
        cls, snapshot: dict[str, Any], *, binding: str,
    ) -> dict[str, Any]:
        required = {"binding", "turnId", "messages", "activeTurnStart"}
        if not isinstance(snapshot, dict) or not required <= snapshot.keys():
            raise ValueError("native snapshot fields are invalid")
        if "activeDispatchCallId" in snapshot and not isinstance(snapshot["activeDispatchCallId"], str):
            raise ValueError("native dispatch marker must be a string")
        if "activeParallelReadIds" in snapshot:
            ids = snapshot["activeParallelReadIds"]
            if (not isinstance(ids, list) or len(ids) >= MAX_PARALLEL_READS
                    or any(not isinstance(item, str) or not item for item in ids)
                    or len(set(ids)) != len(ids)):
                raise ValueError("native parallel dispatch markers are invalid")
        validate_inventory_snapshot(snapshot)
        if snapshot["binding"] != binding:
            raise ValueError("native snapshot binding mismatch")
        cls._native_required(snapshot["binding"], "binding")
        cls._native_required(snapshot["turnId"], "turn id")
        messages = snapshot["messages"]
        if not isinstance(messages, list):
            raise ValueError("native snapshot messages must be a list")
        active_turn_start = snapshot["activeTurnStart"]
        if not isinstance(active_turn_start, int) or isinstance(active_turn_start, bool):
            raise ValueError("native active turn boundary is invalid")
        closed = snapshot.get("turnClosed") is True
        if active_turn_start < 0 or (active_turn_start != len(messages) if closed else active_turn_start >= len(messages)):
            raise ValueError("native active turn boundary is invalid")
        calls: set[str] = set()
        pending: set[str] = set()
        normalized_messages: list[dict[str, Any]] = []
        scan_policies_seen: set[str] = set()
        for index, message in enumerate(messages):
            if not isinstance(message, dict):
                raise ValueError("native snapshot message must be an object")
            role = message.get("role")
            if role == "user":
                message = {k: v for k, v in message.items() if k in {
                    "role", "content", "hidden", "runtimeInputSource", "messageId", "handoffUser",
                    "handoffOmittedCallId", "handoffSourceText", "handoffAttachments", "handoffReferences"}}
                if ("content" not in message
                        or ("hidden" in message and message["hidden"] is not True)
                        or not isinstance(message["content"], str) or not message["content"].strip()):
                    raise ValueError("native user message shape is invalid")
                if "messageId" in message:
                    cls._native_required(message["messageId"], "message id")
                if "handoffUser" in message and (message["handoffUser"] is not True or "messageId" not in message):
                    raise ValueError("native projected user message is invalid")
                if "handoffOmittedCallId" in message:
                    cls._native_required(message["handoffOmittedCallId"], "handoff transaction call id")
                if "handoffSourceText" in message and not isinstance(message["handoffSourceText"], str):
                    raise ValueError("native handoff source text is invalid")
                if "handoffAttachments" in message and (not isinstance(message["handoffAttachments"], list)
                        or handoff_attachments(message["handoffAttachments"]) != message["handoffAttachments"]):
                    raise ValueError("native handoff attachment records are invalid")
                if "handoffReferences" in message and (not isinstance(message["handoffReferences"], list)
                        or handoff_references(message["handoffReferences"]) != message["handoffReferences"]):
                    raise ValueError("native handoff references are invalid")
                if "runtimeInputSource" in message and (
                    not isinstance(message["runtimeInputSource"], str)
                    or RuntimeInputSource(message["runtimeInputSource"]).is_human
                ):
                    raise ValueError("native runtime input source is invalid")
                if pending:
                    raise ValueError("native snapshot has pending tool calls before user message")
                normalized_messages.append(copy.deepcopy(message))
            elif role == "assistant":
                normalized = cls._validate_native_assistant(message)
                if pending:
                    raise ValueError("native snapshot has pending tool calls before assistant message")
                for call in normalized.get("tool_calls", []) or []:
                    call_id = call["id"]
                    if call_id in calls:
                        raise ValueError("native call id is duplicate")
                    calls.add(call_id)
                    pending.add(call_id)
                normalized_messages.append(normalized)
            elif role == "tool":
                if not isinstance(message.get("content"), str):
                    raise ValueError("native tool message shape is invalid")
                call_id = cls._native_required(message.get("tool_call_id"), "call id")
                if call_id not in pending:
                    raise ValueError("native tool call is orphaned or already settled")
                pending.remove(call_id)
                normalized_messages.append({"role": role, "tool_call_id": call_id, "content": message["content"]})
            elif role == "system":
                if message.get("runtimeObservation") is True:
                    if pending:
                        raise ValueError("native conversation has pending tool calls before runtime observation")
                    cls._native_required(message.get("content"), "runtime observation")
                    normalized_messages.append(native_runtime_observation(message["content"]))
                    continue
                if is_output_continuation_control(message):
                    if pending:
                        raise ValueError("output continuation cannot interrupt pending tool calls")
                    normalized_messages.append(copy.deepcopy(message))
                    continue
                if cls._is_native_runtime_state_message(message):
                    if pending:
                        raise ValueError("native runtime state cannot interrupt pending tool calls")
                    normalized_messages.append(copy.deepcopy(message))
                    continue
                if not is_scan_result_policy_message(message):
                    raise ValueError("native system message is not a host scan policy")
                if message["content"] in scan_policies_seen or pending or (
                        message["content"] == SCAN_RESULT_CONTINUATION_POLICY
                        and SCAN_RESULT_CONTINUATION_POLICY_V2 in scan_policies_seen):
                    raise ValueError("native scan policy position is invalid")
                scan_policies_seen.add(message["content"])
                normalized_messages.append(copy.deepcopy(message))
            else:
                raise ValueError("native snapshot role is invalid")
        normalized = {
            "binding": snapshot["binding"],
            "turnId": snapshot["turnId"],
            "messages": normalized_messages,
            **native_window_fields(snapshot),
            "activeTurnStart": active_turn_start,
        }
        if "humanUserMessageIndices" in snapshot:
            indices = snapshot["humanUserMessageIndices"]
            if (not isinstance(indices, list) or any(type(index) is not int or index < 0
                    or index >= len(messages) or messages[index].get("role") != "user"
                    or "runtimeInputSource" in messages[index] for index in indices)
                    or indices != sorted(set(indices))):
                raise ValueError("native human user provenance is invalid")
            normalized["humanUserMessageIndices"] = list(indices)
        relay_ids = snapshot.get("relayInputIds", [])
        if not isinstance(relay_ids, list) or any(not _relay_input_id(item) for item in relay_ids):
            raise ValueError("native relay input identities are invalid")
        if relay_ids:
            normalized["relayInputIds"] = sorted(set(relay_ids))
        for key in ("bindingToolDefinition", "toolDirectories"):
            if key in snapshot:
                normalized[key] = copy.deepcopy(snapshot[key])
        if "toolOrder" in snapshot:
            normalized["toolOrder"] = list(snapshot["toolOrder"])
        for key in ("toolBlockIds", "unloadedToolBlocks"):
            if key in snapshot:
                normalized[key] = list(snapshot[key])
        if "adoptedSubAgentTaskIds" in snapshot:
            normalized["adoptedSubAgentTaskIds"] = list(snapshot["adoptedSubAgentTaskIds"])
        if "compactionRecovery" in snapshot:
            normalized["compactionRecovery"] = merge_native_recoveries([], snapshot["compactionRecovery"])
        if "compactionRecoveryIndex" in snapshot:
            index = snapshot["compactionRecoveryIndex"]
            if (not isinstance(index, list) or any(
                    not isinstance(item, dict)
                    or not {"sourceDigest", "summaryDigest", "summarySource", "sourceEntryCount"} <= set(item)
                    or not all(isinstance(item.get(key), str) and item[key] for key in ("sourceDigest", "summaryDigest", "summarySource"))
                    or type(item.get("sourceEntryCount")) is not int or item["sourceEntryCount"] < 0
                    for item in index)):
                raise ValueError("native compaction recovery index is invalid")
            normalized["compactionRecoveryIndex"] = cls._merge_native_recovery_indexes([], index)
        if "handoffMessageSources" in snapshot:
            sources = snapshot["handoffMessageSources"]
            if (not isinstance(sources, dict) or any(not isinstance(key, str) or not key
                    or not isinstance(value, dict) or set(value) != {"id", "source", "text"}
                    or value["id"] != key or value["source"] not in RuntimeInputSource._value2member_map_
                    or not isinstance(value["text"], str) for key, value in sources.items())):
                raise ValueError("native handoff message sources are invalid")
            normalized["handoffMessageSources"] = copy.deepcopy(sources)
        if "handoffArchive" in snapshot:
            archive = snapshot["handoffArchive"]
            if (not isinstance(archive, dict) or any(not isinstance(key, str) or not key
                    or not isinstance(value, dict) or not {"id", "source"} <= set(value)
                    or set(value) - {"id", "source", "text", "attachments", "references", "fileName", "textFile"}
                    or value["id"] != key or value["source"] not in ("user", "assistant", "tool", "attachment")
                    or not (isinstance(value.get("text"), str)
                            or (value["source"] == "attachment" and isinstance(value.get("fileName"), str)
                                and isinstance(value.get("textFile"), str)))
                    or ("attachments" in value and (not isinstance(value["attachments"], list)
                        or handoff_attachments(value["attachments"]) != value["attachments"]))
                    or ("references" in value and (not isinstance(value["references"], list)
                        or handoff_references(value["references"]) != value["references"]))
                    for key, value in archive.items())):
                raise ValueError("native handoff archive is invalid")
            normalized["handoffArchive"] = copy.deepcopy(archive)
        if "handoffLastReplyId" in snapshot or "handoffLastReplyIndex" in snapshot:
            reply_id, reply_index = snapshot.get("handoffLastReplyId"), snapshot.get("handoffLastReplyIndex")
            if (not isinstance(reply_id, str) or normalized.get("handoffArchive", {}).get(reply_id, {}).get("source") != "assistant"
                    or type(reply_index) is not int or not 0 <= reply_index < len(messages)
                    or messages[reply_index].get("role") != "assistant"):
                raise ValueError("native handoff last reply is invalid")
            normalized["handoffLastReplyId"] = reply_id
            normalized["handoffLastReplyIndex"] = reply_index
            if snapshot.get("handoffPriorReply") is True:
                normalized["handoffPriorReply"] = True
        if "activeDispatchCallId" in snapshot:
            normalized["activeDispatchCallId"] = snapshot["activeDispatchCallId"]
        if "activeParallelReadIds" in snapshot:
            parallel_reads = snapshot["activeParallelReadIds"]
            if not set(parallel_reads) <= cls._native_pending(normalized):
                raise ValueError("native parallel dispatch markers are not pending")
            normalized["activeParallelReadIds"] = list(parallel_reads)
        if closed:
            normalized["turnClosed"] = True
        elif normalized_messages[active_turn_start].get("role") != "user":
            raise ValueError("native active turn must begin with user message")
        cls._native_size_ok(normalized)
        return normalized

    @staticmethod
    def _merge_native_recovery_indexes(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
        by_identity = {}
        for entry in [*existing, *incoming]:
            identity = recovery_identity(entry)
            if identity not in by_identity:
                by_identity[identity] = copy.deepcopy(entry)
            elif "packageInventoryFacts" in entry:
                current = by_identity[identity]
                if "packageInventoryFacts" not in current:
                    current["packageInventoryFacts"] = copy.deepcopy(entry["packageInventoryFacts"])
        return list(by_identity.values())

    def add_native_recoveries(self, session_id: str, *, binding: str, recoveries: list[dict[str, Any]]) -> None:
        with self._session_lock(session_id):
            current = self._native_conversations.get(session_id)
            if current is None or current["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if recoveries:
                merged = merge_native_recoveries(current.get("compactionRecovery", []), recoveries)
                self._save_native(session_id, {**current, "compactionRecovery": merged})

    @staticmethod
    def _new_adopted_subagent_message(entry: dict[str, Any], adopted_ids: list[str]) -> dict[str, Any] | None:
        task_id = entry.get("subAgentTaskId")
        text = entry.get("text")
        if (entry.get("role") != "agent" or not isinstance(task_id, str) or not task_id
                or task_id in adopted_ids or not isinstance(text, str) or not text.strip()):
            return None
        adopted_ids.append(task_id)
        return {"role": "assistant", "content": text}

    def begin_native_turn(
        self, session_id: str, *, binding: str, turn_id: str, message: str,
        initial_history: list[dict[str, Any]] | None = None,
        input_source: RuntimeInputSource = RuntimeInputSource.USER,
        input_id: str = "",
        replaces_client_turn_id: str = "",
        source_text: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
        references: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        turn_id = self._native_required(turn_id, "turn id")
        message = self._native_required(message, "message")
        input_message = _native_input_message(message, input_source)
        if input_source.is_human:
            if input_id:
                input_message["messageId"] = input_id
            if source_text is not None and source_text != message:
                input_message["handoffSourceText"] = source_text
            if attachments:
                input_message["handoffAttachments"] = handoff_attachments(attachments)
            if references:
                input_message["handoffReferences"] = handoff_references(references)
        current_relay_id = _relay_input_id(input_id) if input_source is RuntimeInputSource.AGENT_RELAY else ""
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            existing = self._native_conversations.get(session_id)
            if existing is not None and existing["binding"] == binding:
                pending = self._native_pending(existing)
                if pending:
                    # One shared implementation with request-time normalization:
                    # restore durable applied results, then settle orphans with
                    # the honest tri-state (unknown / not_executed).
                    self.normalize_native_pending(session_id, binding=binding)
                    existing = self._native_conversations.get(session_id) or existing
                if existing["binding"] == binding and existing["turnId"] == turn_id:
                    return copy.deepcopy(existing)
                if existing["binding"] == binding:
                    candidate = copy.deepcopy(existing)
                    if replaces_client_turn_id and input_source.is_human:
                        candidate = replace_native_input(candidate, replaces_client_turn_id, NATIVE_RUNTIME_CONTEXT_PREFIX)
                    relay_ids = set(candidate.get("relayInputIds", []))
                    if current_relay_id and current_relay_id in relay_ids:
                        raise ValueError("Agent relay was already delivered to this session.")
                    indices = confirmed_human_indices(candidate, initial_history or [])
                    archive = candidate.get("handoffArchive", {})
                    source_rows = [item for item in initial_history or [] if isinstance(item, dict)
                                   and classify_history(item).is_human and isinstance(item.get("text"), str)]
                    original_rows = [{**item, "text": item.get("sourceText") or item["text"]} for item in source_rows]
                    original_matches: dict[str, list[dict[str, Any]]] = {}
                    for item, original in zip(source_rows, original_rows):
                        if projected := human_user_projection({"role": "user", "content": original["text"]}):
                            original_matches.setdefault(projected["content"], []).append(item)
                    missing_prefix, missing_tail = missing_human_history(
                        original_rows, [{**item, "content": archive.get(item.get("messageId"), {}).get(
                            "text", item.get("handoffSourceText") or item["content"])}
                            for index in indices if (item := candidate["messages"][index])],
                    )
                    for segment in (missing_prefix, missing_tail):
                        for index, projected in enumerate(segment):
                            originals = original_matches.get(projected["content"], [])
                            if len(originals) == 1:
                                segment[index] = _historical_native_user(originals[0])
                    existing_ids = {
                        row.get("messageId") for row in candidate["messages"]
                        if isinstance(row.get("messageId"), str) and row.get("messageId")
                    }
                    missing_prefix = _unique_missing_human_rows(missing_prefix, existing_ids)
                    missing_tail = _unique_missing_human_rows(missing_tail, existing_ids)
                    if missing_prefix:
                        candidate["messages"][0:0] = missing_prefix
                        candidate.pop("inputMeasurement", None)
                    offset = len(missing_prefix)
                    if "handoffLastReplyIndex" in candidate:
                        candidate["handoffLastReplyIndex"] += offset
                    human_indices = [index + offset for index in indices]
                    if missing_tail:
                        tail_start = len(candidate["messages"])
                        candidate["messages"].extend(missing_tail)
                        human_indices.extend(range(tail_start, tail_start + len(missing_tail)))
                    candidate["humanUserMessageIndices"] = sorted([*range(offset), *human_indices])
                    adopted_ids = candidate.get("adoptedSubAgentTaskIds", [])
                    new_relay_notes = []
                    for item in initial_history or []:
                        if not isinstance(item, dict):
                            continue
                        if classify_history(item) is RuntimeInputSource.AGENT_RELAY:
                            relay_id = _relay_input_id(item.get("clientTurnId"))
                            text = item.get("text")
                            if (relay_id and relay_id != current_relay_id and relay_id not in relay_ids
                                    and isinstance(text, str) and text.strip()):
                                new_relay_notes.append(_native_input_message(text, RuntimeInputSource.AGENT_RELAY))
                                relay_ids.add(relay_id)
                        if report := self._new_adopted_subagent_message(item, adopted_ids):
                            candidate["messages"].append(report)
                    if adopted_ids:
                        candidate["adoptedSubAgentTaskIds"] = adopted_ids
                    candidate["turnId"] = turn_id
                    candidate.pop("turnClosed", None)
                    candidate["activeTurnStart"] = len(candidate["messages"])
                    if input_source.is_human:
                        candidate["humanUserMessageIndices"].append(len(candidate["messages"]))
                    candidate["messages"].append(input_message)
                    candidate["messages"].extend(new_relay_notes)
                    if current_relay_id:
                        relay_ids.add(current_relay_id)
                    if relay_ids:
                        candidate["relayInputIds"] = sorted(relay_ids)
                    _archive_native_user_pastes(candidate, candidate["humanUserMessageIndices"])
                    self._native_size_ok(candidate)
                    return copy.deepcopy(self._save_native(session_id, candidate))
            history_messages: list[dict[str, Any]] = []
            history_humans: list[int] = []
            relay_ids: set[str] = set()
            adopted_ids: list[str] = []
            for item in initial_history or []:
                if not isinstance(item, dict):
                    raise ValueError("native initial history item is invalid")
                if "subAgentTaskId" in item:
                    if report := self._new_adopted_subagent_message(item, adopted_ids):
                        history_messages.append(report)
                    continue
                text = item.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                role = canonical_history_role(item)
                if role == "user":
                    history_humans.append(len(history_messages))
                    history_messages.append(_historical_native_user(item))
                elif role == "runtime":
                    source = classify_history(item)
                    relay_id = _relay_input_id(item.get("clientTurnId")) if source is RuntimeInputSource.AGENT_RELAY else ""
                    if relay_id:
                        if relay_id == current_relay_id or relay_id in relay_ids:
                            continue
                        relay_ids.add(relay_id)
                    history_messages.append(_native_input_message(text, source))
                elif role == "agent":
                    history_messages.append({"role": "assistant", "content": text})
                else:
                    continue
            candidate = {
                "binding": binding,
                "turnId": turn_id,
                "messages": history_messages + [input_message],
                "activeTurnStart": len(history_messages),
                "humanUserMessageIndices": history_humans + ([len(history_messages)] if input_source.is_human else []),
            }
            if adopted_ids:
                candidate["adoptedSubAgentTaskIds"] = adopted_ids
            if current_relay_id:
                relay_ids.add(current_relay_id)
            if relay_ids:
                candidate["relayInputIds"] = sorted(relay_ids)
            _archive_native_user_pastes(candidate, candidate["humanUserMessageIndices"])
            self._native_size_ok(candidate)
            return copy.deepcopy(self._save_native(session_id, candidate))

    def native_conversation(self, session_id: str, *, binding: str) -> dict[str, Any] | None:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                return None
            return copy.deepcopy(snapshot)

    def native_delegation_closed(self, session_id: str, snapshot: dict, call_ids: set[str]) -> bool:
        with self._session_lock(session_id):
            current = self._native_conversations.get(session_id)
            if current is None or current["binding"] != snapshot["binding"]:
                return False
            settled = (row["tool_call_id"] for row in current["messages"] if row["role"] == "tool")
            return current["turnId"] != snapshot["turnId"] or (bool(call_ids) and call_ids.issubset(settled))

    def native_tool_media(self, session_id: str, binding: str) -> ToolMediaHistory:
        with self._session_lock(session_id):
            media = self._native_media.get(session_id)
            if media is None or media.binding != binding:
                media = self._native_media[session_id] = ToolMediaHistory(binding)
            return media

    def native_compaction_epoch(self, session_id: str, *, binding: str) -> int:
        if not session_id or not binding:
            return 0
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            snapshot = self._native_conversations.get(session_id)
            return snapshot.get("compactionEpoch", 0) if snapshot and snapshot["binding"] == binding else 0

    def native_available_tool_names(self, session_id: str, turn_id: str) -> set[str] | None:
        """Read the tool names shown in this turn's latest native request."""
        with self._session_lock(session_id):
            current = self._native_conversations.get(session_id)
            if current and current["turnId"] == turn_id:
                for index in range(len(current["messages"]) - 1, current["activeTurnStart"] - 1, -1):
                    if content := native_runtime_state_content(current["messages"][index]):
                        try:
                            state = json.loads(content[len(NATIVE_RUNTIME_STATE_PREFIX):])
                        except ValueError:
                            return None
                        names = state.get("availableToolNames") if isinstance(state, dict) else None
                        return set(names) if isinstance(names, list) and all(isinstance(n, str) for n in names) else None
        return None

    def native_recovery_index(self, session_id: str, *, binding: str) -> list[dict[str, Any]]:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            current = self._native_conversations.get(session_id)
            if current is None or current["binding"] != binding:
                return []
            index = current.get("compactionRecoveryIndex", [])
            if not current.get("compactionRecovery"):
                return copy.deepcopy(index)
            inline = [{"sourceDigest": r["sourceDigest"], "summaryDigest": r["summaryDigest"],
                       "summarySource": r["summarySource"], "sourceEntryCount": len(r["sourceEntries"])}
                      for r in current["compactionRecovery"]]
            return self._merge_native_recovery_indexes(index, inline)

    def native_read_recovery(self, session_id: str, *, binding: str, entry: Mapping[str, Any]) -> dict[str, Any] | None:
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            current = self._native_conversations.get(session_id)
            if not current or current["binding"] != binding:
                return None
            store = self._ports.native_history_store
            identity = recovery_identity(entry)
            for item in current.get("compactionRecovery", ()):
                if recovery_identity(item) == identity:
                    return copy.deepcopy(item)
            if store:
                authoritative = next((item for item in current.get("compactionRecoveryIndex", ())
                                      if recovery_identity(item) == identity), None)
                if authoritative is not None:
                    return store.read_recovery(session_id, binding, authoritative)
            return None

    def native_recoveries(self, session_id: str, *, binding: str) -> list[dict[str, Any]]:
        return [item for entry in self.native_recovery_index(session_id, binding=binding)
                if (item := self.native_read_recovery(session_id, binding=binding, entry=entry)) is not None]

    def native_handoff_graph(self, session_id: str, *, binding: str | None) -> dict[str, Any] | None:
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            native = self._native_conversations.get(session_id)
            if native and (binding is None or native["binding"] == binding):
                archive = native.get("handoffArchive", {})
                machine = archive.get(NATIVE_MACHINE_HANDOFF_ID)
                graph = parse_handoff_graph(machine["text"]) if machine else latest_handoff_graph(native["messages"])
                return restore_working_handoff(graph, archive) if graph is not None else None
            return None

    def native_handoff_archive(self, session_id: str, *, binding: str, message_id: str) -> dict[str, Any] | None:
        """Resolve a handoff pointer in the owning session and route."""
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            native = self._native_conversations.get(session_id)
            if native is None or native["binding"] != binding:
                return None
            record = native.get("handoffArchive", {}).get(message_id) or native.get("handoffMessageSources", {}).get(message_id)
            if record and record.get("source") == "attachment" and "text" not in record:
                store = self._ports.native_history_store
                attachment = store.read_attachment_text(session_id, record.get("textFile")) if store else None
                return {**record, "text": attachment} if attachment is not None else None
            return copy.deepcopy(record)

    def freeze_native_conversation(self, approval_id: str, session_id: str, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Persist the exact approval snapshot under an immutable approval key."""
        with self._session_lock(session_id):
            store = self._ports.native_history_store
            if store is None:
                raise ValueError("native history store is unavailable")
            selections = self.internal_tool_selections(session_id)
            return store.save_approval(approval_id, session_id, snapshot, selections)

    def frozen_native_conversation(self, reference: dict[str, Any]) -> dict[str, Any] | None:
        with self._ports.shared_state_lock:
            store = self._ports.native_history_store
            value = store.load_approval(reference) if store is not None else None
            return copy.deepcopy(value.get("native")) if value is not None else None

    def order_native_tools(self, session_id: str, *, binding: str, visible_names: list[str]) -> list[str]:
        """Retain visible prior order; append newly exposed names, never permissions."""
        if any(not isinstance(name, str) or not name.strip() for name in visible_names) or len(set(visible_names)) != len(visible_names):
            raise ValueError("native visible tool names are invalid")
        with self._session_lock(session_id):
            current = self._native_conversations.get(session_id)
            if current is None or current["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            visible = set(visible_names)
            order = [name for name in current.get("toolOrder", []) if name in visible]
            retained = set(order)
            order.extend(name for name in visible_names if name not in retained)
            if current.get("toolOrder") == order:
                return list(order)
            self._save_native(session_id, {**current, "toolOrder": order})
            return list(order)

    def _read_native_bound(self, session_id: str, binding: str, default: Any, reader: Callable[[dict[str, Any]], Any]) -> Any:
        if not session_id or not binding:
            return default
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            return default if snapshot is None or snapshot["binding"] != binding else reader(snapshot)

    def owns_native_turn(self, session_id: str, binding: str, turn_id: str) -> bool:
        """A superseding input replaces the original turn even after its steer mailbox drains."""
        return self._read_native_bound(session_id, binding, False, lambda state: state["turnId"] == turn_id)

    def native_pending_call_ids(self, session_id: str, *, binding: str) -> set[str]:
        return self._read_native_bound(session_id, binding, set(), self._native_pending)

    def native_retained_tool_definitions(self, session_id: str, *, binding: str) -> dict[str, dict[str, Any]]:
        from backend.context.native import retained_tool_definitions

        return self._read_native_bound(session_id, binding, {}, lambda s: retained_tool_definitions(s.get("messages", [])))

    def native_is_parallel_read_marked(self, session_id: str, *, binding: str, call_id: str) -> bool:
        return bool(call_id) and self._read_native_bound(
            session_id, binding, False, lambda s: call_id in s.get("activeParallelReadIds", ()),
        )

    def restore_native_conversation(
        self, session_id: str, *, binding: str, snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        return self._restore_native_conversation(session_id, binding, snapshot, self._validate_native_snapshot)

    def _restore_frozen_native_conversation(
        self, session_id: str, *, binding: str, snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        return self._restore_native_conversation(session_id, binding, snapshot, self._validate_owned_native_snapshot)

    def _restore_native_conversation(
        self, session_id: str, binding: str, snapshot: dict[str, Any], validate: Callable[..., dict[str, Any]],
    ) -> dict[str, Any]:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        normalized = validate(snapshot, binding=binding)
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            existing = self._native_conversations.get(session_id)
            if existing is None or existing["binding"] != binding:
                return copy.deepcopy(self._save_native(session_id, normalized))
            if existing.get("turnClosed") and normalized["turnId"] == existing["turnId"]:
                return copy.deepcopy(existing)
            current_messages = existing["messages"]
            incoming_messages = normalized["messages"]
            indexes = self._merge_native_recovery_indexes(
                list(existing.get("compactionRecoveryIndex", ())),
                list(normalized.get("compactionRecoveryIndex", ())),
            )
            recoveries = {recovery_identity(item): item for item in existing.get("compactionRecovery", ())}
            for item in normalized.get("compactionRecovery", ()):
                recoveries.setdefault(recovery_identity(item), item)
            message_sources = {**normalized.get("handoffMessageSources", {}), **existing.get("handoffMessageSources", {})}
            epoch = max(existing.get("compactionEpoch", 0), normalized.get("compactionEpoch", 0))
            def restored(candidate: dict[str, Any]) -> dict[str, Any]:
                candidate = copy.deepcopy(candidate)
                if epoch:
                    candidate["compactionEpoch"] = epoch
                if indexes:
                    candidate["compactionRecoveryIndex"] = indexes
                if recoveries or "compactionRecovery" in candidate:
                    candidate["compactionRecovery"] = list(recoveries.values())
                if message_sources:
                    candidate["handoffMessageSources"] = copy.deepcopy(message_sources)
                self._native_size_ok(candidate)
                return copy.deepcopy(self._save_native(session_id, candidate))
            if incoming_messages == current_messages and normalized["turnId"] == existing["turnId"]:
                return restored(existing)
            existing_open = _pending_suffix(current_messages)
            incoming_open = _pending_suffix(incoming_messages)
            if (existing["turnId"] == normalized["turnId"] and existing_open < len(current_messages)
                    and incoming_open < len(incoming_messages) and any(map(model_handoff_payload, current_messages))
                    and existing.get("activeDispatchCallId") == normalized.get("activeDispatchCallId")
                    and existing.get("activeParallelReadIds", []) == normalized.get("activeParallelReadIds", [])
                    and (existing.get("handoffArchive") or
                         current_messages[existing["activeTurnStart"]] == incoming_messages[normalized["activeTurnStart"]])
                    and current_messages[existing_open:] == incoming_messages[incoming_open:]):
                return restored(existing)
            if (
                normalized["turnId"] == existing["turnId"]
                and existing["activeTurnStart"] <= normalized["activeTurnStart"]
                and existing["messages"][existing["activeTurnStart"]:]
                == incoming_messages[normalized["activeTurnStart"]:]
            ):
                return restored(existing)
            if len(incoming_messages) >= len(current_messages) and incoming_messages[:len(current_messages)] == current_messages:
                if len(incoming_messages) == len(current_messages):
                    raise ValueError("native snapshot conflicts with current turn")
                return restored(normalized)
            if len(current_messages) >= len(incoming_messages) and current_messages[:len(incoming_messages)] == incoming_messages:
                return restored(existing)
            raise ValueError("native snapshot conflicts with current conversation")

    @classmethod
    def _active_output_continuation_index(cls, messages: list[dict[str, Any]]) -> int | None:
        for index in range(len(messages) - 1, -1, -1):
            item = messages[index]
            if item.get("runtimeObservation") is True or cls._is_native_runtime_state_message(item):
                continue
            return index if is_output_continuation_control(item) else None
        return None

    @classmethod
    def native_handoff_tail(cls, snapshot: dict[str, Any]) -> int:
        messages = snapshot["messages"]
        start = snapshot["activeTurnStart"]
        pending = cls._native_pending(snapshot)
        settled = [index for index in range(start, len(messages)) if messages[index].get("role") == "assistant"
                   and not any(call["id"] in pending for call in messages[index].get("tool_calls") or [])]
        # A finished user turn stays indivisible. An open one can contain
        # enough completed model decisions to compact a settled prefix.
        open_turn = bool(pending or (settled and messages[settled[-1]].get("tool_calls"))
                         or cls._active_output_continuation_index(messages) is not None)
        if open_turn and len(settled) >= 6:
            return settled[-3]
        prior = [index for index in _native_task_boundaries(snapshot) if index < start]
        return prior[-2] if len(prior) >= 2 else (prior[0] if prior else start)

    @classmethod
    def _native_handoff_indices(cls, snapshot: dict[str, Any], tail_from: int) -> list[int]:
        messages = snapshot["messages"]
        start = snapshot["activeTurnStart"]
        task_boundaries = _native_task_boundaries(snapshot)
        prior = [index for index in task_boundaries if index < start]
        prior_tail = prior[-2] if len(prior) >= 2 else (prior[0] if prior else start)
        first = task_boundaries[0] if task_boundaries else start
        task_indices = set(task_boundaries)
        def in_tail(index: int) -> bool:
            return index >= tail_from or (tail_from > start and prior_tail <= index < start)
        return [index for index, item in enumerate(messages) if index in {first, start}
                or (index >= min(start, tail_from) and item.get("runtimeInputSource") == RuntimeInputSource.AGENT_RELAY)
                or is_scan_result_policy_message(item)
                or (in_tail(index) and (index in task_indices or item.get("role") in {"assistant", "tool"}
                                        or is_output_continuation_control(item)) and model_handoff_payload(item) is None)]

    @classmethod
    def native_handoff_projection(cls, snapshot: dict[str, Any], *, character_budget: int, measure: Callable[[str], int] = len,
                                  preserve_user_text: bool = False,
                                  ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        messages = snapshot["messages"]
        pending_from = _pending_suffix(messages)
        active = snapshot["activeTurnStart"]
        humans = [index for index in human_indices(snapshot) if not messages[index].get("hidden")]
        if pending_from == len(messages):
            human_set = set(humans)
            last_decision = next((index for index in range(len(messages) - 1, active, -1)
                                  if messages[index]["role"] == "assistant" or index in human_set
                                  or messages[index].get("runtimeInputSource")), len(messages))
            if last_decision < len(messages) and messages[last_decision].get("tool_calls"):
                pending_from = last_decision
        transaction_end = next((index for index in range(pending_from + 1, len(messages))
                                if messages[index]["role"] != "tool"), len(messages))
        revision = _native_handoff_revision(snapshot)
        user_sources = {index: (messages[index].get("messageId") or f"native:{snapshot['turnId']}:{revision}:{index}")
                        for index in humans}
        task_indices = set()
        if active not in user_sources and active < len(messages):
            task_indices.add(active)
        for index, item in enumerate(messages[:pending_from]):
            if item.get("runtimeInputSource") == RuntimeInputSource.PARENT_AGENT:
                task_indices.add(index)
                break
        task_indices.update(index for index in range(active, pending_from)
                            if messages[index].get("runtimeInputSource") == RuntimeInputSource.AGENT_RELAY)
        attempts, inherited = reply_attempts(messages, user_sources, NATIVE_RUNTIME_CONTEXT_PREFIX)
        # A retained reply transaction carries its own eventual result, including when archived.
        last_reply = None if pending_from in attempts else _last_native_public_reply(messages, attempts)
        blocks = project_handoff_blocks(snapshot, humans=humans, archive_indices=user_sources, pending_from=pending_from,
                                        transaction_end=transaction_end,
                                        task_indices=task_indices, last_reply=last_reply,
                                        policy_indices={index for index, item in enumerate(messages) if is_scan_result_policy_message(item)},
                                        continuation_index=cls._active_output_continuation_index(messages),
                                        character_budget=character_budget, measure=measure, preserve_user_text=preserve_user_text)
        duplicate_humans = set(blocks.get("duplicateHumanIndices") or ())
        blocks["lastReplyPrecedesLatestUser"] = bool(last_reply and humans and last_reply[0] < humans[-1])
        blocks["lastReplyPrecedesTurn"] = bool(last_reply and last_reply[0] < active)
        inputs_by_id = {row["id"]: row for row in blocks["taskInputs"]}
        latest_attempt = next(reversed(attempts), None)
        attempt = attempts[latest_attempt] if latest_attempt is not None else inherited
        if attempt and attempt.get("messageId") in inputs_by_id:
            inputs_by_id[attempt["messageId"]]["historicalReplyAttempt"] = attempt
        previous_boundary = 0
        for index in humans:
            if index in duplicate_humans:
                continue
            if preceding := _last_native_public_reply(messages, attempts, previous_boundary, index):
                inputs_by_id[user_sources[index]]["previousReply"] = handoff_previous_reply(
                    blocks["messageArchive"], snapshot["turnId"], preceding[0], preceding[1], measure)
            previous_boundary = index + 1
        for row in native_handoff_message_sources(snapshot):
            if row["source"] != RuntimeInputSource.USER:
                if row["source"] == RuntimeInputSource.PARENT_AGENT and all(
                    item["source"] != RuntimeInputSource.PARENT_AGENT for item in blocks["taskInputs"]
                ):
                    blocks["taskInputs"].insert(0, row)
                else:
                    blocks["taskInputs"].append(row)
        for index in task_indices:
            if source_id := messages[index].get("messageId"):
                blocks["messages"][blocks["sourceIndices"][index]]["messageId"] = source_id
            elif messages[index].get("runtimeInputSource"):
                blocks["messages"][blocks["sourceIndices"][index]]["messageId"] = f"native:{snapshot['turnId']}:{revision}:{index}"
        source = []
        for index, message in enumerate(messages):
            if index in duplicate_humans or (index in blocks["sourceIndices"] and index not in user_sources):
                continue
            if (message["role"] not in {"user", "assistant", "tool"} and message.get("runtimeObservation") is not True
                    or "handoffOmittedCallId" in message):
                continue
            if ((message["role"] == "user" or message.get("runtimeObservation") is True)
                    and index not in user_sources and str(message.get("content")).startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)):
                if message.get("runtimeObservation") is True and '"historicalRemovedChecks":' in message["content"]:
                    blocks["historicalRemovedChecks"] = json.loads(message["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):]).get("historicalRemovedChecks")
                from agent_handoff_guidance import delivered_related_guidance
                if next(delivered_related_guidance(message), None) is None:
                    continue
            if index in user_sources:
                message = {**message, "content": blocks["messages"][blocks["sourceIndices"][index]]["content"],
                           "messageId": user_sources[index], "humanUser": True}
            elif last_reply and index == last_reply[0] and not message.get("tool_calls"):
                continue
            source.append(copy.deepcopy(message))
        return source, blocks

    @classmethod
    def native_compaction_projection(cls, snapshot: dict[str, Any], *, tail_from: int | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        if tail_from is not None:
            messages = snapshot["messages"]
            retained_indices = set(cls._native_handoff_indices(snapshot, tail_from))
            humans = set(human_indices(snapshot))
            retained = [copy.deepcopy(item) for index, item in enumerate(messages) if index in retained_indices]
            archived = [{**copy.deepcopy(item), **({"humanUser": True} if index in humans else {})}
                        for index, item in enumerate(messages) if index not in retained_indices
                        and (item.get("role") in {"assistant", "tool"} or index in humans
                             or ((item.get("role") == "user" or item.get("runtimeObservation") is True)
                                 and not str(item.get("content")).startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)))]
            return archived, retained
        # Every pending call (including approval/question waits) blocks replacement.
        if cls._native_pending(snapshot):
            raise ValueError("native compaction has pending calls")
        start = snapshot["activeTurnStart"]
        known_humans = set(human_indices(snapshot))
        active_runtime_indices = {
            index for index in range(start, len(snapshot["messages"]))
            if snapshot["messages"][index].get("runtimeInputSource") == RuntimeInputSource.AGENT_RELAY
        }
        if not snapshot.get("turnClosed") and snapshot["messages"][start].get("runtimeInputSource"):
            active_runtime_indices.add(start)
        retained = []
        for index, item in enumerate(snapshot["messages"]):
            if index in active_runtime_indices:
                retained.append(copy.deepcopy(item))
            elif index in known_humans and (projected := human_user_projection(item)) is not None:
                retained.append(projected)
        source = project_native_runtime_state_history([
            {**copy.deepcopy(item), **({"humanUser": True} if index in known_humans else {})}
            for index, item in enumerate(snapshot["messages"])
            if index < start or (index not in known_humans and index not in active_runtime_indices)
        ])
        if not retained or not source:
            raise ValueError("native compaction source is unavailable")
        retained.extend(restored_scan_result_policy(snapshot["messages"], retained))
        retained.extend(retained_renderer_corrections(snapshot["messages"]))
        from responses_native_protocol import is_hidden_continuation
        if is_hidden_continuation(snapshot["messages"]):
            retained.append({"role": "system", "content": CONTINUE_MESSAGE})
        return source, retained

    def replace_native_compacted_history(
        self,
        session_id: str,
        *,
        binding: str,
        expected_snapshot: dict[str, Any],
        summary: str,
        expected_selections: dict | None = None,
        retained_selections: dict | None = None,
        recovery: dict[str, Any] | None = None,
        current_context: list[dict[str, Any]] | None = None,
        tail_from: int | None = None,
        handoff_blocks: dict[str, Any] | None = None,
        compaction_pressure_limit: int | None = None,
    ) -> dict[str, Any]:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        summary = self._native_required(summary, "summary")
        expected = self._validate_native_snapshot(expected_snapshot, binding=binding)
        with self._session_lock(session_id):
            current = self._native_conversations.get(session_id)
            if current != expected:
                if current and {**current, "unloadedToolBlocks": None} == {**expected, "unloadedToolBlocks": None}:
                    raise NativeSelectionChanged("native tool exclusions changed")
                raise NativeSnapshotChanged("native snapshot compare-and-replace mismatch")
            if expected_selections is not None and serialize_tool_selections(self._sessions.get(session_id) or {}) != expected_selections:
                raise NativeSelectionChanged("native tool selection changed")
            if handoff_blocks is None:
                _source, retained_messages = self.native_compaction_projection(current, tail_from=tail_from)
            else:
                retained_messages = handoff_blocks["messages"]
            known_humans = human_indices(current)
            if current_context:
                if any(item.get("role") not in {"user", "system"}
                       or not str(item.get("content")).startswith(NATIVE_RUNTIME_CONTEXT_PREFIX) for item in current_context):
                    raise ValueError("native compaction context was not emitted by the current owner")
            kept_indices = self._native_handoff_indices(current, tail_from) if tail_from is not None else None
            messages = (handoff_block_messages(handoff_blocks, summary=summary, current_context=current_context)
                        if handoff_blocks is not None else [{"role": "assistant", "content": summary}]
                        + inject_native_handoff_context(retained_messages, current_context or []))
            if current.get("turnClosed"):
                # A stopped turn has no input row to remap. Its boundary follows the complete handoff.
                active_turn_start = len(messages)
            elif handoff_blocks is None:
                active_turn_start = (1 + kept_indices.index(current["activeTurnStart"]) if kept_indices is not None else
                    1 + sum(index < current["activeTurnStart"] and human_user_projection(current["messages"][index]) is not None for index in known_humans))
            else:
                active_turn_start = handoff_blocks["activeTurnStart"] + len(current_context or [])
            candidate = {
                "binding": binding,
                "turnId": current["turnId"],
                "messages": messages,
                **({"turnClosed": True} if current.get("turnClosed") else {}),
                "activeTurnStart": active_turn_start,
                "compactionEpoch": current.get("compactionEpoch", 0) + 1,
                "humanUserMessageIndices": ([index + 1 for index, original in enumerate(kept_indices) if original in known_humans]
                    if kept_indices is not None else [index + 1 for index, item in enumerate(retained_messages)
                        if item["role"] == "user" and not item.get("runtimeInputSource")]),
            }
            if handoff_blocks is not None:
                from agent_handoff_operations import native_handoff_package_selector_archive

                offset = len(current_context or [])
                candidate["humanUserMessageIndices"] = [index + offset for index in handoff_blocks["humanUserMessageIndices"]]
                candidate["handoffArchive"] = {
                    **copy.deepcopy(handoff_blocks["messageArchive"]), **native_handoff_package_selector_archive(current),
                }
                if handoff_blocks["lastReplyId"]:
                    candidate["handoffLastReplyId"] = handoff_blocks["lastReplyId"]
                    candidate["handoffLastReplyIndex"] = handoff_blocks["lastReplyIndex"] + offset + 1
                    if handoff_blocks.get("lastReplyPrecedesTurn") and handoff_blocks.get("lastReplyPrecedesLatestUser"):
                        candidate["handoffPriorReply"] = True
            for key in ("toolOrder", "toolBlockIds", "unloadedToolBlocks", "bindingToolDefinition", "toolDirectories",
                        "adoptedSubAgentTaskIds", "relayInputIds", "activeDispatchCallId", "activeParallelReadIds"):
                if key in current:
                    candidate[key] = copy.deepcopy(current[key])
            if compaction_pressure_limit is not None:
                candidate["compactionPressureLimit"] = compaction_pressure_limit
            if "compactionRecoveryIndex" in current:
                candidate["compactionRecoveryIndex"] = current["compactionRecoveryIndex"]
            machine = candidate.get("handoffArchive", {}).get(NATIVE_MACHINE_HANDOFF_ID, {})
            if (payload := machine.get("text") or handoff_text_payload(summary)) and (graph := parse_handoff_graph(payload)):
                referenced = {item["id"] for node in graph["nodes"].values() for item in node.get("evidence", ())
                              if item["type"] == "message"}
                if handoff_blocks is not None:
                    referenced.update(handoff_blocks.get("graphEvidenceMessageIds", ()))
                # Earlier pages can still reference sources absent from the working graph.
                selected_sources = dict(current.get("handoffMessageSources", {}))
                selected_sources.update({item["id"]: {key: item[key] for key in ("id", "source", "text")}
                                         for item in native_handoff_message_sources(current)
                                         if item["id"] in referenced})
                if selected_sources:
                    candidate["handoffMessageSources"] = selected_sources
            normalized = self._validate_native_snapshot(candidate, binding=binding)
            if self._native_pending(current) != self._native_pending(normalized):
                raise ValueError("native compaction would change pending calls")
            existing_recoveries = current.get("compactionRecovery", [])
            if recovery is not None or existing_recoveries:
                normalized["compactionRecovery"] = merge_native_recoveries(
                    existing_recoveries, [recovery] if recovery is not None else [])
            return copy.deepcopy(self._save_native(session_id, normalized, selections=retained_selections or {}))

    def append_native_user(self, session_id: str, *, binding: str, message: str, human: bool = True,
                           hidden: bool = False, input_source: RuntimeInputSource | None = None,
                           input_id: str = "", attachments: list[dict[str, Any]] | None = None,
                           source_text: str | None = None, references: list[dict[str, str]] | None = None) -> int | None:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        message = self._native_required(message, "message")
        record = (_native_input_message(message, input_source) if input_source is not None
                  else {"role": "user", "content": message} if human else native_runtime_observation(message))
        if input_source is not None:
            human = input_source.is_human
        relay_id = _relay_input_id(input_id) if input_source is RuntimeInputSource.AGENT_RELAY else ""
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if self._native_pending(snapshot):
                raise ValueError("native conversation has pending tool calls")
            if relay_id and relay_id in snapshot.get("relayInputIds", []):
                return None
            if human and input_id and (input_id in snapshot.get("handoffArchive", {}) or
                    any(item.get("messageId") == input_id for item in snapshot["messages"])):
                return None
            candidate = clone_snapshot_for_append(snapshot, copy_archive=bool(human and not hidden))
            candidate["humanUserMessageIndices"] = human_indices(snapshot)
            if human and not hidden:
                candidate["humanUserMessageIndices"].append(len(candidate["messages"]))
            index = len(candidate["messages"])
            if human and input_id:
                record["messageId"] = input_id
            if human and attachments:
                record["handoffAttachments"] = handoff_attachments(attachments)
            if human and source_text is not None and source_text != message:
                record["handoffSourceText"] = source_text
            if human and references:
                record["handoffReferences"] = handoff_references(references)
            candidate["messages"].append({**record, **({"hidden": True} if hidden and record["role"] == "user" else {})})
            if relay_id:
                candidate["relayInputIds"] = sorted([*candidate.get("relayInputIds", []), relay_id])
            if human and not hidden:
                _archive_native_user_pastes(candidate, [index])
            native_messages_size_ok([candidate["messages"][index]], max_bytes=self.MAX_NATIVE_RESPONSE_BYTES)
            self._save_native(session_id, candidate)
            return index

    def append_native_output_continuation(self, session_id: str, *, binding: str) -> None:
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            candidate = copy.deepcopy(snapshot)
            candidate["messages"].append({"role": "system", "content": CONTINUE_MESSAGE})
            self._save_native(session_id, self._validate_owned_native_snapshot(candidate, binding=binding))

    @staticmethod
    def _is_native_runtime_state_message(message: dict[str, Any]) -> bool:
        return is_native_runtime_state_message(
            message, state_prefix=NATIVE_RUNTIME_STATE_PREFIX, loop_reminder=LOOP_REMINDER,
        )

    def append_native_runtime_state(
        self, session_id: str, *, binding: str, message: dict[str, Any],
        directory: tuple[str, dict] | None = None,
    ) -> None:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        if not self._is_native_runtime_state_message(message):
            raise ValueError("native runtime state must be host-built structured data")
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if self._native_pending(snapshot):
                raise ValueError("native conversation has pending tool calls")
            directories = snapshot.get("toolDirectories", {})
            new_scope = directory is not None and directory[0] not in directories
            if new_scope:
                scope, rows = directory
                snapshot = {**snapshot, "toolDirectories": {**directories, scope: copy.deepcopy(rows)}}
                validate_inventory_snapshot(snapshot)
            for previous in reversed(snapshot["messages"][snapshot["activeTurnStart"]:]):
                if _native_runtime_state_boundary(previous):
                    break
                if native_runtime_state_content(previous):
                    if previous == message:
                        if new_scope:
                            self._save_native(session_id, snapshot)
                        return
                    break
            new_msg = copy.deepcopy(message)
            candidate = clone_snapshot_for_append(snapshot)
            candidate["messages"].append(new_msg)
            native_messages_size_ok([new_msg], max_bytes=self.MAX_NATIVE_RESPONSE_BYTES)
            self._save_native(session_id, candidate)

    def append_native_scan_result_policy_once(
        self, session_id: str, *, binding: str, message: dict[str, Any],
    ) -> None:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        if not is_scan_result_policy_message(message):
            raise ValueError("native scan policy must be the exact host constant")
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if self._native_pending(snapshot):
                raise ValueError("native conversation has pending tool calls")
            if (candidate := build_scan_policy_snapshot(
                snapshot, message, is_scan_policy=is_scan_result_policy_message,
                v2_policy_content=SCAN_RESULT_CONTINUATION_POLICY_V2,
                legacy_policy_content=SCAN_RESULT_CONTINUATION_POLICY, max_bytes=self.MAX_NATIVE_RESPONSE_BYTES,
            )) is not None:
                self._save_native(session_id, candidate)

    def append_native_context_messages(
        self, session_id: str, *, binding: str, new_messages: list[dict[str, Any]],
        expected_prefix_of: list[dict[str, Any]] | None = None,
    ) -> None:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if (candidate := build_context_append_snapshot(
                snapshot, new_messages, expected_prefix_of=expected_prefix_of,
                pending_fn=self._native_pending, is_scan_policy=is_scan_result_policy_message,
                v2_policy_content=SCAN_RESULT_CONTINUATION_POLICY_V2,
                legacy_policy_content=SCAN_RESULT_CONTINUATION_POLICY,
                context_prefix=NATIVE_RUNTIME_CONTEXT_PREFIX, max_bytes=self.MAX_NATIVE_RESPONSE_BYTES,
            )) is not None:
                self._save_native(session_id, candidate)

    def append_native_assistant(self, session_id: str, *, binding: str, message: dict[str, Any],
                                input_guard: Mapping | None = None, active_dispatch_call_id: str | None = None) -> None:
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        normalized = self._validate_native_assistant(message)
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if self._native_pending(snapshot):
                raise ValueError("native conversation has pending tool calls")
            self._save_native(session_id, build_native_assistant_snapshot(
                snapshot, normalized, input_guard=input_guard, active_dispatch_call_id=active_dispatch_call_id,
                record_input_fn=record_native_input, max_bytes=self.MAX_NATIVE_RESPONSE_BYTES,
            ))

    def settle_stopped_dispatch(self, session_id: str, *, binding: str, turn_id: str,
                                call_id: str, content: str) -> None:
        """A late terminal result may close its dispatch, never restore an older turn."""
        with self._session_lock(session_id):
            self._load_native(session_id)
            current = self._native_conversations.get(session_id)
            if (current and current["binding"] == binding and current["turnId"] == turn_id
                    and current.get("activeDispatchCallId") == call_id and call_id in self._native_pending(current)):
                self.settle_native_call(session_id, binding=binding, call_id=call_id, content=content)

    def settle_native_call(self, session_id: str, *, binding: str, call_id: str, content: str) -> None:
        self.settle_native_calls(session_id, binding=binding, results={call_id: content})

    def settle_native_calls(self, session_id: str, *, binding: str, results: dict[str, str]) -> None:
        if not results:
            return
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            self._save_native(session_id, build_settled_native_snapshot(
                snapshot, results, pending=self._native_pending(snapshot),
                validate_id_fn=self._native_required, refresh_handoff_fn=refresh_handoff_transactions,
                max_bytes=self.MAX_NATIVE_RESPONSE_BYTES,
            ))

    def mark_native_dispatch(self, session_id: str, *, binding: str, call_id: str, persist: bool = True) -> None:
        """Persist which queued call is being dispatched right now.

        An empty ``call_id`` resets the marker. The marker survives crashes so
        recovery can tell a call that may have started executing from calls
        that provably never launched.
        """
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        target = str(call_id or "")
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if "activeDispatchCallId" in snapshot and snapshot["activeDispatchCallId"] == target:
                return
            candidate = {**snapshot, "activeDispatchCallId": target}
            if not persist and target and target in snapshot.get("activeParallelReadIds", ()):
                self._native_conversations[session_id] = candidate
                return
            self._save_native(session_id, candidate)

    def mark_native_parallel_reads(self, session_id: str, *, binding: str, call_ids: list[str]) -> None:
        """Persist the additional admitted read calls before worker threads start."""
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if (snapshot.get("activeParallelReadIds") or not 1 <= len(call_ids) < MAX_PARALLEL_READS
                    or len(set(call_ids)) != len(call_ids) or not set(call_ids) <= self._native_pending(snapshot)
                    or snapshot.get("activeDispatchCallId") in call_ids):
                raise ValueError("native parallel reads are not a pending batch")
            self._save_native(session_id, {**snapshot, "activeParallelReadIds": list(call_ids)})

    def normalize_native_pending(self, session_id: str, *, binding: str) -> int:
        """Idempotently settle orphaned tool calls before a provider request.

        Runs at every native request assembly. Recovery of durable applied
        results comes first; the remaining orphans settle with an honest
        tri-state so the model never replays a write that may have run:

        - snapshots without the dispatch marker (legacy) are treated as
          unknown because nothing proves the call never launched;
        - an unmarked proposal settles as not_executed when the snapshot
          proves it never launched;
        - calls marked for dispatch settle as execution_unknown with ``isError`` and
          guidance to inspect current state before retrying.
        """
        session_id = self._native_required(session_id, "session id")
        binding = self._native_required(binding, "binding")
        with self._session_lock(session_id):
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                return 0
            pending = self._native_pending(snapshot)
            if not pending:
                if snapshot.get("activeDispatchCallId") or snapshot.get("activeParallelReadIds"):
                    candidate = copy.deepcopy(snapshot)
                    candidate["activeDispatchCallId"] = ""
                    candidate.pop("activeParallelReadIds", None)
                    self._save_native(session_id, candidate)
                return 0
            recovered = (
                self._ports.recover_native_results(session_id, snapshot, pending)
                if self._ports.recover_native_results is not None else {}
            )
            legacy = "activeDispatchCallId" not in snapshot
            dispatched = set(snapshot.get("activeParallelReadIds", ()))
            dispatched.add(str(snapshot.get("activeDispatchCallId") or ""))
            candidate = copy.deepcopy(snapshot)
            settled = 0
            for call_id in (call["id"] for row in snapshot["messages"] for call in (row.get("tool_calls") or ())
                            if call["id"] in pending):
                if call_id in recovered:
                    content = recovered[call_id]
                elif legacy or call_id in dispatched:
                    content = json.dumps(
                        {
                            "status": "execution_unknown",
                            "reason": "runtime_interrupted",
                            "isError": True,
                            "guidance": (
                                "This call may have started executing before the interruption. "
                                "Inspect the current state before retrying."
                            ),
                            "observations": [],
                        },
                        ensure_ascii=False,
                    )
                else:
                    content = json.dumps(
                        {"status": "not_executed", "reason": "runtime_interrupted", "observations": []},
                        ensure_ascii=False,
                    )
                candidate["messages"].append({"role": "tool", "tool_call_id": call_id, "content": content})
                settled += 1
            candidate["activeDispatchCallId"] = ""
            candidate.pop("activeParallelReadIds", None)
            refresh_handoff_transactions(candidate)
            self._native_size_ok(candidate)
            self._save_native(session_id, candidate)
            return settled

    def native_directory(self, session_id: str, *, binding: str, scope: str) -> dict | None:
        """Return only the directory from a previously admitted request."""
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            return copy.deepcopy(snapshot.get("toolDirectories", {}).get(scope))

    def freeze_native_tool_block_ids(self, session_id: str, *, binding: str, block_ids: list[str]) -> list[str]:
        """Keep the first discovery enum for this stored session/binding."""
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if "toolBlockIds" not in snapshot:
                candidate = copy.deepcopy(snapshot)
                candidate["toolBlockIds"] = sorted(set(block_ids))
                candidate = self._validate_owned_native_snapshot(candidate, binding=binding)
                self._save_native(session_id, candidate)
                snapshot = candidate
            return list(snapshot["toolBlockIds"])

    def freeze_native_binding_tool_definition(self, session_id: str, *, binding: str, definition: dict | None) -> dict | None:
        """Retain the first Unity binding definition, independently of admission."""
        with self._session_lock(session_id):
            self._load_native(session_id, binding)
            snapshot = self._native_conversations.get(session_id)
            if snapshot is None or snapshot["binding"] != binding:
                raise ValueError("native conversation binding mismatch")
            if "bindingToolDefinition" not in snapshot:
                candidate = {**snapshot, "bindingToolDefinition": copy.deepcopy(definition)}
                candidate = self._validate_owned_native_snapshot(candidate, binding=binding)
                self._save_native(session_id, candidate)
                snapshot = candidate
            return copy.deepcopy(snapshot["bindingToolDefinition"])

    def unloaded_tool_blocks(self, session_id: str) -> tuple[str, ...]:
        with self._session_lock(session_id):
            return tuple(self._native_conversations.get(session_id, {}).get("unloadedToolBlocks", ()))

    def internal_tool_blocks(self, session_id: str) -> frozenset[str]:
        with self._session_lock(str(session_id or "").strip()):
            self._load_native(str(session_id or "").strip())
            session = self._sessions.get(str(session_id or "").strip())
            blocks = session.get("internalToolBlocks", []) if session else []
            return frozenset({"core", *(str(item) for item in blocks if str(item))})

    def load_internal_tool_block(self, session_id: str, block: str) -> frozenset[str]:
        return self.load_internal_tool_block_selected(session_id, block, None)

    def load_internal_tool_block_selected(
        self, session_id: str, block: str, tools: list[str] | None,
    ) -> frozenset[str]:
        block = str(block or "").strip()
        if not block:
            return frozenset({"core"})
        return self.load_internal_tool_selections(session_id, {block: tools})[0]

    def load_internal_tool_selections(
        self, session_id: str, groups: Mapping[str, list[str] | None],
    ) -> tuple[frozenset[str], bool]:
        session_id = str(session_id or "").strip()
        if not session_id:
            return frozenset({"core"}), False
        with self._session_lock(session_id):
            self._load_native(session_id)
            session = self._sessions.setdefault(
                session_id,
                {"id": session_id, "createdAt": "", "updatedAt": "", "turns": []},
            )
            result, changed = apply_tool_block_selection_update(session, loads=groups)
            excluded = set(self.unloaded_tool_blocks(session_id)).difference(groups)
            if set_unloaded_blocks(self._native_conversations, session_id, excluded) or changed:
                self._save_native_selection(session_id)
            return result, changed

    def internal_tool_selections(self, session_id: str) -> dict[str, list[str] | None]:
        with self._session_lock(str(session_id or "").strip()):
            self._load_native(session_id)
            session = self._sessions.get(str(session_id or "").strip()) or {}
            return serialize_tool_selections(session)

    def unload_internal_tool_block(self, session_id: str, block: str) -> frozenset[str]:
        session_id = str(session_id or "").strip()
        block = str(block or "").strip()
        if not session_id:
            return frozenset({"core"})
        with self._session_lock(session_id):
            self._load_native(session_id)
            # One-hop calls can precede the first explicit selection or saved chat turn.
            session = self._sessions.get(session_id)
            result, changed = (apply_tool_block_selection_update(session, unload=block)
                               if session is not None else (frozenset({"core"}), False))
            excluded = set(self.unloaded_tool_blocks(session_id)) | ({block} - {"core"})
            if set_unloaded_blocks(self._native_conversations, session_id, excluded) or changed:
                self._save_native_selection(session_id)
            return result

    def mark_cancel_requested(
        self,
        *,
        session_id: str = "",
        turn_id: str = "",
        client_turn_id: str = "",
        reason: str = "user_stop",
    ) -> tuple[str, str, str] | None:
        session_id = str(session_id or "").strip()
        turn_id = str(turn_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        with self._ports.shared_state_lock:
            admitted = {**self._active_turns, **{key: value[0] for key, value in self._waiting_turns.items()}}
            if session_id and not (turn_id or client_turn_id):
                active = [
                    (key, active_turn_id)
                    for key, active_turn_id in admitted.items()
                    if key[0] == session_id
                ]
                if active:
                    for (_active_session_id, active_client_turn_id), active_turn_id in active:
                        self._mark_turn_cancelled((session_id, active_turn_id, active_client_turn_id), reason)
                        waiting = self._waiting_turns.get((session_id, active_client_turn_id))
                        if waiting:
                            waiting[1].set()
                else:
                    # Preserve the supported "stop before the turn starts"
                    # behavior; the next turn consumes this session marker.
                    self._cancelled_targets.setdefault((session_id, "", ""), reason)
                return (session_id, "", "")

            # Desktop can stop a request by its session and client turn ID
            # before admission assigns a server turn ID. Reserve that exact
            # pair without touching any active turn under either ID alone.
            active_targets = [
                (active_session_id, active_turn_id, active_client_id)
                for (active_session_id, active_client_id), active_turn_id in admitted.items()
                if active_turn_id and active_client_id
            ]
            matching = [
                target for target in active_targets
                if (not session_id or target[0] == session_id)
                and (not turn_id or target[1] == turn_id)
                and (not client_turn_id or target[2] == client_turn_id)
            ]
            if not matching:
                matching_parents = [
                    (key, parent) for key, parent in self._subagent_parent_turns.items()
                    if (not session_id or parent[0] == session_id)
                    and (not turn_id or parent[1] == turn_id)
                    and (not client_turn_id or parent[2] == client_turn_id)
                ]
                if len(matching_parents) == 1:
                    key, parent = matching_parents[0]
                    active_turn = self._active_turns.get(key)
                    if active_turn is None:
                        # The queued continuation still needs to settle the tool receipt.
                        self._cancelled_targets.setdefault(parent, reason)
                        return parent
                    matching = [(key[0], active_turn, key[1])]
            colliding = [
                target for target in active_targets
                if (session_id and target[0] == session_id)
                or (turn_id and target[1] == turn_id)
                or (client_turn_id and target[2] == client_turn_id)
            ]
            if colliding and len(matching) != 1 and (turn_id or not (session_id and client_turn_id)):
                return None
            target = matching[0] if matching else (session_id, turn_id, client_turn_id)
            # A client ID can be reused in another session. An unscoped
            # legacy request may cancel owned work now, never a future turn.
            if matching:
                if not self._mark_turn_cancelled(target, reason):
                    return None
            elif session_id or turn_id:
                self._cancelled_targets.setdefault(target, reason)
            if matching:
                waiting = self._waiting_turns.get((target[0], target[2]))
                if waiting:
                    waiting[1].set()
            if target[0] and target[2]:
                self._steer_mailboxes.pop((target[0], target[2]), None)
            return target

    def _control(self, session_id: str, turn_id: str, client_turn_id: str) -> RuntimeTurnControl | None:
        control = self._turn_controls.get((session_id, client_turn_id))
        if control is not None and (not turn_id or control.turn_id == turn_id):
            return control
        return None

    def _mark_turn_cancelled(self, identity: tuple[str, str, str], reason: str) -> bool:
        control = self._control(*identity)
        return control is not None and control.stop(reason) is not None

    def signal_owned_stop(self, *, session_id: str, turn_id: str, client_turn_id: str,
                          reason: str) -> tuple[str, bool, bool, bool] | None:
        control = self._control(session_id, turn_id, client_turn_id)
        if control is None or (stopped := control.stop(reason)) is None:
            return None
        first, write_admitted = stopped
        pending = control.write_settlement
        return control.turn_id, first, write_admitted, bool(pending and pending.is_set())

    def close_turn_dispatch(self, *, session_id: str, turn_id: str, client_turn_id: str) -> str:
        control = self._control(session_id, turn_id, client_turn_id)
        if control is None:
            return ""
        control.close()
        return control.cancel_reason

    def admit_core_dispatch(
        self, *, session_id: str, turn_id: str, client_turn_id: str, write: bool, settlement_read: bool,
        write_settlement: threading.Event | None = None,
    ) -> bool:
        control = self._control(session_id, turn_id, client_turn_id)
        if control is None:
            return False
        with control.lock:
            if not control.active:
                return False
            if control.cancel_reason:
                # A transaction whose write was already sent may still verify
                # it. The turn cannot start another business write.
                return settlement_read
            if write:
                control.observed_write = None
                control.write_admitted = True
                control.write_settlement = write_settlement
            return True

    def stop_child_continuations(self, parent: tuple[str, str, str], reason: str) -> None:
        with self._ports.shared_state_lock:
            for key, owner in self._subagent_parent_turns.items():
                if owner != parent:
                    continue
                turn_id = self._active_turns.get(key) or self._waiting_turns.get(key, ("", None))[0]
                self.mark_cancel_requested(session_id=key[0], turn_id=turn_id, client_turn_id=key[1], reason=reason)

    def core_write_admitted(self, *, session_id: str, turn_id: str, client_turn_id: str) -> bool:
        control = self._control(session_id, turn_id, client_turn_id)
        return bool(control and control.write_admitted)

    def dispatch_stopped(self, *, session_id: str, turn_id: str, client_turn_id: str) -> bool:
        control = self._control(session_id, turn_id, client_turn_id)
        if session_id and client_turn_id:
            return bool(control and control.cancel_reason)
        return bool(turn_id or client_turn_id) and any(
            control.cancel_reason and (not session_id or owner == session_id)
            and (not turn_id or control.turn_id == turn_id) and (not client_turn_id or client == client_turn_id)
            for (owner, client), control in self._turn_controls.copy().items()
        )

    def queue_turn(
        self, *, session_id: str, turn_id: str, client_turn_id: str,
        subagent_parent_turn: tuple[str, str, str] | None = None,
    ) -> threading.Event | None:
        """Track an admitted request waiting for this session's current owner."""
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            if key in self._active_turns or key in self._waiting_turns or key in self._finalizing_turns:
                return None
            cancelled = threading.Event()
            reason = self._consume_reserved_cancel(session_id, turn_id, client_turn_id)
            if reason:
                cancelled.set()
            self._waiting_turns[key] = (turn_id, cancelled)
            self._turn_controls[key] = RuntimeTurnControl(turn_id, active=False, waiting=cancelled, cancel_reason=reason or "")
            if subagent_parent_turn is not None:
                self._subagent_parent_turns[key] = subagent_parent_turn
            return cancelled

    def discard_waiting_turn(self, *, session_id: str, turn_id: str, client_turn_id: str) -> None:
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            waiting = self._waiting_turns.get(key)
            if waiting and waiting[0] == turn_id:
                self._waiting_turns.pop(key)
                control = self._turn_controls.pop(key, None)
                if control is not None:
                    control.close()
                self._subagent_parent_turns.pop(key, None)

    def begin_turn(
        self,
        *,
        session_id: str,
        turn_id: str,
        client_turn_id: str,
        chat_id: str = "",
        exclusive: bool = True,
        plan_mode: bool = False,
        agent_mode: str | None = None,
        sub_agent_route: Mapping[str, Any] | None = None,
        planner_route: Mapping[str, Any] | None = None,
    ) -> bool:
        if not session_id or not client_turn_id:
            return True
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            if key in self._active_turns or any(owner[0] == session_id for owner in self._exclusive_turns):
                return False
            if exclusive and any(owner[0] == session_id for owner in (*self._active_turns, *self._finalizing_turns)):
                return False
            waiting = next((owner for owner in self._waiting_turns if owner[0] == session_id), None)
            if waiting is not None and (waiting != key or self._waiting_turns[waiting][0] != turn_id):
                return False
            control = self._control(session_id, turn_id, client_turn_id)
            if control is not None:
                with control.lock:
                    if control.cancel_reason:
                        return False
                    control.active = True
                    control.waiting = None
            self._waiting_turns.pop(key, None)
            self._active_turns[key] = turn_id
            reason = self._consume_reserved_cancel(session_id, turn_id, client_turn_id)
            mode = agent_mode or ("plan" if plan_mode else "execute")
            self._active_turn_routing[key] = (
                mode, str(chat_id or "").strip()[:180],
                _steer_route(sub_agent_route) if mode != "plan" else {}, _steer_route(planner_route),
            )
            parent = self._subagent_parent_turns.get(key)
            if parent is not None:
                reason = reason or self.consume_cancel_reason(session_id=parent[0], turn_id=parent[1], client_turn_id=parent[2])
            if exclusive:
                self._exclusive_turns.add(key)
            self._finalizing_turns.discard(key)
            self._steer_mailboxes.setdefault(key, [])
            if control is None:
                self._turn_controls[key] = RuntimeTurnControl(turn_id, cancel_reason=reason or "")
            elif reason:
                control.stop(reason)
            return True

    def bind_live_tool_steps(self, session_id: str, client_turn_id: str, turn_id: str, steps: list) -> None:
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            if self._active_turns.get(key) == turn_id:
                self._active_tool_steps[key] = steps

    def live_tool_step(self, session_id: str, client_turn_id: str, turn_id: str, index: int):
        from chat_display_projection import detail_step
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            if self._active_turns.get(key) == turn_id:
                steps = self._active_tool_steps.get(key) or []
                if type(index) is int and 0 <= index < len(steps):
                    return detail_step({"steps": steps}, index)

    def finish_turn(self, *, session_id: str, turn_id: str = "", client_turn_id: str,
                    before_release: Callable[[], None] | None = None) -> list[dict[str, Any]]:
        if not session_id or not client_turn_id:
            return []
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            active_turn_id = self._active_turns.get(key)
            if key in self._waiting_turns or (turn_id and active_turn_id is not None and active_turn_id != turn_id):
                return []
            control = self._turn_controls.get(key)
            if control:
                control.close()
            if active_turn_id and before_release is not None:
                before_release()
            undrained = copy.deepcopy(self._steer_mailboxes.get(key, []))
            if active_turn_id:
                self._finalizing_turns.add(key)
            self._active_turns.pop(key, None)
            self._active_tool_steps.pop(key, None)
            self._active_turn_routing.pop(key, None)
            self._subagent_parent_turns.pop(key, None)
            self._turn_controls.pop(key, None)
            self._steer_mailboxes.pop(key, None)
            self._steer_seen_ids.pop(key, None)
            # A completed turn must not leave cancellation/steer state behind
            # that could affect a later turn reusing either identifier.
            for target in tuple(self._cancelled_targets):
                if (target[1] or target[2]) and RuntimeTurnSignals.matches(
                    target, session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
                ):
                    del self._cancelled_targets[target]
            return undrained

    def session_busy(self, session_id: str | None = None) -> bool:
        with self._ports.shared_state_lock:
            if session_id is None:
                return bool(self._active_turns or self._finalizing_turns or self._waiting_turns)
            return any(key[0] == session_id for key in (*self._active_turns, *self._finalizing_turns, *self._waiting_turns))

    def owns_turn(self, *, session_id: str, turn_id: str, client_turn_id: str) -> bool:
        with self._ports.shared_state_lock:
            return self._active_turns.get((session_id, client_turn_id)) == turn_id

    def has_live_turn(
        self,
        *,
        session_id: str = "",
        turn_id: str = "",
        client_turn_id: str = "",
    ) -> bool:
        """Return whether the queried target matches any active, waiting, or parent-tracked turn."""
        session_id = str(session_id or "").strip()
        turn_id = str(turn_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        if not (session_id or turn_id or client_turn_id):
            return False
        with self._ports.shared_state_lock:
            admitted = {**self._active_turns, **{key: value[0] for key, value in self._waiting_turns.items()}}
            for (active_session_id, active_client_id), active_turn_id in admitted.items():
                if ((not session_id or active_session_id == session_id)
                        and (not turn_id or active_turn_id == turn_id)
                        and (not client_turn_id or active_client_id == client_turn_id)):
                    return True
            for _child_key, parent in self._subagent_parent_turns.items():
                if ((not session_id or parent[0] == session_id)
                        and (not turn_id or parent[1] == turn_id)
                        and (not client_turn_id or parent[2] == client_turn_id)):
                    return True
        return False

    def discard_cancelled_turn(self, session_id: str, turn_id: str) -> None:
        if not turn_id or not session_id:
            return
        with self._session_lock(session_id):
            session = self._sessions.get(session_id)
            if session:
                session["turns"] = [row for row in session["turns"] if row.get("id") != turn_id]
            current = self._native_conversations.get(session_id)
            if current and current["turnId"] == turn_id and not current.get("turnClosed"):
                self._save_native(session_id, closed_native_turn(current, NATIVE_RUNTIME_CONTEXT_PREFIX))

    def record_final_response(
        self,
        *,
        session_id: str,
        client_turn_id: str,
        status: str,
        response: dict[str, Any],
        error: str = "",
    ) -> None:
        """Keep a bounded, exact-turn response for same-process reconnects."""

        session_id = str(session_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        if not session_id or not client_turn_id or not isinstance(response, dict):
            return
        if cancelled(response):
            self.discard_cancelled_turn(session_id, response.get("turnId") or response.get("turn_id"))
        normalized_status = "failed" if str(status).strip().lower() == "failed" else "completed"
        item: dict[str, Any] = {
            "clientTurnId": client_turn_id,
            "status": normalized_status,
            "response": copy.deepcopy(response),
        }
        if error:
            item["error"] = str(error)[:400]
        key = (session_id, client_turn_id)
        with self._ports.shared_state_lock:
            self._finalizing_turns.discard(key)
            self._exclusive_turns.discard(key)
            entries = self._final_responses.setdefault(session_id, [])
            if any(entry["clientTurnId"] == client_turn_id and cancelled(entry["response"])
                   and entry["response"].get("turnId") == response.get("turnId") for entry in entries):
                return
            entries[:] = [entry for entry in entries if entry.get("clientTurnId") != client_turn_id]
            entries.append(item)
            if len(entries) > self.MAX_FINAL_RESPONSES:
                del entries[:-self.MAX_FINAL_RESPONSES]

    def clear_finalizing_turn(self, *, session_id: str, client_turn_id: str) -> None:
        """Close a finalization marker when recovery bookkeeping cannot be stored."""

        with self._ports.shared_state_lock:
            key = (str(session_id or "").strip(), str(client_turn_id or "").strip())
            self._finalizing_turns.discard(key)
            self._exclusive_turns.discard(key)

    def final_response(
        self, *, session_id: str, client_turn_id: str,
    ) -> dict[str, Any]:
        """Return one exact-turn recovery projection without exposing the transcript."""

        session_id = str(session_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        key = (session_id, client_turn_id)
        with self._ports.shared_state_lock:
            if key in self._active_turns or key in self._finalizing_turns or key in self._waiting_turns:
                return {"ok": True, "sessionId": session_id, "clientTurnId": client_turn_id, "status": "running"}
            for item in reversed(self._final_responses.get(session_id, [])):
                if item.get("clientTurnId") != client_turn_id:
                    continue
                result = {
                    "ok": True,
                    "sessionId": session_id,
                    "clientTurnId": client_turn_id,
                    "status": item.get("status") or "completed",
                    "response": copy.deepcopy(item.get("response") or {}),
                }
                if item.get("error"):
                    result["error"] = item["error"]
                return result
        return {"ok": True, "sessionId": session_id, "clientTurnId": client_turn_id, "status": "missing"}

    def runtime_waiting_for_configuration(self) -> bool:
        """Only live-process waits hold settings; historical pending calls do not."""
        with self._ports.shared_state_lock:
            for session_id, entries in self._final_responses.items():
                if not entries:
                    continue
                item = entries[-1]
                if item.get("status") == "failed":
                    continue
                response = item.get("response") or {}
                if self.cancel_requested(session_id=session_id, turn_id=str(response.get("turnId") or response.get("turn_id") or ""),
                                         client_turn_id=str(item.get("clientTurnId") or "")):
                    continue
                plan = response.get("plan") or {}
                if plan.get("nextStep") in {"cancelled", "interrupted", "failed", "done"}:
                    continue
                if (plan.get("completionGate") or {}).get("reason") == "question_pending":
                    return True
                for field in ("write", "shell", "skill"):
                    payload = response.get(field) or {}
                    if payload.get("status") in {"approval_pending", "pending_approval", "awaiting_approval", "pending", "running", "accepted", "queued"}:
                        return True
            return False

    def submit_steer(
        self,
        *,
        session_id: str,
        chat_id: str = "",
        target_client_turn_id: str,
        input_id: str,
        message: str,
        attachments: list[dict[str, Any]] | None = None,
        followup_lane_id: str = "",
        reserve: Callable[[str], dict[str, Any]] | None = None,
        plan_mode: bool | None = None,
        agent_mode: str | None = None,
        sub_agent_route: Mapping[str, Any] | None = None,
        planner_route: Mapping[str, Any] | None = None,
        authenticated_answer: str = "",
    ) -> dict[str, Any]:
        session_id = str(session_id or "").strip()[:180]
        chat_id = str(chat_id or "").strip()[:180]
        target_client_turn_id = str(target_client_turn_id or "").strip()[:240]
        input_id = str(input_id or "").strip()[:180]
        message = str(message or "").strip()
        if not session_id or not target_client_turn_id or not input_id or not (message or attachments):
            return {"accepted": False, "mode": "followup", "reason": "invalid_request"}
        with self._ports.shared_state_lock:
            key = (session_id, target_client_turn_id)
            turn_id = self._active_turns.get(key)
            if not turn_id or self.cancel_requested(
                session_id=session_id, turn_id=turn_id, client_turn_id=target_client_turn_id,
            ):
                return {"accepted": False, "mode": "followup", "reason": "turn_not_active"}
            owner_mode, owner_chat_id, owner_route, owner_planner = self._active_turn_routing[key]
            if owner_chat_id != chat_id:
                return {"accepted": False, "mode": "followup", "reason": "chat_mismatch"}
            mailbox = self._steer_mailboxes.setdefault(key, [])
            seen_ids = self._steer_seen_ids.setdefault(key, set())
            if input_id in seen_ids:
                return {"accepted": True, "mode": "steer", "status": "accepted", "reason": "duplicate_input", "deduped": True, "queuedCount": len(mailbox)}
            if plan_mode is not None and plan_mode != (owner_mode == "plan"):
                return {"accepted": False, "mode": "followup", "reason": "plan_mode_mismatch"}
            requested_planner = _steer_route(planner_route)
            if agent_mode and (
                agent_mode != owner_mode
                or (agent_mode != "plan" and _steer_route(sub_agent_route) != owner_route)
                or (requested_planner and requested_planner != owner_planner)
            ):
                return {"accepted": False, "mode": "followup", "reason": "turn_routing_changed"}
            # Keep the hot same-turn mailbox bounded. Overflow is not dropped:
            # the API atomically falls back to the durable follow-up lane.
            if len(mailbox) >= self.MAX_STEER_MAILBOX:
                return {"accepted": False, "mode": "followup", "reason": "mailbox_full"}
            receipt = {}
            if reserve is not None:
                reserved = reserve(turn_id)
                if not reserved.get("accepted"):
                    return reserved
                receipt = {key: reserved[key] for key in ("queueId", "sequence") if key in reserved}
            mailbox_item: dict[str, Any] = {
                "inputId": input_id,
                "message": message,
            }
            if authenticated_answer:
                mailbox_item["authenticatedAnswer"] = authenticated_answer
            if attachments:
                mailbox_item["attachments"] = copy.deepcopy(attachments)
            normalized_lane_id = str(followup_lane_id or "").strip()[:180]
            if normalized_lane_id:
                mailbox_item["followupLaneId"] = normalized_lane_id
            control = self._control(session_id, turn_id, target_client_turn_id)
            if control is not None:
                with control.lock:
                    if control.active and not control.cancel_reason:
                        mailbox.append(mailbox_item)
                        seen_ids.add(input_id)
                        control.steer_pending = True
                    elif not receipt:
                        return {"accepted": False, "mode": "followup", "reason": "turn_not_active"}
            return {
                "accepted": True,
                "mode": "steer",
                "reason": "accepted",
                "queuedCount": len(mailbox),
                **receipt,
            }

    def steer_pending(self, *, session_id: str, client_turn_id: str) -> bool:
        return self.turn_signals(session_id=session_id, turn_id="", client_turn_id=client_turn_id).steer_pending()

    def drain_steer(self, *, session_id: str, client_turn_id: str) -> list[dict[str, Any]]:
        if not session_id or not client_turn_id:
            return []
        with self._ports.shared_state_lock:
            key = (session_id, client_turn_id)
            items = self._steer_mailboxes.get(key, [])
            self._steer_mailboxes[key] = []
            control = self._turn_controls.get(key)
            if control is not None:
                control.steer_pending = False
            return copy.deepcopy(items)

    def cancel_requested(
        self,
        *,
        session_id: str = "",
        turn_id: str = "",
        client_turn_id: str = "",
    ) -> bool:
        signals = self.turn_signals(session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id)
        if signals.cancelled():
            return True
        if session_id and client_turn_id or not (turn_id or client_turn_id):
            return False
        return any(
            control.cancel_reason and RuntimeTurnSignals.matches(
                (owner_session, control.turn_id, owner_client), session_id=session_id,
                turn_id=turn_id, client_turn_id=client_turn_id,
            )
            for (owner_session, owner_client), control in self._turn_controls.copy().items()
        )

    def turn_signals(self, *, session_id: str, turn_id: str, client_turn_id: str) -> RuntimeTurnSignals:
        return RuntimeTurnSignals(
            session_id, turn_id, client_turn_id,
            self._control(session_id, turn_id, client_turn_id), self._cancelled_targets,
        )

    def consume_cancel_request(
        self,
        *,
        session_id: str = "",
        turn_id: str = "",
        client_turn_id: str = "",
    ) -> bool:
        return self.consume_cancel_reason(
            session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        ) is not None

    def consume_cancel_reason(
        self, *, session_id: str = "", turn_id: str = "", client_turn_id: str = "",
    ) -> str | None:
        session_id = str(session_id or "").strip()
        turn_id = str(turn_id or "").strip()
        client_turn_id = str(client_turn_id or "").strip()
        control = self._control(session_id, turn_id, client_turn_id)
        if control is not None:
            with control.lock:
                if control.reason_consumed or not control.cancel_reason:
                    return None
                control.reason_consumed = True
                return control.cancel_reason
        with self._ports.shared_state_lock:
            return self._consume_reserved_cancel(session_id, turn_id, client_turn_id)

    def _consume_reserved_cancel(self, session_id: str, turn_id: str, client_turn_id: str) -> str | None:
        matched = [target for target in self._cancelled_targets if RuntimeTurnSignals.matches(
            target, session_id=session_id, turn_id=turn_id, client_turn_id=client_turn_id,
        )]
        reason = None
        for target in matched:
            reason = reason or self._cancelled_targets[target]
            del self._cancelled_targets[target]
        return reason

    def set_stream_context(self, value: dict[str, str]) -> None:
        self._stream_context.value = dict(value)

    def clear_stream_context(self) -> None:
        self._stream_context.value = {}

    def stream_context(self) -> dict[str, str]:
        return dict(getattr(self._stream_context, "value", {}) or {})

    def capture_provider_scope(self) -> ProviderRequestScope:
        context = self.stream_context()
        signals = self.turn_signals(session_id=context.get("sessionId", ""), turn_id=context.get("turnId", ""),
                                    client_turn_id=context.get("clientTurnId", ""))
        return ProviderRequestScope(MappingProxyType(context), signals, self._stream_context)
