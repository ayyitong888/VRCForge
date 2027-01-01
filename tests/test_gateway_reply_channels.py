from dashboard_api_models import AgentRuntimeMessageRequest
from fastapi import HTTPException
from backend.transport.http import turns as turn_routes
import asyncio
import json
from unittest.mock import patch

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host import composition
from agent_runtime_event_projection import project_runtime_turn_event
from parameter_bit_packing import APPROVAL_SCHEMA, RESULT_SCHEMA
from backend.agent.planner import RuntimePlannerService
from tests.test_native_approval_success import _project
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import call, run, setup_gateway


START = "vrcforge_start_runtime_observation"
POLL = "vrcforge_get_runtime_observation"
REPORT = "已完成。\n\nGesture Manager 3.9.9 运行时采样 8 帧，衣柜恢复原装，已保存场景。\n"


def test_unread_page_does_not_replace_incomplete_reply_in_live_or_saved_history(tmp_path):
    first = "I have read the first page. The remaining records are still unchecked."
    candidate = call("first-report", "vrcforge_runtime_action", {
        "action": "reply", "reply": first, "completion_claim": {"satisfied": False},
    })
    gateway, model, _ = setup_gateway(tmp_path, [
        call("paged-read", "vrcforge_read_text_file", {"path": "notes.txt"}),
        candidate,
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda _: {
        "ok": True, "text": "first page", "hasMore": True,
        "nextRequest": {"tool": "vrcforge_read_text_file", "arguments": {"path": "notes.txt", "offset": 1}},
    }
    response = run(gateway, tmp_path)
    assert len(model.requests) == 2
    saved = gateway.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]
    for turn in (response, saved):
        assert [message["text"] for message in turn["plan"]["publicMessages"]
                if message["phase"] == "final_answer"] == [first]
        assert [event["payload"]["summary"] for event in turn["timeline"]
                if event["kind"] == "assistant" and event["payload"]["phase"] == "final_answer"] == [first]


@pytest.mark.parametrize("carrier, schema", [("preview", APPROVAL_SCHEMA), ("structuredContent", RESULT_SCHEMA)])
def test_ndmf_unavailable_budget_warning_remains_in_the_model_tool_channel(carrier, schema):
    warning = {"code": "ndmf_merged_parameter_usage_unavailable", "message": "NDMF source cost is unknown."}
    budget = {"verified": False, "maximumBits": 256, "warning": warning}
    result = {"ok": True, carrier: {"schema": schema, "budgetVerification": budget, "details": "x" * 60_000}}
    step = {"kind": "skill" if carrier == "preview" else "write", "status": "executed",
            "tool": "vrcforge_preview_parameter_bit_packing" if carrier == "preview" else "vrcforge_unity_mcp_write",
            "result": result, "outcome": {"status": "ok"}}

    planner = RuntimePlannerService(catalog=None, desktop=None)
    projected = planner.projection.observe_result(step)
    assert projected["budgetVerification"] == budget
    assert "budgetVerification=" not in projected["observation"]
    assert "reply" not in projected


@pytest.mark.parametrize("verified", [True, False])
def test_gesture_manager_observation_and_model_reply_keep_separate_states(tmp_path, verified):
    project = _project(tmp_path)
    avatar = "Avatar/Face Tracking [HD+HD (Quest)]"
    scope = {"avatarPath": avatar, "projectPath": str(project)}
    identity = {"jobId": "a" * 32, "avatarPath": avatar,
                "coreIdentity": "fixture-core|91"}
    poll = {"tool": POLL, "arguments": {**scope, "jobId": identity["jobId"], "stateDetail": "resource"}}
    next_page = {"tool": POLL, "arguments": {**poll["arguments"], "detailPage": 1, "stateDetail": "inline"}}
    receipt = {"schema": "vrcforge.runtime_observation.v1", "ok": True, **identity}
    observed = {**receipt, "status": "completed", "verified": verified, "committed": verified,
                "readback": {"jobId": identity["jobId"], "avatarPath": avatar, "frameCount": 9},
                "sampledFrameCount": 8, "hasMore": True, "truncated": True, "nextRequest": next_page}

    def finish(request):
        reads = [json.loads(message["content"]) for message in request["messages"] if message.get("role") == "tool"]
        evidence = [item["actionId"] for raw in reads for item in raw.get("observations", [])
                    if item.get("actionId")]
        return call("final-observation-report", "vrcforge_runtime_action", {
            "action": "reply", "reply": "运行时采样已结束。" if verified else REPORT,
            "completion_claim": {"satisfied": True, "evidence_action_ids": evidence},
        })

    read_calls = []
    gateway, model, _ = setup_gateway(tmp_path, [
        call("observe-start", START, scope),
        call("observe-status", POLL, poll["arguments"]), finish,
    ])
    _set_mode(gateway, "roslyn_full_auto")

    def start(_args):
        return {**receipt, "status": "pending", "nextAction": poll, "mutationStarted": True, "commitState": "pending"}

    gateway.register_tool(START, "When to use: start. When NOT to use: read.", "write", start, write=True)
    gateway.approval_transactions.register_write_handler(START, "Start observation", "medium", start,
                                                         pre_write_checkpoint_required=False)
    gateway.register_tool(POLL, "When to use: read. When NOT to use: start.", "plan/preview",
                          lambda args: read_calls.append(args) or observed, write=False, polling=True)
    result = run(gateway, project, message="检查衣柜运行效果并回报")
    terminal = {key: result["plan"].get(key) for key in ("nextStep", "reason", "businessStatus", "completionGate")}

    assert len(model.requests) == 3
    expected = "运行时采样已结束。" if verified else REPORT
    assert result["plan"]["reply"] == expected
    finals = [event["payload"] for event in result["timeline"] if event["kind"] == "assistant"
              and event["payload"].get("phase") == "final_answer"]
    assert finals[-1]["summary"] == expected and finals[-1]["messageId"], terminal
    assert finals[-1]["authorRole"] == "model"
    assert sum(final["summary"] == expected for final in finals) == 1
    saved = gateway.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]["plan"]
    assert saved["reply"] == expected
    assert saved.get("businessStatus") == result["plan"].get("businessStatus")
    read = next(step for step in result["steps"] if step.get("tool") == POLL)
    assert read["outcome"]["status"] == "truncated"
    assert read["outcome"]["nextRequest"] == next_page
    if verified:
        assert result["plan"]["nextStep"] == "done", terminal
        assert result["plan"]["task"]["status"] == "reported"
        assert "businessStatus" not in result["plan"]
        assert len(read_calls) == 1
    else:
        assert result["plan"]["nextStep"] == "waiting_for_tool", terminal
        assert result["plan"]["businessStatus"]["code"] == "tool_observation_unavailable"
        assert result["plan"]["businessStatus"]["pollTarget"] == poll
        assert result["plan"]["businessStatus"]["next"]["action"] == "follow_instruction"
        assert len(read_calls) == 2
        projected = project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})
        assert projected["plan"]["businessStatus"] == result["plan"]["businessStatus"]
        assert projected["plan"]["publicMessages"][0]["text"] == REPORT


def test_plan_mode_rejection_retains_model_commentary_and_never_fabricates_a_final(tmp_path):
    commentary = "我想保存这次预览。"
    gateway, _, _ = setup_gateway(tmp_path, [])
    with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", return_value={
        "planner": "llm", "summary": "A save proposal", "reply": commentary,
        "skillNeeded": True, "skillTool": "no_tool_needed_for_this_fixture",
    }):
        result = run(gateway, tmp_path, planMode=True)

    assert result["plan"]["nextStep"] == "plan_mode_blocked"
    assert result["plan"]["businessStatus"]["code"] == "plan_mode_blocked"
    assert result["plan"]["reply"] == commentary
    assert [(event["payload"]["phase"], event["payload"]["summary"])
            for event in result["timeline"] if event["kind"] == "assistant"] == [("commentary", commentary)]
    assert "error" not in result["turnStatus"]


@pytest.mark.parametrize("error,status,channel,code", [
    (AgentGatewayError("Read only", 409, cause_code="session_context_read_only"), 409,
     "businessStatus", "session_context_read_only"),
    (AgentGatewayError("Job missing", 404, cause_code="job_not_found"), 404, "businessStatus", "job_not_found"),
    (TimeoutError("transport deadline"), 504, "hardError", "provider_timeout"),
    (ConnectionError("transport disconnected"), 502, "hardError", "provider_connection_failed"),
])
def test_dashboard_http_status_does_not_turn_business_failures_into_hard_errors(error, status, channel, code):
    request = AgentRuntimeMessageRequest(message="Continue", session_id="fixture")
    with (
        patch.object(composition.AGENT_GATEWAY.turns, "run_turn", side_effect=error),
        pytest.raises(HTTPException) as caught,
    ):
        asyncio.run(turn_routes.app_agent_runtime_message(request))
    assert caught.value.status_code == status
    assert caught.value.detail[channel]["code"] == code
    assert ("hardError" in caught.value.detail) is (channel == "hardError")


@pytest.mark.parametrize("verified", [True, False])
def test_unread_page_does_not_replace_reply_after_a_write(tmp_path, monkeypatch, verified):
    import agent_task_loop
    from tests.test_native_approval_success import _setup_write, _write_replies

    project = _project(tmp_path)
    if verified:
        monkeypatch.setitem(agent_task_loop._VERIFICATION_PROFILES, "fixture", (("persistedReadback", True),))
        monkeypatch.setitem(agent_task_loop._TOOL_DEFAULT_VERIFICATION_PROFILE, "fixture_write", "fixture")
    original = "The selected entry was saved."
    gateway, model, writes, _ = _setup_write(project, [
        call("paged-read", "vrcforge_read_text_file", {"path": "notes.txt"}),
        *_write_replies(project), {"role": "assistant", "content": original},
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda _: {
        "ok": True, "text": "first page", "hasMore": True,
        "nextRequest": {"tool": "vrcforge_read_text_file", "arguments": {"path": "notes.txt", "offset": 1}},
    }
    _set_mode(gateway, "roslyn_full_auto")
    result = run(gateway, project, message="Save the selected entry.", projectRoot=str(project))
    assert len(writes) == 1
    assert result["plan"]["reply"] == original
    assert len(model.requests) == 4
    assert any(event["payload"].get("pagination", {}).get("hasMore") for event in result["timeline"])


def _work_gateway(tmp_path, replies):
    gateway, model, reads = setup_gateway(tmp_path, replies)
    gateway.register_tool("vrcforge_progress_replace", "When to use: record the list. When NOT to use: copy files.",
                          "plan/preview", gateway.progress_writes.replace, effect="session")
    return gateway, model, reads


def _work(call_id, status, *, first="completed"):
    return call(call_id, "vrcforge_progress_replace", {"items": [
        {"id": "first", "title": "First view", "status": first},
        {"id": "second", "title": "Second view", "status": status},
    ]})


def _report(key, text, satisfied, **fields):
    return call(key, "vrcforge_runtime_action", {
        "action": "reply", "reply": text, "completion_claim": {"satisfied": satisfied, **fields},
    })


def test_partial_report_is_delivered_without_turn_failure_or_false_goal_completion(tmp_path):
    from background_goal_runtime import classify_runtime_plan_outcome
    from backend.agent.settlement import terminal_turn_status

    gateway, model, _ = setup_gateway(tmp_path, [
        call("inspect", "vrcforge_read_text_file", {"path": "report.txt"}),
        _report("partial", "Only the first view has been checked.", False),
    ])
    result = run(gateway, tmp_path)
    assert len(model.requests) == 2
    assert result["task"]["status"] == "incomplete"
    assert terminal_turn_status(result["plan"])["status"] == "completed"
    assert classify_runtime_plan_outcome(result["plan"]) == ("parked", "incomplete")
    saved = gateway.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]
    for view in (result, saved, project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})):
        assert view["plan"]["taskCompletion"]["status"] == "incomplete"
        assert [row["text"] for row in view["plan"]["publicMessages"]] == ["Only the first view has been checked."]
        assert [row["payload"]["status"] for row in view["timeline"] if row["kind"] == "assistant"] == ["done"]


def test_progress_reaches_the_user_while_the_same_request_continues(tmp_path):
    from backend.compaction.reply_history import reply_attempts

    gateway, model, _ = _work_gateway(tmp_path, [
        _work("begin", "in_progress", first="pending"), _report("too-early", "Everything is ready.", True),
        _work("first-done", "in_progress"),
        _report("partial", "The second view still needs work.", False),
        {"role": "assistant", "content": "I can check it without repeating the first view."},
        _work("finish", "completed"), _report("deliver", "Both views checked.", True),
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert len(model.requests) == 7
    assert result["task"]["status"] == "reported"
    items = gateway.progress.model_context("native-session", str(tmp_path))["activeTodo"]
    assert [item["status"] for item in items] == ["completed", "completed"]
    expected = [("commentary", "The second view still needs work."),
                ("commentary", "I can check it without repeating the first view."),
                ("final_answer", "Both views checked.")]
    for turn in (result, gateway.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]):
        assert [(msg["phase"], msg["text"]) for msg in turn["plan"]["publicMessages"]] == expected
        assert [(row["payload"]["phase"], row["payload"]["summary"]) for row in turn["timeline"]
                if row["kind"] == "assistant" and row["payload"]["authorRole"] == "model"] == expected
        assert turn["plan"]["reply"] == "Both views checked."
    attempts, _ = reply_attempts(model.requests[-1]["messages"], {}, "Runtime context: ")
    by_call = {item["callId"]: item for item in attempts.values() if item.get("callId")}
    assert by_call["too-early"]["status"] == "withheld"
    assert by_call["partial"]["status"] == "accepted_by_host"
    assert by_call["partial"]["phase"] == "commentary"


def test_structured_blocker_reports_the_remaining_work_once_and_retains_its_owner(tmp_path):
    from chat_display_projection import project_response

    blocker = {"reason": "Device disconnected", "remaining": "Check motion", "assistance": "Reconnect the device"}
    gateway, model, _ = _work_gateway(tmp_path, [
        _work("begin", "in_progress"), _report("help", "Please reconnect the device to check motion.", False, blocker=blocker),
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert len(model.requests) == 2
    assert result["task"]["status"] == "blocked"
    assert result["plan"]["nextStep"] == "paused"
    assert result["plan"]["completionClaim"]["blocker"] == blocker
    saved = gateway.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]
    for view in (result, saved, project_response(result), project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})):
        assert view["plan"]["taskCompletion"]["status"] == "blocked"
        notice = view["plan"]["businessStatus"]
        assert (notice["message"], notice["detail"], notice["next"]) == tuple(blocker.values())
        assert [row["text"] for row in view["plan"]["publicMessages"]] == ["Please reconnect the device to check motion."]
    assert gateway.runtime_sessions.pending_task("native-session", str(tmp_path))["taskId"] == result["task"]["taskId"]
    assert [row["status"] for row in gateway.progress.model_context("native-session", str(tmp_path))["activeTodo"]] == [
        "completed", "in_progress"]
