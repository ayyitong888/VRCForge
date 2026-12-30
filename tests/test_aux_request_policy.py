"""Physical model calls with only the remote SDK replaced."""
import json
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

import vrchat_blendshape_agent as sdk
from chatgpt_integration.adapter import CHATGPT_RESPONSES_BASE_URL, ChatGPTResponsesAdapter
from memory_review_provider import MemoryReviewProviderError, invoke_memory_provider
from provider_runtime_adapters import OpenAIResponsesAdapter
from tests.test_memory_review_provider_adapter import _dreaming_payload, _payload, _settings
from tests.test_provider_physical_usage import run


def _response(text):
    return {
        "status": "completed",
        "output": [{"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": text}]}],
        "usage": {"input_tokens": 17, "output_tokens": 5, "total_tokens": 22},
    }


def _endpoint(provider):
    return CHATGPT_RESPONSES_BASE_URL if provider == "chatgpt" else "https://offline.invalid/v1"


@pytest.mark.parametrize("provider", ["openai", "custom", "chatgpt"])
def test_memory_wire_uses_json_without_planner_tool(provider, monkeypatch):
    calls = []
    candidate = {"kind": "preference", "text": "Use concise answers.", "sourceIds": ["source-a"]}

    def create(**kwargs):
        calls.append(kwargs)
        response = _response(json.dumps({"candidates": [candidate]}))
        return iter([{"type": "response.completed", "response": response}]) if kwargs.get("stream") else response

    client = SimpleNamespace(responses=SimpleNamespace(create=create), close=lambda: None)
    monkeypatch.setattr(ChatGPTResponsesAdapter, "_client", lambda self: (client, None))
    monkeypatch.setattr(OpenAIResponsesAdapter, "_client", lambda self, **kwargs: client)
    settings = replace(_settings(), llm_provider=provider, llm_base_url=_endpoint(provider), llm_api_type="responses")
    result = invoke_memory_provider(settings, _payload(), token_cap=432)
    assert result["candidates"] == [candidate]
    payload, = calls
    assert "tools" not in payload and "tool_choice" not in payload
    if provider == "chatgpt":
        assert "max_output_tokens" not in payload
    else:
        assert payload["max_output_tokens"] == 432
    assert payload["text"]["format"]["type"] == "json_object"
    assert "Memory Review" in payload["instructions"]
    assert settings.request_purpose == "planner"


@pytest.mark.parametrize("provider", ["openai", "custom", "chatgpt"])
def test_summary_and_legacy_planner_with_same_prompt_and_deadline(run, monkeypatch, provider):
    run.config = replace(run.config, provider=provider, api_type="responses", base_url=_endpoint(provider))
    client = SimpleNamespace(responses=SimpleNamespace(create=lambda **kw: run.calls.append(kw) or run.respond()),
                             close=lambda: None)
    monkeypatch.setattr(OpenAIResponsesAdapter, "_client", lambda self, **kwargs: client)
    run.respond = lambda: iter([{"type": "response.completed", "response": _response("完整交接")}])
    deadline = time.monotonic() + 60
    result = run.model.plan("same prompt", _purpose="summary", _deadline=deadline, _usage_callback=run.receipts.append)
    assert (result.text, result.finish_reason) == ("完整交接", "stop")
    assert run.receipts == [dict(result.usage)] and result.usage["outputTokens"] == 5
    run.model.plan("same prompt", _deadline=deadline)
    summary, planner = run.calls
    assert "tools" not in summary and "text" not in summary
    assert sdk.DEFAULT_LLM_SYSTEM_INSTRUCTION not in summary["instructions"]
    assert "vrcforge_plan_action" in json.dumps(planner["tools"])
    assert planner["instructions"] == sdk.DEFAULT_LLM_SYSTEM_INSTRUCTION
    assert [row["runtimePhase"] for row in run.ledger.read_rows()] == ["compaction", "planner"]


@pytest.mark.parametrize("reason", ["length", "stop", ""])
def test_worker_preserves_non_native_finish_reason(run, monkeypatch, reason):
    def request(settings, prompt, **kwargs):
        return sdk.LlmPlanResponse("A 已完成，B 和", {}, usage={"outputTokens": 5}, finish_reason=reason,
                                   truncation={"maxOutputTokens": 5} if reason == "length" else {})

    monkeypatch.setattr(sdk, "request_llm_plan_with_metadata", request)
    monkeypatch.setattr(run.model.workers.catalog, "resolve_output_limit", lambda config: 4096, raising=False)
    result = run.model.plan("same prompt", _deadline=time.monotonic() + 60)
    assert result.finish_reason == reason


@pytest.mark.parametrize(("payload", "body"), [
    (_payload(), {"candidates": []}),
    ({"schema": "vrcforge.automatic_memory_request.v1", "tools": [], "phase": "extract", "input": {}},
     {"summary": "complete"}),
    ({"schema": "vrcforge.automatic_memory_request.v1", "tools": [], "phase": "consolidate", "input": {"scope": "user"}},
     {"summary": "complete", "sourceIds": ["s"]}),
    ({"schema": "vrcforge.automatic_memory_request.v1", "tools": [], "phase": "extract",
      "input": {"sourceType": "investigation_record"}}, {"experience": None}),
    (_dreaming_payload(), {"duplicateGroups": []}),
    (_dreaming_payload(review=True), {"duplicateGroups": []}),
    ({"schema": "vrcforge.memory_dreaming_method_plan_request.v1", "tools": [], "phase": "organize",
      "cases": [{"case": "case1"}, {"case": "case2"}]}, {"methods": []}),
    ({"schema": "vrcforge.memory_dreaming_method_review_request.v1", "tools": [], "phase": "review",
      "cases": [{"case": "case1"}, {"case": "case2"}], "proposal": []}, {"methods": []}),
])
def test_memory_accepts_only_complete_matching_json(payload, body):
    seen = []

    def invoke(reason, output):
        def request(settings, prompt):
            seen.append(settings)
            return sdk.LlmPlanResponse(json.dumps(output), {}, finish_reason=reason)
        return invoke_memory_provider(_settings(), payload, token_cap=512, request=request)

    assert invoke("stop", body) == {**body, "usage": {}}
    for reason in ("length", "", "tool_calls"):
        with pytest.raises(MemoryReviewProviderError):
            invoke(reason, body)
    with pytest.raises(MemoryReviewProviderError):
        invoke("stop", {"action": "reply", "reply": json.dumps(body)})
    assert all(settings.request_purpose == "memory" for settings in seen)

@pytest.mark.parametrize("text", [
    '{"candidates":[{"action":"enter_execution"}]}',
    '{"candidates":[{"kind":"fact","text":"ok","sourceIds":["source-a"],"action":"reply"}]}',
    '{"candidates":[null]}',
    '{"candidates":[{"kind":"fact","text":"ok","sourceIds":"source-a"}]}',
    '{"candidates":[{"kind":"fact","text":"ok","sourceIds":["source-a"],"confidenceFactors":false}]}',
    '{"candidates":[{"action":"enter_execution"}],"candidates":[]}',
])
def test_malformed_candidate_is_not_a_memory_result(text):
    with pytest.raises(MemoryReviewProviderError):
        invoke_memory_provider(
            _settings(), _payload(), token_cap=512,
            request=lambda *_: sdk.LlmPlanResponse(text, {}, finish_reason="stop"),
        )

@pytest.mark.parametrize(("phase", "inputs", "body"), [
    ("consolidate", {"scope": "user"}, {"summary": "text", "sourceIds": "id"}),
    ("extract", {"sourceType": "investigation_record"}, {"experience": {"action": "reply"}}),
])
def test_automatic_memory_rejects_mismatched_fields(phase, inputs, body):
    payload = {"schema": "vrcforge.automatic_memory_request.v1", "tools": [], "phase": phase, "input": inputs}
    with pytest.raises(MemoryReviewProviderError):
        invoke_memory_provider(
            _settings(), payload, token_cap=512,
            request=lambda *_: sdk.LlmPlanResponse(json.dumps(body), {}, finish_reason="stop"),
        )
