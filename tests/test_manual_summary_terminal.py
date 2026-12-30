import json

import pytest

import vrchat_blendshape_agent as model_sdk
from backend.host import composition
from backend.providers.configuration_service import ProviderApiConfig
from backend.transport.http import turns
from dashboard_api_models import AgentCompactRequest


@pytest.mark.parametrize(("finish_reason", "failure"), [
    ("length", "output_truncated"),
    ("", "missing_finish_reason"),
    ("stop", None),
])
def test_manual_summary_requires_terminal_even_for_valid_graph(monkeypatch, finish_reason, failure):
    settings = composition.PROVIDER_TEXT_PROBE.probe_settings(
        ProviderApiConfig("openai", "offline", "https://example.invalid", "fixture", "responses")
    )
    monkeypatch.setattr(turns.manual_compaction, "settings", lambda: settings)
    purposes = []

    def respond(config, prompt):
        purposes.append(getattr(config, "request_purpose", "planner"))
        return model_sdk.LlmPlanResponse(
            text=json.dumps({"nodes": {"remaining": {
                "kind": "task", "status": "pending", "text": "Review B and C",
                "evidence": [{"type": "message", "id": "goal-source"}],
            }}}),
            reasoning={}, finish_reason=finish_reason,
            usage={"exact": True, "inputTokens": 120, "outputTokens": 8},
        )

    monkeypatch.setattr(model_sdk, "request_llm_plan_with_metadata", respond)
    result = turns.app_agent_compact(AgentCompactRequest(history=[
        {"role": "user", "messageId": "goal-source", "text": "Review A, B and C."},
        {"role": "assistant", "text": "A 已完成，B 和 C 待做。"},
    ], realContextLimit=128000))
    usage = result["providerUsage"]
    assert usage["requestCount"] == result["providerAttempts"] == len(purposes) > 0
    assert usage["exact"] and usage["totalTokens"] == 128 * len(purposes)
    if failure:
        assert not result["ok"] and result["fidelity"] == "fallback"
        assert result["fallbackReason"] == failure
        assert result["summary"] == result["recovery"]["summary"] == ""
    else:
        assert result["ok"] and result["fidelity"] == "full"
        assert json.loads(result["summary"])["nodes"]["remaining"]["text"] == "Review B and C"
    assert purposes == ["summary"] * len(purposes)
    assert settings.request_purpose == "planner"
