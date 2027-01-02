from __future__ import annotations
from backend.context.removed_checks import remember_removal
import hashlib
import json
import time
from copy import deepcopy
from typing import TYPE_CHECKING, Any, Callable, Mapping
from backend.common import values
from backend.common.values import ensure_dict
from backend.compaction import handoff as compaction_handoff
from backend.compaction.batch_history import iter_history
from backend.compaction.skill_reattachment import boundary_guidance
from backend.context import budget as context_budget
from backend.compaction.tool_retention import fit_tools, fresh_inventory, project_inventory, inventory_snapshot
from backend.context.selection import project_definition_history
from backend.context import engram, instructions as context_instructions
from backend.context import native as native_context
from backend.context.tool_images import guard_tool_request
from backend.tools import contracts as tool_contracts
from context_compaction import MODEL_HANDOFF_PREFIX
from backend.tasks.todo_gates import mark_pointer_stale_on_compaction
from backend.sessions.history_format import native_input_measurement, normalize_compaction_recovery
from agent_handoff_folding import handoff_character_budget, restore_working_handoff
from agent_handoff_graph import parse_handoff_graph, serialize_handoff_graph
from agent_native_handoff_blocks import (
    NATIVE_MACHINE_HANDOFF_ID,
    fit_handoff_post_context,
    handoff_provider_messages,
    literal_handoff_user_text,
)
from backend.sessions.history_format import NativeSelectionChanged, NativeSnapshotChanged, recovery_identity
from agent_runtime_session_state import (
    NATIVE_RUNTIME_CONTEXT_PREFIX,
    NATIVE_RUNTIME_STATE_PREFIX,
    model_handoff_payload,
    native_compaction_continuation,
    native_runtime_observation,
    native_runtime_state_content,
)
from native_request_composition import NativePlannerRequest, copy_native_request, generated_message_digest
from dataclasses import dataclass
from backend.providers.turn_model import PlannerTurnMetadata
from backend.compaction import budget as compaction_budget
if TYPE_CHECKING:
    from agent_runtime_native_turn import NativeRuntimeTurn


def native_recovery_request(request: dict[str, object], native_turn: NativeRuntimeTurn,
                             recovery: dict[str, object] | None = None) -> dict[str, object]:
    """Rebind historical data to the current turn's owner reader, never inline archives."""
    retain_recovery = getattr(native_turn, "retain_recovery", None)
    if retain_recovery is None:
        return request
    catalog = getattr(native_turn, "retain_recovery_catalog", None)
    recoveries = native_turn.recovery_index() if callable(catalog) else native_turn.recoveries()
    if recovery is not None and not any(
        recovery_identity(item) == recovery_identity(recovery)
        for item in recoveries
    ):
        recoveries.append(recovery)
    if not recoveries:
        return request
    state_index = native_context._latest_native_state_index(request["messages"])
    if callable(catalog):
        text = catalog(recoveries)
        if not isinstance(text, str) or not text.strip():
            raise ValueError("native compaction recovery catalog returned no information")
        information = [text]
    else:
        information = []
        for item in recoveries:
            text = retain_recovery(deepcopy(item))
            if not isinstance(text, str) or not text.strip():
                raise ValueError("native compaction recovery reader returned no information")
            if text not in information:
                information.append(text)
    messages = deepcopy(request["messages"])
    state_message = messages[state_index]
    state = json.loads(state_message["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
    state["compactionRecoveryInformation"] = information
    state_message["content"] = NATIVE_RUNTIME_STATE_PREFIX + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
    return copy_native_request(request, {"messages": messages})


@dataclass(frozen=True)
class NativeReplacement:
    snapshot: dict
    summary: str
    recovery: dict | None
    current_context: list
    handoff_blocks: dict
    pressure_limit: int | None
    project_root: str
    expected_selections: dict
    retained_selections: dict
    refreshable: bool
    request: dict
    tail: list
    dispatch: list
    after_tokens: int
    blocked: bool


@dataclass(frozen=True)
class NativeBudget:
    current_turn_metadata: PlannerTurnMetadata
    work_context_budget: int
    skill_mains: Callable | None

    def propose(
        self, request: dict[str, object], native_turn: NativeRuntimeTurn,
        *, available: bool, context_usage: dict[str, object] | None = None, preserve_pending: bool = False, has_todo: bool = False,
        force: bool = False, phase: str = "mid_turn", provider_receipt: Callable[[Mapping[str, object]], None] | None = None,
        expected_snapshot: dict[str, object] | None = None,
        resume_read_projection: Callable[..., dict[str, Any]] | None = None,
        selected_tools: list[tool_contracts.PlannerTool] | None = None,
        reproject: Callable | None = None,
        related_context: Mapping[str, Any] | None = None,
        rejected_input_tokens: int | None = None,
        on_context_compaction: Callable[[str], None] | None = None,
    ):
        """Compress settled history while retaining current user instructions exactly."""
        if expected_snapshot is not None or any(model_handoff_payload(row) is not None for row in request.get("messages", ())):
            view_snapshot = expected_snapshot if expected_snapshot is not None else native_turn.snapshot()
        else:
            view_snapshot = None
        prior_measurement = (native_input_measurement(expected_snapshot) if expected_snapshot is not None
                             else getattr(native_turn, "input_measurement", None))
        guard = guard_tool_request(self.current_turn_metadata, self.work_context_budget, request, context_usage=context_usage, handoff_snapshot=view_snapshot,
                                         retained_media=len(native_turn.tool_media.rows),
                                         session_id=native_turn.session_id, prior_measurement=None if force else prior_measurement,
                                         resume_read_projection=resume_read_projection, related_context=related_context)
        forced = force or rejected_input_tokens is not None
        projected_tokens = guard.get("softProjectedTokens", guard["beforeTokens"])
        trigger = guard["triggerTokens"]
        early = not forced and not guard["blocked"] and projected_tokens < trigger
        if early:
            # A work-budget pass is optional. A failed summary must not be
            # retried on every tool reply or pause work below window pressure.
            trigger = guard["workBudgetTokens"]
            if not available or not trigger or projected_tokens < trigger or (native_turn.compaction or {}).get("failureClass"):
                return request, guard
            # A large user attachment or a single recent transaction has no
            # retired tool history to summarize.
            if sum(bool(row.get("tool_calls")) for row in request["messages"]) <= 2:
                return request, guard
        # The early target does not reduce the space available for exact user
        # messages or redefine the window's post-compaction pressure limit.
        fit_limit = context_budget.fit_limit(guard["triggerTokens"], guard["contextLimit"])
        if rejected_input_tokens is not None:
            fit_limit = min(fit_limit, rejected_input_tokens - 1)
        sizing_budget = trigger if early else guard["contextLimit"] or guard["workBudgetTokens"]
        snapshot = native_turn.snapshot()
        metadata = {**guard, "triggerTokens": trigger, "attempts": 0, "trigger": "manual" if force else "auto", "phase": phase}
        if expected_snapshot is not None and expected_snapshot != snapshot:
            native_turn.compaction = compaction_handoff.runtime_compaction_audit_view({**metadata, "failureClass": "snapshot_changed"})
            return request, guard
        pressure_limit = snapshot.get("compactionPressureLimit")
        if not forced and pressure_limit in (0, sizing_budget) and guard["beforeTokens"] >= guard["triggerTokens"]:
            # Legacy structured summaries could themselves fill the prompt.
            # Give a hard-blocked conversation one pass through the new packer.
            legacy = next((payload for item in reversed(snapshot["messages"])
                           if (payload := model_handoff_payload(item)) is not None), "") if guard["blocked"] else ""
            legacy_graph = parse_handoff_graph(legacy) if len(legacy) >= 27_000 else None
            if not legacy_graph or any(node.get("settledIndexVersion") or node.get("archivedWorkingSet")
                                       for node in legacy_graph["nodes"].values()):
                if not (native_turn.compaction or {}).get("applied"):
                    native_turn.compaction = {**metadata, "pressure": True, "afterTokens": guard["beforeTokens"],
                                              "suppressionReason": "post_compaction_pressure",
                                              **({"failureClass": "still_over_threshold"} if guard["blocked"] else {})}
                return request, guard
        if not available:
            if native_turn.compaction is None:
                native_turn.compaction = {**metadata, "failureClass": "compactor_unavailable"}
            return request, guard
        pending_call_ids = native_turn.pending_tool_call_ids(snapshot)
        pending_calls = bool(pending_call_ids)
        if pending_calls and not preserve_pending:
            metadata["failureClass"] = "pending_tool_calls"
            native_turn.compaction = compaction_handoff.runtime_compaction_audit_view(metadata)
            return request, guard
        state_index = native_context._latest_native_state_index(request["messages"])
        if not forced:
            source = {
                "messages": [row for row in snapshot["messages"] if not native_runtime_state_content(row)],
                "activeTurnStart": snapshot.get("activeTurnStart"),
                "humanUserMessageIndices": snapshot.get("humanUserMessageIndices"),
            }
            digest = hashlib.sha256(json.dumps(source, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()
            if not native_turn.begin_auto_compaction(digest, sizing_budget):
                if native_turn.compaction is None:
                    native_turn.compaction = {**metadata, "failureClass": "suppressed_after_attempt"}
                return request, guard
        # The latest state and any observations after it are the uncommitted request tail.
        runtime_messages = deepcopy(request["messages"][state_index:])
        started = time.perf_counter()
        announced_compaction = False
        try:
            if native_turn.cancelled():
                raise ValueError("native compaction cancelled")
            # Keep the ordinary session snapshot cold.  Once compaction is actually
            # needed, share one temporary hydrated view across every handoff reader.
            handoff_snapshot = native_turn.handoff_snapshot(snapshot)
            runtime_state = json.loads(runtime_messages[0]["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
            project_root = runtime_state.get("projectPath", "")
            loaded = set(runtime_state.get("loadedToolBlocks", ())) - {"core"}
            original_selected = {tool.name: tool.block for tool in selected_tools or () if tool.block in loaded and tool.name in runtime_state["availableToolNames"]}
            origin = ensure_dict(request.get("_diagnosticOrigin"))
            next_epoch = snapshot.get("compactionEpoch", 0) + 1
            child_read_only = origin.get("childReadOnly") is True
            current_digests = values.ensure_list(origin.get("currentRuntimeContextDigests"))
            current_context = engram.opening(project_root)
            live_todo = origin.get("handoffTodoItems")
            todo_items = live_todo
            for digest in current_digests:
                current = next((item for item in reversed(request["messages"])
                                if item.get("runtimeObservation") is True and isinstance(item.get("content"), str)
                                and item["content"].startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
                                and generated_message_digest(item) == digest), None)
                if current is not None:
                    payload = json.loads(current["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
                    if "runtimeContextTurn" in payload:
                        payload = context_instructions._merged_slot_context(request["messages"], "runtimeContextTurn")
                        if child_read_only and original_selected and payload.get("activatedToolDefinitions"):
                            # Child reads use the activated slot, not the ordinary loader.
                            payload["activatedToolDefinitions"] = [
                                d for d in payload["activatedToolDefinitions"] if d["name"] not in original_selected]
                    if "activeTodo" in payload:
                        payload["activeTodo"] = mark_pointer_stale_on_compaction(live_todo, payload["activeTodo"], next_epoch)
                    if live_todo is None and "activeTodo" in payload:
                        todo_items = values.ensure_list(payload["activeTodo"])
                    if "runtimeContextTurn" in payload and not child_read_only:
                        # This field contains attachment bodies and delegated vision text.
                        # Their owning user message now carries a recoverable pointer.
                        payload["runtimeContextTurn"] = ""
                    if "runtimeContextTurn" in payload:
                        current = {**current, "content": NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
                            payload, ensure_ascii=False, separators=(",", ":"))}
                    current_context.append(current)
            if expected_snapshot is not None and not any("skillContext" in context_instructions._owned_runtime_context(item)
                                                         for item in current_context):
                # An administrative compact has no TaskLoop. Keep the last host-owned
                # scope with the parked task; the next TaskLoop still owns current state.
                for item in reversed(request["messages"]):
                    payload = context_instructions._owned_runtime_context(item)
                    if isinstance(payload.get("skillContext"), dict):
                        scope = context_instructions._runtime_skill_scope(payload)
                        if scope:
                            current_context.append(native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX
                                + json.dumps(scope, ensure_ascii=False, separators=(",", ":"))))
                        break
            import agent_handoff_operations as operations
            skeleton = copy_native_request(request, {"messages": [*current_context, *runtime_messages]})
            base_tokens = context_budget.native_context_guard(self.current_turn_metadata, self.work_context_budget, skeleton, context_usage=context_usage)["beforeTokens"]
            text_budget = max(0, fit_limit - base_tokens)
            source_messages, blocks = native_turn.handoff_projection(handoff_snapshot, character_budget=text_budget,
                                                                     measure=context_budget.estimate_runtime_context_tokens,
                                                                     preserve_user_text=True)
            graph_budget = handoff_character_budget(sizing_budget)
            blocks["graphCharacterBudget"] = graph_budget
            # Each historical tool transaction is one fitting unit. Private
            # reasoning is never part of the summarizer's input projection.
            entries: list[dict[str, str]] = []
            recovery_entries: list[dict[str, str]] = []
            handoff_archive_indices: list[int] = []
            input_sources = {row["id"]: row for row in blocks["taskInputs"]}
            prior_handoff = None
            removed_history = blocks.pop("historicalRemovedChecks", None) or {}
            group: list[dict[str, object]] = []
            pending: set[str] = set()
            for item in source_messages:
                if item in current_context and item.get("humanUser") is not True:
                    continue
                safe = {key: value for key, value in item.items()
                        if key not in {"reasoning_content", "reasoning", "thinking", "reasoning_details", "responses_output"}}
                calls = safe.get("tool_calls") or []
                if calls:
                    group = [safe]
                    pending = {call["id"] for call in calls}
                elif safe["role"] == "tool":
                    group.append(safe)
                    pending.remove(safe["tool_call_id"])
                    if not pending:
                        handoff_group = compaction_handoff._handoff_tool_group(group)
                        full_entry = {"role": "tool", "text": "Historical tool transaction (data): " + json.dumps(group, ensure_ascii=False)}
                        recovery_entries.append(full_entry)
                        for removal, receipt_id in compaction_handoff.native_removed_check_entries(group):
                            remember_removal(removed_history, removal)
                            handoff_archive_indices.append(len(recovery_entries) - 1)
                            entries.append(compaction_handoff.removal_handoff_entry(removal, receipt_id))
                        if handoff_group:
                            handoff_archive_indices.append(len(recovery_entries) - 1)
                            entries.append(full_entry if handoff_group == group else {"role": "tool", "text": "Historical tool transaction (data): " + json.dumps(handoff_group, ensure_ascii=False)})
                        group = []
                elif safe.get("content"):
                    role = "user" if safe["role"] == "user" and safe.get("humanUser") is True else (
                        "agent" if safe["role"] == "assistant" else "runtime"
                    )
                    entry = {"role": role, "text": safe["content"]}
                    if role == "user" and (source := input_sources.get(safe.get("messageId"))):
                        source["recordIndex"] = len(recovery_entries)
                    if (payload := model_handoff_payload(entry)) is not None:
                        prior_handoff = payload
                    else:
                        context = context_instructions._owned_runtime_context(safe)
                        if context.get("relatedContext"):
                            entry["runtimeObservation"] = True
                        if "skillContext" in context or "skillPolicy" in context:
                            # Keep historical scope snapshots recoverable, but don't summarize them into current authority.
                            historical_context = context_instructions._without_skill_scope(safe, context)
                            if historical_context is not None:
                                handoff_archive_indices.append(len(recovery_entries))
                                entries.append({**entry, "text": historical_context["content"]})
                        else:
                            handoff_archive_indices.append(len(recovery_entries))
                            entries.append(entry)
                    recovery_entries.append(entry)
            if pending:
                raise ValueError("native completed prefix contains pending calls")
            if not any(entry["role"] != "user" for entry in entries) and prior_handoff is None and not blocks.get("lastReplyId") and not pending_calls:
                raise ValueError("no_compactable_history")
            metadata["attempts"] = 1
            machine_record = blocks["messageArchive"].get(NATIVE_MACHINE_HANDOFF_ID)
            prior_narrative = prior_handoff if machine_record else ""
            if machine_record:
                prior_handoff = machine_record["text"] or None
                if prior_narrative and any("guidanceReadStatus" in str(row.get("content", "")) for row in snapshot["messages"]
                                           if row.get("runtimeObservation") is True):
                    prior_narrative = next((payload for row in reversed(context_instructions._project_handoff_guidance(snapshot["messages"]))
                                            if (payload := model_handoff_payload(row)) is not None), prior_narrative)
            prior_graph = parse_handoff_graph(prior_handoff) if prior_handoff else None
            if prior_graph is not None:
                restored = restore_working_handoff(prior_graph, blocks["messageArchive"])
                if restored is not prior_graph:
                    prior_handoff = serialize_handoff_graph(restored)
                    prior_graph = restored
            for row in blocks["taskInputs"]:
                if row["source"] == "user" and (owner := blocks["messageArchive"].get(row["id"])):
                    row["verbatimText"] = literal_handoff_user_text(owner, blocks["messageArchive"])
            continuation = native_compaction_continuation(snapshot, blocks, mid_turn=phase == "mid_turn")
            if pending_calls:
                continuation = {k: v for k, v in continuation.items() if k == "archivedGuidanceReads"}
            if removed_history:
                continuation["historicalRemovedChecks"] = removed_history
            retained_tail = handoff_provider_messages(blocks["messages"])
            if view := native_context.persistent_knowledge_view(related_context, retained_tail):
                # Compaction can drop the earlier host observation that supplied the
                # selected page, after the first projection had deduplicated it.
                current = next((row for row in reversed(current_context)
                                if "relatedContext" in context_instructions._owned_runtime_context(row)), None)
                payload = context_instructions._owned_runtime_context(current) if current else {}
                payload["relatedContext"] = view
                content = NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                if current:
                    current["content"] = content
                else:
                    current_context.append(native_runtime_observation(content))
            def record_usage(prompt: str, usage: Mapping[str, object]) -> None:
                context_budget.record_context_usage(context_usage if context_usage is not None else {}, prompt, [], usage,
                                          update_window=False, phase="compaction")
                if provider_receipt is not None:
                    provider_receipt(usage)

            if on_context_compaction is not None and not force:
                announced_compaction = True
                on_context_compaction("started")
            history = tuple(iter_history(handoff_snapshot["messages"]))
            result = yield tuple(entries), {
                "trigger": metadata["trigger"], "phase": metadata["phase"],
                "inputMode": "native",
                "handoff": True,
                "_priorHandoff": prior_handoff,
                "_nativeNarrative": True,
                "_priorNarrative": prior_narrative,
                "hasTodo": has_todo or bool(ensure_dict(request.get("_diagnosticOrigin")).get("hasTodo")),
                "_recoveryHistory": recovery_entries if recovery_entries != entries else None,
                "_handoffArchiveIndices": handoff_archive_indices,
                "_retainedEvidence": compaction_handoff.native_handoff_retained_evidence(handoff_snapshot["messages"], history=history),
                "_handoffTailMessages": [*retained_tail, *current_context],
                "_priorGuidance": continuation.get("archivedGuidanceReads", ()),
                "_handoffTaskInputs": blocks["taskInputs"],
                "_handoffTodo": todo_items,
                "_handoffTurnState": compaction_handoff.native_turn_state(
                    handoff_snapshot, origin, blocks, administrative=expected_snapshot is not None),
                "_outstandingOperations": operations.native_handoff_operations(
                    handoff_snapshot, session_id=native_turn.session_id, current_updates_only=True,
                    live_call_ids=pending_call_ids, prior_graph=prior_graph, history=history),
                "_liveCallIds": pending_call_ids,
                "_handoffOwnerScope": {"sessionId": native_turn.session_id, "projectRoot": project_root},
                "realContextLimit": guard["contextLimit"],
                "_recordUsage": record_usage,
            }
            metadata["attempts"] = compaction_budget.bounded_runtime_compaction_integer(result.get("providerAttempts"), 16)
            for field in ("summarizerInputComplete", "completionFactCount", "completionFactsVerified"):
                if field in result:
                    metadata[field] = result[field]
            if result.get("completionFactsVerified") is False:
                metadata["failureClass"] = "completion_facts_incomplete"
                raise ValueError(metadata["failureClass"])
            if ensure_dict(result.get("completeness")).get("summarizerInputComplete") is False:
                coverage = ensure_dict(result.get("coverage"))
                if not (coverage.get("selectedInputComplete") is True
                        and ensure_dict(result.get("completeness")).get("sourceRecoveryComplete") is True
                        and result.get("fidelity") != "fallback"):
                    metadata.update(compaction_handoff.runtime_compaction_failure(result))
                    raise ValueError("incomplete_summarizer_input")
            summary = str(result.get("summary") or "").strip()
            if not summary or result.get("ok") is False:
                metadata.update(compaction_handoff.runtime_compaction_failure(result))
                raise ValueError("empty_summary")
            recovery = normalize_compaction_recovery(result["recovery"]) if "recovery" in result else None
            package_archive = operations.native_handoff_package_selector_archive(handoff_snapshot, history=history)
            narrative = result.get("handoffNarrative") is True
            if not narrative:
                continuation.pop("recentUserExchange", None)
            elif continuation.get("archivedGuidanceReads") or result.get("archivedGuidanceReads"):
                continuation.update(boundary_guidance(request, selected_tools, continuation, result, [*retained_tail, *current_context],
                                                      self.skill_mains, guard["contextLimit"] or self.work_context_budget))
            if continuation:
                blocks["tailObservations"] = [native_runtime_observation(
                    NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(continuation, ensure_ascii=False, separators=(",", ":")))]
            machine_summary = str(result.get("machineHandoff") or "")
            if narrative:
                blocks["narrative"] = True
                archive = blocks["messageArchive"]
                archive[NATIVE_MACHINE_HANDOFF_ID] = {"id": NATIVE_MACHINE_HANDOFF_ID,
                                                      "source": "assistant", "text": machine_summary}
                for index in blocks["humanUserMessageIndices"]:
                    quote = blocks["messages"][index]
                    quote["content"] = literal_handoff_user_text(archive[quote["messageId"]], archive)
                if ((reply_index := blocks["lastReplyIndex"]) is not None and reply_index != blocks["activeTurnStart"]
                        and blocks.get("lastReplyPrecedesLatestUser", True)):
                    blocks["messages"].pop(reply_index)
                    blocks["lastReplyIndex"] = blocks["lastReplyId"] = None
                    if isinstance(blocks["activeTurnStart"], int) and blocks["activeTurnStart"] > reply_index:
                        blocks["activeTurnStart"] -= 1
                elif reply_index is not None and context_budget.estimate_runtime_context_tokens(blocks["messages"][reply_index]["content"]) > 512:
                    reply_id = json.dumps(blocks["lastReplyId"])
                    blocks["messages"][reply_index]["content"] = (
                        f"[Earlier assistant reply. Retrieve with vrcforge_read_tool_result(messageId={reply_id})]"
                    )
            if child_read_only:
                # Recoverable prior reports are already bounded by the native
                # handoff projection. Keep the recent supporting findings even
                # when the compactor's narrative omits them.
                latest = blocks["lastReplyIndex"]
                latest_reply = blocks["messages"][latest]["content"] if latest is not None else ""
                if latest is not None and context_budget.estimate_runtime_context_tokens(latest_reply) > 512:
                    reply_id = json.dumps(blocks["lastReplyId"])
                    blocks["messages"][latest] = {"role": "assistant", "content": (
                        f"[Earlier child report. Retrieve with vrcforge_read_tool_result(messageId={reply_id})]"
                    )}
                findings = [row["previousReply"] for row in blocks["taskInputs"] if row.get("previousReply")][-2:]
                if recent := [report for report in dict.fromkeys(findings) if report != latest_reply]:
                    current_context.append(native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
                        {"recentChildFindings": recent}, ensure_ascii=False, separators=(",", ":"))))

            graph_valid = parse_handoff_graph(summary) is not None
            full_summary = summary
            original_blocks, original_context = blocks, current_context
            original = origin.get("internalToolSelections", {})

            def fit():
                selected = original_selected
                current_context = list(original_context)
                expected, projected, dispatch = original, request, selected_tools
                added = []
                tail = runtime_messages
                if reproject is not None:
                    if native_turn.cancelled():
                        raise ValueError("native compaction cancelled")
                    expected = native_turn.tool_selections()
                    comparison = inventory_snapshot(snapshot, native_turn.unloaded_blocks())
                    projected, dispatch = reproject(expected)
                    messages = projected["messages"]
                    tail = [messages[native_context._latest_native_state_index(messages)], *runtime_messages[1:]]
                candidate_runtime_messages = native_recovery_request(
                    copy_native_request(projected, {"messages": [dict(tail[0]), *tail[1:]]}), native_turn, recovery)["messages"]
                state_message = candidate_runtime_messages[0]
                state = json.loads(state_message["content"][len(NATIVE_RUNTIME_STATE_PREFIX):])
                if reproject is not None:
                    selected, added = fresh_inventory(projected, state, dispatch, current_context, original, child_read_only)
                dropped = set(selected)
                candidate_base, unavailable = project_inventory(projected, state_message, state, dropped, {})
                if loaded or selected:
                    project_definition_history(original_blocks["messages"], NATIVE_RUNTIME_CONTEXT_PREFIX, [], [], state["availableToolNames"])

                def candidate_request(text, projection):
                    return copy_native_request(candidate_base, {"messages": native_turn.handoff_messages(
                        projection, summary=MODEL_HANDOFF_PREFIX + text, current_context=current_context,
                        include_pending=False) + candidate_runtime_messages})

                def measured_tokens(text, projection):
                    projected_snapshot = {"handoffArchive": {**projection["messageArchive"], **package_archive}}
                    return context_budget.native_context_guard(self.current_turn_metadata, self.work_context_budget, candidate_request(text, projection), context_usage=context_usage,
                                                     handoff_snapshot=projected_snapshot,
                                                     resume_read_projection=resume_read_projection, related_context=related_context)["beforeTokens"]

                summary, blocks, after_tokens = fit_handoff_post_context(full_summary, original_blocks, fit_limit, measured_tokens)
                limit = min(fit_limit, (guard.get("workBudgetTokens") or trigger) - 1)
                required_reduction = 0 if graph_valid or narrative or forced else max(1024, (sizing_budget + 9) // 10)
                if required_reduction:
                    limit = min(limit, guard["beforeTokens"] - required_reduction)
                eligible = {} if child_read_only else {n: selected[n] for n in state["availableToolNames"] if n in selected}
                catalog = projected.dispatch_catalog if isinstance(projected, NativePlannerRequest) else None
                retained, observation = fit_tools(projected, snapshot, eligible, limit - after_tokens, added, pending_call_ids,
                                                  tools=dispatch, catalog=catalog)
                if observation:
                    current_context.append(observation)
                    dropped.difference_update(name for names in retained.values() for name in names)
                    candidate_base, unavailable = project_inventory(projected, state_message, state, dropped, retained)
                    after_tokens = measured_tokens(summary, blocks)
                reduction = guard["beforeTokens"] - after_tokens
                # Unstructured adapters still use the normal reduction gate. A
                # verified graph is durable even when fixed context exhausts the window.
                if rejected_input_tokens is not None and after_tokens >= rejected_input_tokens:
                    raise ValueError("no_reduction")
                if required_reduction and reduction < required_reduction:
                    raise ValueError("insufficient_reduction")
                blocked = guard["hardLimitTokens"] is not None and after_tokens >= guard["hardLimitTokens"]
                if not (graph_valid or narrative) and blocked:
                    raise ValueError("still_over_threshold")
                pressure = after_tokens >= guard["triggerTokens"]
                # A newly chosen large definition can be too expensive for this request.
                # Keep its selection for the next projection without advertising it now.
                saved = dict(retained)
                for name in added:
                    if name in dropped:
                        block = selected[name]
                        saved[block] = sorted([*saved.get(block, ()), name])
                return NativeReplacement(
                    snapshot=comparison if reproject else snapshot, summary=MODEL_HANDOFF_PREFIX + summary, recovery=recovery,
                    current_context=current_context, handoff_blocks=blocks, project_root=project_root,
                    # A parked call revalidates its entire plan on resume. Planning visibility
                    # and the fitted schema budget must not prune its live session selections.
                    expected_selections=expected, retained_selections=expected if pending_calls else saved,
                    refreshable=reproject is not None,
                    pressure_limit=sizing_budget if pressure else None, after_tokens=after_tokens, blocked=blocked,
                    request=candidate_base, tail=candidate_runtime_messages,
                    dispatch=[tool for tool in dispatch or () if tool.name not in unavailable],
                )

            committed = yield fit
            request, runtime_messages = committed.request, committed.tail
            summary, blocks = committed.summary.removeprefix(MODEL_HANDOFF_PREFIX), committed.handoff_blocks
            blocked, after_tokens, pressure = committed.blocked, committed.after_tokens, committed.pressure_limit is not None
            if selected_tools is not None:
                selected_tools[:] = committed.dispatch
            summary_digest = (hashlib.sha256(summary.encode("utf-8")).hexdigest() if summary != full_summary
                              else result.get("summaryDigest"))
            metadata.update({"applied": True, "blocked": blocked, "afterTokens": after_tokens,
                             "pressure": pressure,
                             "entryCount": result.get("entryCount"), "retainedEntryCount": result.get("retainedEntryCount"),
                             "summaryDigest": summary_digest, "fidelity": result.get("fidelity"),
                             "failureClass": "still_over_threshold" if blocked else result.get("fallbackReason"),
                             "retainedSummaryCharacters": len(MODEL_HANDOFF_PREFIX) + len(summary)})
            if graph_valid or machine_summary:
                graph_characters = len(blocks["messageArchive"][NATIVE_MACHINE_HANDOFF_ID]["text"] if narrative else summary)
                metadata["retainedGraphCharacters"] = graph_characters
                metadata["retainedGraphOverflowCharacters"] = max(0, graph_characters - graph_budget)
            if recovery is not None:
                metadata["recovery"] = recovery
                metadata["completeness"] = deepcopy(result.get("completeness", {}))
                metadata["coverage"] = deepcopy(result.get("coverage", {}))
            if context_usage is not None:
                compaction_budget._reset_compacted_context_usage(context_usage, str(summary_digest or summary))
        except Exception as exc:  # noqa: BLE001 - keep the existing transcript on provider/CAS failure.
            metadata["failureClass"] = "cancelled" if native_turn.cancelled() else (
                "snapshot_changed" if isinstance(exc, NativeSnapshotChanged) else
                "selection_changed" if isinstance(exc, NativeSelectionChanged) else
                metadata.get("failureClass") or compaction_budget.classify_runtime_compaction_failure(exc))
        if metadata.get("attempts") is None:
            metadata["attempts"] = 1
        metadata["latencyMs"] = compaction_budget.bounded_runtime_compaction_integer((time.perf_counter() - started) * 1000, 86_400_000)
        native_turn.compaction = compaction_handoff.runtime_compaction_audit_view(metadata)
        if metadata.get("applied") and "recovery" in metadata:
            native_turn.compaction.update({key: metadata[key] for key in ("recovery", "completeness", "coverage")})
        if announced_compaction and on_context_compaction is not None:
            on_context_compaction(
                "completed" if metadata.get("applied") else
                "cancelled" if metadata.get("failureClass") == "cancelled" else "failed"
            )
        persisted = native_turn.snapshot()["messages"] if preserve_pending else native_turn.messages()
        if not metadata.get("applied") and reproject and expected_snapshot is None and not native_turn.cancelled():
            # Any uncommitted summary can leave the original history eligible for dispatch.
            # Refresh its scope after summary I/O before measuring that request.
            fresh, dispatch = reproject(native_turn.tool_selections(), persisted)
            if selected_tools is not None:
                selected_tools[:] = dispatch
            request = native_recovery_request(fresh, native_turn)
        else:
            request = copy_native_request(request, {"messages": persisted + runtime_messages})
        final_guard = context_budget.native_context_guard(self.current_turn_metadata, self.work_context_budget, request, context_usage=context_usage,
                                                handoff_snapshot=native_turn.snapshot(),
                                                session_id=native_turn.session_id,
                                                resume_read_projection=resume_read_projection, related_context=related_context)
        if metadata.get("applied") and metadata["blocked"]:
            final_guard["blocked"] = True
        return request, final_guard
