"""Request-bound routing and protocol conversion on a continuing native turn."""
from backend.providers.turn_model import RuntimePlannerProviderTurnBinding
from backend.context import instructions as context_instructions
from dataclasses import replace
import json
import pytest

from backend.host import composition as host
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_model_history
from responses_native_protocol import build_responses_input
from tests.test_native_context_compaction import Compactor, compaction_limit_with_headroom, fixture
from tests.test_runtime_provider_session_override import configured_owner
from vrchat_blendshape_agent import _native_messages_to_anthropic, _native_messages_to_gemini


def test_project_recovery_flags_reach_the_native_provider_request(tmp_path, monkeypatch):
    from tests.test_agent_configured_provider_loop import _configured_service, _isolated_gateway, _planner_loopback

    project = tmp_path / "project"
    project.mkdir()
    wire = []
    with _planner_loopback([{"assistant_text": "Checked."}], wire, native=True) as url, _isolated_gateway(tmp_path) as gateway:
        config = _configured_service(tmp_path / "providers.json", url)
        config.save_api_config(replace(config.current_api_config(), provider="openai"))
        monkeypatch.setattr(host._RUNTIME_PLANNER_TURN, "configuration", config)
        monkeypatch.setattr(host.PROVIDER_MODEL_CATALOG, "resolve_context_limit", lambda *_args, **_kwargs: 128_000)
        records = gateway.checkpoint_recovery
        shared = {"projectRoot": str(project), "targetTool": "vrcforge_save_current_scene",
                  "resolution": "write_partial_failure"}
        records._append_apply_recovery_entry({
            **shared, "id": "dismissed-partial", "status": "partial", "sessionId": "other-session",
            "error": "Original asset save failed.", "unverifiedTargets": ["Assets/Fixture.asset"],
            "reminderDismissed": True, "needsUserAttention": False, "blockingWrites": False,
        })
        records._append_apply_recovery_entry({
            **shared, "id": "older", "status": "unknown", "sessionId": "recovery-session",
        })
        records._append_apply_recovery_entry({
            **shared, "id": "recorded-flags", "status": "partial",
            "reminderDismissed": False, "needsUserAttention": True, "blockingWrites": True,
        })
        listed = records.list_interrupted_apply_recoveries({"projectRoot": str(project)})
        assert not listed["blockingWrites"]
        assert len(listed["recoveries"]) == 3
        result = gateway.turns.run_turn({
            "message": "Read the project recovery status.", "sessionId": "recovery-session",
            "clientTurnId": "recovery-turn", "projectRoot": str(project),
        })
    assert result["plan"]["nextStep"] == "done"
    assert len(wire) == 1
    contexts = [
        json.loads(content[len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
        for row in wire[0]["body"]["messages"]
        if isinstance(content := row.get("content"), str) and content.startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
    ]
    visible = {row["id"]: row for ctx in contexts for row in ctx.get("projectRecoveries", [])}
    assert set(visible) == {"dismissed-partial", "recorded-flags", "older"}, contexts
    dismissed = visible["dismissed-partial"]
    assert dismissed["status"] == "partial" and dismissed["sameSession"] is False
    assert dismissed["error"] == "Original asset save failed."
    assert dismissed["unverifiedTargets"] == ["Assets/Fixture.asset"]
    keys = ("reminderDismissed", "needsUserAttention", "blockingWrites")
    assert tuple(dismissed[key] for key in keys) == (True, False, False)
    assert tuple(visible["recorded-flags"][key] for key in keys) == (False, True, True)
    assert visible["older"]["sameSession"] is True
    assert all(key not in visible["older"] for key in keys)


def test_mid_turn_change_measures_smaller_model_before_sending(tmp_path, monkeypatch):
    owner, original = configured_owner(tmp_path)
    monkeypatch.setattr(host, "PROVIDER_CONFIGURATION", owner)
    monkeypatch.setattr(host.PROVIDER_MODEL_CATALOG, "resolve_context_limit", lambda config, *, discover=True: config.context_window)
    owner.save_api_config(original, context_window_update=300_000)
    binding = RuntimePlannerProviderTurnBinding(host.PROVIDER_CONFIGURATION, host.PROVIDER_MODEL_CATALOG)
    smaller_window = compaction_limit_with_headroom()
    compactor = Compactor()
    _, planner, model, turn = fixture(compactor)
    planner.turn_scope.binding = binding
    with planner.turn_scope.bind({}):
        first = planner.plan_agent_turn("Continue checking", {}, {}, native_turn=turn)
        assert first["nextStep"] == "done" and not compactor.calls
        assert turn.snapshot()["messages"][-1]["providerRoute"] == replace(original, thinking_level="").native_binding()
        owner.save_api_config(replace(original, model="next", thinking_level="high"), context_window_update=smaller_window)
        second = planner.plan_agent_turn("Continue checking", {}, {}, native_turn=turn)
        assert second["nextStep"] == "done"
        assert binding.current_config().thinking_level == "high"
    assert len(compactor.calls) == 1 and len(model.requests) == 2
    assert turn.compaction["contextLimit"] == smaller_window and turn.compaction["applied"]
    assert "old context old context" not in str(model.requests[-1]["messages"])
    assert "Continue checking" in str(model.requests[-1]["messages"])


def test_cross_model_history_keeps_calls_and_results_in_each_target_protocol():
    call = {"id": "call-old", "type": "function", "function": {"name": "read", "arguments": '{"page":2}'}}
    assistant = {"role": "assistant", "content": "public", "tool_calls": [call],
                 "reasoning_content": "private", "anthropic_content": [{"signature": "private"}],
                 "gemini_parts": [{"thoughtSignature": "private"}], "responses_output": [{"encrypted_content": "private"}],
                 "provider_protocol": "responses", "providerRoute": "a" * 64}
    result = {"role": "tool", "tool_call_id": call["id"], "content": "receipt"}
    history = [assistant, result]
    assert native_model_history(history, provider_route="a"*64)[0]["responses_output"] == assistant["responses_output"]
    projected = native_model_history(history, provider_route="b"*64)
    assert projected == [{"role": "assistant", "content": "public", "tool_calls": [call]}, result]
    for namespace in (None, "vrcforge"):
        _, request, reply = build_responses_input(projected, namespace=namespace)
        assert request.get("namespace") == namespace
        assert request["call_id"] == reply["call_id"] == call["id"] and reply["output"] == "receipt"
    request, reply = _native_messages_to_anthropic(projected)
    assert request["content"][-1]["id"] == reply["content"][0]["tool_use_id"] == call["id"]
    (request, reply), _ = _native_messages_to_gemini(projected)
    assert request["parts"][-1]["functionCall"]["id"] == reply["parts"][0]["functionResponse"]["id"] == call["id"]
    assert request["parts"][-1]["thoughtSignature"] == "skip_thought_signature_validator"

def test_deepseek_thinking_receives_unsigned_calls_as_quoted_history_but_replays_its_own_trace():
    from backend.agent.contracts import PlannerTurnMetadata
    from backend.agent.planner import RuntimePlannerService

    planner = RuntimePlannerService(catalog=None, desktop=None, model=None)
    def transaction(origin, call_id, reasoning=None):
        call = {"id": call_id, "type":"function", "function":{"name":"read_probe","arguments":'{"page":2}'}}
        assistant = {"role":"assistant","content":"Checking.", "tool_calls":[call], "providerRoute":origin}
        if reasoning:
            assistant["responses_output"] = [{"type":"reasoning","content":[{"type":"reasoning_text","text":reasoning}]}]
        return [assistant, {"role":"tool","tool_call_id":call_id,"content":"Read marker " + call_id}]
    foreign = transaction("other", "call_external", "private foreign")
    native = transaction("dest", "call_native", "owned trace")
    unsigned = transaction("dest", "call_old")
    history = [*foreign, *native, *unsigned]
    metadata = PlannerTurnMetadata(provider="deepseek",provider_route="dest",thinking_level="high")
    planner.turn_scope._metadata.set(metadata)
    quoted_foreign, own, own_result, quoted_unsigned = context_instructions.project_provider_history(planner.turn_scope.metadata, history)
    for quoted, source in ((quoted_foreign,foreign), (quoted_unsigned,unsigned)):
        assert quoted["role"] == "system"
        payload=json.loads(quoted["content"].removeprefix(NATIVE_RUNTIME_CONTEXT_PREFIX))
        expected = [{k: source[0][k] for k in ("role","content","tool_calls")}, source[1]]
        assert payload["source"] == "runtime" and payload["priorToolEvents"] == expected
    assert own["responses_output"] == native[0]["responses_output"] and own_result == native[1]
    assert "private foreign" not in str(quoted_foreign) and "owned trace" in str(own)
    planner.turn_scope._metadata.set(replace(metadata, thinking_level="none"))
    assert context_instructions.project_provider_history(planner.turn_scope.metadata, history) == native_model_history(history, provider_route="dest")


@pytest.mark.parametrize("source", ["switched", "missing", "native"])
def test_deepseek_quoted_history_appends_one_record_per_assistant_batch(source):
    from backend.agent.contracts import PlannerTurnMetadata
    from tests.test_deepseek_native_transport import MESSAGE, TOOLS, encoded, make_adapter

    metadata = PlannerTurnMetadata(provider="deepseek", provider_route="dest", thinking_level="high")
    adapter, payloads, _ = make_adapter([[MESSAGE] for _ in range(4)])
    history = [{"role": "user", "content": "Inspect the entries."}]

    def send():
        projected = context_instructions.project_provider_history(metadata, history)
        adapter.send_native_request(model="deepseek-flash", messages=projected, tools=TOOLS, reasoning_effort="high")
        return payloads[-1]["input"]

    previous = send()
    for ids in (("a",), ("b", "c"), ("d",)):
        calls = [{"id": key, "type": "function", "function": {"name": "call_tool", "arguments": "{}"}} for key in ids]
        assistant = {"role": "assistant", "content": "", "tool_calls": calls}
        saved = {**assistant, "providerRoute": "other" if source == "switched" else "dest"}
        if source != "missing":
            saved["responses_output"] = [
                {"type": "reasoning", "id": "rs_" + ids[0], "summary": [],
                 "content": [{"type": "reasoning_text", "text": "private trace " + ids[0]}]},
                *({"type": "function_call", "call_id": c["id"], **c["function"]} for c in calls),
            ]
        # Parallel calls may complete in a different order. Keep each receipt bound to its ID.
        results = [{"role": "tool", "tool_call_id": key, "content": f"result {key}"} for key in reversed(ids)]
        history.extend([saved, *results])
        wire = send()
        assert encoded(wire[:len(previous)]) == encoded(previous)
        added = wire[len(previous):]
        if source == "native":
            assert added[:1 + len(ids)] == saved["responses_output"]
            assert [row["call_id"] for row in added[1 + len(ids):]] == list(reversed(ids))
        else:
            quoted, = added
            assert "private trace" not in str(wire)
            payload = json.loads(quoted["content"].removeprefix(NATIVE_RUNTIME_CONTEXT_PREFIX))
            assert payload["priorToolEvents"] == [assistant, *results]
        previous = wire


def test_three_physical_requests_switch_protocols_between_two_tool_receipts(tmp_path, monkeypatch):
    from tests.test_agent_configured_provider_loop import _configured_service, _isolated_gateway, _planner_loopback, _provider_protocol_loopback

    tools = ["ProjectSettings/ProjectVersion.txt", "Packages/manifest.json"]
    reads = [{"action": "skill", "skill_tool": "read_text_file", "skill_params": {"path": path}} for path in tools]
    end = {"assistant_text": "Both reads finished."}
    a_records, b_records = [], []
    with _planner_loopback([reads[0], end], a_records, native=True) as a_url, _provider_protocol_loopback(
            "generate_content", [reads[1]], b_records) as b_url:
        config = _configured_service(tmp_path/"providers.json", a_url)
        a = replace(config.current_api_config(), provider="openai")
        b = replace(a, provider="custom", model="gemini-probe", api_type="generate_content", base_url=b_url)
        config.save_api_config(b)
        config.save_api_config(a)
        observed = []
        def read(_owner, tool, params, agent_name=None, **_options):
            observed.append(tool)
            config.save_api_config(b if len(observed) == 1 else a)
            return {"ok": True, "tool": tool, "status": "executed", "result": {"ok": True, "fixture": len(observed)},
                    "outcome": {"status": "ok", "summary": f"Read marker {len(observed)}", "verification": {"state":"not_required","checks":[]}}}
        with _isolated_gateway(tmp_path) as gateway:
            monkeypatch.setattr(host._RUNTIME_PLANNER_TURN, "configuration", config)
            monkeypatch.setattr(host.PROVIDER_MODEL_CATALOG, "resolve_context_limit", lambda config, *, discover=True: 128_000)
            monkeypatch.setattr(type(gateway.runtime_skills), "execute", read)
            result = gateway.turns.run_turn({"message":"Check the two files.", "session_id":"switch-protocol",
                                             "client_turn_id":"one", "maxAgenticTurns":4})
    assert result["plan"]["nextStep"] == "done", (result["plan"].get("plannerFailure"), [r["path"] for r in a_records+b_records])
    assert observed == ["vrcforge_read_text_file"] * 2
    assert len(a_records) == 2 and len(b_records) == 1
    assert b_records[0]["body"]["contents"]
    assert "Read marker 1" in json.dumps(b_records[0]["body"])
    wire = a_records[-1]["body"]["messages"]
    assert "Read marker 2" in json.dumps(wire)
    assert not any("gemini_parts" in item or "providerRoute" in item for item in wire)
    returns = [item["tool_call_id"] for item in wire if item["role"] == "tool"]
    calls = [c["id"] for item in wire for c in item.get("tool_calls", [])]
    assert calls == returns and len(set(calls)) == 2


@pytest.mark.parametrize("provider", [
    "deepseek", "openai", "chatgpt", "anthropic", "gemini", "vertexai", "openrouter", "ollama", "custom",
])
def test_handoff_keeps_user_and_signed_output_separate_from_compacted_text(provider):
    from backend.agent.contracts import PlannerTurnMetadata
    from context_compaction import MODEL_HANDOFF_PREFIX
    from tests.test_deepseek_native_transport import REASONING, MESSAGE

    metadata = PlannerTurnMetadata(provider=provider, provider_route="dest", thinking_level="high")
    history = [{"role": "user", "content": "Continue"},
               {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + "Prior work"},
               {"role": "assistant", "content": "Earlier reply"},
               {"role": "assistant", "providerRoute": "dest", "content": "done",
                "responses_output": [REASONING, MESSAGE]}]
    projected = context_instructions.project_provider_history(metadata, history)
    assert [row["role"] for row in projected] == ["user", "system", "system", "assistant"]
    assert projected[0] == history[0] and projected[-1]["responses_output"] == history[-1]["responses_output"]
    for original, note in zip(history[1:3], projected[1:3]):
        assert json.loads(note["content"].removeprefix(NATIVE_RUNTIME_CONTEXT_PREFIX))["priorAssistantText"] == original["content"]

    context = projected[:3]
    if provider == "chatgpt":
        from chatgpt_integration.adapter import build_responses_input as chatgpt_input
        wire = chatgpt_input(context)
    elif provider in {"openai", "deepseek"}:
        wire = build_responses_input(context, system_role="system" if provider == "deepseek" else "developer")
    elif provider in {"gemini", "vertexai"}:
        wire, system = _native_messages_to_gemini(context)
        assert "Earlier reply" in system and "Prior work" in system
    elif provider == "anthropic":
        wire = _native_messages_to_anthropic(context)
    else:
        from tests.test_provider_protocol_clients import _native_chat_settings
        from vrchat_blendshape_agent import build_openai_compatible_request_payload
        wire = build_openai_compatible_request_payload(
            replace(_native_chat_settings(), llm_provider=provider), "", native_messages=context, native_tools=[]
        )["messages"]
    assert not any(item.get("role") in {"assistant", "model"} for item in wire)
    assert "Continue" in json.dumps(wire)
    if provider not in {"anthropic", "gemini", "vertexai"}:
        assert "Earlier reply" in json.dumps(wire) and "Prior work" in json.dumps(wire)

@pytest.mark.parametrize("provider,level,signed", [
    ("deepseek", "low", False), ("deepseek", "low", True),
    ("deepseek", "none", False), ("openai", "low", False),
])
def test_plain_reply_before_runtime_notice_keeps_text_without_inventing_reasoning(provider, level, signed):
    from backend.agent.contracts import PlannerTurnMetadata
    from tests.test_deepseek_native_transport import MESSAGE, REASONING

    metadata = PlannerTurnMetadata(provider=provider, provider_route="dest", thinking_level=level)
    output = [REASONING, MESSAGE] if signed else [MESSAGE]
    history = [{"role": "assistant", "providerRoute": "dest", "content": "done", "tool_calls": [],
                "responses_output": output}, {"role": "system", "content": "Runtime notice"}]
    projected = context_instructions.project_provider_history(metadata, history)
    wire = build_responses_input(projected, namespace=None, require_encrypted_reasoning=False, system_role="system")
    assert wire[-1] == history[-1]
    if provider == "deepseek" and level != "none" and not signed:
        quoted, _ = wire
        assert quoted["role"] == "system"
        assert json.loads(quoted["content"].removeprefix(NATIVE_RUNTIME_CONTEXT_PREFIX)) == {
            "source": "runtime", "priorAssistantText": "done",
        }
    else:
        assert wire[:-1] == output
