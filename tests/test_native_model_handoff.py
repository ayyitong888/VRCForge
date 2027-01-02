from backend.compaction import native as native_compaction
from backend.context import budget as context_budget
from backend.context import native as native_context
import json
from pathlib import PureWindowsPath

import pytest

from agent_handoff_graph import HANDOFF_GRAPH_SCHEMA, parse_handoff_graph
from context_compaction import LEGACY_HANDOFF_PREFIX, MODEL_HANDOFF_PREFIX, NATIVE_TRANSACTION_PREFIX, compact_context
from tests.test_native_context_compaction import fixture


def _prior_graph(prompt):
    return json.loads(prompt.split("\nPRIOR_HANDOFF=", 1)[1].split("\nRETAINED_STATUS=", 1)[0])


def _node(kind, text, status=None, **fields):
    return {"kind": kind, "text": text, **({"status": status} if status else {}), **fields}


@pytest.mark.parametrize("narrative", [True, False])
def test_live_handoff_points_to_receipts_and_executions_separately_from_archives(narrative):
    from agent_native_handoff_blocks import NATIVE_MACHINE_HANDOFF_ID
    from agent_runtime_session_state import model_handoff_fields

    graph = json.dumps({"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
        "live": _node("task", "Pending response", "in_progress",
                      operationRef={"id": "call-A", "kind": "receipt", "callId": "call-A"}),
        "retry": _node("task", "Resolve correction", "pending", hostCorrection=True,
                       correctionOriginCallId="call-B", correctionReceiptId="call-C"),
        "write": _node("task", "Pending write", "in_progress",
                       operationRef={"id": "exec-D", "kind": "execution", "callId": "call-D"}),
        "plain": _node("task", "Inspect", "pending"),
        "index": _node("task", "Settled operations\nold done operation:old:2", "done", settledOperationIndex=True),
    }, "edges": []})
    entry = {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + ("Resume work" if narrative else graph)}
    _, fields = model_handoff_fields(entry, handoff_snapshot={
        "handoffArchive": {NATIVE_MACHINE_HANDOFF_ID: {"text": graph}},
    })
    assert fields["recoverReceipts"] == {"live": "call-A", "retry": "call-C"}
    assert fields["recoverOperations"] == {"write": "exec-D"}
    assert fields["recentSettledOperations"] == [{"id": "old", "status": "done", "messageId": "operation:old:2"}]


def _with_source(prompt, payload):
    source = json.loads(prompt.split("\nREDACTED_ENTRIES=", 1)[1])[0]["sourceRef"]
    for node in payload["nodes"].values():
        node.setdefault("evidence", [source])
    payload["edges"] = [edge + [{"reason": "Prerequisite recorded in this fixture", "evidence": [source]}]
                        if len(edge) == 3 and edge[1] in {"depends_on", "blocked_by"} else edge
                        for edge in payload.get("edges", ())]
    return payload


class ModelHandoff:
    def __init__(self):
        self.prompts = []

    def compact(self, entries, metadata):
        def summarize(prompt):
            self.prompts.append(prompt)
            if isinstance(_prior_graph(prompt), dict):
                return {}
            return _with_source(prompt, {"nodes": {
                "goal": _node("goal", "Retain the inspection objective."),
                "readback": _node("issue", "Readback is required", "open", facts="Evidence was partial"),
                "inspect": _node("task", "Review the next authorized evidence.", "pending"),
            }, "edges": [["inspect", "blocked_by", "readback"], ["inspect", "belongs_to", "goal"]]})
        return compact_context(entries, handoff=metadata["handoff"], has_todo=metadata["hasTodo"],
                               real_context_limit=metadata["realContextLimit"],
                               recovery_history=metadata.get("_recoveryHistory"),
                               handoff_archive_indices=metadata.get("_handoffArchiveIndices"),
                               prior_handoff=metadata.get("_priorHandoff"),
                               retained_evidence=metadata.get("_retainedEvidence") or (),
                               task_inputs=metadata.get("_handoffTaskInputs") or (), summarizer=summarize)


def _pair(state, index, *, wait=False):
    ids = [f"group-{index}-a", f"group-{index}-b"]
    calls = [{"id": call_id, "type": "function", "function": {"name": "read", "arguments": "{}"}} for call_id in ids]
    if index == 0:
        calls.append({"id": "old-todo", "type": "function", "function": {"name": "call_tool", "arguments": json.dumps({
            "tool": "progress_list", "arguments": {}})}})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None, "tool_calls": calls})
    for call_id in ids[:1] if wait else ids:
        state.settle_native_call("s", binding="b", call_id=call_id, content=json.dumps({"status": "complete", "raw": call_id}))
    if index == 0:
        state.settle_native_call("s", binding="b", call_id="old-todo", content='{"activeTodo":["OLD_TODO_CONTENT"]}')
    if wait:
        state.mark_native_dispatch("s", binding="b", call_id=ids[-1])
    return ids[-1]


def _request(planner, snapshot, observe=None):
    return native_context.build_native_plan_request(planner.projection, snapshot["messages"], observe=observe or {}, exposure_layer="execution",
        project_context_active=False, project_path="", internal_tool_blocks=(),
        global_instructions="ORIGINAL_AGENT_RULES", project_instructions="EXACT_PROJECT_AGENTS")[0]


def test_manual_native_handoff_orders_user_graph_and_exact_pending_approval_after_restart(tmp_path):
    from agent_native_history_store import NativeHistoryStore
    from backend.tasks.progress import ProgressEvidence
    from tests.test_native_handoff_blocks import _state
    from tests.test_todo_lean_and_readonly import _domain

    todo = _domain(tmp_path).replace({
        "sessionId": "s",
        "items": [{"progressId": "task1", "title": "TODO_EXACT_CONTENT", "status": "in_progress"}],
    }, ProgressEvidence())
    history_path = tmp_path / "native-history"
    compactor = ModelHandoff()
    state, planner, model, turn = fixture(compactor, prior=False, current="ORIGINAL_USER_TASK", limit=32_000,
                                          store=NativeHistoryStore(history_path))
    for index in range(8):
        _pair(state, index)
        if index == 0:
            state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None, "tool_calls": [
                {"id": "old-progress-only", "type": "function", "function": {"name": "progress_update", "arguments": "{}"}}]})
            state.settle_native_call("s", binding="b", call_id="old-progress-only", content='{"content":"OLD_PROGRESS_ONLY_LIST"}')
    approval_call_id = _pair(state, 8, wait=True)
    before = turn.snapshot()
    pending_start = next(i for i, item in enumerate(before["messages"]) if any(call["id"] == approval_call_id for call in item.get("tool_calls", [])))
    with planner.turn_scope.bind({}):
        request = _request(planner, before, {"activeTodo": todo["items"]})
        candidate, _ = planner.native_compaction.compact(request, turn, force=True, preserve_pending=True, has_todo=True)
    assert turn.compaction["applied"] is True
    assert not model.requests
    after = turn.snapshot()
    graph_index = next(i for i, row in enumerate(after["messages"]) if str(row.get("content")).startswith(MODEL_HANDOFF_PREFIX))
    assert 0 < after["activeTurnStart"] < graph_index
    graph = parse_handoff_graph(after["messages"][graph_index]["content"].removeprefix(MODEL_HANDOFF_PREFIX))
    assert graph["nodes"]["readback"]["status"] == "open"
    assert after["messages"][after["activeTurnStart"]]["content"] == before["messages"][before["activeTurnStart"]]["content"]
    assert after["messages"][graph_index + 1:] == before["messages"][pending_start:]
    assert "TODO_EXACT_CONTENT" in json.dumps(after["messages"])
    assert "EXACT_PROJECT_AGENTS" in candidate["instructions"]
    rewritten_prompt, = compactor.prompts
    for pinned in ("TODO_EXACT_CONTENT", "OLD_TODO_CONTENT", "OLD_PROGRESS_ONLY_LIST", "EXACT_PROJECT_AGENTS"):
        assert pinned not in rewritten_prompt
    assert "ORIGINAL_USER_TASK" in rewritten_prompt.split("\nTASK_INPUTS=", 1)[1].split("\nPRIOR_HANDOFF=", 1)[0]
    assert "group-4-a" in rewritten_prompt
    assert "group-0-a" in rewritten_prompt and "group-0-b" in rewritten_prompt
    records = json.loads(rewritten_prompt.split("REDACTED_ENTRIES=", 1)[1])
    assert "group-5-a" in json.dumps(records) and approval_call_id not in json.dumps(records)
    next_record = next(record for record in records if "group-1-a" in json.dumps(record.get("transaction")))
    restarted = _state(NativeHistoryStore(history_path))
    restored = restarted.restore_native_conversation("s", binding="b", snapshot=before)
    assert restored == after
    archive = restarted.native_recoveries("s", binding="b")[-1]
    assert any("OLD_TODO_CONTENT" in entry["text"] for entry in archive["sourceEntries"])
    assert archive["sourceDigest"] in rewritten_prompt
    assert any("OLD_PROGRESS_ONLY_LIST" in row["text"] for row in archive["sourceEntries"])
    assert "group-1-a" in archive["sourceEntries"][next_record["recordIndex"]]["text"]
    assert restored["activeDispatchCallId"] == approval_call_id
    assert restarted._native_pending(restored) == {approval_call_id}
    restarted.settle_native_call("s", binding="b", call_id=approval_call_id, content='{"status":"approved"}')
    assert not restarted._native_pending(restarted.native_conversation("s", binding="b"))


def test_long_active_turn_retains_all_user_texts_and_last_public_reply():
    compactor = ModelHandoff()
    state, planner, _, turn = fixture(compactor, prior=False, current="ORIGINAL_USER_TASK", limit=32_000)
    _pair(state, 90)
    for ordinal in (1, 2):
        state.begin_native_turn("s", binding="b", turn_id=f"previous-{ordinal}", message=f"PREVIOUS_EXACT_INPUT_{ordinal}")
        _pair(state, 90 + ordinal)
        state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": f"PREVIOUS_EXACT_REPLY_{ordinal}"})
    state.begin_native_turn("s", binding="b", turn_id="current", message="CURRENT_LONG_TURN")
    for index in range(8):
        _pair(state, index)
    before = turn.snapshot()
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, before), turn, force=True)
    assert turn.compaction["applied"] is True
    after = turn.snapshot()
    assert [row["content"] for row in after["messages"] if row.get("handoffUser")] == [
        "ORIGINAL_USER_TASK", "PREVIOUS_EXACT_INPUT_1", "PREVIOUS_EXACT_INPUT_2", "CURRENT_LONG_TURN"]
    assert [row["content"] for row in after["messages"] if str(row.get("content")).startswith("PREVIOUS_EXACT_REPLY")] == ["PREVIOUS_EXACT_REPLY_2"]
    assert "group-91-a" in compactor.prompts[0].split("REDACTED_ENTRIES=", 1)[1]
    assert "group-90-a" in compactor.prompts[0] and "group-4-a" in compactor.prompts[0]


def test_verified_handoff_larger_than_the_old_graph_limit_is_kept_in_one_call():
    from context_compaction import estimate_compaction_prompt_tokens

    attempts = []
    evidence = "evidence " * 6000

    def summarize(prompt):
        attempts.append(prompt)
        return _with_source(prompt, {"nodes": {
            "goal": _node("goal", "Intent"),
            "readback": _node("task", evidence, "pending"),
        }})
    result = compact_context([{"role": "tool", "text": "OLD_TOOL_ROW"}], handoff=True, real_context_limit=240_000, summarizer=summarize)
    assert result["ok"] is True and len(attempts) == 1
    assert "targetTokens" not in result
    assert estimate_compaction_prompt_tokens(result["summary"]) > 12_000
    assert "OLD_TOOL_ROW" in attempts[0]
    assert parse_handoff_graph(result["summary"])["nodes"]["readback"]["text"] == evidence
    assert result["recovery"]["summary"] == result["summary"]


def test_long_handoff_merges_ordered_pages_and_keeps_earliest_decision_after_provider_size_retry():
    source = [{"role": "agent", "text": "EARLIEST_HANDOFF ordered batch: inspect, apply, validate."}]
    source.extend({"role": "tool", "text": f"BEGIN_COMPLETE_GROUP_{i} " + "result " * 700 + f" END_COMPLETE_GROUP_{i};"}
                  for i in range(12))
    seen_groups = []
    attempts = 0
    def summarize(prompt):
        nonlocal attempts
        attempts += 1
        rows = json.loads(prompt.split("REDACTED_ENTRIES=", 1)[1])
        text = "\n".join(row["text"] for row in rows)
        for i in range(12):
            assert (f"BEGIN_COMPLETE_GROUP_{i} " in text) == (f"END_COMPLETE_GROUP_{i};" in text)
        if attempts == 1:
            assert "EARLIEST_HANDOFF" in text
            raise RuntimeError("HTTP 413 payload too large")
        prior = _prior_graph(prompt)
        if prior is not None:
            assert prior["nodes"]["order"]["text"] == "inspect, apply, validate"
        seen_groups.extend(i for i in range(12) if f"BEGIN_COMPLETE_GROUP_{i} " in text)
        return {} if prior else _with_source(prompt, {"nodes": {
            "goal": _node("goal", "Follow the agreed order."),
            "order": _node("decision", "inspect, apply, validate", scope="graph",
                           order={"before": ["inspect"], "after": ["apply", "validate"],
                                  "reason": "The original batch calls for inspection first."}),
            "inspect": _node("task", "Inspect", "pending"),
            "apply": _node("task", "Apply", "pending"),
            "validate": _node("task", "Validate", "pending"),
        }, "edges": [["validate", "depends_on", "apply"]]})

    result = compact_context(source, handoff=True, real_context_limit=9_000, target_tokens=1200, summarizer=summarize)
    assert result["ok"] is True
    assert result["fidelity"] == "paged" and result["coverage"]["omittedEntries"] == 0
    assert result["coverage"]["complete"] is True
    assert seen_groups == list(range(12))
    from agent_runtime_session_state import model_handoff_continuation
    projected = model_handoff_continuation({"role": "assistant", "content": MODEL_HANDOFF_PREFIX + result["summary"]})
    assert json.loads(projected.removeprefix(MODEL_HANDOFF_PREFIX))["readyTaskIds"] == ["inspect"]


def test_failed_later_page_cannot_install_partial_handoff():
    source = [{"role": "agent", "text": "Example " * 1300 + str(i)} for i in range(5)]
    calls = 0
    def summarize(_prompt):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("HTTP 401 unauthorized")
        return _with_source(_prompt, {"nodes": {"goal": _node("goal", "Continue the work."),
                                               "validate": _node("task", "Validate.", "pending")}})
    result = compact_context(source, handoff=True, real_context_limit=8_000, target_tokens=1200, summarizer=summarize)
    assert calls == 2 and result["coverage"]["completedPages"] == 1
    assert result["ok"] is False and not result["summary"]
    assert len(result["recovery"]["sourceEntries"]) == 5


def test_retained_success_is_evidence_for_handoff_reconciliation_without_quoting_tail():
    from backend.compaction.handoff import native_handoff_retained_evidence
    private_path = str(PureWindowsPath("C:/", "Users", "Private Name", "Material.zip"))
    tail = [
        {"role": "assistant", "tool_calls": [{"id": "recent-callback", "function": {"name": "call_tool", "arguments": json.dumps({
            "tool": "unity_import_outfit_package", "arguments": {"packagePath": private_path,
            "selectedPrefab": "Assets/Material/Prefab.prefab", "dependencyMode": "selected_only"}})}}]},
        {"role": "tool", "tool_call_id": "recent-callback", "content": json.dumps({"observations": [{"runtimeTool": "vrcforge_import_outfit_package",
          "actionId": "later-exact-action", "outcome": {"status": "done", "persistenceState": "persisted"},
          "observation": "VERBATIM_TAIL_BODY"}]})},
    ]
    evidence = native_handoff_retained_evidence(tail)
    prompts = []
    result = compact_context([{"role": "tool", "text": "Material.zip returned an earlier approval failure before the outfit import."}],
        handoff=True, retained_evidence=evidence, summarizer=lambda prompt: prompts.append(prompt) or _with_source(prompt, {
            "nodes": {
                "goal": _node("goal", "Follow ordered imports."),
                "first-import": _node("attempt", "Import Material.zip", "failure", reason="Approval was denied"),
                "import": _node("task", "Import Material.zip", "done",
                                 evidence=[{"type": "receipt", "id": "later-exact-action"}]),
                "outfit": _node("task", "Continue outfit import", "pending"),
            }, "edges": [["first-import", "attempt_of", "import"], ["outfit", "depends_on", "import"]],
        }))
    assert result["ok"] and "Continue outfit import" in result["summary"]
    projection = prompts[0].split("RETAINED_STATUS=", 1)[1].split("\nREDACTED_ENTRIES=", 1)[0]
    facts, = json.loads(projection)
    assert facts["callId"] == "recent-callback"
    assert facts["selectors"] == {"packagePath": "Material.zip", "selectedPrefab": "Assets/Material/Prefab.prefab",
                                  "dependencyMode": "selected_only"}
    assert facts["outcomes"] == [{"tool": "vrcforge_import_outfit_package", "actionId": "later-exact-action", "status": "done",
                                  "persistenceState": "persisted"}]
    assert "Private Name" not in prompts[0] and "VERBATIM_TAIL_BODY" not in prompts[0]


def test_repeated_compaction_resolves_linked_work_and_keeps_failure_history():
    order_source = {"type": "message", "id": "recorded-order"}
    recovery_source = {"type": "receipt", "id": "older-call"}
    shader_source = {"type": "receipt", "id": "shader-read"}
    prior = {"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
                 "goal": _node("goal", "Finish imports and validate the avatar."),
                 "package-a": _node("task", "Import package A", "pending"),
                 "package-b": _node("task", "Import package B", "pending"),
                 "check": _node("task", "Check the shader", "pending"),
                 "recovery": _node("issue", "Package A recovery pending", "open", facts="Recovery paused writes"),
                 "shader": _node("issue", "Shader cannot be accessed", "open", facts="Readback did not return a shader"),
                 "retry": _node("attempt", "Original import attempt", "failure", reason="Unity reloaded",
                                evidence=[{"type": "receipt", "id": "older-call"}]),
                 "order": _node("decision", "Import A before B", scope="graph", evidence=[order_source],
                                order={"before": ["package-a"], "after": ["package-b"], "reason": "Original import order."}),
             },
             "edges": [["package-b", "depends_on", "package-a", {"decisionId": "order"}],
                       ["package-a", "blocked_by", "recovery", {"reason": "Recovery paused writes", "evidence": [recovery_source]}],
                       ["check", "blocked_by", "shader", {"reason": "Shader lookup failed", "evidence": [shader_source]}],
                       ["retry", "attempt_of", "package-a"]]}
    rows = [{"role": "tool", "text": "receipt-2: Package A import confirmed."}]

    def summarize(prompt):
        from agent_handoff_folding import task_narrative

        assert _prior_graph(prompt) == task_narrative(prior)
        return _with_source(prompt, {"nodes": {
            "package-a": {"status": "done"},
            "recovery": {"status": "closed"},
        }})

    result = compact_context(rows, handoff=True, prior_handoff=json.dumps(prior), summarizer=summarize)
    graph = parse_handoff_graph(result["summary"])
    for node_id in ("goal", "package-b", "check", "shader", "order"):
        assert graph["nodes"][node_id] == prior["nodes"][node_id]
    assert graph["nodes"]["package-a"]["status"] == "done"
    assert graph["nodes"]["retry"] == prior["nodes"]["retry"]
    assert graph["nodes"]["recovery"]["status"] == "closed"
    assert {"type": "receipt", "id": "older-call"} in graph["nodes"]["retry"]["evidence"]
    assert graph["edges"] == prior["edges"]
    assert result["recovery"]["sourceEntries"] == rows

    from agent_runtime_session_state import native_model_history
    message = {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + result["summary"]}
    projected, = native_model_history([message])
    assert json.loads(projected["content"].removeprefix(MODEL_HANDOFF_PREFIX))["readyTaskIds"] == ["package-b"]
    assert parse_handoff_graph(message["content"].removeprefix(MODEL_HANDOFF_PREFIX)) == graph


def test_older_phase_graph_is_supplied_as_linked_prerequisites():
    prior = {"schema": "vrcforge.agent_handoff_graph.v1", "goal": "Verify the document",
             "completed": [{"id": "find", "action": "Find document", "result": "Located", "evidence": "call-1"}],
             "attempted": [{"id": "early-read", "action": "Read document", "outcome": "failure", "reason": "Network stalled"}],
             "decisions": [], "blocked": [], "nextSteps": [
                 {"id": "read", "action": "Read again", "phase": 1, "dependsOn": ["find"]},
                 {"id": "verify", "action": "Verify document", "phase": 2, "dependsOn": []},
             ]}
    prompts = []
    source = [{"role": "assistant", "text": MODEL_HANDOFF_PREFIX + json.dumps(prior)},
              {"role": "tool", "text": "A partial document required a new read before verification."}]

    def summarize(prompt):
        prompts.append(prompt)
        old = _prior_graph(prompt)
        assert ["read", "depends_on", "find"] in old["edges"]
        assert ["verify", "depends_on", "read"] in old["edges"]
        pointer = json.loads(prompt.split("\nPRIOR_HANDOFF_SOURCE=", 1)[1].split("\n", 1)[0])
        return {"nodes": {
            "read-first": _node("decision", "Locate the document before reading it", evidence=[pointer],
                                order={"before": ["find"], "after": ["read"], "reason": "Recorded read prerequisite"}),
            "verify-last": _node("decision", "Verify after reading", evidence=[pointer],
                                 order={"before": ["read"], "after": ["verify"], "reason": "Recorded verification phase"}),
        }}

    result = compact_context(source[1:], handoff=True, recovery_history=source, handoff_archive_indices=[1],
                             prior_handoff=json.dumps(prior), summarizer=summarize)
    graph = parse_handoff_graph(result["summary"])
    assert ["read", "depends_on", "find", {"decisionId": "read-first"}] in graph["edges"]
    assert ["verify", "depends_on", "read", {"decisionId": "verify-last"}] in graph["edges"]
    assert graph["nodes"]["early-read"] == _node("attempt", "Read document", "failure", reason="Network stalled")


def test_retries_one_wrong_handoff_envelope_with_same_graph_and_same_records():
    prior = {"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
        "goal": _node("goal", "Finish verification"),
        "inspect": _node("task", "Read artifact", "pending"),
    }, "edges": []}
    rows = [{"role": "assistant", "text": "Artifact review completed."}]
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return {"nodes": []}
        return _with_source(prompt, {"nodes": {"inspect": {"status": "done"}}})

    result = compact_context(rows, handoff=True, prior_handoff=json.dumps(prior), summarizer=summarize)
    assert result["ok"] and result["providerAttempts"] == 2
    assert len(prompts) == 2 and _prior_graph(prompts[0]) == _prior_graph(prompts[1]) == prior
    assert prompts[0].split("REDACTED_ENTRIES=", 1)[1] == prompts[1].split("REDACTED_ENTRIES=", 1)[1]
    assert "Schema feedback" in prompts[1]
    assert parse_handoff_graph(result["summary"])["nodes"]["inspect"]["status"] == "done"

    def partial(prompt):
        return _with_source(prompt, {"nodes": {"valid": _node("task", "Continue with evidence", "pending",
                             metadata={"api_key": "credential fixture"}),
                         "invented": _node("task", "Use invented evidence", "pending",
                                           evidence=[{"type": "scan", "id": "made-up-reference"}])},
                         "edges": [["valid", "depends_on", "INVALID_PROVIDER_REFERENCE"]]})

    result = compact_context(rows, handoff=True, prior_handoff=json.dumps(prior), summarizer=partial)
    assert result["ok"] and result["providerAttempts"] == 1
    graph = parse_handoff_graph(result["summary"])
    assert graph["nodes"]["valid"]["metadata"] == {"api_key": "[REDACTED_SECRET]"}
    assert "invented" not in graph["nodes"] and graph["edges"] == []


def test_verbatim_assistant_reply_is_never_cut_to_force_fit():
    compactor = ModelHandoff()
    state, planner, model, turn = fixture(compactor, prior=False, current="ORIGINAL_USER_TASK", limit=8_000)
    for index in range(8):
        _pair(state, index)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "EXACT_LARGE_REPLY " * 5000})
    before = turn.snapshot()
    with planner.turn_scope.bind({}):
        _, guard = planner.native_compaction.compact(_request(planner, before), turn, force=True)
    assert guard["blocked"] is True
    assert turn.compaction["applied"] is True and turn.compaction["blocked"] is True
    assert turn.compaction["failureClass"] == "still_over_threshold"
    assert turn.compaction["afterTokens"] > turn.compaction["hardLimitTokens"]
    saved = turn.snapshot()
    reply_id = saved["handoffLastReplyId"]
    assert state.native_handoff_archive("s", binding="b", message_id=reply_id)["text"] == before["messages"][-1]["content"]
    graph = next(row["content"] for row in saved["messages"] if row.get("content", "").startswith(MODEL_HANDOFF_PREFIX))
    assert parse_handoff_graph(graph.removeprefix(MODEL_HANDOFF_PREFIX))["nodes"]["inspect"]["status"] == "pending"
    assert saved["compactionRecovery"][-1]["summary"] == graph.removeprefix(MODEL_HANDOFF_PREFIX)
    assert len(compactor.prompts) == 1
    from tests.test_native_context_compaction import plan

    assert plan(planner, turn)["nextStep"] == "context_compaction_required"
    assert not model.requests


@pytest.mark.parametrize("exact_trigger", [False, True])
def test_successful_native_compaction_at_or_above_trigger_pauses_without_locking(tmp_path, monkeypatch, exact_trigger):
    import threading

    from agent_native_history_store import NativeHistoryStore
    from agent_runtime_native_turn import NativeRuntimeTurn
    from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
    from tests.test_native_context_compaction import Compactor, plan

    compactor = Compactor()
    store = NativeHistoryStore(tmp_path)
    state, planner, model, turn = fixture(compactor, prior=False, current="Original request", limit=16_000, store=store)
    def measured_at_trigger(summary, blocks, fit_limit, _measure):
        return summary, blocks, fit_limit + (1 if exact_trigger else 401)

    monkeypatch.setattr(native_compaction, "fit_handoff_post_context", measured_at_trigger)
    for index in range(3):
        _pair(state, index)
    with planner.turn_scope.bind({}):
        request = _request(planner, turn.snapshot())
        compactor.summary = json.dumps({"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
            "active": _node("task", "Review the pending task", "pending"),
        }, "edges": []})
        planner.native_compaction.compact(request, turn, force=True)
        pressure = turn.compaction
        assert pressure["applied"] and not pressure["blocked"]
        assert pressure["triggerTokens"] <= pressure["afterTokens"] < pressure["hardLimitTokens"]
        if exact_trigger:
            assert pressure["afterTokens"] == pressure["triggerTokens"] == 13_600
    assert pressure["pressure"] is True and "sessionReadOnly" not in pressure
    assert "failureClass" not in pressure
    pause = plan(planner, turn)
    assert pause["nextStep"] == "paused"
    assert pause["businessStatus"]["code"] == "context_pressure"
    assert not model.requests and len(compactor.calls) == 1
    restored = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store))
    assert restored.native_conversation("s", binding="b") == turn.snapshot()
    assert "sessionReadOnly" not in restored.get_session("s")
    assert not store._read_only_path("s").exists()
    assert restored.native_conversation("s", binding="b")["compactionPressureLimit"] == 16_000

    resumed = NativeRuntimeTurn(restored, planner.projection.observe_result, "s", "current", "b", "", [], None, None, None, compaction_only=True)
    real_guard = context_budget.native_context_guard

    measured = 14_000

    def at_pressure(metadata, work_budget, request, **kwargs):
        guard = real_guard(metadata, work_budget, request, **kwargs)
        return {**guard, "beforeTokens": measured, "blocked": measured >= guard["hardLimitTokens"]}

    monkeypatch.setattr(context_budget, "native_context_guard", at_pressure)
    resumed.allow_pressure_send = True
    assert plan(planner, resumed)["nextStep"] == "done"
    resumed.allow_pressure_send = False
    assert plan(planner, resumed)["businessStatus"]["code"] == "context_pressure"
    resumed.allow_pressure_send = True
    measured = 15_200
    assert plan(planner, resumed)["contextCompaction"]["blocked"] is True
    assert len(model.requests) == len(compactor.calls) == 1

    # An explicit send may proceed after this same turn compacted successfully.
    measured = 14_000
    turn.allow_pressure_send = True
    assert plan(planner, turn)["nextStep"] == "done"


@pytest.mark.parametrize(("detail_repetitions", "folded"), [(500, False), (3_000, True)])
def test_native_budget_folds_completed_branch_only_when_needed(tmp_path, detail_repetitions, folded):
    from agent_native_history_store import NativeHistoryStore
    from tests.test_native_context_compaction import Compactor
    from tests.test_native_handoff_blocks import _state

    pointer = {"type": "receipt", "id": "verified-detail"}
    summary = json.dumps({"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
        "complete": _node("task", "Completed export", "done", evidence=[pointer]),
        "detail": _node("task", "Verified rows " * detail_repetitions, "done", evidence=[pointer]),
        "pending": _node("task", "Review the exported result", "pending"),
    }, "edges": [["detail", "belongs_to", "complete"], ["pending", "depends_on", "detail"]]})
    store = NativeHistoryStore(tmp_path)
    state, planner, _, turn = fixture(Compactor(summary), prior=False, current="Original scope", limit=32_000, store=store)
    for index in range(4):
        _pair(state, index)
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"] is True
    assert turn.compaction["afterTokens"] < turn.compaction["triggerTokens"]
    restarted = _state(store)
    saved = restarted.native_conversation("s", binding="b")
    node_graph = next(row["content"] for row in saved["messages"] if row.get("content", "").startswith(MODEL_HANDOFF_PREFIX))
    graph = parse_handoff_graph(node_graph.removeprefix(MODEL_HANDOFF_PREFIX))
    assert turn.compaction["retainedGraphCharacters"] < 30_000
    assert graph["nodes"]["pending"] == parse_handoff_graph(summary)["nodes"]["pending"]
    assert ("detail" not in graph["nodes"]) == folded
    if folded:
        assert graph["nodes"]["complete"]["milestone"] is True
        assert graph["edges"] == [["pending", "depends_on", "complete"]]
        record = restarted.native_handoff_archive("s", binding="b", message_id="subgraph:complete")
        assert parse_handoff_graph(record["text"]) == parse_handoff_graph(summary)
    else:
        assert graph["nodes"]["detail"]["status"] == "done"
        assert graph["edges"] == parse_handoff_graph(summary)["edges"]
    index = next(node for node in graph["nodes"].values() if node.get("settledOperationIndex"))
    assert index["text"].splitlines()[1:] == ["complete done", "detail done"]
    for key in ("complete", "detail"):
        record = restarted.native_handoff_archive("s", binding="b", message_id=f"operation:{key}")
        archived = json.loads(record["text"])
        assert archived["id"] == key and archived["node"] == parse_handoff_graph(summary)["nodes"][key]
        assert ["detail", "belongs_to", "complete"] in archived["edges"]


def test_saved_legacy_graph_pressure_can_compact_on_the_next_turn():
    from tests.test_native_context_compaction import Compactor, compaction_limit_with_headroom

    limit = compaction_limit_with_headroom()
    graph = json.dumps({"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
        "task": _node("task", "Detailed saved working graph " * 2000, "pending"),
    }, "edges": []})
    state, planner, _, turn = fixture(Compactor(graph), prior=False, limit=limit)
    snapshot = turn.snapshot()
    _, projection = turn.handoff_projection(snapshot, character_budget=limit)
    state.replace_native_compacted_history("s", binding="b", expected_snapshot=snapshot,
        summary=MODEL_HANDOFF_PREFIX + graph, handoff_blocks=projection, compaction_pressure_limit=limit)
    with planner.turn_scope.bind({}):
        _, guard = planner.native_compaction.compact(_request(planner, turn.snapshot()), turn)
    assert turn.compaction["applied"] is True
    assert not guard["blocked"]
    assert "compactionPressureLimit" not in turn.snapshot()


def test_native_pressure_preserves_both_long_endpoints_and_retrieves_middle_after_restart(tmp_path):
    from agent_native_history_store import NativeHistoryStore
    from tests.test_native_handoff_blocks import _state

    originals = {
        "head": "OPENING_REQUEST " + "alpha " * 3600 + " ORIGINAL_END",
        "middle": "MIDDLE_UPDATE " + "bravo " * 2800,
        "tail": "LATEST_UPDATE " + "charlie " * 3600 + " LATEST_CONSTRAINT",
    }
    store = NativeHistoryStore(tmp_path)
    compactor = ModelHandoff()
    state, planner, _, turn = fixture(compactor, prior=False, current=originals["head"], limit=24_000, store=store)
    for index, (identity, text) in enumerate(list(originals.items())[1:]):
        _pair(state, index)
        state.append_native_user("s", binding="b", input_id=identity, message=text)
    with planner.turn_scope.bind({}):
        planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"] is True
    assert turn.compaction["afterTokens"] < turn.compaction["triggerTokens"]
    restarted = _state(store)
    saved = restarted.native_conversation("s", binding="b")
    first, middle, latest = [row for row in saved["messages"] if row.get("handoffUser")]
    for row, original in zip((first, middle, latest), originals.values()):
        assert row["content"].startswith(original[:180]) and "pasted-text-1.txt" in row["content"]
        assert original not in row["content"]
        source = restarted.native_handoff_archive("s", binding="b", message_id=row["messageId"])
        assert source["text"] == original
        [attachment] = source["attachments"]
        assert restarted.native_handoff_archive("s", binding="b", message_id=attachment["messageId"])["text"] == original


def test_native_handoff_projects_lossless_transactions_and_drops_registry_definitions_only():
    definition = {"name": "inspect", "description": "A recreatable registry description", "parameters": {"type": "object"}}
    observations = [{"actionId": "result-a", "loadedToolDefinitions": [definition],
                     "observation": "argumentValidationIssues=limit:maximum->20", "outcome": {"status": "failed"}}]
    calls = [{"id": key, "function": {"name": "call_tool", "arguments": json.dumps({"tool": tool, "arguments": {"target": key}})}}
             for key, tool in (("load", "load_internal_tool_block"), ("read", "read_business_data"))]
    group = [{"role": "assistant", "content": "Inspect both selected targets.", "tool_calls": calls},
             *({"role": "tool", "tool_call_id": call["id"], "content": json.dumps({"observations": observations})} for call in calls)]
    row = {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(group)}
    seen = []

    def summarize(prompt):
        records = json.loads(prompt.split("\nREDACTED_ENTRIES=", 1)[1])
        seen.extend(records)
        return _with_source(prompt, {"nodes": {"goal": _node("goal", "Inspect the selected targets")}})

    result = compact_context([row], summarizer=summarize, handoff=True)
    assert result["ok"] and result["recovery"]["sourceEntries"] == [row]
    projected_request, projected_catalog, projected_work = seen[0]["transaction"]
    assert projected_request["content"] == group[0]["content"]
    assert [item["function"]["arguments"]["arguments"]["target"] for item in projected_request["tool_calls"]] == ["load", "read"]
    receipt, = projected_catalog["content"]["observations"]
    assert receipt == {key: value for key, value in observations[0].items() if key != "loadedToolDefinitions"} | {"loadedToolNames": ["inspect"]}
    assert projected_work["content"]["observations"] == observations


def test_native_handoff_seeds_verbatim_legacy_decision_and_keeps_archive_pointer():
    legacy = "Current goal:\n- Finish the batch.\n\nDecisions:\n- Inspect, then apply and verify.\n\nTodo:\n- Inspect."
    old = {"role": "assistant", "text": LEGACY_HANDOFF_PREFIX + legacy}
    record = {"role": "user", "text": "Keep the established order."}
    prompts = []
    result = compact_context([record], handoff=True, prior_handoff=legacy, recovery_history=[old, record],
                             handoff_archive_indices=[1], summarizer=lambda prompt: prompts.append(prompt) or {})
    assert result["ok"] and "LEGACY_HANDOFF_TEXT=" in prompts[0]
    decision = parse_handoff_graph(result["summary"])["nodes"]["legacy-decision-1"]
    assert decision == {"kind": "decision", "text": "Inspect, then apply and verify.",
                        "evidence": [{"type": "archive", "id": result["recovery"]["sourceDigest"] + ":0"}]}
    assert result["recovery"]["sourceEntries"][0] == old


def test_handoff_prompt_uses_excerpts_and_keeps_exact_recovery_receipts():
    result_ref = "result_wardrobe_preview"
    observation = {
        "actionId": "action_fixture",
        "runtimeTool": "vrcforge_setup_outfit",
        "observation": ("Setup Outfit completed. " + "sampled result body, " * 400
                        + json.dumps({"resultRef": result_ref})
                        + "sampled result body, " * 400 + "Scene changes in memory."),
        "outcome": {"status": "done", "persistenceState": "in_memory"},
        "handoffReceipt": {"jobId": "fixture-job", "persistenceState": "in_memory"},
        "readback": {"inMemory": True, "persisted": False},
    }
    group = [{"role": "assistant", "content": "", "tool_calls": [{"id": "setup", "function": {
        "name": "unity_setup_outfit", "arguments": '{}'}}]},
        {"role": "tool", "tool_call_id": "setup", "content": json.dumps({"observations": [observation]})}]
    row = {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(group)}
    prompts = []

    def summarize(prompt):
        prompts.append(prompt)
        return {"nodes": {"task": _node("task", "Bind the wardrobe", "pending",
                                       evidence=[{"type": "scan", "id": result_ref}])}}

    result = compact_context([row], summarizer=summarize, handoff=True)

    assert result["ok"] and result["recovery"]["sourceEntries"] == [row]
    projected = json.loads(prompts[0].split("\nREDACTED_ENTRIES=", 1)[1])[0]
    receipt, = projected["transaction"][1]["content"]["observations"]
    assert receipt["outcome"] == observation["outcome"]
    assert receipt["handoffReceipt"] == observation["handoffReceipt"]
    assert receipt["readback"] == observation["readback"]
    assert receipt["observation"].startswith("Setup Outfit completed.")
    assert receipt["observation"].endswith("Scene changes in memory.")
    assert "[Excerpt." in receipt["observation"] and len(receipt["observation"]) < 2000
    archive_id = projected["sourceRef"]["id"]
    assert f'vrcforge_read_tool_result(archiveId="{archive_id}")' in receipt["observation"]
    assert receipt["archivedReferences"] == [{"resultRef": result_ref}]
    assert parse_handoff_graph(result["summary"])["nodes"]["task"]["evidence"] == [{"type": "scan", "id": result_ref}]


def test_handoff_prompt_omits_settled_proof_details_only_from_model_view():
    completed = {
        "kind": "receipt", "id": "read-scan", "tool": "vrcforge_scan_wardrobe", "state": "done",
        "callId": "read-call", "scopeId": "host-completed-scope", "outcomeStatus": "ok",
        "selectors": {"avatarPath": "Avatar"}, "operationKind": "read",
    }
    pending = {
        "kind": "execution", "id": "pending-write", "tool": "vrcforge_setup_outfit", "state": "executing",
        "callId": "pending-call", "scopeId": "host-active-scope", "operationKind": "write",
        "selectors": {"objectPath": "Avatar/Outfit"},
    }
    seen = []

    def summarize(prompt):
        seen.append(_prior_graph(prompt))
        return {}

    result = compact_context([{"role": "user", "text": "Continue the wardrobe."}],
                             summarizer=summarize, handoff=True, outstanding_operations=[completed, pending])

    assert result["ok"]
    projected = {node["text"]: node for node in seen[0]["nodes"].values() if node["kind"] == "task"}
    assert projected["vrcforge_scan_wardrobe (avatarPath=Avatar)"]["status"] == "done"
    assert projected["vrcforge_setup_outfit (objectPath=Avatar/Outfit)"]["status"] == "in_progress"
    assert {"toolTask", "toolAttempt", "operationRef", "evidence"}.isdisjoint(
        key for node in seen[0]["nodes"].values() for key in node)
    saved = parse_handoff_graph(result["summary"])
    settled = next(node for node in saved["nodes"].values() if node.get("toolTask", {}).get("tool") == "vrcforge_scan_wardrobe")
    assert settled["toolTask"]["scopeId"] == "host-completed-scope"


def test_native_graph_budget_keeps_active_plan_and_archives_originals_across_repeated_compaction():
    from agent_handoff_folding import pack_native_handoff, task_narrative
    from agent_handoff_graph import serialize_handoff_graph

    graph = {"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
        "a": _node("task", "Install base", "done"),
        "b": _node("task", "Bind wardrobe", "in_progress", todoNote="Create FX before saving"),
        "c": _node("task", "Reopen and verify", "pending"),
        "failed": _node("attempt", "Tried to bind the outfit", "failure",
                        reason="The FX layer was missing", attemptReceiptId="bind-attempt",
                        evidence=[{"type": "receipt", "id": "bind-attempt"}]),
        **{f"operation-{i}": _node("task", "Old raw body " * 100, "done") for i in range(1000)},
    }, "edges": [["b", "depends_on", "a"], ["c", "depends_on", "b"], ["failed", "attempt_of", "b"]]}
    archive = {}
    packed = pack_native_handoff(serialize_handoff_graph(graph), archive)
    assert len(packed) <= 30_000
    assert pack_native_handoff(pack_native_handoff(packed, archive), archive) == packed
    assert sum(ref.startswith("operation:") for ref in archive) == 1002
    original = json.loads(archive["operation:failed"]["text"])
    assert original["node"] == graph["nodes"]["failed"]
    loaded = parse_handoff_graph(packed)
    view = task_narrative(loaded)
    assert view["edges"] == graph["edges"]
    assert view["nodes"]["a"]["status"] == "done"
    assert view["nodes"]["b"]["status"] == "in_progress"
    assert view["nodes"]["c"]["status"] == "pending"
    assert view["nodes"]["failed"]["reason"] == "The FX layer was missing"
    assert "bind-attempt" not in serialize_handoff_graph(view)


def test_native_narrative_adds_machine_frontier_without_replaying_the_full_plan():
    from agent_native_handoff_blocks import NATIVE_MACHINE_HANDOFF_ID
    from agent_runtime_session_state import native_model_history

    narrative = ("底模已装好。现在做衣柜，FX 尚未完成。曾直接绑定失败，因为缺 FX 层，"
                 "改为先创建 FX。衣柜应用后保存重开，再检查效果。")
    original_line = "Keep two spaces  and original punctuation!"
    prompts = []

    class NarrativeCompactor:
        def compact(self, history, metadata):
            def summarize(prompt):
                prompts.append(prompt)
                return narrative

            return compact_context(history, handoff=True, native_narrative=metadata["_nativeNarrative"],
                                   prior_narrative=metadata["_priorNarrative"],
                                   pending_write_sources=[{"id": "exec-fx-1", "operation": "Create FX"}],
                                   prior_handoff=metadata["_priorHandoff"], summarizer=summarize,
                                   handoff_archive_indices=metadata["_handoffArchiveIndices"],
                                   recovery_history=metadata["_recoveryHistory"],
                                   task_inputs=metadata["_handoffTaskInputs"], real_context_limit=272_000)

    state, planner, _, turn = fixture(NarrativeCompactor(), prior=False, current=original_line, limit=272_000)
    graph = json.dumps({"schema": HANDOFF_GRAPH_SCHEMA, "nodes": {
        "wardrobe": _node("task", "Wardrobe after the base avatar", "pending"),
        "write": _node("task", "Create FX", "in_progress", toolTask={"operationKind": "write"},
                       operationRef={"id": "exec-fx-1", "kind": "execution"}),
        "stale-write": _node("task", "Earlier menu change", "in_progress", toolTask={"operationKind": "write"},
                             operationRef={"id": "exec-stale", "kind": "execution"}),
    }, "edges": []})
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": MODEL_HANDOFF_PREFIX + graph})
    second_line = "  Newest: finish the wardrobe.  "
    assert state.append_native_user("s", binding="b", message=second_line) is not None
    repeated_prose = narrative + "\n已创建 FX 层，等结果待确认，查 exec-fx-1。"
    narrative = repeated_prose
    for _ in range(3):
        with planner.turn_scope.bind({}):
            planner.native_compaction.compact(_request(planner, turn.snapshot()), turn, force=True)
        assert turn.compaction["applied"] is True
        snapshot = turn.snapshot()
        archive = snapshot["handoffArchive"]
        assert parse_handoff_graph(archive[NATIVE_MACHINE_HANDOFF_ID]["text"])["nodes"]["wardrobe"]["status"] == "pending"
        rendered = native_model_history(snapshot["messages"], handoff_snapshot=snapshot)
        handoff, = (row["content"].removeprefix(MODEL_HANDOFF_PREFIX) for row in rendered
                    if str(row.get("content", "")).startswith(MODEL_HANDOFF_PREFIX))
        prose, frontier = handoff.split("\n\nCurrent handoff graph (data): ", 1)
        pending, prose = prose.split("\n\n", 1)
        assert pending.startswith("Host pending interrupted writes") and "exec-fx-1" in pending
        assert prose == repeated_prose
        assert "wardrobe" in json.loads(frontier)["readyTaskIds"]
        quotes = [row["content"].split("\n", 1)[1] for row in rendered
                  if str(row.get("content", "")).startswith("[User message ")]
        assert quotes == [original_line, second_line]
        assert HANDOFF_GRAPH_SCHEMA not in json.dumps(rendered)
    assert all("exec-fx-1" in prompt.split("\nPENDING_WRITES=", 1)[1].split("\n", 1)[0] for prompt in prompts)
    assert all("exec-stale" not in prompt for prompt in prompts)
    assert json.loads(prompts[0].split("\nTASK_INPUTS=", 1)[1].split("\n", 1)[0]) == [second_line, original_line]
    assert all(HANDOFF_GRAPH_SCHEMA not in prompt for prompt in prompts)


def test_native_narrative_only_quotes_current_writes_from_the_owning_recovery_log(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    recovery = gateway.checkpoint_recovery
    project = str(tmp_path / "test-project")
    record = {"sessionId": "owner", "projectRoot": project, "status": "applying", "targetTool": "create_fx"}
    recovery._append_apply_recovery_entry({**record, "id": "still-applying"})
    recovery._append_apply_recovery_entry({**record, "id": "settled"})
    recovery._append_apply_recovery_entry({**record, "id": "settled", "status": "done"})
    recovery._append_apply_recovery_entry({**record, "id": "other-user", "sessionId": "other"})
    recovery._append_apply_recovery_entry({**record, "id": "other-project", "projectRoot": str(tmp_path / "other")})

    assert recovery.pending_handoff_writes("owner", project) == [{
        "id": "still-applying", "operation": "create_fx", "reader": "vrcforge_preview_interrupted_apply_recovery",
    }]


def test_pending_handoff_reconciles_only_exact_verified_runtime_receipt(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    recovery = gateway.checkpoint_recovery
    project = str(tmp_path / "test-project")
    recovery._append_apply_recovery_entry({
        "id": "recovery_verified", "sessionId": "owner", "projectRoot": project,
        "operationId": "operation-verified", "executionId": "execution-verified",
        "status": "applying", "targetTool": "create_fx",
    })
    recovery._append_apply_recovery_entry({
        "id": "recovery_retry", "sessionId": "owner", "projectRoot": project,
        "operationId": "operation-verified", "executionId": "execution-first-attempt",
        "checkpointId": "same-target", "status": "applying", "targetTool": "create_fx",
    })
    recovery._append_apply_recovery_entry({
        "id": "recovery_uncertain", "sessionId": "owner", "projectRoot": project,
        "operationId": "operation-verified", "executionId": "execution-other-target",
        "checkpointId": "different-target", "status": "applying", "targetTool": "create_fx",
    })
    before = recovery._coalesced_apply_recoveries(include_resolved=True)

    gateway.runtime_runs.append({
        "event": "runtime_turn_completed", "status": "completed", "sessionId": "owner",
        "turnId": "turn-verified", "clientTurnId": "client-verified", "projectRoot": project,
        "approvalIds": ["operation-verified"],
        "steps": [{
            "actionId": "action-verified", "tool": "create_fx", "status": "done",
            "outcome": {"status": "done", "executionId": "execution-verified", "committed": True,
                        "checkpointId": "same-target", "readbackEvidence": {"readbackVerified": True}},
        }],
    })
    reads = []
    def read_exact(session_id, project_root):
        reads.append((session_id, project_root))
        return gateway.runtime_runs.list_runs(
            limit=10, session_id=session_id, project_root=project_root,
        )["runs"]

    live_handles = set()
    assert recovery.pending_handoff_writes("owner", project, receipt_reader=read_exact, live_handles=live_handles) == [{
        "id": "recovery_uncertain", "operation": "create_fx", "reader": "vrcforge_preview_interrupted_apply_recovery",
    }]
    assert {"execution-other-target", "different-target"} <= live_handles
    assert {"execution-verified", "same-target"}.isdisjoint(live_handles)
    assert reads == [("owner", project)]
    assert recovery._coalesced_apply_recoveries(include_resolved=True) == before


def test_pending_handoff_keeps_receipt_with_wrong_scope_or_unverified_asset(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    recovery = gateway.checkpoint_recovery
    project = str(tmp_path / "test-project")
    recovery._append_apply_recovery_entry({
        "id": "recovery_scope", "sessionId": "owner", "projectRoot": project,
        "operationId": "operation-scope", "status": "applying", "targetTool": "create_fx",
    })
    gateway.runtime_runs.append({
        "event": "runtime_turn_completed", "status": "completed", "sessionId": "owner",
        "turnId": "turn-scope", "clientTurnId": "client-scope", "projectRoot": project,
        "approvalIds": ["operation-scope"], "steps": [{
            "actionId": "execution-scope", "tool": "create_fx", "status": "executed",
            "outcome": {"status": "ok", "committed": True, "readbackVerified": False,
                        "verification": {"state": "failed"}},
        }],
    })
    assert recovery.pending_handoff_writes(
        "owner", project,
        receipt_reader=lambda session, root: gateway.runtime_runs.list_runs(
            limit=10, session_id=session, project_root=root,
        )["runs"],
    )
