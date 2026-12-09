from tests.app_turn_fixture import bind_manual_compaction
from backend.compaction import native as native_compaction
from backend.agent.compaction import NativeCompaction
import json
import re

import pytest
from fastapi.testclient import TestClient

from backend.host import composition as dashboard
from backend.host.gateway import AgentGateway
from agent_handoff_folding import task_narrative
from agent_handoff_graph import parse_handoff_graph
from agent_runtime_input import RuntimeInputSource
from agent_runtime_session_state import model_handoff_payload
from context_compaction import MODEL_HANDOFF_PREFIX, compact_context
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from tests.test_native_context_guard import _Catalog, _Desktop, _NativeModel, _Turn


@pytest.mark.parametrize(("first_source", "at_pressure"), [
    (RuntimeInputSource.USER, False), (RuntimeInputSource.PARENT_AGENT, False), (RuntimeInputSource.USER, True),
])
def test_manual_native_endpoint_keeps_exact_instruction_and_todo_sources(tmp_path, monkeypatch, first_source, at_pressure):
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    project = tmp_path / "project"
    project.mkdir()
    global_text = "\ufeff\r\n  Global scope 中文  \r\n"
    project_text = "\ufeff\r\n\tProject scope 🐾\r\n\r\n"
    assert gateway.instructions.path.parent == tmp_path
    gateway.instructions.path.write_bytes(global_text.encode())
    (project / "AGENTS.md").write_bytes(project_text.encode())
    prompts = []
    requests = []

    class Compactor:
        def compact(self, history, metadata):
            def summarize(prompt):
                prompts.append(prompt)
                if metadata["_priorHandoff"] is None:
                    digest = re.search(r"recovery sourceDigest ([0-9a-f]{64})", prompt)[1]
                    rows = json.loads(prompt.split("\nREDACTED_ENTRIES=", 1)[1])
                    record = next(row for row in rows if "Long historical detail" in row["text"])
                    sources = json.loads(prompt.split("\nTASK_INPUTS=", 1)[1].split("\nPRIOR_HANDOFF=", 1)[0])
                    return {"nodes": {
                        "goal": {"kind": "goal", "text": "Model paraphrase of the goal",
                                 "evidence": [{"type": "message", "id": sources[0]["id"]}]},
                        "old-inspection": {"kind": "task", "status": "done", "text": "Read the historical material",
                                           "evidence": [{"type": "archive", "id": f"{digest}:{record['recordIndex']}"}]},
                        "inspect": {"kind": "task", "status": "pending", "text": "Inspect the saved observation",
                                    "evidence": [record["sourceRef"]]},
                    }, "edges": [["inspect", "belongs_to", "goal"], ["inspect", "depends_on", "old-inspection"]]}
                return {"nodes": {"inspect": {"text": "Inspect the newer observation"}}}
            metadata["_recordUsage"]("fixture", {"exact": True, "inputTokens": 12, "outputTokens": 8})
            return compact_context(history, summarizer=summarize, handoff=True, has_todo=metadata["hasTodo"],
                                   input_mode="native",
                                   prior_handoff=metadata["_priorHandoff"], recovery_history=metadata["_recoveryHistory"],
                                   handoff_archive_indices=metadata["_handoffArchiveIndices"],
                                   task_inputs=metadata["_handoffTaskInputs"])

    compact = NativeCompaction.compact

    def capture_request(scope, request, *args, **kwargs):
        requests.append(request)
        return compact(scope, request, *args, **kwargs)

    monkeypatch.setattr(NativeCompaction, "compact", capture_request)
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=_NativeModel(), compactor=Compactor(),
                      turn=_Turn(PlannerTurnMetadata(verified_context_limit=12000, native_binding="fixture",
                                                     provider="openai", model="requested")),
                      global_instructions=lambda: gateway.instructions.read().content)
    gateway.bind_runtime_planner(planner)
    bind_manual_compaction(monkeypatch, dashboard.turn_routes.manual_compaction, gateway)
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    todo = [{"title": "  TODO one 中文\r\n  ", "summary": "Exact source", "status": "in_progress", "order": 1},
            {"title": "TODO two 🐾", "summary": "second", "status": "pending", "order": 2}]
    monkeypatch.setattr(gateway.progress, "list", lambda **scope: {"items": todo} if scope["session_id"] == "owner" else {"items": []})
    state = gateway.runtime_sessions
    with planner.turn_scope.bind({}):
        binding = planner.turn_scope.native_conversation_binding(str(project))
    for index, message in enumerate(("  Exact first request\r\n", "Older material", "Earlier reply", "Recent pair", "Current approval request")):
        state.begin_native_turn("owner", binding=binding, turn_id=f"turn-{index}", message=message,
                                input_source=first_source if index == 0 else RuntimeInputSource.USER)
        if index < 4:
            state.append_native_assistant("owner", binding=binding, message={"role": "assistant", "content": (
                "Long historical detail " * 850 if index == 1 else f"settled-{index}"
            )})
    call = {"id": "pending-call", "type": "function", "function": {"name": "call_tool", "arguments": '{"tool":"write","arguments":{}}'}}
    state.append_native_assistant("owner", binding=binding, message={"role": "assistant", "tool_calls": [call]})
    state.mark_native_dispatch("owner", binding=binding, call_id="pending-call")

    if at_pressure:
        def measured_at_trigger(summary, blocks, fit_limit, _measure):
            return summary, blocks, fit_limit + 1

        monkeypatch.setattr(native_compaction, "fit_handoff_post_context", measured_at_trigger)

    client = TestClient(dashboard.app)
    compact_body = {
        "sessionId": "owner", "projectRoot": str(project), "provider": "openai", "model": "requested",
        "trigger": "manual", "phase": "standalone", "requireNative": True,
    }
    reply = client.post("/api/app/agent/compact", json=compact_body)
    assert reply.status_code == 200, reply.text
    assert reply.json().get("nativeApplied") is True, reply.text[:800]
    assert reply.json()["providerUsage"]["model"] == "requested"
    assert prompts and all("Global scope" not in prompt and "Project scope" not in prompt and "TODO one" not in prompt for prompt in prompts)
    grounding = json.loads(prompts[0].split("\nTASK_INPUTS=", 1)[1].split("\nPRIOR_HANDOFF=", 1)[0])
    assert grounding[0]["source"] == first_source.value
    assert grounding[0]["text"] == "  Exact first request\r\n" and grounding[0]["goalSource"] is True
    request = requests[0]
    for tag, exact in (("global_user_instructions", global_text), ("project_instructions", project_text)):
        original = request["instructions"].split(f"<{tag}>\n", 1)[1].rsplit(f"\n</{tag}>", 1)[0]
        assert original.encode() == exact.encode()
    saved = state.native_conversation("owner", binding=binding)
    contexts = [json.loads(message["content"].split(": ", 1)[1]) for message in saved["messages"]
                if isinstance(message.get("content"), str) and '"activeTodo"' in message["content"]]
    assert request.get("_diagnosticOrigin")["handoffTodoItems"] == todo
    assert contexts[-1]["activeTodo"] == [
        {"title": todo[0]["title"], "status": "in_progress", "pointerStale": False, "harnessChecks": []},
        {"title": todo[1]["title"], "status": "pending", "openChecksCount": 0},
    ]
    assert saved["compactionEpoch"] == 1
    assert state._native_pending(saved) == {"pending-call"}
    assert any(message.get("content") == first_source.model_text("  Exact first request\r\n") for message in saved["messages"])
    original_graph = parse_handoff_graph(next(payload for row in saved["messages"] if (payload := model_handoff_payload(row))))
    assert original_graph["nodes"]["inspect"]["text"] == "Inspect the saved observation"

    assert reply.json()["pressure"] is at_pressure
    if at_pressure:
        assert reply.json()["afterTokens"] == reply.json()["triggerTokens"] == 10_200
        later = client.post("/api/app/agent/compact", json=compact_body)
        assert later.status_code == 200 and later.json()["nativeApplied"] is True, later.text
        queue = client.post("/api/app/agent/runs/queue", json={
            "sessionId": "owner", "laneId": "owner-chat", "clientTurnId": "later", "message": "Continue",
        })
        assert queue.status_code == 200 and queue.json()["accepted"], queue.text
        assert state._native_pending(state.native_conversation("owner", binding=binding)) == {"pending-call"}
        return

    original_recovery = state.native_recoveries("owner", binding=binding)[0]
    state.settle_native_call("owner", binding=binding, call_id="pending-call", content='{"status":"approved"}')
    for index in range(3):
        state.begin_native_turn("owner", binding=binding, turn_id=f"next-{index}", message=f"New task {index}")
        state.append_native_assistant("owner", binding=binding, message={"role": "assistant", "content": f"New observation {index}"})
    second = client.post("/api/app/agent/compact", json=compact_body)
    assert second.status_code == 200, second.text
    assert second.json().get("nativeApplied") is True, second.text[:800]
    saved_again = state.native_conversation("owner", binding=binding)
    assert saved_again["compactionEpoch"] == 2
    graph = parse_handoff_graph(next(payload for row in saved_again["messages"] if (payload := model_handoff_payload(row))))
    assert graph["nodes"]["goal"] == original_graph["nodes"]["goal"] == {
        "kind": "goal", "text": "  Exact first request\r\n",
        "evidence": [{"type": "message", "id": grounding[0]["id"]}],
    }
    assert saved_again["handoffMessageSources"][grounding[0]["id"]]["text"] == "  Exact first request\r\n"
    assert graph["nodes"]["inspect"] == {**original_graph["nodes"]["inspect"], "text": "Inspect the newer observation"}
    assert json.loads(prompts[1].split("\nPRIOR_HANDOFF=", 1)[1].split("\nRETAINED_STATUS=", 1)[0]) == task_narrative(original_graph)
    assert "Inspect the saved observation" not in prompts[1].split("\nREDACTED_ENTRIES=", 1)[1]
    recoveries = state.native_recoveries("owner", binding=binding)
    assert recoveries[0] == original_recovery
    original_operation = state.native_handoff_archive("owner", binding=binding, message_id="operation:old-inspection")
    archived_operation = json.loads(original_operation["text"])["node"]
    assert archived_operation["text"] == "Read the historical material"
    assert saved_again["handoffArchive"]["operation:old-inspection"] == saved["handoffArchive"]["operation:old-inspection"]
    assert graph["edges"] == original_graph["edges"]
    digest, record_index = archived_operation["evidence"][0]["id"].split(":")
    archive = next(archive for archive in recoveries if archive["sourceDigest"] == digest)
    assert archive["sourceEntries"][int(record_index)]["text"] == "Long historical detail " * 850

    state.begin_native_turn("short", binding=binding, turn_id="first", message="Only the first request")
    response = client.post("/api/app/agent/compact", json={
        "sessionId": "short", "projectRoot": str(project), "provider": "openai", "model": "requested",
        "trigger": "manual", "phase": "standalone", "history": [],
    })
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "no_content"
    assert len(prompts) == 2
