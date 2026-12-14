from __future__ import annotations
from backend.context import budget as context_budget

from contextlib import contextmanager
from tests.native_planner_fixture import NativePlannerFixture
from dataclasses import dataclass, field
import json

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot
from backend.agent.contracts import PlannerModelResult, PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService


@dataclass
class _Catalog:
    def read(self, _layer: str, *, project_context_active: bool = True) -> PlannerCatalogSnapshot:
        return PlannerCatalogSnapshot()


@dataclass
class _Desktop:
    def summarize_action_result(self, result: object) -> str:
        return str(result)


@dataclass
class _NativeModel:
    requests: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)

    def plan(self, _prompt: str) -> PlannerModelResult:
        raise AssertionError("native context guard must use native transport")

    def plan_native(self, request: dict) -> PlannerModelResult:
        self.requests.append(request)
        return PlannerModelResult(
            text="done",
            usage=self.usage,
            assistant_message={"role": "assistant", "content": "done"},
            finish_reason="stop",
        )


@dataclass
class _Turn:
    metadata: PlannerTurnMetadata

    @contextmanager
    def bind(self, _request: dict):
        yield self.metadata


def test_native_guard_blocks_serialized_request_before_provider_call() -> None:
    model = _NativeModel()
    planner = RuntimePlannerService(
        catalog=_Catalog(),
        desktop=_Desktop(),
        model=model,
        turn=_Turn(PlannerTurnMetadata(verified_context_limit=100)),
    )
    messages = [{"role": "user", "content": "x" * 5000}]
    usage: dict[str, object] = {}

    with planner.turn_scope.bind({"provider": "fixture", "model": "native"}):
        plan = planner.plan_agent_turn(
            "continue",
            {},
            {},
            context_usage=usage,
            native_turn=NativePlannerFixture(messages),
        )

    assert model.requests == []
    assert plan["nextStep"] == "context_compaction_required"
    assert plan["contextCompaction"]["applied"] is False
    assert plan["contextCompaction"]["blocked"] is True
    assert plan["contextCompaction"]["measurement"] == "native_serialized_request_estimate"
    assert usage["nativeContextGuard"]["blocked"] is True


def test_client_context_limit_is_ignored_without_host_binding() -> None:
    model = _NativeModel()
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model)

    plan = planner.plan_agent_turn(
        "continue",
        {"_contextCompactionLimit": 1},
        {},
        native_turn=NativePlannerFixture([{"role": "user", "content": "small"}]),
    )

    assert model.requests
    assert plan["nextStep"] == "done"


@pytest.mark.parametrize("reported_input", [319_721, None])
def test_native_guard_records_only_input_from_its_own_provider_receipt(reported_input: int | None) -> None:
    provider_usage = {"exact": True, "outputTokens": 4}
    if reported_input is not None:
        provider_usage["inputTokens"] = reported_input
    model = _NativeModel(usage=provider_usage)
    metadata = PlannerTurnMetadata(verified_context_limit=500_000, provider="chatgpt", model="gpt-6.1-sol")
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model, turn=_Turn(metadata))
    context_usage = {"lastInputTokens": 400_000, "requestCount": 1}

    with planner.turn_scope.bind({}):
        plan = planner.plan_agent_turn(
            "continue", {}, {}, context_usage=context_usage,
            native_turn=NativePlannerFixture([{"role": "user", "content": "small"}]),
        )

    assert plan["nextStep"] == "done"
    guard = context_usage["nativeContextGuard"]
    assert guard["requestTokens"] == context_usage["lastPromptEstimatedTokens"]
    assert guard.get("observedInputTokens") == reported_input


@pytest.mark.parametrize(("request_tokens", "compaction_attempted"), [(440_411, False), (475_000, True)])
def test_native_soft_trigger_uses_exact_prior_input_without_relaxing_hard_gate(
    request_tokens: int, compaction_attempted: bool,
) -> None:
    # Live run: provider reported 319,721 for the prior request, estimated at
    # about 422,000 locally. The next local estimate was 440,411.
    metadata = PlannerTurnMetadata(verified_context_limit=500_000, provider="chatgpt", model="gpt-6.1-sol")
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=_NativeModel(), turn=_Turn(metadata))
    previous_estimate = 422_000
    previous_input = 319_721
    previous_request = {"instructions": "fixture", "messages": [{"role": "user", "content": ""}], "tools": []}
    previous_request["messages"][0]["content"] = "x" * (
        previous_estimate * 4 - len(json.dumps(previous_request, separators=(",", ":")))
    )
    request = {**previous_request, "messages": [
        *previous_request["messages"], {"role": "assistant", "content": ""},
    ]}
    request["messages"][-1]["content"] = "x" * (
        request_tokens * 4 - len(json.dumps(request, separators=(",", ":")))
    )
    native_turn = NativePlannerFixture(request["messages"])

    with planner.turn_scope.bind({}):
        prior_guard = context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, previous_request)
        assert prior_guard["requestTokens"] == previous_estimate
        usage = {
            "nativeContextGuard": {
                **prior_guard,
                "observedInputTokens": previous_input,
                "observedProvider": metadata.provider,
                "observedModel": metadata.model,
            },
            "lastInputTokens": previous_input,
            "lastPromptEstimatedTokens": previous_estimate,
            "lastUsageExact": True,
        }
        _, guard = planner.native_compaction.compact(request, native_turn, context_usage=usage)

    assert guard["beforeTokens"] == request_tokens
    assert guard["softProjectedTokens"] == previous_input + request_tokens - previous_estimate
    assert guard["blocked"] is compaction_attempted
    assert (native_turn.compaction is not None) is compaction_attempted


def test_native_guard_does_not_compact_calibrated_133k_input_just_because_it_has_images():
    from backend.context.attachments import NATIVE_VISUAL_BLOCK_TOKEN_ESTIMATE

    metadata = PlannerTurnMetadata(verified_context_limit=272_000, provider="chatgpt",
                                   model="fixture-vision", provider_route="fixture-route")
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=_NativeModel(), turn=_Turn(metadata))
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA="}}
    before = {"instructions": "fixture", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "x" * 960_000}, image,
    ]}]}
    after = {**before, "messages": [*before["messages"],
              {"role": "assistant", "content": "继续查看已验证的平滑度"},
              {"role": "user", "content": [image]}]}
    turn = NativePlannerFixture(after["messages"])
    turn.session_id = "fixture-session"
    with planner.turn_scope.bind({}):
        previous = context_budget.native_context_guard(planner.turn_scope.metadata, planner.work_context_budget, before, session_id=turn.session_id)
        usage = {
            "nativeContextGuard": {**previous, "observedInputTokens": 133_000,
                                   "observedProvider": metadata.provider, "observedModel": metadata.model},
            "lastInputTokens": 133_000, "lastPromptEstimatedTokens": previous["requestTokens"],
            "lastUsageExact": True,
        }
        outgoing, guard = planner.native_compaction.compact(after, turn, context_usage=usage)
    assert outgoing is after and turn.compaction is None
    assert guard["requestTokens"] > guard["triggerTokens"]
    assert guard["beforeTokens"] == (
        133_000 + guard["requestTokens"] - previous["requestTokens"] + NATIVE_VISUAL_BLOCK_TOKEN_ESTIMATE
    )
    assert guard["beforeTokens"] < guard["triggerTokens"] and guard["blocked"] is False


def test_native_input_calibration_survives_restart_without_carrying_billing(tmp_path):
    from threading import RLock
    from types import SimpleNamespace
    from agent_native_history_store import NativeHistoryStore
    from agent_runtime_native_turn import NativeRuntimeTurn
    from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts

    metadata = PlannerTurnMetadata(verified_context_limit=272_000, provider="fixture",
                                   model="vision", provider_route="a" * 64)
    model = _NativeModel(usage={"exact": True, "inputTokens": 145_000, "outputTokens": 3})
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model, turn=_Turn(metadata))

    def restart():
        return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(RLock(), NativeHistoryStore(tmp_path)))

    def run(state, turn_id):
        turn = NativeRuntimeTurn(state, planner.projection.observe_result, "session", turn_id, "project",
                                 "continue", [], None, None, None)
        usage = {}
        with planner.turn_scope.bind({}):
            planner.plan_agent_turn("continue", {}, {}, context_usage=usage, native_turn=turn)
        return turn, usage

    state = restart()
    state.begin_native_turn("session", binding="project", turn_id="old", message="inspect")
    state.append_native_assistant("session", binding="project", message={"role": "assistant", "content": "x" * 820_000})
    _, first = run(state, "first")
    assert first["lastInputTokens"] == 145_000
    state.append_native_user("session", binding="project", message="y" * 225_000, human=False)
    with planner.turn_scope.bind({}):
        def pre_turn(trigger):
            return planner.native_compaction.compact_session(
                "session", "", binding="project", state=restart(), projection=planner.projection,
                progress=SimpleNamespace(model_context=lambda *_: {"activeTodo": []}),
                global_instructions=None, trigger=trigger, phase="pre_turn", record_provider_usage=None,
            )

        assert pre_turn("auto")["status"] == "below_threshold"
        assert pre_turn("manual")["failureClass"] == "compactor_unavailable"
    model.usage = {"exact": True, "outputTokens": 4}
    turn, second = run(restart(), "second")
    guard = second["nativeContextGuard"]
    assert guard["requestTokens"] > guard["hardLimitTokens"]
    assert turn.compaction is None and len(model.requests) == 2
    assert guard["beforeTokens"] == 145_000 + guard["requestTokens"] - first["lastPromptEstimatedTokens"]
    assert second["requestCount"] == 1 and second["outputTokens"] == 4
    assert "lastInputTokens" not in second and "observedInputTokens" not in guard
    assert "inputMeasurement" not in json.dumps(model.requests[-1])

    turn.replace_compacted_history(turn.snapshot(), "Summary of the previous requests")
    assert "inputMeasurement" not in turn.snapshot()


def test_saved_measurement_respects_scope_and_real_pressure():
    from dataclasses import replace
    from backend.sessions.history_format import native_input_measurement, record_native_input

    metadata = PlannerTurnMetadata(verified_context_limit=272_000, provider="fixture",
                                   model="vision", provider_route="route")
    messages = [{"role": "user", "content": "inspect"}, {"role": "assistant", "content": "done"}]
    snapshot = {"messages": messages, "binding": "project"}
    request = {"messages": messages}
    measured = context_budget.native_context_guard(metadata, 0, request, session_id="session")
    record_native_input(snapshot, {**measured, "observedProvider": metadata.provider,
                                   "observedModel": metadata.model, "observedInputTokens": 265_000})
    prior = native_input_measurement(snapshot)

    def guard(route=metadata, session="session", rows=messages):
        return context_budget.native_context_guard(route, 0, {"messages": rows}, session_id=session,
                                                   prior_measurement=prior)

    assert guard()["blocked"] and guard()["beforeTokens"] == 265_000
    assert not guard(session="another")["blocked"]
    assert not guard(replace(metadata, provider_route="another"))["blocked"]
    assert not guard(replace(metadata, model="another"))["blocked"]
    assert not guard(replace(metadata, verified_context_limit=250_000))["blocked"]
    assert not guard(rows=messages[:1])["blocked"]
    assert native_input_measurement({**snapshot, "binding": "another"}) is None
    assert native_input_measurement({**snapshot, "compactionEpoch": 1}) is None
    assert native_input_measurement({**snapshot, "messages": messages[:1]}) is None
