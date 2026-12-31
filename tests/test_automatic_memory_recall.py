from backend.context import assembly as context_assembly
import json

import pytest

from backend.host.gateway import AgentGateway
from agent_memory_tools import register_memory_tools
from agent_native_history_store import project_native_binding
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from automatic_memory_pipeline import AutomaticMemoryPipeline, STORE_SCHEMA
from context_compaction import project_memory_evidence
from backend.agent.contracts import PlannerModelResult
from tests.test_automatic_memory_pipeline import source, run
from tests.test_native_runtime_gateway import call, run as run_native, setup_gateway
from tests.test_runtime_planner_service import FakeModel, service
from memory_consolidation_sources import MemoryScope, admit_memory_sources
from memory_review_inputs import collect_user_chat_records


def test_fresh_session_gets_project_source_locator_without_its_conversation_summary(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    enabled = {"memoryEnabled": True, "crossSessionEnabled": True}
    gateway.memory_access.bind_preferences(lambda: enabled)
    pipeline = AutomaticMemoryPipeline(gateway.audit_dir / "memory-review" / "automatic-memory.json")
    evidence = source(project)
    def invoke(payload):
        if payload["phase"] == "extract":
            return {"summary": "Source detail", "usage": {}}
        return {"summary": "Keep the fitted wardrobe; validation remains unfinished.",
                "sourceIds": [evidence.source_id], "usage": {}}
    run(pipeline, [evidence], invoke)
    observed = gateway.turns.runtime_observe("fresh-independent-session", str(project))
    assert observed["session"]["turnCount"] == 0
    assert observed["session"]["restoredFromTranscript"] is False
    assert observed["automaticMemory"]["sources"] == [{"chatId": evidence.source_id}]
    prompt = context_assembly.message_with_runtime_context(service().projection, "Continue", observed)
    assert "validation remains unfinished" not in prompt
    assert "Source chatId: " + evidence.source_id in prompt
    assert "Source detail" not in prompt
    assert gateway.turns.runtime_observe("other", str(tmp_path / "other"))["automaticMemory"]["summary"] == ""
    enabled["crossSessionEnabled"] = False
    assert gateway.turns.runtime_observe("disabled", str(project))["automaticMemory"]["summary"] == ""


def test_user_summary_recalled_with_real_chat_source_and_project_scope_isolated(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.memory_access.bind_preferences(lambda: {"memoryEnabled": True, "crossSessionEnabled": True})
    pipeline = AutomaticMemoryPipeline(gateway.audit_dir / "memory-review" / "automatic-memory.json")
    project = tmp_path / "project"
    project.mkdir()
    records = collect_user_chat_records([
        {"id": "general-chat-real-id", "items": [
            {"id": "u1", "type": "user", "text": "Please remember that I prefer concise answers."},
            {"id": "a1", "type": "agent", "text": "Understood."},
        ]},
        {"id": "unrelated-project-chat", "projectPath": str(project), "items": [
            {"id": "u2", "type": "user", "text": "Please remember that this project is private."},
            {"id": "a2", "type": "agent", "text": "Understood."},
        ]},
    ], scope="user")
    user_scope = MemoryScope("user", "user")
    sources, _ = admit_memory_sources(records, scope=user_scope)
    assert len(sources) == 1
    plan = pipeline.prepare(user_scope, sources, {"user_chat"})
    staged = pipeline.generate(plan, lambda payload: {
        "summary": "Prefer concise answers.",
        **({"sourceIds": [sources[0].source_id]} if payload["phase"] == "consolidate" else {}),
    }, lambda: True)
    pipeline.commit(staged, sources, {"user_chat"})
    evidence = source(project, "Project wardrobe remains unfinished")
    run(pipeline, [evidence], lambda payload: {
        "summary": "Project wardrobe remains unfinished.",
        **({"sourceIds": [evidence.source_id]} if payload["phase"] == "consolidate" else {}),
    })
    general = gateway.turns.runtime_observe("new-general-session", "")
    assert "Prefer concise answers" in general["automaticMemory"]["summary"]
    assert "Project wardrobe" not in general["automaticMemory"]["summary"]
    assert general["automaticMemory"]["sources"] == [{"chatId": "general-chat-real-id"}]
    assert general["session"]["turnCount"] == 0
    prompt = context_assembly.message_with_runtime_context(service().projection, "Help", general)
    assert "Source chatId: general-chat-real-id" in prompt
    assert sources[0].source_id not in prompt
    scoped = gateway.turns.runtime_observe("new-project-session", str(project))["automaticMemory"]
    assert "Prefer concise answers" not in scoped["summary"]
    assert "Project wardrobe" not in scoped["summary"]
    assert scoped["sources"] == [{"chatId": evidence.source_id}]
    other = gateway.turns.runtime_observe("other-project-session", str(tmp_path / "other"))["automaticMemory"]
    assert "Project wardrobe" not in other["summary"]
    assert other["sources"] == []


@pytest.mark.parametrize("scope", ["general", "project"])
def test_native_reply_attributes_only_current_cited_memories(tmp_path, scope):
    project_root = str(tmp_path) if scope == "project" else ""
    selected = {}
    current_message = "Use full sentences for this reply."

    def answer(request):
        wire = json.dumps(request["messages"])
        assert selected["explicit"]["memoryId"] in wire
        return call("memory-final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "A concise answer.",
        })

    gateway, model, _ = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "No prior context needed."},
        call("invalid-final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "A generic answer.", "memory_ids": ["unavailable"],
        }),
        answer,
        lambda _request: call("disabled-final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "No citation.",
            "memory_ids": [row["memoryId"] for row in selected.values()],
        }),
    ])
    preferences = {"memoryEnabled": True, "crossSessionEnabled": True}
    gateway.memory_access.bind_preferences(lambda: preferences)
    pipeline = AutomaticMemoryPipeline(gateway.audit_dir / "memory-review" / "automatic-memory.json")
    evidence = source(tmp_path)
    user_scope = MemoryScope("user", "user")
    sources, _ = admit_memory_sources(collect_user_chat_records([{
        "id": "general-chat", "items": [
            {"id": "u1", "type": "user", "text": "Please remember that I prefer concise answers."},
            {"id": "a1", "type": "agent", "text": "Understood."},
        ],
    }], scope="user"), scope=user_scope)
    assert len(sources) == 1
    plan = pipeline.prepare(user_scope, sources, {"user_chat"})
    staged = pipeline.generate(plan, lambda payload: {
        "summary": "Use fewer words.",
        **({"sourceIds": [sources[0].source_id]} if payload["phase"] == "consolidate" else {}),
    }, lambda: True)
    pipeline.commit(staged, sources, {"user_chat"})
    run(pipeline, [evidence], lambda payload: {
        "summary": "Verify the wardrobe.",
        **({"sourceIds": [evidence.source_id]} if payload["phase"] == "consolidate" else {}),
    })
    selected["explicit"] = gateway.memory_access.create({
        "text": "Prefer bullet lists.", "scope": "project" if project_root else "user",
        "projectRoot": project_root,
    })["memory"]
    gateway.memory_access.create({"text": "Unused preference.", "scope": "user"})
    raw = gateway.turns.runtime_observe("preflight", project_root)["automaticMemory"]["items"]
    assert not raw if project_root else bool(raw)

    def turn(number):
        message = current_message if number == 3 else "How should I present it?"
        return run_native(gateway, tmp_path, message=message, projectRoot=project_root,
                          sessionId="memory-session", clientTurnId=f"memory-{number}")

    assert "memoryUsage" not in turn(1)
    assert "memoryUsage" not in turn(2)
    result = turn(3)
    messages = model.requests[-1]["messages"]
    wire = json.dumps(messages)
    assert any(row["role"] == "user" and current_message in str(row.get("content")) for row in messages)
    assert "Cross-conversation Memory index" in wire
    assert "Automatically derived general-conversation summary" not in wire
    assert "do not establish a user-confirmed preference" not in wire
    assert "Saved memories (mem_*):" in wire
    assert result["plan"]["reply"] == "A concise answer."
    assert "memoryUsage" not in result["plan"]
    assert "memoryUsage" not in gateway.continuations.get_runtime_session("memory-session", client_turn_id="memory-3")["response"]
    preferences["crossSessionEnabled"] = False
    assert "memoryUsage" not in turn(4)
    assert len(model.requests) == 4


def test_native_reply_cites_an_older_memory_only_after_reading_its_full_text(tmp_path, monkeypatch):
    from backend.host import composition

    older = {}

    def select_memory(request):
        receipt = next(item["content"] for item in request["messages"] if item["role"] == "tool")
        assert older["memoryId"] in receipt
        assert "cerulean" in receipt and "end of the preference" not in receipt
        return call("read-memory", "read_memory", {"memoryId": older["memoryId"]})

    def answer(request):
        receipt = next(item["content"] for item in reversed(request["messages"]) if item["role"] == "tool")
        assert older["memoryId"] in receipt and older["text"] in receipt
        return call("list-final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "Use the saved color.", "memory_ids": [older["memoryId"]],
        })

    gateway, model, _ = setup_gateway(tmp_path, [
        call("list-memory", "list_memory", {"query": "cerulean"}), select_memory, answer,
    ])
    register_memory_tools(gateway, lambda _ids: None)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(gateway.turns.runtime_planner, "_catalog", composition.create_runtime_planner_catalog())
    body = "My palette is cerulean. " + "Use this for clothing. " * 10 + "The end of the preference."
    older.update(gateway.memory_access.create({"text": body, "scope": "user"})["memory"])
    for index in range(12):
        gateway.memory_access.create({"text": f"Newer preference {index}.", "scope": "user"})
    response = gateway.turns.run_turn({"message": "Recall my palette.", "sessionId": "listed-memory-session"})
    assert len(model.requests) == 3
    assert older["memoryId"] not in json.dumps(model.requests[0]["messages"])
    assert response.get("memoryUsage") == [{"id": older["memoryId"], "text": body}], response["plan"]


def test_json_reply_cites_only_present_memory_ids():
    model = FakeModel(PlannerModelResult(json.dumps({
        "action": "reply", "reply": "Use a short answer.", "memory_ids": ["mem_real", "mem_guessed"],
    })))
    observe = {"memory": {"items": [{"memoryId": "mem_real", "scope": "user", "kind": "preference",
                                     "source": "stated", "preview": "Keep it short."}]}}
    result = service(model=model).plan_agent_turn("Answer my question.", {}, observe)
    assert "mem_real" in model.prompts[0] and "Keep it short." in model.prompts[0]
    assert result["reply"] == "Use a short answer."
    assert "memoryUsage" not in result


def test_memory_index_requires_same_scope_id_read_for_full_text_and_citation():
    from backend.context.instructions import _available_memory_items, _cited_memory_items, _listed_memory_items

    body = "User explicitly prefers this exact wording " + ("with context " * 40)
    observe = {"memory": {"items": [{"memoryId": "mem_scope", "scope": "project", "kind": "preference",
                                     "source": "stated", "preview": body[:180]}]}}
    index = _available_memory_items(observe)
    assert index[0]["preview"]
    assert "text" not in index[0]
    assert _cited_memory_items(["mem_scope"], index) == []
    read = _listed_memory_items({"tool": "vrcforge_read_memory", "status": "executed", "result": {
        "ok": True, "memory": {"memoryId": "mem_scope", "scope": "project", "kind": "preference", "text": body},
    }})
    assert _cited_memory_items(["mem_scope"], read) == [{"id": "mem_scope", "text": body}]
    assert not _listed_memory_items({"tool": "vrcforge_read_memory", "outcome": {"status": "denied"},
                                     "result": {"ok": True, "memory": read[0]}})


def test_old_project_memory_is_filtered_at_load_and_final_native_request(tmp_path):
    from tests.test_cross_session_conversation_service import Harness, trusted_context

    original_choice = "Keep the first costume flat-chested."
    old_summary = "Applicable choice: The first costume must be flat-chested."
    path = "Assets/Wardrobe/Original.prefab"
    gateway, model, _ = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "Recorded for this costume."},
        {"role": "assistant", "content": "I will inspect the new preview."},
        {"role": "assistant", "content": "I will continue the current inspection."},
        {"role": "assistant", "content": "I will continue the original costume."},
    ])
    gateway.memory_access.bind_preferences(lambda: {"memoryEnabled": True, "crossSessionEnabled": True})
    item = source(tmp_path, original_choice)
    pipeline = AutomaticMemoryPipeline(gateway.audit_dir / "memory-review" / "automatic-memory.json")
    pipeline.path.parent.mkdir(parents=True)
    raw_store = json.dumps({"schema": STORE_SCHEMA, "revision": 7, "scopes": {item.scope.scope_key: {
        "summary": old_summary, "sourceIds": [item.source_id],
        "sources": {item.source_id: {**item.reference(), "summary": old_summary}},
    }}}).encode()
    pipeline.path.write_bytes(raw_store)
    proof = project_memory_evidence([
        {"tool": "vrcforge_get_asset_info", "receiptId": "asset", "outcome": {"status": "ok"},
         "result": {"ok": True, "assetPath": path, "isPrefab": True}},
        {"tool": "vrcforge_import_outfit_package", "receiptId": "dependency", "outcome": {"status": "failed",
         "rootCause": {"confirmed": True, "category": "dependency", "targetPath": path,
                       "requiredPath": "Assets/Common/Material.mat"}}},
    ])
    assert len(proof) == 2
    assert gateway.memory.store.list(project_root=str(tmp_path)) == []

    run_native(gateway, tmp_path, sessionId="source-task", clientTurnId="a1", message=original_choice)
    run_native(gateway, tmp_path, sessionId="fresh-task", clientTurnId="c1", message="The arms disappeared.")
    binding = project_native_binding(str(tmp_path))
    state = gateway.runtime_sessions
    old_slot = native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({
        "runtimeContextInformation": "\nCross-conversation memory.\n- summary:project [project/derived summary] " + old_summary,
        "activeTodo": [{"id": "inspection", "status": "in_progress"}],
    }))
    with state.shared_state_lock:
        snapshot = state.native_conversation("fresh-task", binding=binding)
        state._save_native("fresh-task", {**snapshot, "messages": [*snapshot["messages"], old_slot]})

    run_native(gateway, tmp_path, sessionId="fresh-task", clientTurnId="c2", message="Continue investigating.")
    current = model.requests[-1]
    wire = json.dumps(current["messages"], ensure_ascii=False)
    assert old_summary not in wire and original_choice not in wire and "summary:project" not in wire
    assert path not in wire and "Assets/Common/Material.mat" not in wire
    explicit = gateway.memory.list(project_root=str(tmp_path), scope="project")["memories"]
    assert explicit == []
    assert "The arms disappeared." in wire and "inspection" in wire
    assert "Source chatId: " + item.source_id in wire
    assert old_slot in state.native_conversation("fresh-task", binding=binding)["messages"]
    assert pipeline.path.read_bytes() == raw_store

    run_native(gateway, tmp_path, sessionId="source-task", clientTurnId="a2", message="Continue my original outfit.")
    assert any(row.get("role") == "user" and row.get("content") == original_choice for row in model.requests[-1]["messages"])

    harness = Harness()
    harness.chats["offscreen"]["items"] = [{"id": "a1", "type": "user", "text": original_choice}]
    read = harness.service().read_conversation({**trusted_context(), "chatId": "offscreen"})
    assert read["chatId"] == "offscreen" and read["messages"][0]["text"] == original_choice
