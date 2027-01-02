from __future__ import annotations
from backend.compaction import summary as compaction_summary
from tests.compaction_fixture import make_compactor
from backend.providers.turn_model import RuntimePlannerProviderTurnBinding
from backend.agent.failures import provider_retry_reason
from tests.runtime_model_fixture import make_runtime_model
from backend.providers.errors import RuntimePlannerProviderCancelledError
from backend.providers.errors import RuntimePlannerProviderTimeoutError
import vrchat_blendshape_agent as model_sdk
from agent_runtime_session_state import RuntimeTurnSignals
from backend.context import assembly as context_assembly
from backend.context import observations
from backend.context import prompt as legacy_prompt
from backend.context.observations import RuntimePlannerDesktopObservation
from backend.external.catalog import EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES
from backend.tools import scoped_catalog
from backend.tools.contracts import RUNTIME_BLOCKED_SKILLS
from backend.tools.contracts import WRAPPER_ONLY_WRITE_TARGETS

from backend.unity import job_status

from dataclasses import replace
from types import SimpleNamespace
import threading
import time
from unittest.mock import patch

import pytest
from test_runtime_planner_service import service

from backend.common.values import McpResult
from backend.host import composition
from backend.agent.planner import RuntimePlannerService
from agent_task_loop import AgentTaskLoop
from backend.providers.configuration_service import ProviderApiConfig
from provider_request_ledger import ProviderRequestLedger
from responses_native_protocol import parse_native_response, stream_response
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, EXPOSURE_LAYER_PLANNING
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.contracts import PlannerModelResult
from profiled_tool_registry import CapabilityProfile
from vrchat_blendshape_agent import LlmPlanResponse


@pytest.fixture(autouse=True)
def offline_model_capacity(monkeypatch):
    # These wiring tests stub model transport; catalog transport is independent
    # and is exercised in test_provider_model_catalog_service.
    monkeypatch.setattr(composition.PROVIDER_MODEL_CATALOG, "resolve_context_limit", lambda config, **kwargs: None)


def test_real_compile_mcp_result_exposes_typed_diagnostic_to_next_planner_turn():
    diagnostic = {"file": "Assets/VRCForge/Editor/UserToolCommands.cs", "line": 183,
                  "column": 53, "message": "CS0117: 'VRCForgeToolRegistry' does not contain a definition for 'Describe'",
                  "severity": "error", "privateDump": "hidden-diagnostic-dump"}
    snapshot = {"ok": True, "isCompiling": False, "captureComplete": True,
                "errorCount": 1, "warningCount": 0, "errors": [diagnostic], "warnings": []}
    core = McpResult(exit_code=0, stdout="opaque-wire-output-must-stay-hidden", stderr="", payload={
        "structuredContent": {"success": True, "data": snapshot}, "isError": False,
    })
    with patch.object(job_status, "load_dashboard_settings", return_value=SimpleNamespace()), patch.object(
        job_status, "invoke_unity_mcp", return_value=core,
    ):
        result = job_status.read_agent_compile_errors({"maxErrors": 20})
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, service().projection, {
        "tool": "vrcforge_get_compile_errors", "status": "executed", "result": result,
    })
    assert "CS0117" in observation and "Describe" in observation
    assert "UserToolCommands.cs" in observation and '"line":183' in observation
    assert '"authority":"untrusted_tool_output"' in observation
    assert "opaque-wire-output" not in observation and "hidden-diagnostic-dump" not in observation
    assert result == snapshot


def fixture_config() -> ProviderApiConfig:
    return ProviderApiConfig(
        provider="custom",
        api_key="fixture-secret-key",
        base_url="http://127.0.0.1:11434/v1",
        model="fixture-model",
        api_type="chat_completions",
        thinking_level="medium",
    )


def test_direct_asset_query_validation_does_not_wait_for_installed_skill_files(monkeypatch):
    def unexpected_read(*args, **kwargs):
        pytest.fail("An already selected Unity tool only needs its registered schema")

    monkeypatch.setattr(type(composition.AGENT_GATEWAY.skills), "build_skill_registry", unexpected_read)
    args = {"projectPath": "Example", "query": "City_Noir", "typeName": "Prefab", "folder": "Assets", "limit": 50}
    planner = composition.AGENT_GATEWAY.turns.runtime_planner
    assert planner.validate_tool_arguments("unity_find_assets", args, exposure_layer="execution")["ok"]
    assert not planner.validate_tool_arguments("unity_find_assets", {"unknown": True}, exposure_layer="execution")["ok"]


def test_queued_asset_queries_route_without_reading_installed_skills(monkeypatch):
    import json
    from tests.native_planner_fixture import make_native_planner_turn

    def unexpected_read(*args, **kwargs):
        pytest.fail("Queued direct calls must not rebuild the installed Skill catalogue")

    monkeypatch.setattr(type(composition.AGENT_GATEWAY.skills), "build_skill_registry", unexpected_read)
    planner = RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(), desktop=None, model=object())
    turn = make_native_planner_turn(planner, "Find the two assets")
    args = {"query": "City_Noir", "typeName": "Prefab", "folder": "Assets", "limit": 50}
    calls = [
        {"id": "first", "type": "function", "function": {"name": "call_tool", "arguments": json.dumps({
            "tool": "unity_find_assets", "arguments": args})}},
        {"id": "next", "type": "function", "function": {"name": "unity_find_assets", "arguments": json.dumps({
            **args, "query": "MellowKnit"})}},
    ]
    turn.admit({"role": "assistant", "tool_calls": calls}, tool_names={"call_tool", "unity_find_assets"})
    result = planner._llm_plan_agent_turn("", {}, [], exposure_layer="execution", native_turn=turn)
    assert result["skillTool"] == "vrcforge_find_assets"
    assert result["skillParams"] == args
    assert turn._queued_failure_scopes["next"] == "project_read"


def test_queued_mixed_batch_rechecks_installed_skill_and_original_admission(monkeypatch):
    import json
    from tests.native_planner_fixture import make_native_planner_turn

    guide = "my-outfit-guide"
    row = {"name": guide, "source": "user", "skillType": "package", "enabled": True}
    monkeypatch.setattr(type(composition.AGENT_GATEWAY.skills), "build_skill_registry",
                        lambda *a, **kw: {"skills": [row.copy()]})
    planner = RuntimePlannerService(catalog=composition.create_runtime_planner_catalog(), desktop=None, model=object())
    def route(names, admitted):
        turn = make_native_planner_turn(planner, "Read the selected items")
        calls = [{"id": name, "type": "function", "function": {"name": "call_tool",
                  "arguments": json.dumps({"tool": name, "arguments": {"name": guide} if name == "activate_skill" else {}})}} for name in names]
        turn.admit({"role": "assistant", "tool_calls": calls}, tool_names={"call_tool", *admitted})
        plan = planner._llm_plan_agent_turn("", {}, [], exposure_layer="execution", native_turn=turn)
        return plan, turn

    mixed = ["unity_find_assets", "activate_skill"]
    plan, turn = route(mixed, mixed)
    assert plan["skillTool"] == "vrcforge_find_assets"
    assert turn._queued_failure_scopes["activate_skill"] == ""
    assert route(["activate_skill"], ["activate_skill"])[0]["skillTool"] == guide
    assert not route(["activate_skill"], [])[0]["skillNeeded"]
    row["enabled"] = False
    assert not route(["activate_skill"], ["activate_skill"])[0]["skillNeeded"]


def test_compaction_provider_activity_keeps_its_phase_before_the_next_model_request():
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    context = {"sessionId": "timed-session", "turnId": "timed-turn", "clientTurnId": "timed-client"}
    events = []
    telegram_phases = []

    def request(_settings, _prompt, *, stream_activity_callback, **_kwargs):
        stream_activity_callback({"kind": "reasoning_activity"})
        return LlmPlanResponse(text="fixture reply", usage={}, reasoning={}, finish_reason="stop")

    composition.AGENT_GATEWAY.runtime_sessions.set_stream_context(context)
    try:
        with (
            patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=fixture_config()),
            patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()),
            patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request) as provider,
            patch.object(composition.EVENT_BUS, "broadcast_from_sync", side_effect=lambda kind, payload: events.append((kind, payload))),
            patch.object(composition.RUNTIME_STATUS, "observe_phase",
                         side_effect=lambda payload: telegram_phases.append(payload["phase"])),
            binding.bind({}),
        ):
            summary = model.prepare().plan("summarize", _purpose="summary", _deadline=time.monotonic() + 120)
            assert summary.finish_reason == "stop"
            with patch.object(composition.PROVIDER_TEXT_PROBE, "probe", return_value="allow"):
                model.prepare().review("review")
            for _ in range(2):
                model.plan_native({"instructions": "continue", "messages": [], "tools": []})
        assert provider.call_count == 3
        assert telegram_phases == ["waiting_for_model", "waiting_for_model"]
        assert [event for event, _ in events] == ["agentRuntimeDelta"] * 6
        assert [payload for _, payload in events] == [
            {**context, "phase": phase, "providerRequestIndex": index, **marker}
            for index, phase in [(1, "compacting_context"), (2, "waiting_for_model"), (3, "waiting_for_model")]
            for marker in ([{}, {"activity": True}] if index == 1
                           else [{"providerRequestStarted": True}, {"activity": True}])
        ]
    finally:
        model.workers.shutdown()
        composition.AGENT_GATEWAY.runtime_sessions.clear_stream_context()


@pytest.mark.parametrize("runtime_tail", [[], [{"role": "system", "content": 'Current runtime state (data): {"modelTurnBudget":{"maxModelTurns":36,"modelTurnsUsed":2,"remainingModelTurns":34}}'}]])
@pytest.mark.parametrize("provider", ["custom", "chatgpt"])
def test_native_model_reuses_provider_owner_and_keeps_replay_out_of_ui(runtime_tail, provider):
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    receipt = {"role": "assistant", "content": None, "reasoning_content": "synthetic-private-replay",
               "tool_calls": [{"id": "call-native", "type": "function",
                               "function": {"name": "read_file", "arguments": "{}"}}]}
    calls, events = [], []

    def request(_settings, _prompt, **kwargs):
        calls.append((_prompt, kwargs))
        kwargs["stream_activity_callback"]({"kind": "tool_call_activity"})
        return LlmPlanResponse("", {}, assistant_message=receipt, finish_reason="tool_calls")

    context = {"sessionId": "native-owner", "turnId": "turn-native", "clientTurnId": "client-native"}
    composition.AGENT_GATEWAY.runtime_sessions.set_stream_context(context)
    try:
        with (patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=replace(fixture_config(), provider=provider)),
              patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()),
              patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request),
              patch.object(composition.EVENT_BUS, "broadcast_from_sync", side_effect=lambda kind, payload: events.append(payload))):
            with binding.bind({}):
                result = model.plan_native({"instructions": "short policy", "messages": [{"role": "user", "content": "read"}, *runtime_tail], "tools": []})
        assert calls[0][1]["native_messages"] == [{"role": "system", "content": "short policy"}, {"role": "user", "content": "read"}, *runtime_tail]
        assert calls[0][1]["native_tools"] == []
        assert calls[0][1].get("session_id") == (context["sessionId"] if provider == "chatgpt" else None)
        assert result.assistant_message == receipt
        assert result.finish_reason == "tool_calls"
        assert model.workers.active_call_count() == 0
        assert "synthetic-private-replay" not in repr(events)
        assert "synthetic-private-replay" not in repr(result)
    finally:
        composition.AGENT_GATEWAY.runtime_sessions.clear_stream_context()


def test_provider_receipts_keep_unique_indices_when_first_usage_is_missing():
    from provider_request_metrics import RequestMetrics
    from native_request_composition import attach_native_request_composition

    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    records = []
    calls = []

    def request(_settings, prompt, *, stream_activity_callback, **_kwargs):
        calls.append(prompt)
        receipt = RequestMetrics(stream_activity_callback, {"input": [], "model": "fixture"})
        receipt.finish({}, success=len(calls) > 1, error="fixture" if len(calls) == 1 else "")
        if len(calls) == 1:
            raise RuntimeError("fixture failed without usage")
        return LlmPlanResponse(text="ok", reasoning={}, usage={}, finish_reason="stop")

    context = {"sessionId": "index-session", "turnId": "index-turn", "clientTurnId": "index-client"}
    composition.AGENT_GATEWAY.runtime_sessions.set_stream_context(context)
    try:
        with (patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=fixture_config()),
              patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()),
              patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request),
              patch.object(type(composition.AGENT_GATEWAY.runtime_runs), "append", side_effect=records.append),
              patch.object(composition.EVENT_BUS, "broadcast_from_sync")):
            with binding.bind({}):
                with pytest.raises(RuntimeError, match="fixture failed"):
                    model.plan("first")
                model.plan_native(attach_native_request_composition({
                    "instructions": "private-composition-text", "messages": [], "tools": []}))
                model.prepare().plan("compact", _purpose="summary", _deadline=time.monotonic() + 30)
        assert [r["requestIndex"] for r in records] == [1, 1, 2, 2, 3, 3]
        assert [r["phase"] for r in records] == ["planner"] * 2 + ["native"] * 2 + ["compaction"] * 2
        assert records[2]["metrics"]["nativeComposition"]["instructions"]["chars"] == len("private-composition-text")
        assert "nativeComposition" not in records[3]["metrics"]
        assert "private-composition-text" not in repr(records)
        assert all(all(r[k] == v for k, v in context.items()) for r in records)
        assert records[1]["metrics"]["usagePresent"] is False
        assert records[0]["metrics"]["requestId"] == records[1]["metrics"]["requestId"]
        assert records[0]["metrics"]["requestId"] != records[2]["metrics"]["requestId"]
    finally:
        model.workers.shutdown()
        composition.AGENT_GATEWAY.runtime_sessions.clear_stream_context()


def test_native_planner_leaf_writes_joinable_rows_for_write_and_scan_mock_transport(tmp_path, monkeypatch):
    """The real dashboard leaf must pass its durable ledger into native transport."""
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    context = {
        "sessionId": "native-ledger-session",
        "turnId": "native-ledger-turn",
        "clientTurnId": "native-ledger-task",
    }
    responses = [
        {
            "id": "resp-native-ledger-write",
            "status": "completed",
            "model": "fixture-model",
            "output": [{
                "id": "fc-native-ledger-write",
                "type": "function_call",
                "call_id": "call-native-ledger-write",
                "name": "call_tool",
                "namespace": "vrcforge",
                "arguments": '{"tool":"vrcforge_manage_fx_animator","arguments":{"secret":"drop"}}',
            }],
            "usage": {"input_tokens": 12, "output_tokens": 4, "total_tokens": 16,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        },
        {
            "id": "resp-native-ledger-scan",
            "status": "completed",
            "model": "fixture-model",
            "output": [{
                "id": "fc-native-ledger-scan",
                "type": "function_call",
                "call_id": "call-native-ledger-scan",
                "name": "call_tool",
                "namespace": "vrcforge",
                "arguments": '{"tool":"vrcforge_scan_fx_animator","arguments":{"secret":"drop"}}',
            }],
            "usage": {"input_tokens": 8, "output_tokens": 3, "total_tokens": 11,
                      "input_tokens_details": {"cached_tokens": 0},
                      "output_tokens_details": {"reasoning_tokens": 0}},
        },
    ]

    class FakeClient:
        def __init__(self, response):
            self.responses = SimpleNamespace(
                create=lambda **_payload: iter([{"type": "response.completed", "response": response}])
            )
            self.closed = 0

        def close(self):
            self.closed += 1

    def request(_settings, _prompt, **kwargs):
        response = responses.pop(0)
        raw = stream_response(
            FakeClient(response),
            {"model": "fixture-model", "input": [], "tools": kwargs["native_tools"]},
            kwargs["cancel_event"],
            kwargs["stream_callback"],
            kwargs["stream_activity_callback"],
            error_factory=lambda message, _response: RuntimeError(message),
            provider_label="Fixture Responses",
            request_observer=kwargs["stream_activity_callback"],
        )
        native = parse_native_response(raw, kwargs["native_tools"], namespace="vrcforge")
        return LlmPlanResponse(
            text=native.text,
            reasoning={},
            usage=native.usage,
            assistant_message=native.assistant_message,
            finish_reason=native.finish_reason,
        )

    native_request = {
        "instructions": "short policy",
        "messages": [{"role": "user", "content": "capture"}],
        "tools": [{
            "type": "function",
            "function": {"name": "call_tool", "parameters": {}},
        }],
        "_diagnosticComposition": {"instructions": {"chars": 12}},
        "_requestMetadata": {"toolMetadata": {
            "vrcforge_manage_fx_animator": {"permission": "Write", "effect": "write"},
            "vrcforge_scan_fx_animator": {"permission": "ReadOnly", "effect": "read"},
        }},
        "_approvalTaskContext": {
            "firstApprovalRequestOrdinal": 1,
            "firstApprovalRequestIds": ["approval-physical-1"],
        },
    }
    monkeypatch.setattr(composition.AGENT_GATEWAY.audit, "path", tmp_path / "approvals.jsonl")
    composition.AGENT_GATEWAY.runtime_sessions.set_stream_context(context)
    try:
        with (
            patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=fixture_config()),
            patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()),
            patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request),
            patch.object(composition.EVENT_BUS, "broadcast_from_sync"),
        ):
            with binding.bind({}):
                results = [model.plan_native(native_request), model.plan_native(native_request)]
        assert all(result.finish_reason == "tool_calls" for result in results)
        rows = ProviderRequestLedger(tmp_path / "provider-requests.jsonl").read_rows()
        assert len(rows) == 2
        write_row, scan_row = rows
        assert write_row["providerRequestId"] == "resp-native-ledger-write"
        assert write_row["localDispatchId"] and write_row["localDispatchId"] != write_row["providerRequestId"]
        assert write_row["sessionId"] == context["sessionId"]
        assert write_row["turnId"] == context["turnId"]
        assert write_row["taskId"] == context["clientTurnId"]
        assert write_row["requestOrdinal"] == 1
        assert write_row["firstApprovalRequestOrdinal"] == 1
        assert write_row["firstApprovalRequestIds"] == ["approval-physical-1"]
        assert write_row["toolCalls"] == [{
            "id": "call-native-ledger-write",
            "name": "vrcforge_manage_fx_animator",
            "permission": "Write",
            "effect": "write",
        }]
        assert write_row["phases"] == ["审批"]
        assert write_row["tokenUsage"]["cacheReadTokens"] == 0
        assert write_row["tokenUsage"]["reasoningTokens"] == 0
        assert scan_row["providerRequestId"] == "resp-native-ledger-scan"
        assert scan_row["requestOrdinal"] == 2
        assert scan_row["toolCalls"] == [{
            "id": "call-native-ledger-scan",
            "name": "vrcforge_scan_fx_animator",
            "permission": "ReadOnly",
            "effect": "read",
        }]
        assert scan_row["phases"] == ["预览"]
        assert "secret" not in repr(rows)
    finally:
        model.workers.shutdown()
        composition.AGENT_GATEWAY.runtime_sessions.clear_stream_context()


def test_provider_turn_binding_uses_frozen_native_route():
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = fixture_config()
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config):
        with binding.bind({"native_binding": "client-forged", "api_type": "responses"}) as metadata:
            assert metadata.native_binding == config.native_binding()
    automatic = replace(config, api_type="auto")
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=automatic):
        with binding.bind({}) as metadata:
            assert metadata.native_binding == automatic.native_binding()
            assert metadata.native_binding
    non_native = replace(config, api_type=None)
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=non_native):
        with binding.bind({}) as metadata:
            assert metadata.native_binding == ""


def test_runtime_catalog_reads_one_config_snapshot_per_turn_and_keeps_planning_read_only(monkeypatch):
    gateway = composition.AGENT_GATEWAY
    original_ensure_config = gateway.external_config.ensure_config
    config = original_ensure_config()
    config_reads = 0

    def current_config():
        nonlocal config_reads
        config_reads += 1
        return config

    monkeypatch.setattr(gateway.external_config, "ensure_config", current_config)
    catalog = composition.create_runtime_planner_catalog()

    first = catalog.read(EXPOSURE_LAYER_EXECUTION)
    first_read_count = config_reads
    assert first_read_count == 1
    assert any(tool.write for tool in first.visible_tools)

    second = catalog.read(EXPOSURE_LAYER_PLANNING)
    assert config_reads == first_read_count + 1
    assert not any(tool.write for tool in second.visible_tools)


@pytest.mark.parametrize("second_outcome", ["reply", "failed", "cancelled"])
def test_each_model_call_starts_a_fresh_stream_boundary_even_for_format_retry(second_outcome):
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    calls = []
    events = []

    def request(_settings, _prompt, *, stream_callback, **_kwargs):
        calls.append(_prompt)
        if len(calls) == 2 and second_outcome != "reply":
            error = (RuntimePlannerProviderCancelledError
                     if second_outcome == "cancelled" else RuntimeError)
            raise error("fixture stopped")
        text = '{"reply":"first invalid draft"' if len(calls) == 1 else '{"action":"reply","reply":"corrected reply"}'
        stream_callback(text)
        return LlmPlanResponse(text=text, reasoning={}, usage={})

    context = {"sessionId": "stream-boundary", "turnId": "turn-boundary", "clientTurnId": "client-boundary"}
    composition.AGENT_GATEWAY.runtime_sessions.set_stream_context(context)
    try:
        with (patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=fixture_config()),
              patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()),
              patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request),
              patch.object(composition.EVENT_BUS, "broadcast_from_sync", side_effect=lambda kind, payload: events.append((kind, payload)))):
            with binding.bind({}):
                model.plan("first")
                if second_outcome == "reply":
                    model.plan("format correction")
                else:
                    with pytest.raises(RuntimeError, match="fixture stopped"):
                        model.plan("format correction")
        phases = [payload.get("phase") or "done" for kind, payload in events if kind == "agentRuntimeDelta"]
        expected = ["waiting_for_model", "waiting_for_model"]
        assert phases == expected
        assert all(payload["clientTurnId"] == context["clientTurnId"] for _, payload in events)
        assert model.workers.active_call_count() == 0
        assert "fixture-secret-key" not in repr(events)
    finally:
        model.workers.shutdown()
        composition.AGENT_GATEWAY.runtime_sessions.clear_stream_context()


@pytest.mark.parametrize("first_response", [
    '{"action":"reply","reply":"discarded draft\ninvalid JSON"}',
    '{"reply":"discarded draft"}',
    None,
])
def test_planner_format_validation_never_publishes_attempt_as_assistant_body(first_response):
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    final = '{"action":"reply","reply":"accepted answer"}'
    responses = iter([first_response, final] if first_response else [final])
    prompts, events = [], []

    def request(_settings, prompt, *, stream_callback, **_kwargs):
        prompts.append(prompt)
        text = next(responses)
        stream_callback(text)
        return LlmPlanResponse(text=text, reasoning={}, usage={})

    composition.AGENT_GATEWAY.runtime_sessions.set_stream_context({"clientTurnId": "format-publication"})
    try:
        with (patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=fixture_config()),
              patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()),
              patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request),
              patch.object(composition.EVENT_BUS, "broadcast_from_sync", side_effect=lambda kind, payload: events.append(payload))):
            with binding.bind({}):
                plan = service(model=model)._llm_plan_agent_turn("hello", {}, [])
        assert plan["reply"] == "accepted answer"
        assert len(prompts) == (2 if first_response else 1)
        if first_response:
            assert plan["formatCorrection"]["parseRecovered"] is True
        # The real parser validates/retries; only the runtime's accepted timeline
        # may publish a body, after its separate completion-evidence gate too.
        assert all("textDelta" not in event and not event.get("done") for event in events)
        assert "discarded draft" not in repr(events)
        assert '"action"' not in repr(events)
    finally:
        model.workers.shutdown()
        composition.AGENT_GATEWAY.runtime_sessions.clear_stream_context()


def test_internal_tool_index_lists_only_tools_visible_in_the_requested_planner_layer() -> None:
    visible = PlannerTool(
        name="unity_status",
        runtime_name="vrcforge_unity_status",
        description="Inspect Unity status.",
        category="read/debug",
        block="diagnostics_build/compile_logs",
        write=False,
    )
    snapshot = PlannerCatalogSnapshot(
        visible_tools=(visible,),
        routable_tools=(
            visible,
            PlannerTool(
                name="unity_get_compile_errors",
                runtime_name="vrcforge_get_compile_errors",
                description="Unavailable in this layer.",
                category="read/debug",
                block="diagnostics_build/compile_logs",
                write=False,
            ),
        ),
    )

    with patch.object(
        scoped_catalog.RuntimePlannerCatalog,
        "read",
        return_value=snapshot,
    ) as read:
        inventory = composition.INTERNAL_TOOL_BLOCKS.inventory(
            {
                "sessionId": "index-layer-test",
                "block": "diagnostics",
                "exposureLayer": EXPOSURE_LAYER_PLANNING,
                "projectContextActive": False,
            }
        )

    assert inventory["tree"]["name"] == "diagnostics_build/compile_logs"
    assert [item["name"] for item in inventory["tree"]["tools"]] == ["unity_status"]
    read.assert_called_once_with(
        EXPOSURE_LAYER_PLANNING,
        project_context_active=False,
    )


def test_binding_changes_selection_at_request_boundary_and_resets_in_finally() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = fixture_config()

    with patch.object(
        composition.PROVIDER_CONFIGURATION,
        "current_api_config",
        return_value=config,
    ) as current_api_config:
        with pytest.raises(RuntimeError, match="stop"):
            with binding.bind(
                {
                    "provider": "custom",
                    "model": "fixture-model",
                    "_requestedContextLimit": 64_000,
                }
            ) as metadata:
                assert metadata.verified_context_limit is None
                assert metadata.planner_label.endswith("fixture-model")
                assert "fixture-secret-key" not in repr(metadata)
                assert binding.current_config() is config
                changed = replace(config, model="changed", thinking_level="high")
                current_api_config.return_value = changed
                assert binding.current_config() is config
                refreshed = binding.refresh_request()
                assert refreshed.model == "changed" and refreshed.thinking_level == "high"
                assert binding.current_config() is changed
                raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="not bound"):
        binding.current_config()


def test_pinned_sub_agent_route_survives_global_refresh() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    original = fixture_config()
    changed = replace(original, model="global-model", thinking_level="high")
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=original) as current:
        with binding.bind({
            "provider": original.provider, "model": "child-model", "thinkingLevel": "default",
            "subAgentRoute": {"provider": original.provider, "model": "child-model", "thinkingLevel": "default"},
            "_pinnedSubAgentRoute": {"provider": original.provider, "model": "child-model", "thinkingLevel": "default"},
        }) as metadata:
            assert metadata.provider == original.provider
            assert metadata.model == "child-model"
            assert metadata.thinking_level == ""
            current.return_value = changed
            refreshed = binding.refresh_request()
            assert refreshed is metadata
            assert refreshed.provider == original.provider
            assert refreshed.model == "child-model"
            assert refreshed.thinking_level == ""
            assert binding.current_config().model == "child-model"


def test_untrusted_sub_agent_route_field_does_not_pin_main_turn() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    original = fixture_config()
    changed = replace(original, model="global-model", thinking_level="high")
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=original) as current:
        with binding.bind({"provider": original.provider,
                           "subAgentRoute": {"provider": original.provider, "model": "main-model", "thinkingLevel": "default"}}):
            current.return_value = changed
            refreshed = binding.refresh_request()
            assert refreshed.model == "global-model"
            assert refreshed.thinking_level == "high"


def test_binding_adopts_a_refreshed_catalog_without_replacing_configuration():
    from tests.test_provider_model_catalog_service import _service

    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = fixture_config()
    response = {"data": [{"id": config.model, "context_window": 64_000}]}
    catalog = _service(response=response)
    with (patch.object(binding, "catalog", catalog),
          patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config)):
        with binding.bind({}) as metadata:
            assert metadata.verified_context_limit == 64_000
            response["data"][0]["context_window"] = 32_000
            catalog.fetch_provider_models(config)
            assert binding.refresh_request().verified_context_limit == 32_000
            assert binding.current_config() is config
        with binding.bind({}) as metadata:
            assert metadata.verified_context_limit == 32_000


def test_context_settings_take_effect_in_the_bound_turn_and_stay_with_the_model(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from tests.provider_http_app import provider_http_app
    from tests.test_provider_model_catalog_service import _service

    config = replace(fixture_config(), thinking_level="")
    old = composition.PROVIDER_CONFIGURATION
    persistence = replace(old._persistence, config_path=tmp_path / "config.json")
    preferences = composition.ProviderConfigurationService(persistence, old._policy, threading.RLock())
    preferences.save_api_config(config)
    catalog = _service(response={"data": [{"id": config.model, "context_window": 32_000},
                                          {"id": "other-model", "context_window": 96_000}]})
    monkeypatch.setattr(composition, "PROVIDER_CONFIGURATION", preferences)
    monkeypatch.setattr(composition, "PROVIDER_MODEL_CATALOG", catalog)
    monkeypatch.setattr(composition.APP_AUTH, "authenticate_app_request", lambda request: None)
    client = TestClient(provider_http_app(preferences, catalog))
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    target = {"provider": config.provider, "model": config.model}
    endpoint = "/api/app/models/context-window"

    with binding.bind({}) as initial:
        assert initial.verified_context_limit == 32_000
        assert client.get(endpoint, params=target).json()["contextWindowSource"] == "official"
        missing = client.get(endpoint, params={**target, "model": "unknown-model"}).json()
        assert missing["contextWindow"] == "128000" and missing["contextWindowSource"] == "default"
        assert client.put(endpoint, json={**target, "contextWindow": "0"}).status_code == 400
        applied = client.put(endpoint, json={**target, "contextWindow": "32000001"}).json()
        assert applied["contextWindow"] == "32000001" and applied["contextWindowSource"] == "user"
        assert binding.refresh_request().verified_context_limit == 32_000_001
        reopened = composition.ProviderConfigurationService(persistence, old._policy, threading.RLock())
        assert reopened.model_context_window(config.provider, config.model) == 32_000_001
        with binding.bind({"provider": config.provider, "model": "other-model"}) as other:
            assert other.verified_context_limit == 96_000
        assert binding.refresh_request().verified_context_limit == 32_000_001
        cleared = client.put(endpoint, json={**target, "contextWindow": None}).json()
        assert cleared["contextWindow"] == "32000" and cleared["contextWindowSource"] == "official"
        assert binding.refresh_request().verified_context_limit == 32_000


def test_model_and_compactor_share_the_exact_bound_config_without_projecting_secret() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    compactor = make_compactor(binding, model, composition.AGENT_GATEWAY)
    config = fixture_config()
    settings = SimpleNamespace()
    compact_call: dict[str, object] = {}

    def fake_compact_context(history, **kwargs):
        compact_call.update({"history": history, **kwargs})
        return {"summary": "bounded"}

    with (
        patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=config,
        ) as current_api_config,
        patch.object(
            composition.PROVIDER_TEXT_PROBE,
            "probe_settings",
            return_value=settings,
        ) as probe_settings,
        patch.object(
            model_sdk,
            "request_llm_plan_with_metadata",
            return_value=LlmPlanResponse(
                text='{"action":"reply","reply":"done"}',
                reasoning={"itemCount": 1, "summary": "fixture"},
                usage={"exact": True, "inputTokens": 4, "outputTokens": 2},
            ),
        ),
        patch.object(compaction_summary, "compact_context", side_effect=fake_compact_context),
    ):
        with binding.bind(
            {
                "provider": "custom",
                "model": "fixture-model",
                "_requestedContextLimit": 64_000,
            }
        ) as metadata:
            model_result = model.plan("prompt")
            compact_result = compactor.compact(
                ({"role": "user", "text": "history"},),
                {"targetTokens": 100, "realContextLimit": metadata.verified_context_limit},
            )

    assert probe_settings.call_count == 1
    assert all(call.args[0] is config for call in probe_settings.call_args_list)
    assert model_result.planner_label.endswith("fixture-model")
    assert model_result.reasoning == {"itemCount": 1, "summary": "fixture"}
    assert compact_result == {"summary": "bounded"}
    assert compact_call["provider"] == "custom"
    assert compact_call["model"] == "fixture-model"
    assert "fixture-secret-key" not in repr(model_result)
    assert "fixture-secret-key" not in repr(compact_call)


def test_compactor_uses_injected_model_owner_and_propagates_cancellation() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)

    class CancelledModel:
        def plan(self, prompt: str, *, _purpose, _deadline=None, _usage_callback=None):
            assert prompt == "compact prompt"
            assert _purpose == "summary"
            assert callable(_usage_callback)
            assert isinstance(_deadline, float)
            raise RuntimePlannerProviderCancelledError("cancelled")

    compactor = make_compactor(binding, CancelledModel(), composition.AGENT_GATEWAY)
    config = fixture_config()
    settings = SimpleNamespace()

    def invoke_summarizer(history, **kwargs):
        return kwargs["summarizer"]("compact prompt")

    with (
        patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config),
        patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=settings),
        patch.object(compaction_summary, "compact_context", side_effect=invoke_summarizer),
        patch.object(composition, "request_llm_plan", return_value="wrong direct path"),
    ):
        with binding.bind({"provider": "custom", "model": "fixture-model", "_requestedContextLimit": 64_000}):
            with pytest.raises(RuntimePlannerProviderCancelledError, match="cancelled"):
                compactor.compact(({"role": "user", "text": "history"},), {"targetTokens": 100})


def test_model_worker_routes_three_visual_journey_samples_through_one_turn_owner() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    model = make_runtime_model(binding)
    config = fixture_config()
    prompts: list[str] = []
    settings_seen: list[object] = []
    responses = iter(
        [
            '{"action":"write","write_tool":"vrcforge_capture_multi_screenshot","write_params":{}}',
            '{"action":"skill","skill_tool":"vrcforge_vision_audit_multi","skill_params":{"captureReceipt":"receipt"}}',
            '{"action":"reply","reply":"done","completion_claim":{"satisfied":true,"evidence_action_ids":["capture","audit"]}}',
        ]
    )

    def request(
        settings,
        prompt: str,
        *,
        stream_callback=None,
        stream_activity_callback=None,
        cancel_event=None,
        **_kwargs,
    ) -> LlmPlanResponse:
        settings_seen.append(settings)
        prompts.append(prompt)
        assert callable(stream_callback)
        assert callable(stream_activity_callback)
        assert cancel_event is not None
        return LlmPlanResponse(text=next(responses), reasoning={}, usage={})

    turn_context = {
        "sessionId": "visual-worker-session",
        "turnId": "visual-worker-turn",
        "clientTurnId": "visual-worker-client-turn",
    }
    with (
        patch.object(
            composition.PROVIDER_CONFIGURATION,
            "current_api_config",
            return_value=config,
        ) as current_api_config,
        patch.object(
            model_sdk,
            "request_llm_plan_with_metadata",
            side_effect=request,
        ) as request_model,
        patch.object(
            type(composition.AGENT_GATEWAY.runtime_sessions),
            "stream_context",
            return_value=turn_context,
        ),
        patch.object(
            RuntimeTurnSignals,
            "cancelled",
            return_value=False,
        ),
        patch.object(composition.EVENT_BUS, "broadcast_from_sync"),
    ):
        with binding.bind(
            {
                "provider": "custom",
                "model": "fixture-model",
                "_requestedContextLimit": 64_000,
            }
        ):
            results = [model.plan(f"visual-journey-sample-{index}") for index in range(3)]

    assert request_model.call_count == 3
    assert prompts == [
        "visual-journey-sample-0",
        "visual-journey-sample-1",
        "visual-journey-sample-2",
    ]
    assert len(settings_seen) == 3
    assert all(settings.llm_provider == config.provider for settings in settings_seen)
    assert all(settings.llm_model == config.model for settings in settings_seen)
    assert all(result.planner_label.endswith(config.model) for result in results)
    assert model.workers.active_call_count() == 0


def test_cancelled_turn_finishes_while_provider_transport_unwinds(monkeypatch) -> None:
    config = fixture_config()
    model = make_runtime_model(SimpleNamespace(current_config=lambda: config))
    model.workers._CANCEL_JOIN_SECONDS = 5
    started, cancel, signalled, release, stopped = (threading.Event() for _ in range(5))
    errors = []

    def request(_settings, _prompt, *, cancel_event, **_kwargs):
        started.set()
        assert cancel_event.wait(2)
        signalled.set()
        assert release.wait(3)
        raise RuntimeError("transport closed")

    def run():
        try:
            model.plan("cancel while waiting for model")
        except Exception as exc:
            errors.append(exc)
        finally:
            stopped.set()

    monkeypatch.setattr(composition.PROVIDER_TEXT_PROBE, "probe_settings", lambda _: SimpleNamespace())
    monkeypatch.setattr(model_sdk, "request_llm_plan_with_metadata", request)
    monkeypatch.setattr(RuntimeTurnSignals, "cancelled", lambda _: cancel.is_set())
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert started.wait(2)
        cancel.set()
        assert signalled.wait(1)
        assert stopped.wait(1), "Stop must finish before the provider transport closes"
        assert isinstance(errors[0], RuntimePlannerProviderCancelledError)
        assert model.workers.active_call_count() == 1
    finally:
        release.set()
        thread.join(3)
        assert model.workers.shutdown(1)["ok"]


def test_four_cancelled_provider_workers_release_capacity_and_fifth_enters() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = fixture_config()
    calls = 0
    stop_requested = False
    def request(_settings, _prompt, *, stream_callback=None, cancel_event=None, **_kwargs):
        nonlocal calls, stop_requested
        calls += 1
        stop_requested = True
        while not cancel_event.is_set():
            time.sleep(0.001)
        raise RuntimeError("cancelled")
    context = {"sessionId":"s", "turnId":"t", "clientTurnId":"c"}
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config), \
         patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()), \
         patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request), \
         patch.object(type(composition.AGENT_GATEWAY.runtime_sessions), "stream_context", return_value=context), \
         patch.object(RuntimeTurnSignals, "cancelled", side_effect=lambda: stop_requested):
        with binding.bind({"provider":"custom", "model":"fixture-model"}):
            model = make_runtime_model(binding)
            for _ in range(5):
                stop_requested = False
                with pytest.raises(RuntimePlannerProviderCancelledError):
                    model.plan("cancel")
                deadline = time.monotonic() + 1
                while model.workers.active_call_count() and time.monotonic() < deadline:
                    time.sleep(0.005)
                assert model.workers.active_call_count() == 0
    assert calls == 5


def test_provider_activity_stops_publishing_on_accepted_runtime_cancel() -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = fixture_config()
    context = {"sessionId": "s", "turnId": "t", "clientTurnId": "c"}
    stop_requested = False

    def request(_settings, _prompt, *, stream_activity_callback, cancel_event, **_kwargs):
        nonlocal stop_requested
        stream_activity_callback({"kind": "reasoning_activity"})
        stop_requested = True
        with pytest.raises(RuntimePlannerProviderCancelledError):
            stream_activity_callback({"kind": "reasoning_activity"})
        assert cancel_event.is_set()
        raise RuntimePlannerProviderCancelledError("transport stopped")

    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config), \
         patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()), \
         patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request) as request_model, \
         patch.object(composition.EVENT_BUS, "broadcast_from_sync") as broadcast, \
         patch.object(type(composition.AGENT_GATEWAY.runtime_sessions), "stream_context", return_value=context), \
         patch.object(RuntimeTurnSignals, "cancelled", side_effect=lambda: stop_requested):
        with binding.bind({"provider": "custom", "model": "fixture-model"}):
            model = make_runtime_model(binding)
            with pytest.raises(RuntimePlannerProviderCancelledError):
                model.plan("stop during a stream")
            with pytest.raises(RuntimePlannerProviderCancelledError):
                model.plan("no next model request")
        assert request_model.call_count == 1
    assert sum(call.args[1].get("activity") is True for call in broadcast.call_args_list) == 1


@pytest.mark.parametrize("phase,activity", [("first_byte", False), ("idle", True), ("overall", True), ("overall", False)])
def test_provider_deadline_errors_are_structured_and_reclaim_worker(phase: str, activity: bool) -> None:
    binding = RuntimePlannerProviderTurnBinding(composition.PROVIDER_CONFIGURATION, composition.PROVIDER_MODEL_CATALOG)
    config = fixture_config()
    context = {"sessionId":"s", "turnId":"t", "clientTurnId":"c"}
    def request(_settings, _prompt, *, stream_activity_callback=None, cancel_event=None, **_kwargs):
        if activity:
            stream_activity_callback({"kind":"reasoning_activity"})
        while not cancel_event.is_set():
            if activity and phase == "overall":
                stream_activity_callback({"kind":"reasoning_activity"})
            time.sleep(0.005)
        raise RuntimeError("closed")
    with patch.object(composition.PROVIDER_CONFIGURATION, "current_api_config", return_value=config), \
         patch.object(composition.PROVIDER_TEXT_PROBE, "probe_settings", return_value=SimpleNamespace()), \
         patch.object(model_sdk, "request_llm_plan_with_metadata", side_effect=request), \
         patch.object(type(composition.AGENT_GATEWAY.runtime_sessions), "stream_context", return_value=context), \
         patch.object(RuntimeTurnSignals, "cancelled", return_value=False):
        with binding.bind({"provider":"custom", "model":"fixture-model"}):
            model = make_runtime_model(binding)
            model.workers._FIRST_BYTE_TIMEOUT_SECONDS = 0.05 if phase == "overall" else 0.03
            model.workers._IDLE_TIMEOUT_SECONDS = 1 if phase == "overall" and not activity else 0.03
            model.workers._OVERALL_TIMEOUT_SECONDS = 0.05 if phase == "overall" else None
            with pytest.raises(RuntimePlannerProviderTimeoutError) as raised:
                model.plan("timeout")
            assert raised.value.code == "provider_timeout"
            assert raised.value.phase == phase
            assert provider_retry_reason(raised.value) == ("timeout" if phase == "first_byte" else "")
            assert model.workers.active_call_count() == 0


def test_silent_timeout_never_overlaps_a_worker_still_closing(monkeypatch):
    release = threading.Event()
    model = make_runtime_model(SimpleNamespace(current_config=fixture_config))
    model.workers._IDLE_TIMEOUT_SECONDS = 0.03
    model.workers._CANCEL_JOIN_SECONDS = 0.01

    def request(*args, **kwargs):
        release.wait(2)
        raise RuntimeError("closed")

    monkeypatch.setattr(model_sdk, "request_llm_plan_with_metadata", request)
    try:
        waits = []
        plan = service(model=model).plan_agent_turn(
            "check", {}, {}, provider_retry_wait=lambda delay: waits.append(delay) or True,
        )
        assert model.workers.active_call_count() == 1
        assert plan["plannerFailure"]["code"] == "provider_timeout"
        assert not waits
    finally:
        release.set()
        model.workers.shutdown()


def test_catalog_filters_only_visible_tools_and_keeps_full_routing_metadata() -> None:
    catalog = composition.create_runtime_planner_catalog()
    planning = catalog.read(EXPOSURE_LAYER_PLANNING)
    execution = catalog.read(EXPOSURE_LAYER_EXECUTION)
    gateway = composition.AGENT_GATEWAY
    config = gateway.external_config.ensure_config()

    expected_planning = {
        name
        for name, tool in gateway._tools.items()
        if gateway.external_catalog.tool_available(tool, config, EXPOSURE_LAYER_PLANNING, external=False)
        and scoped_catalog.provider_capability_visible(tool, catalog.vision_capability)
    }
    expected_execution = {
        name
        for name, tool in gateway._tools.items()
        if gateway.external_catalog.tool_available(tool, config, EXPOSURE_LAYER_EXECUTION, external=False)
        and scoped_catalog.provider_capability_visible(tool, catalog.vision_capability)
    }
    routable_writes = {
        name
        for name in gateway._write_handlers
        if name not in gateway._tools
        and (name not in WRAPPER_ONLY_WRITE_TARGETS or (
            name == "vrcforge_repair_project_chat_store"
            and gateway._write_handlers[name].external_mcp_capability
            == EXTERNAL_MCP_TYPED_WRAPPER_CAPABILITIES[name]
        ))
    }
    visible_execution_writes = {
        name
        for name, handler in gateway._write_handlers.items()
        if name in routable_writes
        and gateway.external_catalog.write_handler_available(handler, config, EXPOSURE_LAYER_EXECUTION)
    }
    expected_execution.update(visible_execution_writes)
    expected_routable = set(gateway._tools) | routable_writes
    runtime_only_exclusions = (RUNTIME_BLOCKED_SKILLS - {"vrcforge_execute_shell"}) | {
        # Channel-owned selection is absent from ordinary desktop/Unity catalogs.
        "vrcforge_request_project_selection",
    }
    expected_planning.difference_update(runtime_only_exclusions)
    expected_execution.difference_update(runtime_only_exclusions)
    expected_routable.difference_update(runtime_only_exclusions)
    expected_skills = {
        str(item.get("name") or "")
        for item in gateway.skills.build_skill_registry(config, EXPOSURE_LAYER_EXECUTION)["skills"]
        if str(item.get("name") or "")
    }

    # Planner-facing names are the profile's plain aliases; runtime_name keeps
    # the registered/internal identity used for routing and handler lookup.
    assert {item.runtime_name for item in planning.visible_tools} == expected_planning
    assert {item.runtime_name for item in execution.visible_tools} == expected_execution
    for snapshot, layer in ((planning, EXPOSURE_LAYER_PLANNING), (execution, EXPOSURE_LAYER_EXECUTION)):
        browser_visible = gateway.external_catalog.tool_available(gateway._tools["vrcforge_browser"], config, layer, external=False)
        routable = expected_routable if browser_visible else expected_routable - {"vrcforge_browser"}
        assert {item.runtime_name for item in snapshot.routable_tools} == routable
    for profile, snapshot in (
        (CapabilityProfile.UNITY_PROJECT, planning),
        (CapabilityProfile.UNITY_PROJECT, execution),
    ):
        aliases: dict[str, set[str]] = {}
        for item in composition._RUNTIME_PROFILED_TOOL_REGISTRY.project(profile):
            aliases.setdefault(item.internal_name, set()).add(item.model_name)
        assert all(item.name in aliases[item.runtime_name] for item in snapshot.visible_tools)
        assert all(item.name in aliases[item.runtime_name] for item in snapshot.routable_tools)
    assert {item.name for item in planning.skills} == expected_skills
    assert {item.name for item in execution.skills} == expected_skills
    planning_routable = {item.runtime_name: item for item in planning.routable_tools}
    assert all(planning_routable[name].write for name in routable_writes)
    assert not routable_writes.intersection(item.runtime_name for item in planning.visible_tools)


def test_no_project_catalog_exposes_only_general_agent_capabilities() -> None:
    catalog = composition.create_runtime_planner_catalog()

    planning = catalog.read(
        EXPOSURE_LAYER_PLANNING,
        project_context_active=False,
    )
    execution = catalog.read(
        EXPOSURE_LAYER_EXECUTION,
        project_context_active=False,
    )

    planning_names = {item.name for item in planning.visible_tools}
    execution_names = {item.name for item in execution.visible_tools}
    routable_names = {item.name for item in execution.routable_tools}
    planning_runtime = {item.runtime_name for item in planning.visible_tools}
    execution_runtime = {item.runtime_name for item in execution.visible_tools}
    routable_runtime = {item.runtime_name for item in execution.routable_tools}
    setup_reads = {"vrcforge_project_lifecycle_status", "vrcforge_project_create_plan"}
    setup_writes = {"vrcforge_create_project", "vrcforge_register_project", "vrcforge_select_project"}
    general = scoped_catalog.RUNTIME_PLANNER_GENERAL_AGENT_TOOLS
    assert planning_runtime - general == setup_reads
    assert execution_runtime - general == setup_reads | setup_writes
    assert routable_runtime - general == setup_reads | setup_writes
    assert "ask_user" in planning_names
    assert "delegate_subagent" in planning_names
    assert "know_yourself" in planning_names
    assert {"get_goal", "create_goal", "update_goal"} <= planning_names
    assert "vrcforge_know_yourself" in planning_runtime
    assert "shell" in execution_names
    assert "vrcforge_avatar_encryption_scan" not in routable_runtime
    assert "vrcforge_scan_project_index" not in routable_runtime
    assert "vrcforge_unity_status" not in routable_runtime
    assert {item.runtime_name for item in execution.routable_tools if item.name.startswith("unity_")} <= setup_reads | setup_writes
    # Installed instruction metadata is readable before a Unity project is
    # bound; this does not expose builtin workflows or executable Unity tools.
    for snapshot in (planning, execution):
        for skill in snapshot.skills:
            assert skill.skill_type == "package"
            assert skill.source == "user" or (skill.source, skill.distribution) == ("builtin", "bundled")


def test_app_planner_tool_registry_uses_profiled_model_names() -> None:
    with composition.AGENT_GATEWAY.turns.scope._bind_runtime_skill_scope(AgentTaskLoop("Inspect tool registry")):
        handler = composition.AGENT_GATEWAY._tools["vrcforge_tool_registry"].handler
        registries = [handler({
            "exposureLayer": exposure,
            "projectContextActive": project_active,
        }) for project_active in (False, True) for exposure in ("planning", "execution")]
    for registry in registries:
        assert "list_skill_packages" in {item["name"] for item in registry["tools"]}
        assert "vrcforge_list_skill_packages" not in {item["name"] for item in registry["tools"]}
        assert registry["nameScope"] == "app_planner"
        assert registry["count"] == len(registry["tools"])
        assert all("runtimeName" in item for item in registry["tools"])
        assert all(not item["name"].startswith("vrcforge_") for item in registry["tools"])
        entries = {item["runtimeName"]: item for item in registry["tools"]}
        assert entries["vrcforge_list_skill_packages"]["name"] == "list_skill_packages"
        assert entries["vrcforge_tool_registry"]["name"] == "tool_registry"
        assert entries["vrcforge_list_skill_packages"]["modelInvocable"] is True


def test_external_tool_registry_keeps_internal_names() -> None:
    handler = composition.AGENT_GATEWAY._tools["vrcforge_tool_registry"].handler
    registry = handler({
        "exposureLayer": "planning",
        "_appPlannerProjection": True,
    })
    entries = {item["name"]: item for item in registry["tools"]}
    assert "vrcforge_list_skill_packages" in entries
    assert "list_skill_packages" not in entries


def test_internal_indexed_catalog_loads_per_session_without_leaking_to_external_mcp() -> None:
    session_id = "internal-tree-regression"
    root = composition.INTERNAL_TOOL_BLOCKS.inventory(
        {"sessionId": session_id, "projectContextActive": True}
    )
    assert root["loadedBlocks"] == ["core"]

    branch = composition.INTERNAL_TOOL_BLOCKS.inventory(
        {"sessionId": session_id, "block": "behavior", "projectContextActive": True}
    )
    assert branch["tree"]["name"] == "behavior"
    assert [item["name"] for item in branch["tree"]["children"]] == [
        "behavior/animator_clips_bindings",
        "behavior/parameters_menus_layers",
        "behavior/face_eye_lipsync",
        "behavior/interaction_generated_systems",
    ]

    loaded = composition.INTERNAL_TOOL_BLOCKS.load(
        {"sessionId": session_id, "block": "integrations/vrcfury", "tools": ["unity_scan_vrcfury"], "projectContextActive": True}
    )
    assert loaded["loadedBlocks"] == ["behavior/interaction_generated_systems", "core"]
    assert loaded["block"] == "behavior/interaction_generated_systems"
    integrations = composition.INTERNAL_TOOL_BLOCKS.inventory(
        {"sessionId": session_id, "block": "integrations/vrcfury", "projectContextActive": True}
    )
    assert integrations["tree"]["name"] == "behavior/interaction_generated_systems"
    assert any(
        item["name"] == "unity_scan_vrcfury"
        for item in integrations["tree"]["tools"]
    )

    external_names = {
        item["name"]
        for item in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution", tool_blocks=["*"]
        )
    }
    assert {
        "vrcforge_list_internal_tool_blocks",
        "vrcforge_load_internal_tool_block",
        "vrcforge_unload_internal_tool_block",
    }.isdisjoint(external_names)


def test_internal_catalog_labels_core_tools_as_core_for_exact_load() -> None:
    leaves = scoped_catalog.internal_tool_block_leaves(composition.AGENT_GATEWAY.turns.runtime_planner.catalog_view.read(
        "execution", project_context_active=True,
    ))
    health = next(item for item in leaves if item["name"] == "find_files")
    assert health["block"] == "core"
    session_id = "core-exact-load-regression"
    loaded = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": session_id,
        "block": "diagnostics_build/compile_logs",
        "tools": ["find_files"],
        "exposureLayer": "execution",
        "projectContextActive": True,
    })
    assert loaded["ok"] is False
    assert loaded["mutationStarted"] is False
    core_loaded = composition.INTERNAL_TOOL_BLOCKS.load({
        "sessionId": session_id,
        "block": "core",
        "tools": ["find_files"],
        "exposureLayer": "execution",
        "projectContextActive": True,
    })
    assert core_loaded["ok"] is True
    assert core_loaded["selectedTools"] == ["find_files"]


def test_no_project_planner_prompt_is_general_and_omits_unity_tools() -> None:
    planner = RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(),
        desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
    )

    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection,
        r"看下Q:\虚构资料\星海アーカイブ\NebulaArchive是怎么加密的",
        [],
        project_context_active=False,
    )

    assert "general-purpose local Agent" in prompt
    assert "bounded read-only list/read/find/search tools" in prompt
    assert "Shell for commands, scripts, or processes" in prompt
    assert "read relevant contents to explain a mechanism" in prompt
    assert "know_yourself" in prompt
    assert "completion_claim.satisfied=true" in prompt
    assert "Cite the completed actionIds that establish the requested outcomes in completion_claim.evidence_action_ids" in prompt
    assert "avatar_encryption_scan" not in prompt
    assert "scan_project_index" not in prompt
    assert "unity_status" not in prompt


def test_no_project_planner_can_select_know_yourself_readiness() -> None:
    class Model:
        def plan(self, _prompt: str) -> PlannerModelResult:
            return PlannerModelResult(
                text=(
                    '{"action":"skill","skill_tool":"know_yourself",'
                    '"skill_params":{},"summary":"check readiness"}'
                )
            )

    planner = RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(),
        desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=Model(),
    )

    plan = planner.plan_agent_turn(
        "I am new. Is VRCForge ready, and what should I do next?",
        {"_projectContextActive": False},
        {},
    )

    assert plan["skillNeeded"] is True
    assert plan["skillDisplayTool"] == "know_yourself"
    assert plan["skillTool"] == "vrcforge_know_yourself"


def test_connection_help_prompt_uses_docs_without_a_fixed_readiness_entrypoint() -> None:
    planner = RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(),
        desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
    )

    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection,
        "MCP 一直连不上怎么办？",
        [],
        project_context_active=False,
    )

    assert "know_yourself" in prompt
    assert "consult the relevant installed guide when available" in prompt
    assert "discover and load the relevant read-only diagnostic tools" in prompt
    assert "Use visible diagnostics instead of host Shell for those logs" in prompt


def test_no_project_planner_rejects_unity_tool_while_project_turn_keeps_it() -> None:
    class Model:
        def plan(self, _prompt: str) -> PlannerModelResult:
            return PlannerModelResult(
                text=(
                        '{"action":"skill","skill_tool":"unity_avatar_encryption_scan",'
                    '"skill_params":{},"summary":"scan"}'
                )
            )

    planner = RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(),
        desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=Model(),
    )

    general = planner.plan_agent_turn(
        "inspect an ordinary folder",
        {"_projectContextActive": False},
        {},
    )
    project = planner.plan_agent_turn(
        "inspect the selected Unity avatar",
        {"_projectContextActive": True},
        {},
    )

    assert general["plannerFailed"] is True
    assert general["skillNeeded"] is False
    assert project["skillNeeded"] is True
    assert project["skillTool"] == "vrcforge_avatar_encryption_scan"


@pytest.mark.parametrize(
    ("provider_config", "vision_config", "expected_visible"),
    [
        (
            SimpleNamespace(
                provider="openai",
                api_key="fixture-key",
                base_url="",
                model="gpt-4o",
                api_type="",
                gateway=SimpleNamespace(mode=""),
            ),
            SimpleNamespace(provider="", api_key="", base_url="", model="", enabled=False, configured=False, api_type="", gateway=SimpleNamespace(mode="")),
            True,
        ),
        (
            SimpleNamespace(
                provider="deepseek",
                api_key="fixture-key",
                base_url="",
                model="deepseek-v4-flash",
                api_type="",
                gateway=SimpleNamespace(mode=""),
            ),
            SimpleNamespace(
                provider="anthropic",
                api_key="vision-key",
                base_url="",
                model="claude-sonnet-4",
                enabled=True,
                configured=True,
                api_type="",
                gateway=SimpleNamespace(mode=""),
            ),
            True,
        ),
        (
            SimpleNamespace(
                provider="deepseek",
                api_key="fixture-key",
                base_url="",
                model="deepseek-v4-flash",
                api_type="",
                gateway=SimpleNamespace(mode=""),
            ),
            SimpleNamespace(provider="", api_key="", base_url="", model="", enabled=False, configured=False, api_type="", gateway=SimpleNamespace(mode="")),
            True,
        ),
        (
            SimpleNamespace(provider="openai", api_key="", base_url="", model="gpt-4o", api_type="", gateway=SimpleNamespace(mode="")),
            SimpleNamespace(provider="", api_key="", base_url="", model="", enabled=False, configured=False, api_type="", gateway=SimpleNamespace(mode="")),
            False,
        ),
        (
            SimpleNamespace(
                provider="custom",
                api_key="fixture-key",
                base_url="https://future.example/v1",
                model="future-multimodal-model",
                api_type="",
                gateway=SimpleNamespace(mode=""),
            ),
            SimpleNamespace(provider="", api_key="", base_url="", model="", enabled=False, configured=False, api_type="", gateway=SimpleNamespace(mode="")),
            True,
        ),
    ],
)
def test_catalog_exposes_visual_audit_for_any_configured_vision_capability(
    provider_config: SimpleNamespace,
    vision_config: SimpleNamespace,
    expected_visible: bool,
) -> None:
    with patch.object(
        composition.PROVIDER_CONFIGURATION,
        "current_api_config",
        return_value=provider_config,
    ), patch.object(
        composition.PROVIDER_CONFIGURATION,
        "current_vision_config",
        return_value=vision_config,
    ):
        planning = composition.create_runtime_planner_catalog().read(
            EXPOSURE_LAYER_PLANNING
        )

    visible = {item.name for item in planning.visible_tools}
    routable = {item.name for item in planning.routable_tools}
    assert ("vision_audit_multi" in visible) is expected_visible
    assert "vision_audit_multi" in routable
    assert any(item.runtime_name == "vrcforge_vision_audit_multi" for item in planning.visible_tools) is expected_visible
    assert any(item.runtime_name == "vrcforge_vision_audit_multi" for item in planning.routable_tools)
