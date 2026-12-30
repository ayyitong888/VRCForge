from tests.compaction_fixture import make_compactor
from tests.runtime_model_fixture import make_runtime_model
from backend.providers.errors import RuntimePlannerProviderCancelledError
from backend.providers.errors import RuntimePlannerProviderTimeoutError
import vrchat_blendshape_agent as model_sdk
from agent_runtime_session_state import RuntimeTurnSignals
from backend.context import budget as context_budget
from copy import deepcopy
from types import SimpleNamespace
import json
import time

import pytest

from backend.host import composition as dashboard
from backend.host.gateway import AgentGateway
from backend.agent.contracts import PlannerModelResult
from test_runtime_planner_dashboard_wiring import fixture_config
from test_dashboard_server import bind_test_runtime_planner


USAGE = {"exact": True, "inputTokens": 100, "outputTokens": 10, "cacheReadTokens": 40}


def test_compaction_usage_accumulates_without_changing_main_request_window():
    from test_native_context_compaction import fixture
    usage = {}
    context_budget.record_context_usage(usage, "main request", [{"text": "history"}], USAGE)
    before = deepcopy(usage)
    _, planner, _, _ = fixture()
    with planner.turn_scope.bind({}):
        guard_before = context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, {"messages": []}, context_usage=usage)
    context_budget.record_context_usage(usage, "summary page", [], USAGE,
                                                update_window=False, phase="compaction")
    context_budget.record_context_usage(usage, "failed page", [], {},
                                                update_window=False, phase="compaction")
    assert usage["requestCount"] == 3 and usage["inputTokens"] == 200
    assert usage["cacheReadTokens"] == 80 and usage["cacheUsageComplete"] is False
    assert usage["exact"] is False and usage["lastUsageExact"] is True
    assert usage["usageByPhase"]["planner"]["requestCount"] == 1
    assert usage["usageByPhase"]["planner"]["inputTokens"] == 100
    assert usage["usageByPhase"]["compaction"]["requestCount"] == 2
    assert usage["usageByPhase"]["compaction"]["inputTokens"] == 100
    assert usage["usageByPhase"]["compaction"]["exact"] is False
    assert usage["usageByPhaseComplete"] is True
    assert usage["usageByPhaseCoveredRequestCount"] == usage["requestCount"]
    assert "cacheWriteTokens" not in usage["usageByPhase"]["planner"]
    assert "cacheWriteTokens" not in usage["usageByPhase"]["compaction"]
    for key in before:
        if key.startswith(("last", "peak", "sentHistory")):
            assert usage[key] == before[key]
    with planner.turn_scope.bind({}):
        assert context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, {"messages": []}, context_usage=usage) == guard_before


def test_old_aggregate_usage_is_marked_phase_incomplete():
    usage = {
        "requestCount": 2,
        "inputTokens": 200,
        "outputTokens": 20,
        "totalTokens": 220,
        "exact": True,
    }
    context_budget.record_context_usage(usage, "new request", [], USAGE)
    assert usage["requestCount"] == 3
    assert usage["usageByPhaseComplete"] is False
    assert usage["usageByPhaseCoveredRequestCount"] == 1


def test_phase_cache_write_explicit_zero_is_preserved():
    usage = {}
    context_budget.record_context_usage(
        usage, "zero cache write", [], {**USAGE, "cacheWriteTokens": 0}
    )
    assert usage["usageByPhase"]["planner"]["cacheWriteTokens"] == 0


def test_cache_write_accumulates_and_keeps_independent_coverage():
    usage = {}
    context_budget.record_context_usage(
        usage, "known write", [], {**USAGE, "cacheWriteTokens": 8}
    )
    assert usage["cacheWriteTokens"] == 8
    assert usage["cacheWriteUsageRequestCount"] == 1
    assert usage["cacheWriteUsageComplete"] is True
    assert usage["usageByPhase"]["planner"]["cacheWriteTokens"] == 8

    context_budget.record_context_usage(usage, "missing write", [], {})
    assert usage["cacheWriteTokens"] == 8
    assert usage["cacheWriteUsageRequestCount"] == 1
    assert usage["cacheWriteUsageComplete"] is False

    context_budget.record_context_usage(
        usage, "explicit zero write", [], {**USAGE, "cacheWriteTokens": 0}
    )
    assert usage["cacheWriteTokens"] == 8
    assert usage["cacheWriteUsageRequestCount"] == 2
    assert usage["cacheWriteUsageComplete"] is False
    assert usage["usageByPhase"]["planner"]["cacheWriteTokens"] == 8


def model_fixture(monkeypatch, request):
    model = make_runtime_model(SimpleNamespace(current_config=fixture_config))
    monkeypatch.setattr(dashboard.PROVIDER_TEXT_PROBE, "probe_settings", lambda _: SimpleNamespace(request_purpose="planner"))
    monkeypatch.setattr(model_sdk, "request_llm_plan_with_metadata", request)
    monkeypatch.setattr(RuntimeTurnSignals, "cancelled", lambda _: False)
    return model


def test_compactor_records_each_page_and_failed_attempt_without_forwarding_private_callback(monkeypatch):
    calls, receipts = [], []
    def request(settings, prompt, **kwargs):
        calls.append((settings, kwargs))
        if len(calls) == 2:
            raise RuntimeError("HTTP 503 temporary")
        return PlannerModelResult("Safe summary", usage=USAGE, finish_reason="stop")
    model = model_fixture(monkeypatch, request)
    compactor = make_compactor(SimpleNamespace(current_config=fixture_config), model, dashboard.AGENT_GATEWAY)
    result = compactor.compact(({"role": "user", "text": "字" * 3000},), {
        "targetTokens": 2000, "realContextLimit": 6000, "_recordUsage": lambda prompt, usage: receipts.append((prompt, usage))})
    assert len(receipts) == len(calls) == result["providerAttempts"] == 3
    for settings, kwargs in calls:
        assert settings.request_purpose == "summary"
        assert "_usage_callback" not in kwargs and "_deadline" not in kwargs and "_purpose" not in kwargs
    assert receipts[0][1] == USAGE and receipts[2][1] == USAGE
    assert receipts[1][1].get("exact") is not True
    assert result["completeness"]["summarizerInputComplete"] is True


def test_compaction_absolute_deadline_stops_active_worker_and_later_pages(monkeypatch):
    calls, receipts = [], []
    def request(_settings, prompt, *, cancel_event, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            return PlannerModelResult("Safe first page", usage=USAGE, finish_reason="stop")
        assert cancel_event.wait(1), "whole-compaction deadline must cancel the worker"
        raise RuntimeError("transport closed")
    model = model_fixture(monkeypatch, request)
    compactor = make_compactor(SimpleNamespace(current_config=fixture_config), model, dashboard.AGENT_GATEWAY)
    compactor.summary._TOTAL_TIMEOUT_SECONDS = 0.05
    result = compactor.compact(({"role": "user", "text": "字" * 3000},), {
        "targetTokens": 2000, "realContextLimit": 6000, "_recordUsage": lambda p, u: receipts.append(u)})
    assert len(calls) == len(receipts) == 2
    assert result["fallbackReason"] == "compaction_deadline"
    assert result["completeness"]["summarizerInputComplete"] is False
    assert model.workers.active_call_count() == 0


def test_cancel_after_receipt_preserves_known_usage(monkeypatch):
    finished, receipts = [], []
    def request(*args, **kwargs):
        finished.append(True)
        return PlannerModelResult("Safe summary", usage=USAGE, finish_reason="stop")
    model = model_fixture(monkeypatch, request)
    monkeypatch.setattr(RuntimeTurnSignals, "cancelled", lambda _: bool(finished))
    with pytest.raises(RuntimePlannerProviderCancelledError):
        model.prepare().plan("fixture", _purpose="summary", _deadline=time.monotonic() + 1,
                             _usage_callback=receipts.append)
    assert receipts == [USAGE]


def test_expired_deadline_does_not_admit_or_charge_a_provider_attempt(monkeypatch):
    receipts = []
    model = model_fixture(monkeypatch, lambda *_a, **_k: pytest.fail("expired call was admitted"))
    with pytest.raises(RuntimePlannerProviderTimeoutError) as raised:
        model.prepare().plan("fixture", _purpose="summary", _deadline=time.monotonic() - 1,
                             _usage_callback=receipts.append)
    assert raised.value.phase == "compaction"
    assert receipts == [] and model.workers.active_call_count() == 0


def test_gateway_cancel_restores_window_but_keeps_compaction_cost(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.register_tool("vrcforge_test_read", "Read fixture", "read/debug", lambda _: {"ok": True}, write=False)
    def plan(_):
        return {"text": json.dumps({"action": "skill", "skill_tool": "vrcforge_test_read", "skill_params": {}, "summary": "read"}),
                "usage": {"exact": True, "inputTokens": 18000, "outputTokens": 10, "cacheReadTokens": 0}}
    def compact(history, metadata):
        metadata["_recordUsage"]("page", USAGE)
        gateway.turns.cancellation.request_runtime_cancel({"sessionId": "billing-cancel", "clientTurnId": "billing-ui", "reason": "test"})
        return {"summary": "Safe compact summary", "providerAttempts": 1,
                "completeness": {"summarizerInputComplete": True}, "summaryDigest": "test-digest"}
    bind_test_runtime_planner(gateway, plan, compact=compact)
    response = gateway.turns.run_turn({"message": "continue", "sessionId": "billing-cancel", "clientTurnId": "billing-ui",
        "history": [{"role": "user", "text": "original"}, {"role": "agent", "text": "older reply"},
                    {"role": "user", "text": "Recent first input"}, {"role": "agent", "text": "Recent first reply"},
                    {"role": "user", "text": "Recent second input"}, {"role": "agent", "text": "Recent second reply"}],
        "_contextCompactionLimit": 20000})
    assert response["plan"]["nextStep"] == "cancelled"
    assert response["contextUsage"]["inputTokens"] == 18100
    assert response["contextUsage"]["requestCount"] == 2
    assert response["contextUsage"]["peakInputTokens"] == 18000
    phases = response["contextUsage"]["usageByPhase"]
    assert phases["planner"]["inputTokens"] == 18000
    assert phases["compaction"]["inputTokens"] == 100


def test_compaction_calibration_uses_paired_receipt_and_is_scoped_to_model_protocol(monkeypatch):
    from dataclasses import replace
    from context_compaction import estimate_compaction_prompt_tokens
    calls = []
    def request(_settings, prompt, **kwargs):
        calls.append(prompt)
        return PlannerModelResult("Safe summary", finish_reason="stop", usage={
            **USAGE, "inputTokens": estimate_compaction_prompt_tokens(prompt) * 2})
    model = model_fixture(monkeypatch, request)
    config = fixture_config()
    turn = SimpleNamespace(current_config=lambda: config)
    compactor = make_compactor(turn, model, dashboard.AGENT_GATEWAY)
    history = tuple({"role": "user", "text": "historical observation " * 100} for _ in range(30))
    metadata = {"targetTokens": 1000, "realContextLimit": 10000, "inputMode": "native"}
    first = compactor.compact(history, metadata)
    second = compactor.compact(history, metadata)
    assert first["inputEstimateRatio"] == 1
    assert second["inputEstimateRatio"] == 2
    assert second["retainedEntryCount"] < first["retainedEntryCount"]
    assert estimate_compaction_prompt_tokens(calls[-1]) * 2 <= second["requestBudgetTokens"]
    for changed in (replace(config, model="different-model"), replace(config, api_type="different-protocol")):
        turn.current_config = lambda: changed
        assert compactor.compact(history, metadata)["inputEstimateRatio"] == 1
