"""Public phase semantics through the real local gateway, without a provider."""
from copy import deepcopy
import json

import pytest

from backend.host.gateway import AgentGateway
from agent_runtime_event_projection import project_runtime_turn_event
from chat_snapshot_transport import snapshot_page
from dashboard_api_models import ChatTranscriptsRequest
from provider_runtime_adapters import ProviderResponseError
from responses_native_protocol import parse_native_response
from session_store_integrity import is_valid_chat_record
from tests.test_native_runtime_gateway import call, run, setup_gateway


def message(item_id, text, phase):
    return {"id": item_id, "type": "message", "role": "assistant", "phase": phase,
            "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}


def receipt(messages, calls=()):
    outputs = list(messages)
    for native_call in calls:
        outputs.append({"type": "function_call", "call_id": native_call["id"],
                        "name": native_call["function"]["name"], "namespace": "vrcforge",
                        "arguments": native_call["function"]["arguments"]})
    return parse_native_response({"output": outputs}, [
        {"type": "function", "function": {"name": name}}
        for name in ("call_tool", "vrcforge_runtime_action")
    ]).assistant_message


def test_multiple_messages_surround_queued_tools_once_and_preserve_replay(tmp_path):
    calls = [call(f"read-{n}", "vrcforge_read_text_file", {"path": f"{n}.txt"})["tool_calls"][0]
             for n in (1, 2)]
    before = receipt([message("c1", "First update.", "commentary"),
                      message("c2", "Second update.", "commentary")], calls)
    # Existing completion evidence must still be claimed through its control tool.
    finish_call = call("finish", "vrcforge_runtime_action", {
        "action": "reply", "reply": "Final result.", "completion_claim": {"satisfied": True}})["tool_calls"][0]
    after = receipt([message("c3", "Checked both.", "commentary"),
                     message("f1", "Final result.", "final_answer")], [finish_call])
    gateway, model, invoked = setup_gateway(tmp_path, [before, after])
    result = run(gateway, tmp_path)
    assert len(invoked) == 2 and len(model.requests) == 2
    assert [event["kind"] for event in result["timeline"]] == [
        "assistant", "assistant", "tool_call", "tool_result", "tool_call", "tool_result",
        "assistant", "assistant"]
    assistants = [event["payload"] for event in result["timeline"] if event["kind"] == "assistant"]
    assert [item["messageId"] for item in assistants] == ["c1", "c2", "c3", "f1"]
    assert [item["phase"] for item in assistants] == ["commentary"] * 3 + ["final_answer"]
    assert [item["status"] for item in assistants] == ["progress"] * 3 + ["done"]
    assert result["plan"]["reply"] == "Final result."
    replay = next(item for item in model.requests[-1]["messages"] if item.get("responses_output"))
    assert replay == before


def test_commentary_only_stops_without_pending_or_extra_request_and_accepts_new_turn(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [
        receipt([message("c", "Checking.", "commentary")]),
        receipt([message("f", "Done.", "final_answer")]),
    ])
    result = run(gateway, tmp_path)
    assert len(model.requests) == 1
    assert result["plan"]["nextStep"] == "planner_failed"
    assert result["plan"]["reason"] == "native_final_answer_missing"
    assert result["turnStatus"]["status"] == "failed"
    assert result["plan"]["reply"] == ""
    assert [event["payload"]["status"] for event in result["timeline"]] == ["progress"]
    assert not gateway.runtime_sessions.runtime_waiting_for_configuration()
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    terminal = restarted.runtime_runs.read_events()[-1]
    assert terminal["event"] == "runtime_turn_completed" and terminal["status"] == "failed"
    replay = restarted.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]
    assert replay["plan"]["businessStatus"]["code"] == "native_final_answer_missing"
    assert replay["plan"]["reply"] == ""
    assert replay["completedAt"] == result["completedAt"]
    next_result = run(gateway, tmp_path, message="Continue", clientTurnId="next-turn")
    assert next_result["plan"]["reply"] == "Done."
    assert len(model.requests) == 2


def test_phase_projection_storage_schema_and_snapshot_text_paths(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [receipt([
        message("c", "Checking.", "commentary"), message("f", "Final.", "final_answer")])])
    result = run(gateway, tmp_path)
    projected = project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})
    assert projected["plan"]["publicMessages"] == result["plan"]["publicMessages"]
    assert [event["payload"]["messageId"] for event in projected["timeline"]] == ["c", "f"]
    chat = {"id": "phase-chat", "items": [{"id": "a", "type": "agent", "response": result,
                                              "timeline": result["timeline"]}]}
    assert is_valid_chat_record(chat)
    assert ChatTranscriptsRequest(chats=[chat]).chats == [chat]
    restored = json.loads(snapshot_page({"chats": [chat]}, text_offset=0)["text"])
    assert restored["chats"] == [chat]
    assert "/chats/0/items/0/response/plan/publicMessages/0/text" in restored["_validatedChatTextPaths"]
    invalid = deepcopy(chat)
    invalid["items"][0]["response"]["plan"]["publicMessages"][0]["phase"] = "private_reasoning"
    assert not is_valid_chat_record(invalid)


def test_legacy_phase_missing_keeps_concatenated_reply(tmp_path):
    items = [message("a", "First. ", None), message("b", "Second.", None)]
    for item in items:
        item.pop("phase")
    gateway, _, _ = setup_gateway(tmp_path, [receipt(items)])
    result = run(gateway, tmp_path)
    assert result["plan"]["reply"] == "First. Second."
    assert [event["payload"]["summary"] for event in result["timeline"]] == ["First. Second."]


def test_commentary_only_after_tool_does_not_trigger_completion_correction(tmp_path):
    native_call = call("read", "vrcforge_read_text_file", {"path": "1.txt"})["tool_calls"][0]
    gateway, model, invoked = setup_gateway(tmp_path, [
        receipt([message("before", "Checking.", "commentary")], [native_call]),
        receipt([message("after", "Still checking.", "commentary")]),
    ])
    result = run(gateway, tmp_path)
    assert len(invoked) == 1 and len(model.requests) == 2
    assert result["plan"]["reason"] == "native_final_answer_missing"
    assert result["turnStatus"]["status"] == "failed"
    assert result["plan"]["reply"] == ""
    assert [event["payload"]["phase"] for event in result["timeline"] if event["kind"] == "assistant"] == ["commentary", "commentary"]


def test_natural_final_retains_original_phase_without_completion_tool(tmp_path):
    read = call("read", "vrcforge_read_text_file", {"path": "1.txt"})["tool_calls"][0]
    candidate = receipt([message("candidate", "Original proposed final.", "final_answer")])
    gateway, model, invoked = setup_gateway(tmp_path, [receipt([], [read]), candidate])
    result = run(gateway, tmp_path)
    public = [event["payload"] for event in result["timeline"] if event["kind"] == "assistant"]
    assert len(invoked) == 1 and len(model.requests) == 2
    assert public[0] == {"label": "Assistant", "summary": "Original proposed final.",
                         "status": "done", "phase": "final_answer", "messageId": "candidate",
                         "authorRole": "model"}
    assert [item["status"] for item in public] == ["done"]
    assert result["plan"]["nextStep"] == "done"
    assert is_valid_chat_record({"id": "acceptance", "items": [{"id": "a", "type": "agent", "response": result, "timeline": result["timeline"]}]})


def empty_responses_provider_receipt(_request):
    raw = {"status": "completed", "output": []}
    try:
        parse_native_response(raw, [])
    except RuntimeError as exc:
        raise ProviderResponseError(str(exc), raw) from exc


@pytest.mark.parametrize("events,output,headers", [
    ([{"type": "response.output_text.delta", "delta": "Already visible"}], [], {}),
    ([{"type": "response.function_call_arguments.delta", "delta": "{"}], [], {}),
    ([], [dict(message("r", "", "final_answer"), content=[{"type": "refusal", "refusal": ""}])], {}),
    ([], [], {"x-no-more-retry": "true"}),
])
def test_empty_terminal_does_not_replay_started_output_or_denied_retry(events, output, headers):
    from types import SimpleNamespace
    from backend.agent.retry import ProviderRetries
    from tests.test_chatgpt_responses_adapter import completed, make_adapter
    from chatgpt_integration.adapter import ChatGPTResponseError

    class Stream(list):
        response = SimpleNamespace(headers=headers)

    adapter, client, _ = make_adapter([])
    client.responses.create = lambda **kwargs: Stream([*events, completed(output)])
    with pytest.raises(ChatGPTResponseError) as exc:
        adapter.send_native_request(model="fixture", messages=[], tools=[])
    assert not ProviderRetries(0, None, None).retry_reason(exc.value, queued=False, cancelled=None)


def test_empty_retry_obeys_cancellation_and_shared_budget():
    from backend.agent.retry import ProviderRetries

    with pytest.raises(ProviderResponseError) as exc:
        empty_responses_provider_receipt({})
    assert not ProviderRetries(5, None, None).retry_reason(exc.value, queued=False, cancelled=None)
    retries = ProviderRetries(0, None, lambda _: False)
    assert not retries.retry_reason(exc.value, queued=False, cancelled=lambda: True)
    reason = retries.retry_reason(exc.value, queued=False, cancelled=None)
    assert reason == "empty_response"
    with pytest.raises(RuntimeError, match="cancelled"):
        retries.backoff(exc.value, reason)
    assert retries.decision == "CANCELLED"


def test_retry_empty_completed_message_after_tool_once(tmp_path):
    from tests.test_chatgpt_responses_adapter import completed, make_adapter
    from chatgpt_integration.adapter import ChatGPTResponseError

    def empty_message(request):
        adapter, _, _ = make_adapter([
            {"type": "response.reasoning_summary_text.delta", "delta": "thinking"},
            completed([message("empty", "", "final_answer")], usage={
                "input_tokens": 184465, "output_tokens": 107,
                "output_tokens_details": {"reasoning_tokens": 101},
            }),
        ])
        try:
            adapter.send_native_request(model="fixture", messages=request["messages"], tools=request["tools"])
        except ChatGPTResponseError as exc:
            exc.provider_usage = {"inputTokens": exc.usage["input_tokens"],
                                  "outputTokens": exc.usage["output_tokens"], "exact": True}
            raise

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read", "vrcforge_read_text_file", {"path": "1.txt"}),
        empty_message, receipt([message("final", "Checked.", "final_answer")]),
    ])
    result = run(gateway, tmp_path)
    assert len(invoked) == 1 and len(model.requests) == 3
    assert model.requests[1]["messages"] == model.requests[2]["messages"]
    assert result["plan"]["reply"] == "Checked."
    assert result["contextUsage"]["requestCount"] == 3
    assert result["contextUsage"]["cumulativeOutputTokens"] == 107


@pytest.mark.parametrize("response", [
    pytest.param(empty_responses_provider_receipt, id="empty-responses-output"),
    pytest.param(receipt([message("blank", "  ", "final_answer")]), id="blank-final"),
    pytest.param(call("finish", "vrcforge_runtime_action", {
        "action": "reply", "summary": "Internal summary without an answer."}), id="control-summary"),
])
def test_stopping_without_a_final_has_an_error_instead_of_an_answer(tmp_path, response):
    attempts = 2 if response is empty_responses_provider_receipt else 1
    gateway, model, invoked = setup_gateway(tmp_path, [response] * attempts)
    result = run(gateway, tmp_path)
    assert len(model.requests) == attempts and not invoked
    assert result["turnStatus"]["status"] == "failed"
    assert result["plan"]["reason"] == "native_final_answer_missing"
    assert result["plan"]["reply"] == ""
    assert not any(event["kind"] == "assistant" for event in result.get("timeline", []))
    terminal = gateway.runtime_runs.read_events()[-1]
    assert terminal["status"] == "failed"
    assert terminal["continuationEvent"]["plan"]["businessStatus"]["code"] == "native_final_answer_missing"


def test_final_answer_message_is_valid_when_control_has_no_reply(tmp_path):
    finish = call("finish", "vrcforge_runtime_action", {"action": "reply"})["tool_calls"][0]
    gateway, model, invoked = setup_gateway(tmp_path, [receipt([
        message("answer", "Formal answer.", "final_answer"),
    ], [finish])])
    result = run(gateway, tmp_path)
    assert len(model.requests) == 1 and not invoked
    assert result["turnStatus"]["status"] == "completed"
    assert result["plan"]["reply"] == "Formal answer."
    assert [event["payload"]["messageId"] for event in result["timeline"] if event["kind"] == "assistant"] == ["answer"]


def test_natural_final_completes_on_last_allowed_turn(tmp_path):
    read = call("read", "vrcforge_read_text_file", {"path": "1.txt"})["tool_calls"][0]
    gateway, model, _ = setup_gateway(tmp_path, [receipt([], [read]), receipt([
        message("candidate", "Original unaccepted text.", "final_answer")])])
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    public = [event["payload"] for event in result["timeline"] if event["kind"] == "assistant"]
    assert len(model.requests) == 2
    assert public[0]["phase"] == "final_answer"
    assert public[0]["summary"] == "Original unaccepted text."
    assert public[0]["status"] == "done"
    assert result["plan"]["nextStep"] == "done"


def test_delivered_failure_report_retains_the_failed_read_and_original_message(tmp_path):
    read = call("read", "vrcforge_read_text_file", {"path": "1.txt"})["tool_calls"][0]
    gateway, model, invoked = setup_gateway(tmp_path, [receipt([], [read]), receipt([
        message("blocked", "The read failed; I cannot complete this task.", "final_answer")])])
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
                          "plan/preview", lambda args: {"ok": False, "error": "fixture-read-failed"}, write=False)
    result = run(gateway, tmp_path)
    assert len(model.requests) == 2
    assert result["task"]["status"] == "reported"
    assert result["task"]["actions"][0]["status"] == "failed"
    public = [event["payload"] for event in result["timeline"] if event["kind"] == "assistant"]
    assert len(public) == 1
    assert public[0]["status"] == "done"
    assert public[0]["phase"] == "final_answer"
    assert public[0]["messageId"] == "blocked"
    assert public[0]["summary"] == "The read failed; I cannot complete this task."
