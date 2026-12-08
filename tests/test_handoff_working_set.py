import json

from agent_handoff_folding import handoff_character_budget, pack_native_handoff, restore_working_handoff
from agent_handoff_graph import HANDOFF_GRAPH_SCHEMA, handoff_view, parse_handoff_graph, serialize_handoff_graph
from agent_handoff_sources import source_nodes
from agent_native_handoff_blocks import NATIVE_MACHINE_HANDOFF_ID, fit_handoff_post_context
from agent_runtime_session_state import native_model_history
from agent_tool_result_reader import bind_tool_result_context, read_tool_result
from context_compaction import MODEL_HANDOFF_PREFIX
from backend.context.observations import sanitize_planner_observation_text


def _task(text, status, **extra):
    return {"kind": "task", "text": text, "status": status,
            "evidence": [{"type": "receipt", "id": "verified-sample"}], **extra}


def _graph(nodes, edges=()):
    return {"schema": HANDOFF_GRAPH_SCHEMA, "nodes": nodes, "edges": list(edges)}


def test_long_handoff_keeps_completed_operation_index_and_full_phase_readback():
    done = {f"complete-{index}": _task(f"Verified exact output {index}", "done") for index in range(85)}
    zombies = {}
    for index in range(18):
        call = f"desktop-{index}"
        zombies[f"operation-{index}"] = _task("Historical desktop snapshot " * 25, "in_progress",
            operationRef={"id": call, "callId": call, "tool": "vrcforge_agent_desktop_action"})
    active_id = "operation-live"
    zombies[active_id] = _task("Waiting for package readback", "in_progress",
                               operationRef={"id": "job-1", "callId": "package-call", "jobId": "job-1"})
    retries = [{"id": f"attempt-{index}", "kind": "receipt", "callId": f"retry-{index}",
                "tool": "read-file", "scopeId": f"scope-{index}", "state": "receipt_pending",
                "outcomeStatus": "failed", "failureReason": "path_not_found"} for index in range(12)]
    dialogs = [{"id": f"answer-{index}", "source": "user", "text": "Exact answer approved",
                "references": [{"id": f"question-{index}", "text": "Long prior proposal " * 30}]} for index in range(10)]
    phase = {
        "phase": {"kind": "task", "text": "Export phase", "group": True},
        "host-leaf": _task("Exact output: Assets/Export.prefab " * 1200, "done", toolTask={"state": "verified"}),
        "skipped": _task("Obsolete draft", "abandoned"),
        "next": _task("Review export", "pending"),
        "blocked": _task("Wait for validation", "pending"),
        "issue": {"kind": "issue", "text": "Validation is pending", "status": "open", "facts": "Awaiting receipt"},
    }
    graph = _graph({**phase, **zombies, **done}, [
        ["host-leaf", "belongs_to", "phase"], ["skipped", "belongs_to", "phase"],
        ["next", "depends_on", "host-leaf"], ["blocked", "blocked_by", "issue"],
    ])
    graph["nodes"].update(source_nodes(dialogs, retries, graph, live_call_ids={"job-1"}))
    assert all(graph["nodes"][f"operation-{i}"]["status"] == "abandoned" for i in range(18))
    assert all(node["status"] == "abandoned" for key, node in graph["nodes"].items() if key.startswith("tool-task-"))
    answers = [node for node in graph["nodes"].values() if node.get("userReplyId")]
    assert len(answers) == 10
    assert all("Exact answer approved" in node["text"] and len(node["text"]) <= 200 for node in answers)
    archive = {}
    packed_text = pack_native_handoff(serialize_handoff_graph(graph), archive, character_budget=30_000)
    assert len(packed_text) <= 30_000
    packed = parse_handoff_graph(packed_text)
    index = packed["nodes"]["settled-operations"]
    assert [line.split()[0] for line in index["text"].splitlines() if line.startswith("complete-")] == list(done)[-40:]
    older = set()
    page = index["settledPage"]
    while page:
        document = json.loads(archive[page]["text"])
        for entry in document["operations"]:
            older.add(entry["id"])
            original = json.loads(archive[entry["messageId"]]["text"])
            assert original["node"] == graph["nodes"][entry["id"]]
        page = document["previousPage"]
    assert set(list(done)[:-40]) <= older
    assert packed["nodes"][active_id]["status"] == "in_progress"
    assert "issue" in handoff_view(packed)["openIssueIds"]
    assert "next" in handoff_view(packed)["readyTaskIds"]
    with bind_tool_result_context("owner", "turn", "project", [], handoff_lookup=lambda _, key: archive.get(key)):
        arguments = {"messageId": "subgraph:phase"}
        chunks = []
        while arguments:
            response = read_tool_result(arguments, sanitize=sanitize_planner_observation_text)
            chunks.append(response["text"])
            arguments = response["nextRequest"]["arguments"] if response["hasMore"] else None
    restored_phase = parse_handoff_graph("".join(chunks))
    assert restored_phase["nodes"]["host-leaf"] == phase["host-leaf"]
    assert restored_phase["nodes"]["skipped"] == phase["skipped"]
    # This historical leaf contains prose only. Its full text remains in the subgraph.
    assert packed["nodes"]["phase"]["keyOutputs"] == []
    assert pack_native_handoff(packed_text, archive, character_budget=30_000) == packed_text
    assert json.loads(archive["operation:operation-0"]["text"])["node"]["status"] == "abandoned"
    packed["nodes"]["operation-0"] = _task("Verified delayed desktop result", "done")
    next_pack = parse_handoff_graph(pack_native_handoff(serialize_handoff_graph(packed), archive))
    assert "operation-0 done operation:operation-0:2" in next_pack["nodes"]["settled-operations"]["text"]
    assert json.loads(archive["operation:operation-0:2"]["text"])["node"]["status"] == "done"


def test_graph_is_fitted_before_user_quotes_and_narrative_has_the_same_frontier():
    graph = _graph({
        "phase": _task("Scene ready", "done"),
        "leaf": _task("Verified work " * 4200, "done"),
        "next": _task("Read result", "pending"),
        "blocked": _task("Wait for user feedback", "pending"),
        "issue": {"kind": "issue", "text": "Missing input", "status": "open", "facts": "User must choose"},
    }, [["leaf", "belongs_to", "phase"], ["next", "depends_on", "leaf"], ["blocked", "blocked_by", "issue"]])
    texts = ["Opening request " * 180, "Intact latest instruction " * 170]
    messages = [{"role": "user", "messageId": str(i), "handoffUser": True, "content": text}
                for i, text in enumerate(texts)]
    archive = {str(i): {"id": str(i), "source": "user", "text": text} for i, text in enumerate(texts)}
    blocks = {"messages": messages, "messageArchive": archive, "humanUserMessageIndices": [0, 1],
              "activeTurnStart": 1, "graphCharacterBudget": 30_000}
    measure = lambda summary, projection: len(summary) + sum(len(row["content"]) for row in projection["messages"])
    fitted, result, size = fit_handoff_post_context(serialize_handoff_graph(graph), blocks, 10_000, measure)
    assert size < 10_000
    assert [row["content"] for row in result["messages"]] == texts
    snapshot = {"messages": [{"role": "assistant", "content": MODEL_HANDOFF_PREFIX + "Continue the verified work."}],
                "handoffArchive": {**result["messageArchive"],
                    NATIVE_MACHINE_HANDOFF_ID: {"id": NATIVE_MACHINE_HANDOFF_ID, "source": "assistant", "text": fitted}}}
    payload = native_model_history(snapshot["messages"], handoff_snapshot=snapshot)[0]["content"]
    view = json.loads(payload.split("Current handoff graph (data): ", 1)[1])
    assert view["readyTaskIds"] == ["next"]
    assert view["openIssueIds"] == ["issue"]
    assert view["completedMilestones"][0]["messageId"] == "subgraph:phase"
    assert "Continue the verified work." in payload


def test_active_graph_overflow_preserves_canonical_dependencies_and_user_message_bodies():
    assert [handoff_character_budget(limit) for limit in (8_000, 80_000, 272_000)] == [30_000, 40_000, 64_000]
    graph = _graph({**{f"active-{i}": _task("Exact active description " * 160, "pending") for i in range(75)},
                    "issue": {"kind": "issue", "text": "Unresolved validation", "status": "open", "facts": "Waiting"}},
                   [["active-0", "blocked_by", "issue"], ["active-1", "depends_on", "active-0"]])
    texts = ["Original scope with both ends intact " * 110, "Latest instruction with exact target " * 100]
    messages = [{"role": "user", "messageId": str(i), "handoffUser": True, "content": body}
                for i, body in enumerate(texts)]
    archive = {str(i): {"id": str(i), "source": "user", "text": body} for i, body in enumerate(texts)}
    blocks = {"messages": messages, "messageArchive": archive, "humanUserMessageIndices": [0, 1],
              "activeTurnStart": 1, "graphCharacterBudget": 30_000}
    measure = lambda summary, projection: len(summary) + sum(len(row["content"]) for row in projection["messages"])
    fitted, result, size = fit_handoff_post_context(serialize_handoff_graph(graph), blocks, 6500, measure)
    assert size <= 6_500
    assert len(fitted) <= 30_000
    packed = parse_handoff_graph(fitted)
    restored = restore_working_handoff(packed, result["messageArchive"])
    assert restored == graph
    assert [result["messageArchive"][row["messageId"]]["text"] for row in messages] == texts
    for original, row in zip(texts, result["messages"]):
        assert row["content"] == original or (row["content"].startswith(original[:180])
                                               and row["content"].endswith(original[-180:]))


def test_rejected_preview_keeps_open_conditions_and_observation_sources_on_resumption():
    from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
    from tests.test_native_context_compaction import fixture
    from tests.test_native_model_handoff import _request
    from tests.test_provider_protocol_clients import _native_chat_settings
    from vrchat_blendshape_agent import build_openai_compatible_request_payload

    evidence = [{"type": "receipt", "id": "scan-slot-3"}]
    observation = {"text": "Slot 3 used the preview material at inspection.", "evidence": evidence}
    graph = _graph({
        "material": _task("Check the restored material after the preview", "pending",
                          todoId="check-material", facts=[observation]),
        "config": {"kind": "goal", "text": "Preserve the object's exit configuration", "userRequirement": True,
                   "evidence": [{"type": "message", "id": "original"}]},
    })
    archive = {NATIVE_MACHINE_HANDOFF_ID: {"text": serialize_handoff_graph(graph)}}
    todo = {"progressId": "check-material", "title": graph["nodes"]["material"]["text"], "status": "in_progress"}
    messages = [{"role": "assistant", "content": MODEL_HANDOFF_PREFIX + "Currently choosing a preview color."},
                native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({"activeTodo": [todo]})),
                {"role": "user", "content": "不通过"}]
    _, planner, _, _ = fixture(prior=False)
    for feedback in ("不通过", "继续"):
        messages[-1]["content"] = feedback
        rendered = native_model_history(messages, handoff_snapshot={"handoffArchive": archive})
        request = _request(planner, {"messages": rendered})
        wire = build_openai_compatible_request_payload(
            _native_chat_settings(), request["instructions"], native_messages=request["messages"],
            native_tools=request["tools"],
        )["messages"]
        handoff = next(row["content"] for row in wire if str(row["content"]).startswith(MODEL_HANDOFF_PREFIX))
        frontier = json.loads(handoff.split("Current handoff graph (data): ", 1)[1])
        assert any(row["role"] == "user" and row["content"] == feedback for row in wire)
        assert frontier["readyTaskIds"] == ["material"]
        assert frontier["uncoveredRequirementIds"] == ["config"]
        assert frontier["details"]["config"] == graph["nodes"]["config"]["text"]
        assert frontier["facts"]["material"] == [observation]
