"""Low-overhead snapshot cloning, incremental size checks, and context append validation."""
from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any


MAX_PARALLEL_READS = 8

_EXCLUDED_SIZE_FIELDS = frozenset({"handoffAttachments", "handoffSourceText", "handoffReferences"})


def native_messages_size_ok(messages: Iterable[Mapping[str, Any]], *, max_bytes: int) -> None:
    """Validate serialized byte size for the supplied messages only."""
    for message in messages:
        if any(field in message for field in _EXCLUDED_SIZE_FIELDS):
            payload = {key: value for key, value in message.items() if key not in _EXCLUDED_SIZE_FIELDS}
        else:
            payload = message
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > max_bytes:
            raise ValueError("Individual native message exceeds the size limit")


def clone_snapshot_for_append(
    snapshot: Mapping[str, Any],
    *,
    copy_archive: bool = False,
    copy_parallel_reads: bool = False,
) -> dict[str, Any]:
    """Shallow-copy snapshot fields mutated on append without deep-copying old history."""
    candidate = dict(snapshot)
    candidate["messages"] = list(snapshot["messages"])
    if copy_archive and isinstance(snapshot.get("handoffArchive"), Mapping):
        candidate["handoffArchive"] = dict(snapshot["handoffArchive"])
    if copy_parallel_reads and isinstance(snapshot.get("activeParallelReadIds"), list):
        candidate["activeParallelReadIds"] = list(snapshot["activeParallelReadIds"])
    return candidate


def validate_context_messages_for_append(
    existing: list[dict[str, Any]],
    new_messages: Iterable[dict[str, Any]],
    *,
    is_scan_policy: Callable[[dict[str, Any]], bool],
    v2_policy_content: str,
    legacy_policy_content: str,
    context_prefix: str,
) -> list[dict[str, Any]]:
    """Validate and normalize newly appended runtime context and scan policy messages."""
    policies_seen = {
        str(message.get("content") or "")
        for message in existing
        if is_scan_policy(message)
    }
    appended: list[dict[str, Any]] = []
    for message in new_messages:
        if not isinstance(message, dict):
            raise ValueError("Native request messages are invalid.")
        content = message.get("content")
        if message.get("runtimeObservation") is True and isinstance(content, str) and content.startswith(context_prefix):
            appended.append({"role": "system", "content": content, "runtimeObservation": True})
            continue
        if message.get("role") == "system":
            if not is_scan_policy(message) or content in policies_seen:
                raise ValueError("Unexpected native system context message.")
            if content == legacy_policy_content and v2_policy_content in policies_seen:
                raise ValueError("native scan policy position is invalid")
            policies_seen.add(str(content))
            appended.append(copy.deepcopy(message))
            continue
        if message.get("role") != "user" or not isinstance(content, str) or not content.startswith(context_prefix):
            raise ValueError("Unexpected native context message.")
        appended.append({"role": "system", "content": content, "runtimeObservation": True})
    return appended


def build_scan_policy_snapshot(
    snapshot: Mapping[str, Any],
    message: dict[str, Any],
    *,
    is_scan_policy: Callable[[dict[str, Any]], bool],
    v2_policy_content: str,
    legacy_policy_content: str,
    max_bytes: int,
) -> dict[str, Any] | None:
    """Return updated snapshot appending one scan policy, or None if already present."""
    if any(item == message for item in snapshot["messages"]):
        return None
    if message["content"] == legacy_policy_content and any(
        is_scan_policy(item) and item.get("content") == v2_policy_content for item in snapshot["messages"]
    ):
        raise ValueError("native scan policy position is invalid")
    new_msg = copy.deepcopy(message)
    native_messages_size_ok([new_msg], max_bytes=max_bytes)
    candidate = clone_snapshot_for_append(snapshot)
    candidate["messages"].append(new_msg)
    return candidate


def build_context_append_snapshot(
    snapshot: Mapping[str, Any],
    new_messages: list[dict[str, Any]],
    *,
    expected_prefix_of: list[dict[str, Any]] | None,
    pending_fn: Callable[[Mapping[str, Any]], set[str]],
    is_scan_policy: Callable[[dict[str, Any]], bool],
    v2_policy_content: str,
    legacy_policy_content: str,
    context_prefix: str,
    max_bytes: int,
) -> dict[str, Any] | None:
    """Validate and append host runtime context messages in a single snapshot copy."""
    existing = snapshot["messages"]
    if expected_prefix_of is not None:
        if expected_prefix_of[:len(existing)] != existing:
            raise ValueError("Native context must not rewrite conversation history.")
        new_messages = expected_prefix_of[len(existing):]
    if not new_messages:
        return None
    if pending_fn(snapshot):
        raise ValueError("native conversation has pending tool calls")
    appended = validate_context_messages_for_append(
        existing,
        new_messages,
        is_scan_policy=is_scan_policy,
        v2_policy_content=v2_policy_content,
        legacy_policy_content=legacy_policy_content,
        context_prefix=context_prefix,
    )
    if not appended:
        return None
    native_messages_size_ok(appended, max_bytes=max_bytes)
    candidate = clone_snapshot_for_append(snapshot)
    candidate["messages"].extend(appended)
    return candidate


def build_native_assistant_snapshot(
    snapshot: Mapping[str, Any],
    normalized: dict[str, Any],
    *,
    input_guard: Mapping[str, Any] | None,
    active_dispatch_call_id: str | None,
    record_input_fn: Callable[[dict[str, Any], Mapping[str, Any] | None], None],
    max_bytes: int,
) -> dict[str, Any]:
    """Append an assistant message to a shallow-cloned snapshot."""
    existing_ids = {call["id"] for item in snapshot["messages"] for call in item.get("tool_calls", []) or []}
    if existing_ids.intersection(call["id"] for call in normalized.get("tool_calls", []) or []):
        raise ValueError("native call id is duplicate")
    candidate = clone_snapshot_for_append(snapshot)
    candidate["messages"].append(normalized)
    if active_dispatch_call_id is not None:
        candidate["activeDispatchCallId"] = str(active_dispatch_call_id)
    record_input_fn(candidate, input_guard)
    native_messages_size_ok([normalized], max_bytes=max_bytes)
    return candidate


def build_settled_native_snapshot(
    snapshot: Mapping[str, Any],
    results: Mapping[str, str],
    *,
    pending: set[str],
    validate_id_fn: Callable[[str, str], str],
    refresh_handoff_fn: Callable[..., None],
    max_bytes: int,
) -> dict[str, Any]:
    """Append a batch of tool results and refresh only touched handoff transactions."""
    all_calls = {call["id"] for item in snapshot["messages"] for call in item.get("tool_calls", []) or []}
    candidate = clone_snapshot_for_append(snapshot, copy_parallel_reads=True)
    added: list[dict[str, Any]] = []
    for raw_id, content in results.items():
        call_id = validate_id_fn(raw_id, "call id")
        if not isinstance(content, str):
            raise ValueError("native tool content must be string")
        if call_id in all_calls and call_id not in pending:
            raise ValueError("native call is already settled")
        if call_id not in pending:
            raise ValueError("native call is unknown")
        pending.remove(call_id)
        tool_msg = {"role": "tool", "tool_call_id": call_id, "content": content}
        candidate["messages"].append(tool_msg)
        added.append(tool_msg)
        if candidate.get("activeDispatchCallId") == call_id:
            candidate["activeDispatchCallId"] = ""
        if call_id in candidate.get("activeParallelReadIds", ()):
            candidate["activeParallelReadIds"].remove(call_id)
    refresh_handoff_fn(candidate, settled_call_ids=set(results))
    native_messages_size_ok(added, max_bytes=max_bytes)
    return candidate


def apply_tool_block_selection_update(
    session: dict[str, Any], *, loads: Mapping[str, list[str] | None] | None = None, unload: str = "",
) -> tuple[frozenset[str], bool]:
    """Merge the approved selection as a single session update."""
    blocks_before = session.get("internalToolBlocks")
    selections_before = session.get("internalToolSelections") or {}
    blocks = {"core", *(str(item) for item in (blocks_before or []))}
    selections = selections_before.copy()
    for block, tools in (loads or {}).items():
        blocks.add(block)
        if tools is None:
            selections[block] = None
        elif block not in selections:
            selections[block] = set(tools)
        elif selections[block] is not None and not set(tools).issubset(selections[block]):
            selections[block] = set(selections[block]).union(tools)
    if unload and unload != "core":
        blocks.discard(unload)
        selections.pop(unload, None)
    ordered = sorted(blocks)
    changed = ordered != blocks_before or selections != selections_before
    if changed:
        session.update(internalToolBlocks=ordered, internalToolSelections=selections)
    return frozenset(blocks), changed


def is_native_runtime_state_message(
    message: dict[str, Any], *, state_prefix: str, loop_reminder: str,
) -> bool:
    """Validate host-built structured runtime state message."""
    if set(message) != {"role", "content"} or message.get("role") != "system":
        return False
    content = message.get("content")
    if not isinstance(content, str) or not content.startswith(state_prefix):
        return False
    try:
        state = json.loads(content[len(state_prefix):])
    except (TypeError, ValueError):
        return False
    required = {"exposureLayer", "projectContextActive", "allowedRuntimeActions", "availableToolNames"}
    optional = {
        "agentMode", "planMode", "modeConstraint", "projectPath", "loadedToolBlocks", "shellExecutor",
        "compactionRecoveryInformation", "checkpointChoice", "executionMode", "questionTask",
        "toolLoopReminder", "pendingApprovals",
    }
    if not isinstance(state, dict) or not required <= state.keys() or state.keys() - required - optional:
        return False
    if not isinstance(state["exposureLayer"], str) or state["exposureLayer"] not in {"planning", "execution"} or not isinstance(state["projectContextActive"], bool):
        return False
    for key in ("allowedRuntimeActions", "availableToolNames", "loadedToolBlocks", "compactionRecoveryInformation"):
        if key in state and (not isinstance(state[key], list) or any(not isinstance(item, str) for item in state[key])):
            return False
    return (
        all(isinstance(state[key], str) for key in ("modeConstraint", "projectPath") if key in state)
        and ("agentMode" not in state or state["agentMode"] in ("execute", "plan", "orchestrator"))
        and ("planMode" not in state or isinstance(state["planMode"], bool))
        and ("executionMode" not in state or state["executionMode"] in ("approval", "auto", "roslyn_full_auto"))
        and ("questionTask" not in state or isinstance(state["questionTask"], dict))
        and ("toolLoopReminder" not in state or state["toolLoopReminder"] == loop_reminder)
        and ("pendingApprovals" not in state or (
            isinstance(state["pendingApprovals"], list) and len(state["pendingApprovals"]) <= 8
            and all(
                isinstance(item, dict) and set(item) == {"approvalId", "tool", "status"}
                and item["status"] == "awaiting_user_decision"
                and all(isinstance(item[key], str) and item[key] for key in ("approvalId", "tool"))
                for item in state["pendingApprovals"]
            )
        ))
        and ("checkpointChoice" not in state or (
            isinstance(state["checkpointChoice"], dict)
            and state["checkpointChoice"].get("mode") in {"skip", "require"}
            and set(state["checkpointChoice"]) == {"mode"}
        ))
        and ("shellExecutor" not in state or isinstance(state["shellExecutor"], dict))
    )




def validate_inventory_snapshot(snapshot):
    if "bindingToolDefinition" in snapshot:
        definition = snapshot["bindingToolDefinition"]
        if definition is not None and (not isinstance(definition, dict)
                or set(definition) != {"name", "description", "parameters"}
                or not isinstance(definition["name"], str) or not definition["name"]
                or not isinstance(definition["description"], str)
                or not isinstance(definition["parameters"], dict)):
            raise ValueError("native binding tool definition is invalid")
    directories = snapshot.get("toolDirectories", {})
    if not isinstance(directories, dict) or any(
        not isinstance(scope, str) or not isinstance(rows, dict) or any(
            not isinstance(name, str) or not isinstance(row, list) or len(row) != 2
            or any(not isinstance(field, str) for field in row)
            for name, row in rows.items()
        ) for scope, rows in directories.items()
    ):
        raise ValueError("native tool directory is invalid")
    for key in ("toolBlockIds", "unloadedToolBlocks"):
        if key in snapshot:
            ids = snapshot[key]
            if not isinstance(ids, list) or not ids or any(not isinstance(x, str) or not x for x in ids) or len(ids) != len(set(ids)):
                raise ValueError("native tool block snapshot is invalid")
    if "adoptedSubAgentTaskIds" in snapshot:
        ids = snapshot["adoptedSubAgentTaskIds"]
        if not isinstance(ids, list) or any(not isinstance(item, str) or not item for item in ids) or len(ids) != len(set(ids)):
            raise ValueError("native adopted sub-agent task IDs are invalid")
    if "toolOrder" in snapshot:
        order = snapshot["toolOrder"]
        if not isinstance(order, list) or any(not isinstance(name, str) or not name.strip() for name in order) or len(set(order)) != len(order):
            raise ValueError("native tool order is invalid")


def set_unloaded_blocks(conversations, session_id, blocks):
    current = conversations.get(session_id)
    if current is None or set(current.get("unloadedToolBlocks", ())) == blocks:
        return False
    candidate = dict(current)
    if blocks:
        candidate["unloadedToolBlocks"] = sorted(blocks)
    else:
        candidate.pop("unloadedToolBlocks", None)
    conversations[session_id] = candidate
    return True


def serialize_tool_selections(session: Mapping[str, Any]) -> dict[str, list[str] | None]:
    return {
        block: (sorted(value) if value is not None else None)
        for block, value in (session.get("internalToolSelections") or {}).items()
    }
