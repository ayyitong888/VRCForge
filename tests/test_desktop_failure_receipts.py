from backend.context.observations import RuntimePlannerDesktopObservation
from backend.tools import scoped_catalog
from types import SimpleNamespace

import pytest

from backend.host.gateway import AgentGateway
from agent_task_loop import AgentTaskLoop
from desktop_executor import DesktopExecutorError
from desktop_worker import EmbeddedDesktopWorker
from tool_effect import ToolEffect


DESKTOP_TOOL = "vrcforge_agent_desktop_action"


@pytest.mark.parametrize(("operation", "mutation", "step_mutation", "retryable", "status"), [
    ("click", False, False, True, "not_executed"),
    ("click", False, False, False, "not_executed"),
    ("focus_window", False, False, True, "failed"),
    ("focus_window", True, True, False, "unknown"),
    ("sequence", True, False, False, "partial"),
])
def test_desktop_worker_receipt_reaches_runtime_contract(tmp_path, operation, mutation, step_mutation, retryable, status):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)

    class Controller:
        def execute(self, _action, _cancelled):
            error = DesktopExecutorError("Fixture desktop failure.")
            error.mutation_started = mutation
            error.failed_step_mutation_started = step_mutation
            error.retryable = retryable
            error.completed_steps = ([{"index": 1, "operation": "click", "result": {"windowHandle": 42}}]
                                     if mutation and not step_mutation else [])
            raise error

    worker = EmbeddedDesktopWorker(gateway.desktop, tmp_path / "captures", controller_factory=lambda _: Controller(),
                                   poll_interval_seconds=0.05)
    request = {"action": "computer_use", "waitTimeoutMs": 3000, "params": {"operation": operation}}
    if operation == "sequence":
        request["params"]["steps"] = [{"operation": "click"}, {"operation": "screenshot"}]
    worker.start()
    try:
        result = gateway.desktop.request_desktop_action_and_wait(request)
    finally:
        worker.stop()
    assert result["event"]["status"] == "failed"
    assert result["event"]["resultSummary"]["mutationStarted"] is mutation
    tool = SimpleNamespace(name=DESKTOP_TOOL, description="Fixture desktop operation", effective_effect=ToolEffect.WRITE)
    outcome, _, _ = gateway._runtime_skill_executor._direct_outcome(tool, result, request)
    assert outcome["status"] == status, outcome
    assert outcome["mutationStarted"] is mutation
    assert outcome["error"]["retryable"] is retryable
    if operation == "sequence":
        assert result["result"]["steps"][0]["operation"] == "click"


def test_preflight_rejection_does_not_block_later_success_or_become_success_evidence():
    arguments = {"params": {"operation": "click", "screenshotId": "stale"}}
    outcome = {"status": "not_executed", "summary": "Screenshot has expired.", "mutationStarted": False,
               "committed": False, "commitState": "not_started", "safeToRetry": True,
               "error": {"code": "desktop_preflight_rejected", "type": "validation", "retryable": True}}
    loop = AgentTaskLoop("Resolve the visible issue.")
    rejected = loop.record_action(kind="skill", tool=DESKTOP_TOOL, arguments=arguments, raw_result={}, outcome=outcome)
    action_id = rejected["actionId"]
    assert not loop.action_blocks_completion(action_id)
    report = loop.gate_terminal({"nextStep": "done", "reply": "The screenshot expired."})
    assert report["task"]["status"] == "reported"
    assert report["task"]["actions"][0]["outcome"]["status"] == "not_executed"
    assert loop.pending_obligations() == []
    alternative = loop.record_action(kind="skill", tool="fixture_verified_alternative", arguments={}, raw_result={},
                                     outcome={"status": "ok", "summary": "Readback through the alternative route."})
    assert not loop.action_blocks_completion(action_id)
    assert action_id not in loop.completed_action_ids()
    assert loop.gate_terminal({"nextStep": "done", "reply": "Checked another way."})["task"]["status"] == "reported"
    claim = {"satisfied": True, "evidenceActionIds": [alternative["actionId"]]}
    settled = loop.gate_terminal({"nextStep": "done", "completionClaim": claim})
    assert settled["task"]["status"] == "reported"
    assert settled["task"]["evidenceActionIds"] == [alternative["actionId"]]


def test_gateway_recovers_after_desktop_preflight_failure(tmp_path, monkeypatch):
    from backend.host import composition
    from backend.agent.planner import RuntimePlannerService
    from tests.test_desktop_turn_identity import foreground_unity_turn
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish

    gateway, turn = foreground_unity_turn(tmp_path, monkeypatch)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    composition.register_agent_gateway_tools()
    registry = scoped_catalog.build_runtime_profiled_tool_registry(*gateway.external_catalog.registered_definitions())
    monkeypatch.setattr(composition, "_RUNTIME_PROFILED_TOOL_REGISTRY", registry)

    def dispatch(request, **_scope):
        if request["params"]["operation"] == "focus_window":
            return {"ok": False, "status": "not_executed", "error": "Windows denied foreground focus.",
                    "errorCode": "desktop_preflight_rejected", "failurePhase": "preflight", "mutationStarted": False,
                    "committed": False, "commitState": "not_started", "safeToRetry": True, "retryable": True}
        return {"ok": True, "status": "completed", "result": {"operation": "list_windows", "count": 1,
                                                               "windows": [{"windowHandle": 101, "processId": 372}]}}

    monkeypatch.setattr(gateway.desktop, "request_desktop_action", dispatch)
    model = NativeModel([
        call("bad-focus", "agent_desktop_action", {"action": "computer_use", "params": {"operation": "focus_window", "windowHandle": 101}}),
        call("alternative", "agent_desktop_action", {"action": "computer_use", "params": {"operation": "list_windows"}}),
        finish,
    ])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=model, turn=NativeTurn(),
    ))
    result = gateway.turns.run_turn({**turn, "message": "Identify the current Unity window."}, desktop_foreground=True)
    assert len(model.requests) == 3, result["plan"]
    failure = result["steps"][0]["outcome"]
    assert failure["status"] == "failed"
    assert failure["error"]["retryable"] is True
    assert failure["mutationStarted"] is False
    assert result["plan"]["nextStep"] == "done", result["plan"]
    assert result["task"]["status"] == "reported"
    assert result["task"]["actions"][-1]["status"] == "completed"
    assert result["task"]["evidenceActionIds"] == [result["task"]["actions"][-1]["actionId"]]
