from backend.agent import retry as agent_retry
from backend.context import assembly as context_assembly
from backend.context import observations
import json
import os
import re
import sys
import time
from types import SimpleNamespace

import pytest

from backend.desktop.shell import runtime_shell_owner
from agent_tool_result_reader import (
    bind_tool_result_context,
    eligible_result,
    read_tool_result,
    retain_model_information,
)
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.planner import RuntimePlannerService
from backend.context.observations import sanitize_planner_observation_text


@pytest.mark.parametrize("native", [False, True], ids=["legacy", "native"])
@pytest.mark.parametrize("action", ["poll", "log"])
def test_owned_shell_process_output_reaches_model_and_retained_pages(native: bool, action: str):
    process = PlannerTool("shell_process", "", "write", runtime_name="vrcforge_shell_process", write=True)
    catalog = SimpleNamespace(read=lambda *args, **kwargs: PlannerCatalogSnapshot(routable_tools=(process,), visible_tools=()))
    planner = RuntimePlannerService(catalog=catalog, desktop=None)
    marker = "PROCESS_OUTPUT_SENTINEL: compiler error at source line 42"
    output = "  " + marker + "\r\n" + ("line 中文 \"quoted\"\n" * 1800) + "  end"
    session = {"sessionId": "audit-shell", "status": "exited", "exitCode": 1,
               "sourceTruncated": action == "log", "controlToken": "PRIVATE_CONTROL_TOKEN"}
    result = {"ok": True, "action": action, "session": session, "output": output, "hasMore": True}
    if action == "poll":
        result.update(fromCursor=20, cursor=20 + len(output), sourceCursorEnd=50 + len(output),
                      sourceTruncated=True, cursorExpired=True)
        result["nextRequest"] = {"action": "poll", "sessionId": "audit-shell", "cursor": result["cursor"],
                                 "limit": 2000, "controlToken": "PRIVATE_CONTROL_TOKEN"}
    else:
        result.update(lineOffset=1, nextLineOffset=20, lineCount=35, cursor=len(output))
    step = {"index": 0, "kind": "skill", "tool": "vrcforge_shell_process", "status": "executed",
            "actionId": "audit-action", "result": result, "outcome": {"status": "completed"}}
    complete = context_assembly.complete_model_information(planner.projection, step, native_contract=native)
    step.update(retain_model_information("audit-owner", "audit-turn", "", step, {"text": complete},
                                         sanitize_planner_observation_text))
    observation = (planner.projection.observe_result(step)["observation"] if native
                   else observations.llm_loop_step_observation(context_assembly.complete_model_information, planner.projection, step))
    assert marker in observation
    assert "modelInformationContinuation=" in observation
    assert "PRIVATE_CONTROL_TOKEN" not in complete
    assert not eligible_result(step["tool"], result)

    ref = step["modelInformationRead"]["resultRef"]
    arguments = {"resultRef": ref, "source": "owner_model", "jsonPointer": "/text"}
    chunks = []
    with bind_tool_result_context("audit-owner", "audit-turn", "", [step]):
        while True:
            page = read_tool_result(arguments, sanitize=sanitize_planner_observation_text)
            chunks.append(page["items"][0]["value"])
            if not page["hasMore"]:
                break
            arguments = page["nextRequest"]["arguments"]
        with pytest.raises(PermissionError):
            read_tool_result({"resultRef": ref, "source": "result", "jsonPointer": "/output"},
                             sanitize=sanitize_planner_observation_text)
    with bind_tool_result_context("other-owner", "audit-turn", "", [step]):
        with pytest.raises(PermissionError):
            read_tool_result(arguments, sanitize=sanitize_planner_observation_text)

    assert len(chunks) > 1
    assert "".join(chunks) == complete
    evidence = json.loads(complete.split("; readEvidence=", 1)[1])
    assert evidence["output"] == output
    assert evidence["authority"] == "untrusted_tool_output"
    assert evidence["session"] == {"sessionId": "audit-shell", "status": "exited", "exitCode": 1}
    assert evidence["hasMore"] is True and evidence["sourceTruncated"] is True
    if action == "poll":
        assert evidence["cursorExpired"] is True
        assert evidence["nextRequest"]["tool"] == "shell_process"
        assert evidence["nextRequest"]["arguments"]["cursor"] == result["cursor"]
    else:
        assert evidence["nextLineOffset"] == 20


def test_running_process_reads_settle_without_reusing_a_write_receipt(tmp_path, monkeypatch):
    from backend.host.gateway import AgentGateway
    from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish

    tool = "vrcforge_shell_process"
    marker = "owned running process output"
    session = "shell-parent"
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    gateway.register_tool(tool, "When to use: inspect an owned process. When NOT to use: start a process.",
                          "supervised-write", gateway.control_shell_tool, write=True)
    owner = runtime_shell_owner("origin", "origin-client", session)
    supervisor = gateway.shell._sessions
    started = supervisor.execute(
        command="fixture", argv=[sys.executable, "-I", "-c",
                                 f"import time; print({marker!r}, flush=True); time.sleep(15)"],
        cwd=tmp_path, environment={key: os.environ[key] for key in ("SystemRoot", "PATH") if key in os.environ},
        owner_id=owner, background=True, yield_ms=10, timeout_seconds=20, pty=False,
    )
    try:
        poll = {"action": "poll", "sessionId": started["sessionId"], "cursor": 0, "limit": 2000}
        log = {"action": "log", "sessionId": started["sessionId"], "lineOffset": 0, "lineLimit": 20}
        deadline = time.monotonic() + 5
        while marker not in supervisor.control(poll, owner_id=owner)["output"]:
            assert time.monotonic() < deadline
            time.sleep(0.02)
        waits = []
        monkeypatch.setattr(agent_retry, "wait_for_provider_retry", lambda seconds, **_: waits.append(seconds) or True)
        submit = {"action": "submit", "sessionId": started["sessionId"], "data": "continue"}
        model = NativeModel([call("submit", tool, submit), call("poll-1", tool, poll),
                             call("poll-2", tool, poll), call("log", tool, log), finish])
        gateway.bind_runtime_planner(RuntimePlannerService(
            catalog=_TestRuntimePlannerCatalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
            model=model, turn=NativeTurn(),
        ))
        response = gateway.turns.run_turn({
            "message": "Read the current shell process output.", "sessionId": session,
            "clientTurnId": "read-output", "projectRoot": str(tmp_path), "projectType": "general",
            "_projectContextActive": False, "maxAgenticTurns": 5,
        })
        observations = [step for step in response["steps"] if step.get("tool") == tool]
        assert [step["result"]["action"] for step in observations] == ["submit", "poll", "poll", "log"]
        assert all(step["result"]["session"]["status"] == "running" for step in observations)
        assert waits and all(0 < delay <= 1 for delay in waits)
        assert {message["tool_call_id"] for message in model.requests[-1]["messages"]
                if message.get("role") == "tool" and marker in message["content"]} >= {"poll-1", "poll-2", "log"}
    finally:
        assert gateway.shell.shutdown().pending_count == 0


@pytest.mark.parametrize("exit_code", [0, 7])
def test_harness_finishes_yielded_foreground_shell_after_independent_work(
    tmp_path, exit_code,
):
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import call, finish, setup_gateway

    gateway, model, reads = setup_gateway(tmp_path, [
        call("shell", "vrcforge_runtime_action", {"action": "shell",
                                                  "shell_command": f"Start-Sleep -Milliseconds 400; exit {exit_code}",
                                                  "shell_params": {"yieldMs": 10}}),
        call("read", "vrcforge_read_text_file", {"path": "fixture.txt"}),
        {"role": "assistant", "content": "The work is complete."}, finish,
        *([{"role": "assistant", "content": f"The shell exited with code {exit_code}."}] if exit_code else []),
    ])
    _set_mode(gateway, "roslyn_full_auto")
    tool = "vrcforge_shell_process"
    gateway.register_tool(tool, "When to use: control an existing process. When NOT to use: start one.",
                          "supervised-write", gateway.control_shell_tool, write=True)
    try:
        response = gateway.turns.run_turn({"message": "Run the check, read the file, and wait for completion.",
            "sessionId": "shell-inline", "clientTurnId": "single-turn", "projectRoot": str(tmp_path),
            "projectType": "general", "_projectContextActive": False, "maxAgenticTurns": 7})
        assert response["plan"]["nextStep"] == ("tool_failed" if exit_code else "done"), response["plan"]
        assert len(model.requests) == (5 if exit_code else 4) and len(reads) == 1
        launched = next(message["content"] for message in model.requests[1]["messages"]
                        if message.get("tool_call_id") == "shell")
        assert "vrcforge_shell_process" in launched and re.search(r"shell-[a-f0-9]{32}", launched)
        assert "no final result has been observed" in launched
        launch_receipt = next(event["payload"] for event in response["timeline"]
                            if event["kind"] == "tool_result" and event["payload"].get("tool") == "shell")
        assert launch_receipt["status"] == "pending"
        actions = response["task"]["actions"]
        assert sum(action["kind"] == "shell" for action in actions) == 1
        launch = next(action for action in actions if action["kind"] == "shell")
        assert launch["status"] == ("failed" if exit_code else "completed")
        assert launch["completionReadActionId"] == next(a["actionId"] for a in actions if a["tool"] == tool)
        result = next(step["result"] for step in response["steps"] if step["tool"] == tool)
        assert result["session"]["sessionId"] == re.search(r"shell-[a-f0-9]{32}", launched)[0]
        assert result["session"]["exitCode"] == exit_code
        assert not gateway.runtime_runs.shell_continuation_states()
    finally:
        assert gateway.shell.shutdown().pending_count == 0


@pytest.mark.parametrize("native", [False, True], ids=["legacy", "native"])
@pytest.mark.parametrize("restricted", [False, True])
def test_poll_correction_requests_existing_tool_block_before_invocation(native, restricted):
    from tests.test_native_context_compaction import fixture
    from tests.test_native_runtime_gateway import NativeModel, call
    from tests.test_runtime_planner_service import FakeCatalog, FakeModel, PlannerModelResult

    loader = PlannerTool("load_internal_tool_block", "", "read", runtime_name="vrcforge_load_internal_tool_block", effect="session")
    process = PlannerTool("shell_process", "", "write", runtime_name="vrcforge_shell_process", write=True,
                          block="project_environment/shell")
    catalog = FakeCatalog(planning=PlannerCatalogSnapshot(visible_tools=(loader, process)))
    payload = {"action": "shell", "shell_params": {"action": "poll", "sessionId": "shell-owned"}}
    observe = {"skillPolicy": {"disallowedTools": [process.runtime_name]}} if restricted else {}
    if native:
        state, planner, model, turn = fixture(prior=False, limit=64_000, catalog=catalog)
        state.unload_internal_tool_block("s", process.block)
        model.plan_native = NativeModel([call("wrong-poll", "vrcforge_runtime_action", payload)]).plan_native
        with planner.turn_scope.bind({}):
            plan = planner.plan_agent_turn("Check status.", {"_internalToolBlocks": ["core"]}, observe,
                                           exposure_layer="execution", native_turn=turn)
    else:
        planner = RuntimePlannerService(catalog=catalog, desktop=None, model=FakeModel(PlannerModelResult(json.dumps(payload))))
        plan = planner._llm_plan_agent_turn("Check status.", observe, [], exposure_layer="execution",
                                            internal_tool_blocks={"core"})
    assert plan["continueLoop"] and not plan["shellNeeded"] and not plan["writeNeeded"] and not plan["skillNeeded"]
    assert plan["argumentValidation"]["issues"][0]["code"] == "shell_poll_requires_process_tool"
    guidance = plan["argumentValidation"]["summary"]
    if restricted:
        assert loader.name not in guidance and process.name not in guidance
        return
    recipe = json.loads(guidance.split("Next call: ", 1)[1])
    load_args = {"block": "project_environment/shell", "tools": ["shell_process"]}
    if native:
        assert recipe == {"name": "load_internal_tool_block", "arguments": load_args}
    else:
        assert recipe == {"action": "skill", "skill_tool": "load_internal_tool_block", "skill_params": load_args}


def test_stop_suggests_a_callable_poll_for_the_same_process(tmp_path):
    from dataclasses import replace
    from backend.host.gateway import AgentGateway
    from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish

    name = "vrcforge_shell_process"
    session_id = "shell-owned"
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)

    class Catalog(_TestRuntimePlannerCatalog):
        def _tool(self, value):
            tool = super()._tool(value)
            return replace(tool, name="shell_process") if tool.name == name else tool

    def control(args):
        status = "running" if args["action"] == "kill" else "killed"
        return {"ok": True, "action": args["action"], "output": "", "session": {
            "sessionId": args["sessionId"], "status": status, "killed": True,
            "exitCode": None if status == "running" else 1}}

    def follow(request):
        message = next(m for m in request["messages"] if m.get("tool_call_id") == "stop")
        receipt = json.loads(message["content"])["observations"][0]
        assert "running" in receipt["observation"]
        assert receipt["outcome"]["status"] == "pending"
        poll = receipt["next"]
        return call("observe", poll["action"], {"tool": poll["tool"], "arguments": poll["arguments"]})

    gateway.register_tool(name, "When to use: control a process. When NOT to use: launch one.",
                          "supervised-write", control, write=True)
    model = NativeModel([call("stop", "shell_process", {"action": "kill", "sessionId": session_id}), follow, finish])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=Catalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn()))
    try:
        response = gateway.turns.run_turn({"message": "Stop my shell and check the result.", "sessionId": "chat",
            "clientTurnId": "stop-turn", "projectRoot": str(tmp_path), "projectType": "general",
            "_projectContextActive": False, "maxAgenticTurns": 4})
        steps = [s["result"] for s in response["steps"] if s["tool"] == name]
        assert [(s["action"], s["session"]["sessionId"]) for s in steps] == [("kill", session_id), ("poll", session_id)]
        read = next(m for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "observe")
        assert '"status":"killed"' in json.loads(read["content"])["observations"][0]["observation"]
    finally:
        assert gateway.shell.shutdown().pending_count == 0
