"""Offline request, receipt, and policy checks for provider-hosted web search."""
from dataclasses import replace
import json
from types import SimpleNamespace as NS

import httpx
import openai
import pytest

from agent_runtime_session_state import AgentRuntimeSessionState
from backend.agent.planner import RuntimePlannerService
from backend.agent.observe import timeline_event as host_timeline_event
from backend.context.native import build_native_plan_request
from backend.diagnostics.request_details import bind_visible_timeline, chat_scope
from backend.host import composition as host
from backend.providers.configuration_service import ProviderApiConfig
from backend.providers.turn_model import ProviderWorkers
from backend.providers.web_search import _WEB_SEARCH_RECEIPT, native_search_tool, publish_search_result
from provider_request_ledger import ProviderRequestLedger
from provider_runtime_adapters import DeepSeekResponsesAdapter
from responses_native_protocol import build_responses_input
from tests.test_chatgpt_responses_adapter import make_adapter, completed
from tests.test_deepseek_native_runtime import _settings
from tests.test_native_responses_protocol import TOOLS, CALL, MESSAGE, FakeClient
import vrchat_blendshape_agent as sdk


SOURCE = {"title": "Release notes", "url": "https://example.org/release"}
SEARCH = {"id": "ws_1", "type": "web_search_call", "status": "completed", "kind": "search",
          "action": {"type": "search", "queries": ["private query"],
                     "sources": [{**SOURCE, "snippet": "private snippet"}]}}


def request_for(observe=None):
    service = RuntimePlannerService(catalog=host.create_runtime_planner_catalog(), desktop=object())
    return build_native_plan_request(
        service.projection, [{"role": "user", "content": "Verify the package name."}],
        observe=observe or {}, exposure_layer="planning", project_context_active=False, project_path="",
        internal_tool_blocks=["core"], global_instructions="", project_instructions="",
    )[0]


@pytest.mark.parametrize("provider,model,protocol,kind", [
    ("deepseek", "deepseek-flash", "responses", "deepseek_web_search"),
    ("deepseek", "deepseek-flash", "messages", "deepseek_web_search"),
    ("deepseek", "deepseek-v4-pro", "responses", None),
    ("openai", "gpt-4.1-mini", "responses", "web_search"),
    ("openai", "gpt-4.1-nano", "responses", None),
    ("openai", "gpt-4.1-mini", "chat_completions", None),
    ("anthropic", "claude-sonnet-4-6", "messages", "web_search_20250305"),
    ("chatgpt", "gpt-5", "responses", "web_search"),
    ("openrouter", "openai/gpt-5", "responses", None),
    ("custom", "deepseek-flash", "responses", None),
    ("ollama", "test/model", "chat_completions", None),
])
def test_search_is_route_scoped_and_opt_in(provider, model, protocol, kind):
    settings = replace(_settings(), llm_provider=provider, llm_model=model, llm_api_type=protocol)
    assert native_search_tool(settings) is None
    tool = native_search_tool(replace(settings, native_web_search=True))
    assert (tool or {}).get("type") == kind
    if tool and protocol == "messages":
        assert tool["name"] == ("web_search" if provider == "anthropic" else "deepseek_web_search")


@pytest.mark.parametrize("blocked", [False, True])
def test_worker_sends_only_authorized_search_and_publishes_public_sources(tmp_path, monkeypatch, blocked):
    request = request_for({"skillPolicy": {"disallowedTools": ["vrcforge_web_search"]}} if blocked else {})
    output = [MESSAGE] if blocked else [SEARCH, MESSAGE]
    payloads, visible = [], []
    def wire(http_request):
        payloads.append(json.loads(http_request.content))
        event = completed(output, id="response_1", model="deepseek-flash",
                          usage={"input_tokens": 31, "output_tokens": 11, "total_tokens": 42,
                                 "server_tool_use": {"tool_search": 0 if blocked else 2}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(event) + "\n\ndata: [DONE]\n\n")
    monkeypatch.setattr(DeepSeekResponsesAdapter, "_client", lambda *a, **k: openai.OpenAI(
        api_key="fixture", base_url="https://offline.invalid", max_retries=0,
        http_client=httpx.Client(transport=httpx.MockTransport(wire))))
    workers = ProviderWorkers(host.PROVIDER_TEXT_PROBE, host.PROVIDER_MODEL_CATALOG)
    config = ProviderApiConfig("deepseek", "fixture", "https://offline.invalid", "deepseek-flash", api_type="auto")
    def capture_visible(kind, **data):
        event = host_timeline_event(
            kind, turn_id="t", sequence=len(visible), label=data.get("label", ""), summary=data.get("summary", ""),
            status=data.get("status", ""), tool=data.get("tool", ""), phase=data.get("phase", ""),
            subagent_status=data.get("subagent_status", ""), action_id=data.get("action_id", ""),
            message_id=data.get("message_id", ""), author_role=data.get("author_role", ""),
            call_trace=data.get("call_trace"), capture_result=None, pagination=None,
        )
        visible.append((kind, event["payload"]))
    with chat_scope({"chatId": "test"}):
        bind_visible_timeline(capture_visible)
        response = workers.request(
            request["instructions"], config=config, context={"sessionId": "s", "turnId": "t", "clientTurnId": "c"},
            request_index=1, signals=NS(cancelled=lambda: False, steer_pending=lambda: False),
            request_ledger=ProviderRequestLedger(tmp_path / "requests.jsonl"),
            events=NS(publish=lambda _: None, delta=lambda _: None), append_metrics=lambda _: None,
            native_request=request,
        )
    assert len(payloads) == 1
    tools = [t["type"] for t in payloads[0]["tools"]]
    assert "function" in tools
    assert ("deepseek_web_search" in tools) is not blocked
    assert ("prefer the provider's built-in web search" in json.dumps(payloads[0]["input"])) is not blocked
    assert response.text == "Reading."
    rows = [data for kind, data in visible if kind == "tool_result"]
    if blocked:
        assert rows == []
        return
    assert len(rows) == 1 and rows[0]["tool"] == "vrcforge_web_search"
    assert rows[0]["webSearch"] == {"provider": "DeepSeek", "count": 2, "sources": [SOURCE]}
    assert "private" not in json.dumps(rows)
    assert response.usage["server_tool_use"]["tool_search"] == 2
    assert response.assistant_message["provider_protocol"] == "responses"
    assert response.assistant_message["responses_output"][0]["action"]["queries"] == ["private query"]


def test_responses_mixed_with_function_calls_replays_order_without_local_search():
    result = sdk.request_responses_plan_with_metadata(
        replace(_settings(), llm_model="deepseek-flash", native_web_search=True), "",
        native_messages=[{"role": "user", "content": "Test"}], native_tools=TOOLS,
        client_factory=lambda **_: FakeClient([completed([SEARCH, CALL, MESSAGE])]),
    )
    receipt = AgentRuntimeSessionState._validate_native_assistant(result.assistant_message)
    assert [c["id"] for c in receipt["tool_calls"]] == [CALL["call_id"]]
    inputs = build_responses_input([receipt, {"role": "tool", "tool_call_id": CALL["call_id"], "content": "done"}],
                                   namespace=None, require_encrypted_reasoning=False)
    assert inputs[:3] == [SEARCH, CALL, MESSAGE]
    assert inputs[3]["type"] == "function_call_output"


def test_subscription_search_is_outside_function_namespace():
    payloads = []
    client = FakeClient()
    search = {"id": "ws_1", "type": "web_search_call", "status": "completed", "encrypted_content": "opaque"}
    client.responses.create = lambda **payload: payloads.append(payload) or iter([completed([search, MESSAGE])])
    adapter, _, _ = make_adapter([], client_kwargs=lambda **_: client)
    result = adapter.send_native_request(model="gpt-5", messages=[{"role": "user", "content": "Test"}],
                                         tools=TOOLS, search_tool={"type": "web_search"})
    assert [tool["type"] for tool in payloads[0]["tools"]] == ["namespace", "web_search"]
    assert result.assistant_message["tool_calls"] == []
    receipt = AgentRuntimeSessionState._validate_native_assistant(result.assistant_message)
    assert build_responses_input([receipt])[0] == search


def test_only_rejected_tool_is_removed_and_no_repeat_probe_within_turn(monkeypatch):
    state, payloads = {}, []
    def send(**payload):
        payloads.append(payload)
        if len(payloads) == 1:
            error = RuntimeError("provider reported an error")
            error.status_code = 400
            error.body = {"error": {"message": "Tool web_search is not supported with this model"}}
            raise error
        return iter([completed([MESSAGE])])
    monkeypatch.setattr("provider_runtime_adapters.OpenAIResponsesAdapter._client",
                        lambda *a, **k: NS(responses=NS(create=send), close=lambda: None))
    for _ in range(2):
        result = sdk.request_llm_plan_with_metadata(
            replace(_settings(provider="openai"), native_web_search=True), "",
            native_messages=[{"role": "user", "content": "Test"}], native_tools=TOOLS, native_turn_state=state)
        assert result.text == "Reading."
    assert [len(p["tools"]) for p in payloads] == [2, 1, 1]
    assert payloads[0]["tools"][-1] == {"type": "web_search"}
    assert "web_search_call.action.sources" in payloads[0]["include"]
    assert "web_search_call.action.sources" not in payloads[1].get("include", [])
    assert payloads[0]["tools"][:-1] == payloads[1]["tools"] == payloads[2]["tools"]
    assert payloads[0]["input"] == payloads[1]["input"]


@pytest.mark.parametrize("status,message,partial", [
    (401, "web_search not supported", None), (429, "web_search not supported", None),
    (400, "unsupported field: temperature", None), (400, "unsupported tool web_search", "text"),
    (400, "unsupported tool web_search", "activity"),
])
def test_never_reissue_ambiguous_or_started_requests(monkeypatch, status, message, partial):
    attempts = []
    def send(settings, protocol, prompt, images, callback, cancel, activity_callback, *_):
        attempts.append(protocol)
        if partial == "activity":
            activity_callback({"kind": "tool_call_activity"})
        elif partial == "text":
            callback("Started")
        error = RuntimeError("upstream error")
        error.status_code = status
        error.body = {"error": {"message": message}}
        raise error
    monkeypatch.setattr(sdk, "_request_llm_protocol_with_metadata", send)
    with pytest.raises(RuntimeError, match="upstream error"):
        sdk.request_llm_plan_with_metadata(replace(_settings(provider="openai"), native_web_search=True),
                                           "", native_messages=[], native_tools=TOOLS, stream_callback=lambda _: None,
                                           stream_activity_callback=lambda _: None)
    assert attempts == ["responses"]


def test_citing_a_url_alone_does_not_claim_a_hosted_search():
    rows = []
    publish_search_result(lambda kind, **data: rows.append(data), "Test",
                          {"annotations": [{"type": "url_citation", "url_citation": SOURCE}]}, {})
    assert not rows


def test_visible_results_only_use_verified_fields_and_deduplicate_sources():
    receipts = [
        {"server_tool_calls": [{"reasoning_content": "private", "calls": [
            {"action": {"type": "search"}, "sources": [SOURCE, {"url": "file:///secret"}]}]}],
         "annotations": [{"type": "url_citation", "url_citation": SOURCE}]},
        {"responses_output": [SEARCH, {"type": "message", "content": [{"annotations": [SOURCE]}]}]},
        {"anthropic_content": [{"type": "server_tool_use", "name": "web_search"},
                               {"type": "web_search_tool_result", "content": [{**SOURCE, "encrypted_content": "private"}]}]},
        {"grounding_metadata": {"web_search_queries": ["private"], "grounding_chunks": [
            {"web": {"uri": SOURCE["url"], "title": SOURCE["title"]}}]}},
    ]
    for receipt in receipts:
        rows = []
        publish_search_result(lambda kind, **data: rows.append(data), "Test", receipt, {})
        assert rows == [{"tool": "vrcforge_web_search", "status": "completed",
                         "call_trace": {"webSearch": {"provider": "Test", "count": 1, "sources": [SOURCE]},
                                        "webSearchTrusted": _WEB_SEARCH_RECEIPT}}]


def test_live_terminal_and_reopened_chat_keep_only_public_search_fields():
    from backend.agent.events import publish_timeline
    from agent_runtime_event_projection import project_runtime_turn_event
    from chat_display_projection import display_chat_item

    public = {"provider": "DeepSeek", "count": 2, "sources": [SOURCE]}
    event = {"id": "evt1", "sequence": 0, "timestamp": "2026-01-01T00:00:00Z", "kind": "tool_result",
             "payload": {"tool": "vrcforge_web_search", "status": "completed", "webSearch": {
                 **public, "queries": ["private"], "sources": [{**SOURCE, "signature": "private"}]}}}
    owner = {"sessionId": "s", "turnId": "t", "clientTurnId": "c"}
    live = []
    publish_timeline(NS(publish=live.append), {**owner, "timelineEvent": event})
    response = {**owner, "continuationSource": "foreground_completed", "plan": {"reply": "Done."}, "timeline": [event]}
    terminal = project_runtime_turn_event(response)
    saved = display_chat_item({"id": "a", "type": "agent", "response": response}, {"id": "chat"})
    for projected in (live[0]["timelineEvent"], terminal["timeline"][0], saved["timeline"][0]):
        assert projected["payload"]["webSearch"] == public
        assert "private" not in json.dumps(projected)
