from backend.providers.turn_model import RuntimePlannerProviderTurnBinding
from backend.context import budget as context_budget
from unittest.mock import patch

import pytest

from backend.host import composition
from backend.providers.configuration_service import ProviderApiConfig
from backend.agent.planner import RuntimePlannerService


@pytest.mark.parametrize("requested, expected", [(None, 500_000), (800_000, 500_000), (250_000, 500_000)])
def test_continuation_uses_host_model_capacity_when_client_limit_missing(requested, expected):
    # A saved question may predate frontend model discovery. It must still
    # participate in the same backend pre-sampling guard as ordinary turns.
    config = ProviderApiConfig(provider="chatgpt", api_key="fixture-account", model="gpt-6.1-sol", base_url="")
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    request = {"provider": config.provider, "model": config.model, "_requestedContextLimit": requested}
    planner = RuntimePlannerService(catalog=None, desktop=None, turn=binding)
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config), patch.object(
        composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=500_000, create=True,
    ):
        with planner.turn_scope.bind(request) as metadata:
            assert metadata.verified_context_limit == expected
            guard = context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, {"instructions": "", "messages": [], "tools": []}, context_usage={
                "lastInputTokens": 558_025, "lastPromptEstimatedTokens": 1, "lastUsageExact": True,
            })
            assert guard is not None
            assert guard["contextLimit"] == expected
            assert guard["blocked"] is True


def test_unmatched_client_limit_does_not_override_host_capacity():
    config = ProviderApiConfig(provider="custom", api_key="fixture", model="fixture-model", base_url="")
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config), patch.object(
        composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=128_000, create=True,
    ):
        with binding.bind({"_requestedContextLimit": 1_000_000}) as metadata:
            assert metadata.verified_context_limit == 128_000


def test_missing_client_limit_compacts_before_first_native_request_and_keeps_user_message():
    from tests.test_native_context_compaction import Compactor, compaction_limit_with_headroom, fixture

    compactor = Compactor()
    state, planner, model, turn = fixture(compactor, current="Keep the accepted model unchanged.")
    planner.turn_scope.binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = ProviderApiConfig(provider="custom", api_key="fixture", model="fixture-model", base_url="")
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config), patch.object(
        composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", return_value=compaction_limit_with_headroom(8_000),
    ):
        with planner.turn_scope.bind({"provider": config.provider, "model": config.model, "_requestedContextLimit": None}):
            result = planner.plan_agent_turn("Keep the accepted model unchanged.", {}, {}, native_turn=turn, context_usage={})
    assert result["nextStep"] == "done"
    assert len(compactor.calls) == 1
    assert len(model.requests) == 1
    assert turn.compaction["applied"] is True
    messages = [m["content"] for m in model.requests[0]["messages"] if m["role"] == "user"]
    assert messages.count("[User message ui-current]\nKeep the accepted model unchanged.") == 1
    assert turn.snapshot()["messages"][turn.snapshot()["activeTurnStart"]]["content"] == "Keep the accepted model unchanged."
