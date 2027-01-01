"""Completion and shared Play accounting at the native worker boundary."""
import pytest

from agent_task_loop import AgentTaskLoop
from backend.agent.play_rounds import PlayRounds, owner_session
from backend.context import native
from backend.host import composition as host
from backend.tasks.subagents import child_terminal_result, child_failure_notes
from tests.test_native_runtime_gateway import AgentGateway
from tests.test_native_tool_ordering import resident_definitions, runtime_state


def test_worker_report_is_independent_of_exploratory_failures_and_unsatisfied_claims():
    raw = {"steps": [{"tool": "probe", "status": "failed", "error": "Unavailable path"}]}
    plan = {"reply": "Checked the scene.", "nextStep": "done",
            "task": {"status": "completed", "actions": [{"status": "failed"}, {"status": "completed"}]}}
    result = child_terminal_result(raw, plan, "completed", execution_worker=True)
    assert result["status"] == "completed" and result["finalReport"] == plan["reply"]
    assert "Unavailable path" in child_failure_notes(raw)[0]
    for status in ("reported", "unconfirmed"):
        plan["task"]["status"] = status
        delivered = child_terminal_result(raw, plan, "completed", execution_worker=True)
        assert delivered["status"] == "completed" and delivered["finalReport"] == plan["reply"]
        assert delivered["evidenceCoverage"] == {"taskStatus": status}
    plan["task"]["status"] = "failed"
    failed = child_terminal_result({}, plan, "failed", execution_worker=True)
    assert failed["status"] == "failed" and failed["finalReport"] == plan["reply"]
    assert "without a report" not in failed["error"]


def test_confirmed_operation_and_exact_readback_settle_only_correlated_writes():
    target = {"avatarPath": "Avatar", "projectPath": "D:/Project"}
    tool = "vrcforge_gesture_manager_set_parameter"
    loop = AgentTaskLoop("change")
    for key, status, value in [("old", "unknown", 1), ("other", "unknown", 2),
                               ("denied", "denied", 1), ("live", "running", 1)]:
        loop.record_action(kind="write", tool=tool, arguments=dict(target, parameterName="Option", value=value),
                           raw_result={}, outcome={"status": status}, action_id=key)
    resumed = AgentTaskLoop("change")
    resumed.resume_pending_task({"receipts": loop.pending_receipts()})
    manager = dict(avatarPath="Avatar", moduleConnected=True, runtimeParameters=[dict(name="Option", value=1)])
    read = dict(ok=True, targetAvatarPath="Avatar", isPlayMode=True, boundManagerCount=1, managers=[manager])
    for name, expected in [("Wrong", []), ("Option", ["old"])]:
        manager["runtimeParameters"][0]["name"] = name
        receipt = resumed.record_action(kind="skill", tool="vrcforge_gesture_manager_status", arguments=target,
                                        raw_result=read, outcome={"status": "ok"})
        assert receipt.get("correctedActionIds", []) == expected
    receipt = loop.record_action(kind="write", tool=tool, arguments=dict(target, parameterName="Option", value=1),
                                 raw_result={"readbackVerified": True}, outcome={"status": "done"}, action_id="retry")
    assert receipt["correctedActionIds"] == ["old"]


def test_play_reservations_are_shared_by_parent_and_child(tmp_path):
    sessions = AgentGateway(tmp_path / "config.json", tmp_path / "audit").runtime_sessions
    task = {"childSessionId": "child", "parentSessionId": "parent"}
    parent = PlayRounds(sessions, "parent", "project")
    child = PlayRounds(sessions, owner_session("child", True, "id", lambda _: {"task": task}), "project")
    parent.decision("允许本地播放测试", "question", "进入播放模式，最多 1 轮？")
    assert child.reserve("attempt") is None
    assert parent.reserve("race")["result"]["playRounds"]["pending"] == 1
    child.finish("attempt", {"status": "not_executed"})
    assert parent.reserve("retry") is None
    parent.finish("retry", {"result": {"isPlayMode": True, "readbackVerified": True}})
    assert child.reserve("extra")["result"]["playRounds"]["used"] == 1


@pytest.mark.parametrize("foreground", [True, False])
def test_delegate_request_separates_parent_desktop_from_child_roles(foreground):
    with host.RUNTIME_PLANNER.bind_tool_profile("execute"):
        with host.AGENT_GATEWAY.desktop.runtime_turn_context({"_projectType": "general"}, desktop_foreground=foreground):
            request, _ = native.build_native_plan_request(
                host.RUNTIME_PLANNER.projection, [], observe={"agentMode": "execute"}, exposure_layer="execution",
                project_context_active=False, project_path="", internal_tool_blocks=["core"],
                global_instructions="", project_instructions="",
            )
    assert ("agent_desktop_action" in runtime_state(request)["availableToolNames"]) is foreground
    delegate = next(t for t in resident_definitions(request) if t["name"] == "delegate_subagent")
    role = delegate["parameters"]["properties"]["role"]
    assert "llm_worker" not in str(request)
    assert "desktop=available" not in role["description"]
    assert "No child role can use the desktop" in role["description"]


def test_empty_history_orchestrator_native_request_keeps_execution_subagent_role():
    with host.RUNTIME_PLANNER.bind_tool_profile("orchestrator"):
        request, _ = native.build_native_plan_request(
            host.RUNTIME_PLANNER.projection, [], observe={"agentMode": "orchestrator"}, exposure_layer="execution",
            project_context_active=False, project_path="", internal_tool_blocks=["core"],
            global_instructions="", project_instructions="",
        )

    delegate = next(t for t in resident_definitions(request) if t["name"] == "delegate_subagent")
    assert "llm_worker" in delegate["parameters"]["properties"]["role"]["enum"]


def test_child_receipts_keep_profiles_and_tool_limits_without_inheriting_foreground():
    with host.AGENT_GATEWAY.desktop.runtime_turn_context({"_projectType": "general"}, desktop_foreground=True):
        for role in host.AGENT_GATEWAY.external_catalog.roles:
            for tools in (None, [], ["vrcforge_read_text_file"]):
                result = host.SUB_AGENT_ACTIONS.capabilities(
                    dict(toolProfile=role.tool_profile, handler=role.handler, tools=tools))
                assert result["desktop"] is False and result["desktopReason"]
                assert result["toolProfile"] == role.tool_profile and result["tools"] == tools


def test_play_limit_only_binds_play_and_does_not_absorb_unlimited_requests(tmp_path):
    from backend.agent.play_rounds import play_limit

    assert play_limit("最多 2 次截图，进入 Play 测试") is None
    assert play_limit("进入 Play，最多 3 次截图") is None
    sessions = AgentGateway(tmp_path / "config.json", tmp_path / "audit").runtime_sessions
    meter = PlayRounds(sessions, "session", "project")
    meter.reserve("earlier")
    meter.decision("允许本地播放测试", "approved", "可以用 Gesture Manager 做最多 1 轮、每轮 60 秒？")
    assert meter.reserve("current") is None
    meter.decision("不同意最多 3 轮 Play", "declined")
    assert meter.reserve("next")["result"]["playRounds"]["limit"] == 1
