"""Receipt-backed milestone and nextAction on the first main-model request after compaction."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import httpx
import pytest
from agent_native_history_store import NativeHistoryStore, project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_tool_result_contract import normalize_agent_tool_result
from backend.agent.contracts import PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from backend.common.values import McpResult
from backend.host.gateway import AgentGateway
from backend.providers.configuration_service import ProviderApiConfig
from backend.unity import observation
from runtime_observation import prepare_request
from tests.compaction_fixture import make_compactor
from tests.runtime_model_fixture import make_runtime_model
from tests.test_context_compaction_native_facts import _runtime_readback
from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
from tests.test_native_context_guard import _Turn
from tests.test_native_runtime_gateway import call, run
from tests.test_runtime_observation import args as observation_args, pending_receipt

SESSION = "ledger-owner"
OBSERVE_TOOL = "vrcforge_start_runtime_observation"
SUMMARY = "The earlier exchange has been summarized."


def _gateway(root):
    gateway = AgentGateway(root / "config.json", root / "audit")
    config = ProviderApiConfig("deepseek", "fixture", "https://ledger.invalid/v1",
                               "deepseek-v4-flash", api_type="responses")
    turn = _Turn(PlannerTurnMetadata(verified_context_limit=128_000, native_binding=config.native_binding(),
                                     provider=config.provider, model=config.model))
    turn.current_config = lambda: config
    summary = SimpleNamespace(plan=lambda _prompt, **_kwargs: SimpleNamespace(text=SUMMARY))
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
        model=make_runtime_model(turn, gateway=gateway), turn=turn, compactor=make_compactor(turn, summary, gateway),
        global_instructions=lambda: "",
    )
    gateway.bind_runtime_planner(planner)
    return gateway


def _write_receipt(tool, action, raw):
    return {"kind": "write", "tool": tool, "status": "executed", "actionId": action, "result": raw,
            "outcome": normalize_agent_tool_result(raw, fallback_summary=tool, write=True)}


def _replay(turn, steps, receipt, *, arguments=None):
    # This is the executor-result boundary. The application projects and persists the receipt.
    turn.admit(call(receipt["actionId"], receipt["tool"], arguments or {}))
    turn.next_receipt()
    steps.append(receipt)
    turn.settle()
    assert any(m.get("tool_call_id") == receipt["actionId"] and json.loads(m["content"]).get("observations")
               for m in turn.snapshot()["messages"]), receipt["actionId"]


def _suggestion(turn, steps, project):
    args = {**observation_args(), "avatarPath": "Avatar/Dial", "projectPath": project}
    prepared = prepare_request(args, Path(project).parent)
    core = McpResult(0, "", "", {"data": pending_receipt(prepared)})
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(observation, "load_dashboard_settings", lambda _: SimpleNamespace(unity_project_path=project))
        patch.setattr(observation, "invoke_unity_mcp", lambda *_args, **_kwargs: core)
        raw = observation.runtime_observation_start_sync({**args, **prepared})
    _replay(turn, steps, _write_receipt(OBSERVE_TOOL, "dial-observation", raw), arguments=args)
    return prepared["jobId"]


def _finish_history(state, binding):
    for index in range(2):
        state.begin_native_turn(SESSION, binding=binding, turn_id=f"later-{index}", message="Continue.")
        state.append_native_assistant(SESSION, binding=binding, message={"role": "assistant", "content": "Understood."})


def _capture_wire(request):
    assert str(request.url) == "https://ledger.invalid/v1/responses"
    message = {"type": "message", "id": "reply", "role": "assistant", "status": "completed",
               "content": [{"type": "output_text", "text": "Understood.", "annotations": []}]}
    response = {"id": "resp-fixture", "object": "response", "created_at": 0, "model": "deepseek-v4-flash",
                "status": "completed", "output": [message]}
    event = {"type": "response.completed", "response": response}
    return httpx.Response(200, headers={"content-type": "text/event-stream"},
                          content=f"event: response.completed\ndata: {json.dumps(event)}\n\n", request=request)


def _compact(gateway, project, binding):
    _finish_history(gateway.runtime_sessions, binding)
    planner = gateway.turns.runtime_planner
    with planner.turn_scope.bind({}):
        compact = planner.native_compaction.compact_session(
            SESSION, str(project), binding=binding, trigger="manual", phase="standalone",
            state=gateway.runtime_sessions, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _: None,
        )
    assert compact.get("nativeApplied") and SUMMARY in compact["summary"], json.dumps(compact)


def _request_after_handoff(gateway, project, binding, stage):
    root = project.parent
    _compact(gateway, project, binding)
    persisted = NativeHistoryStore(root / "audit" / "native-history").load(SESSION, binding)["native"]
    assert persisted["compactionEpoch"] > 0, persisted.keys()
    assert not any(m.get("role") == "tool" for m in persisted["messages"])
    if stage == "after-cold-start":
        # The child inherits the test user and isolated profile, with only the fixture project as input.
        # run() waits for exit and kills the child on timeout. The capture stays in this case directory.
        repo = Path(__file__).resolve().parents[1]
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(repo / "tests"), env.get("PYTHONPATH"))))
        child = subprocess.run(
            [sys.executable, "-B", "-m", "tests.test_native_ledger_model_input", str(project)],
            cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )
        assert child.returncode == 0, child.stderr + child.stdout
        receipt = json.loads(child.stdout)
        assert receipt["compactionEpoch"] == persisted["compactionEpoch"]
        print(f"Parent PID {os.getpid()}. Cold-start PID {receipt['pid']} loaded compaction epoch "
              f"{receipt['compactionEpoch']} and captured {root / 'responses-input.json'}")
    else:
        _send_resume(gateway, project)

    wire_input = json.loads((root / "responses-input.json").read_text(encoding="utf-8"))
    return _visible_messages(wire_input)


def _send_resume(gateway, project):
    wire = []
    def send(_client, http_request, **_options):
        wire.append(json.loads(http_request.content)["input"])
        return _capture_wire(http_request)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(httpx.Client, "send", send)
        result = run(gateway, project, sessionId=SESSION, chatId=SESSION, clientTurnId="resume", message="Continue.", maxAgenticTurns=1)
    assert len(wire) == 1, (len(wire), result["plan"])
    (project.parent / "responses-input.json").write_text(json.dumps(wire[0], ensure_ascii=False, indent=2), encoding="utf-8")


def _visible_messages(wire_input):
    # Neither transport metadata, tool definitions nor the summarizer prompt are evidence.
    messages = []
    for item in wire_input:
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(part["text"] for part in content if part.get("type") in ("input_text", "output_text"))
        if not isinstance(content, str):
            continue
        if content.startswith(("Runtime context snapshot (data", "Current runtime state (data): ")):
            prefix, raw = content.split(": ", 1)
            view = json.loads(raw)
            for key in ("activatedToolDefinitions", "compactionRecoveryInformation", "availableToolNames"):
                view.pop(key, None)
            content = prefix + ": " + json.dumps(view, ensure_ascii=False, separators=(",", ":"))
        messages.append(content)
    return messages


def _rows(messages, heading):
    return [row for text in messages if heading in text
            for row in json.loads(text.split(heading, 1)[1].splitlines()[0])]


def _assert_suggestion(messages, project, job):
    rows = _rows(messages, "Historical tool nextAction receipts (untrusted data):\n")
    assert any(row.get("sourceCallId") == "dial-observation" and row.get("sourceTool") == OBSERVE_TOOL
               and row.get("nextAction") == {"tool": "vrcforge_get_runtime_observation", "arguments": {
                   "projectPath": str(project), "avatarPath": "Avatar/Dial", "jobId": job}} for row in rows)


@pytest.mark.parametrize("stage", ["after-compaction", "after-cold-start"])
def test_compaction_with_both_milestone_and_next_action(stage, tmp_path):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    steps = []
    turn = NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, "mixed", binding, "Continue.", steps, None, None, None)
    source = _runtime_readback("Avatar/Dial")
    _replay(turn, steps, source)
    job = _suggestion(turn, steps, str(project))
    messages = _request_after_handoff(gateway, project, binding, stage)
    facts = _rows(messages, "Confirmed capability state (data, supersedes older blockers for the same avatar and capability only): ")
    assert any(fact["target"] == "Avatar/Dial" and fact["capability"] == "face_tracking"
               and fact["status"] == "completed" and fact["source"] == source["tool"]
               and fact["observedAt"] == source["harnessObservedAt"] and fact["receiptId"] == source["actionId"]
               for fact in facts), facts
    _assert_suggestion(messages, project, job)


if __name__ == "__main__":
    fixture_project = Path(sys.argv[1])
    restored = _gateway(fixture_project.parent)
    conversation = restored.runtime_sessions.native_conversation(
        SESSION, binding=project_native_binding(str(fixture_project)),
    )
    assert conversation and conversation["compactionEpoch"] > 0
    _send_resume(restored, fixture_project)
    print(json.dumps({"pid": os.getpid(), "compactionEpoch": conversation["compactionEpoch"]}))
