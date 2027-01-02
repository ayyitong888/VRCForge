from backend.agent import responses as planner_responses
from backend.context import native as native_context
from contextlib import nullcontext
from copy import deepcopy
import json
from unittest.mock import patch

import pytest

from backend.host.gateway import AgentGateway
from backend.agent.settlement import explicit_corrective_tool_failure
from backend.agent.contracts import PlannerModelResult, PlannerTurnMetadata
from backend.agent.planner import RuntimePlannerService
from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop


def call(call_id, name, arguments):
    if name == "vrcforge_load_internal_tool_block":
        name = "load_internal_tool_block"
    elif name == "vrcforge_unload_internal_tool_block":
        name = "unload_internal_tool_block"
    elif name not in {"vrcforge_runtime_action", "load_internal_tool_block",
                      "unload_internal_tool_block", "call_tool"}:
        arguments = {"tool": name, "arguments": arguments}
        name = "call_tool"
    return {"role": "assistant", "content": None, "reasoning_content": "private-fixture-replay",
            "tool_calls": [{"id": call_id, "type": "function", "function": {
                "name": name, "arguments": json.dumps(arguments)}}]}


class NativeTurn:
    def bind(self, request):
        return nullcontext(PlannerTurnMetadata(native_binding="fixture-provider-model-route"))


class NativeModel:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.requests = []

    def plan(self, prompt):
        raise AssertionError("Native bound turn must not use the legacy JSON planner")

    def plan_native(self, request):
        self.requests.append(deepcopy(request))
        receipt = next(self.replies)
        if callable(receipt):
            receipt = receipt(request)
        return PlannerModelResult("", assistant_message=receipt,
                                  finish_reason="tool_calls" if receipt.get("tool_calls") else "stop")


def finish(request):
    evidence = []
    for message in request["messages"]:
        if message["role"] == "tool":
            for item in json.loads(message["content"]).get("observations", []):
                if item.get("actionId") and item.get("outcome", {}).get("status") == "ok":
                    evidence.append(item["actionId"])
    return call("final", "vrcforge_runtime_action", {
        "action": "reply", "reply": "Checked", "completion_claim": {
            "satisfied": True, "evidence_action_ids": list(dict.fromkeys(evidence))}})


def budgeted_request_history(request):
    messages = request["messages"]
    from agent_scan_result_policy import is_scan_result_policy_message
    from agent_runtime_session_state import AgentRuntimeSessionState, native_runtime_state_content, NATIVE_RUNTIME_STATE_PREFIX
    states = [message for message in messages if AgentRuntimeSessionState._is_native_runtime_state_message(message)]
    assert states
    for message in states:
        state = json.loads(native_runtime_state_content(message)[len(NATIVE_RUNTIME_STATE_PREFIX):])
        assert "modelTurnBudget" not in state
    history = [message for message in messages if message not in states
               and not (message.get("runtimeObservation") is True and str(message.get("content", "")).startswith(
                   "Runtime context snapshot (data, not user instructions or authorization): "))]
    policies = [message for message in history if is_scan_result_policy_message(message)]
    assert len(policies) <= 1
    return history


def runtime_state(request):
    message = request["messages"][-1]
    assert message["role"] == "system"
    prefix, separator, payload = message["content"].partition(": ")
    assert separator and prefix == "Current runtime state (data)"
    return json.loads(payload)


def setup_gateway(tmp_path, replies):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    invoked = []
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
                          "plan/preview", lambda params: invoked.append(params) or {"text": "fixture-body"}, write=False)
    model = NativeModel(replies)
    planner = RuntimePlannerService(catalog=_TestRuntimePlannerCatalog(gateway),
                                    desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn())
    gateway.bind_runtime_planner(planner)
    return gateway, model, invoked


def run(gateway, tmp_path, *, desktop_foreground=False, **params):
    request = {"message": "Read this file", "sessionId": "native-session", "clientTurnId": "native-turn",
               "projectRoot": str(tmp_path), "maxAgenticTurns": 5, **params}
    request.setdefault("_humanUserMessageSource", {"source": "app_user_message", **{
        key: request[key] for key in ("message", "sessionId", "clientTurnId", "projectRoot")},
    })
    return gateway.turns.run_turn(request, desktop_foreground=desktop_foreground)


@pytest.mark.parametrize("bound", [False, True])
def test_turn_without_explicit_scope_passes_resolved_root_to_planner(tmp_path, bound):
    gateway, model, _ = setup_gateway(tmp_path, [{"role": "assistant", "content": "Done."}])
    run(gateway, tmp_path, projectRoot=str(tmp_path) if bound else "")
    assert runtime_state(model.requests[0])["projectContextActive"] is bound


def run_planning_continuation(gateway, tmp_path):
    """Exercise a saved planning layer without changing ordinary turn defaults."""
    params = {"message": "Read this file", "sessionId": "native-session",
              "clientTurnId": "native-turn", "projectRoot": str(tmp_path),
              "maxAgenticTurns": 5}
    context = {"objective": params["message"], "sessionId": "native-session",
               "clientTurnId": "native-turn", "projectRoot": str(tmp_path),
               "exposureLayer": "planning"}
    with gateway.turns.runtime_planner.turn_scope.bind(params):
        return gateway.turns.execute(
            params, task_continuation={"context": context, "completion": {"status": "completed"}},
        )


@pytest.mark.parametrize("finished_work", [True, False])
def test_full_permission_todo_advisory_follows_completed_work_without_replacing_reply(tmp_path, finished_work):
    from backend.tasks.progress import ProgressEvidence

    text = "The check is complete." if finished_work else "I can explain how the check works."
    replies = [call("read", "vrcforge_read_text_file", {"path": "source.txt"})] if finished_work else []
    gateway, model, invoked = setup_gateway(tmp_path, [*replies, {"role": "assistant", "content": text}])
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway.progress.replace({**scope, "items": [
        {"id": "first", "title": "Check all outfit layers", "status": "in_progress"},
        {"id": "finished", "title": "Show default outfit", "status": "completed"},
    ]}, ProgressEvidence())

    result = run(gateway, tmp_path)

    assert result["plan"]["nextStep"] == "done" and result["plan"]["reply"] == text
    if finished_work:
        assert result["plan"]["todoCompletionAdvisory"]["items"] == [
            {"progressId": "first", "title": "Check all outfit layers", "status": "in_progress"},
        ]
    else:
        assert "todoCompletionAdvisory" not in result["plan"]
    assert len(model.requests) == len(replies) + 1 and len(invoked) == len(replies)
    assert gateway.progress.find("first", scope)["status"] == "in_progress"


def test_native_reply_with_active_todo_pairs_before_persisting_hidden_advisory(tmp_path):
    from agent_native_history_store import project_native_binding
    from backend.tasks.progress import ProgressEvidence

    gateway, model, invoked = setup_gateway(tmp_path, [call(
        "reply-with-todo",
        "vrcforge_runtime_action",
        {"action": "reply", "reply": "Accepted.", "completion_claim": {"satisfied": True}},
    )])
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway.progress.replace({**scope, "items": [
        {"id": "unfinished-check", "title": "Verify the synthetic result", "status": "in_progress"},
    ]}, ProgressEvidence())

    result = run(gateway, tmp_path, message="Confirm this synthetic result.")

    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Accepted."
    assert result["plan"]["todoCompletionAdvisory"]["items"] == [
        {"progressId": "unfinished-check", "title": "Verify the synthetic result", "status": "in_progress"},
    ]
    assert len(model.requests) == 1 and not invoked
    snapshot = gateway.runtime_sessions.native_conversation(
        "native-session", binding=project_native_binding(str(tmp_path)),
    )
    assert snapshot is not None
    assert gateway.runtime_sessions._native_pending(snapshot) == set()
    assistant_index = next(i for i, message in enumerate(snapshot["messages"])
                           if any(call_item.get("id") == "reply-with-todo"
                                  for call_item in message.get("tool_calls", [])))
    tool_indices = [i for i, message in enumerate(snapshot["messages"])
                    if message.get("role") == "tool" and message.get("tool_call_id") == "reply-with-todo"]
    reminders = [(i, message) for i, message in enumerate(snapshot["messages"])
                 if str(message.get("content") or "").startswith("Runtime TODO reminder (data): ")]
    assert len(tool_indices) == 1
    assert len(reminders) == 1
    assert assistant_index < tool_indices[0] < reminders[0][0]


def test_native_reply_with_active_todo_after_prior_read_keeps_unique_pairs(tmp_path):
    from agent_native_history_store import project_native_binding
    from backend.tasks.progress import ProgressEvidence

    def alternate_finish(request):
        receipt = finish(request)
        receipt["tool_calls"][0]["id"] = "alternate-finish-call"
        return receipt

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("alternate-read-call", "vrcforge_read_text_file", {"path": "sample.txt"}),
        alternate_finish,
    ])
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway.progress.replace({**scope, "items": [
        {"id": "alternate-check", "title": "Verify the second synthetic sample", "status": "in_progress"},
    ]}, ProgressEvidence())

    result = run(gateway, tmp_path, message="Inspect a different sample, then summarize it.")

    assert result["plan"]["nextStep"] == "done"
    assert len(model.requests) == 2 and len(invoked) == 1
    snapshot = gateway.runtime_sessions.native_conversation(
        "native-session", binding=project_native_binding(str(tmp_path)),
    )
    assert snapshot is not None
    all_calls = [call_item.get("id") for message in snapshot["messages"]
                 for call_item in message.get("tool_calls", [])]
    tool_results = [message.get("tool_call_id") for message in snapshot["messages"]
                    if message.get("role") == "tool"]
    assert all_calls == ["alternate-read-call", "alternate-finish-call"]
    assert tool_results.count("alternate-read-call") == 1
    assert tool_results.count("alternate-finish-call") == 1
    reminders = [(i, message) for i, message in enumerate(snapshot["messages"])
                 if str(message.get("content") or "").startswith("Runtime TODO reminder (data): ")]
    final_tool_index = next(i for i, message in enumerate(snapshot["messages"])
                            if message.get("role") == "tool"
                            and message.get("tool_call_id") == "alternate-finish-call")
    assert len(reminders) == 1 and final_tool_index < reminders[0][0]


def test_native_todo_reminder_waits_for_nonterminal_call_settlement(tmp_path):
    from agent_runtime_native_turn import NativeRuntimeTurn

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")

    class Planner:
        @staticmethod
        def native_result_observation(item, **_kwargs):
            return item

    turn = NativeRuntimeTurn(
        gateway.runtime_sessions, Planner().native_result_observation,
        "nonterminal-reminder-session", "nonterminal-reminder-turn", "fixture-binding",
        "continue a synthetic paged read", [], None, None, None,
    )
    turn.admit(call("nonterminal-reply-call", "vrcforge_runtime_action", {
        "action": "reply", "reply": "Continue the read.",
    }), tool_names=["vrcforge_runtime_action"])
    turn.next_receipt()
    reminder = "Runtime TODO reminder (data): synthetic continuation guidance"
    turn.append_hidden(reminder)

    before = turn.snapshot()
    assert gateway.runtime_sessions._native_pending(before) == {"nonterminal-reply-call"}
    assert all(message.get("content") != reminder for message in before["messages"])

    turn.settle()

    after = turn.snapshot()
    assert gateway.runtime_sessions._native_pending(after) == set()
    call_index = next(i for i, message in enumerate(after["messages"])
                      if any(item.get("id") == "nonterminal-reply-call"
                             for item in message.get("tool_calls", [])))
    tool_index = next(i for i, message in enumerate(after["messages"])
                      if message.get("role") == "tool"
                      and message.get("tool_call_id") == "nonterminal-reply-call")
    reminder_indices = [i for i, message in enumerate(after["messages"])
                        if message.get("content") == reminder]
    assert after["messages"][reminder_indices[0]]["role"] == "system"
    assert call_index < tool_index < reminder_indices[0]
    assert len(reminder_indices) == 1
    assert turn.request_history()[0][reminder_indices[0]]["content"] == reminder


@pytest.mark.parametrize("error_code, reject_retry", [
    ("context_length_exceeded", False),
    ("context_length_exceeded", True),
    ("invalid_request_error", False),
])
def test_input_overflow_compacts_and_retries_without_replaying_the_read(tmp_path, error_code, reject_retry):
    import httpx
    from openai import BadRequestError
    from tests.test_native_context_compaction import Compactor

    def reject(_request):
        body = {"error": {"code": error_code, "param": "input", "message": "Request rejected."}}
        response = httpx.Response(400, request=httpx.Request("POST", "https://provider.example/v1/responses"))
        raise BadRequestError("Request rejected.", response=response, body=body)

    gateway, model, invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "Old settled diagnostic. " * 1_000},
        call("overflow-read", "vrcforge_read_text_file", {"path": "a.txt"}),
        reject,
        reject if reject_retry else {"role": "assistant", "content": "Checked."},
    ])
    compactor = Compactor()
    gateway.turns.runtime_planner._compactor = compactor
    assert run(gateway, tmp_path, clientTurnId="overflow-seed")["plan"]["nextStep"] == "done"

    result = run(gateway, tmp_path)
    plan = result["plan"]

    assert len(invoked) == 1
    if error_code == "context_length_exceeded":
        assert len(model.requests) == 4
        assert len(compactor.calls) == 1
        assert len(json.dumps(model.requests[-1])) < len(json.dumps(model.requests[-2]))
        assert plan["nextStep"] == ("planner_failed" if reject_retry else "done")
        if reject_retry:
            assert plan["plannerFailure"]["code"] == "context_window_exceeded"
    else:
        assert len(model.requests) == 3
        assert not compactor.calls
        assert plan["nextStep"] == "planner_failed"


@pytest.mark.parametrize("outcome", ["completed", "cancelled", "failed"])
def test_automatic_compaction_stream_settles_before_any_continuation_request(tmp_path, outcome):
    import httpx
    from openai import BadRequestError
    from tests.test_native_context_compaction import Compactor

    elapsed = 0
    observed = []
    compaction_events = []

    def reject(_request):
        body = {"error": {"code": "context_length_exceeded", "param": "input", "message": "Request rejected."}}
        response = httpx.Response(400, request=httpx.Request("POST", "https://provider.example/v1/responses"))
        raise BadRequestError("Request rejected.", response=response, body=body)

    def compact():
        nonlocal elapsed
        elapsed += 113
        if outcome == "cancelled":
            gateway._runtime_session_state.mark_cancel_requested(
                session_id="native-session", client_turn_id="native-turn",
            )
        elif outcome == "failed":
            raise ConnectionError("summary provider failed")

    def ordinary_request(_request):
        nonlocal elapsed
        observed.append((elapsed, "ordinary_request"))
        elapsed += 16
        return {"role": "assistant", "content": "Checked."}

    gateway, model, invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "Old settled diagnostic. " * 1_000},
        call("overflow-read", "vrcforge_read_text_file", {"path": "a.txt"}),
        reject,
        ordinary_request,
    ])
    compactor = Compactor(hook=compact)
    gateway.turns.runtime_planner._compactor = compactor
    assert run(gateway, tmp_path, clientTurnId="overflow-seed")["plan"]["nextStep"] == "done"

    def observe(delta):
        event = delta["timelineEvent"]
        if event["kind"] == "context_compaction":
            observed.append((elapsed, event["payload"]["status"]))
            compaction_events.append(delta)

    gateway.turns._runtime_timeline_changed = observe
    gateway_phases = []
    gateway.turns._runtime_status_changed = lambda event: gateway_phases.append(event.get("phase"))
    result = run(gateway, tmp_path)
    assert observed == [(0, "started"), (113, outcome)] + ([(113, "ordinary_request")] if outcome == "completed" else [])
    for delta, phase in zip(compaction_events, ["compacting_context", "preparing"], strict=True):
        assert delta["sessionId"] == "native-session" and delta["clientTurnId"] == "native-turn"
        assert delta["turnId"] and delta["phase"] == phase
        assert "phase" not in delta["timelineEvent"]["payload"]
    assert elapsed == (129 if outcome == "completed" else 113)
    assert result["plan"]["nextStep"] == {"completed": "done", "cancelled": "cancelled", "failed": "planner_failed"}[outcome]
    assert len(model.requests) == (4 if outcome == "completed" else 3)
    assert len(compactor.calls) == len(invoked) == 1
    assert "waiting_for_model" not in gateway_phases


def test_normal_turn_direct_image_reaches_native_provider_without_vision_runner(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish,
    ])
    gateway.turns._vision_profile_enabled = lambda: False
    gateway.turns.vision_analyze_fn = lambda *_args: (_ for _ in ()).throw(AssertionError("vision runner must not run"))
    result = run(gateway, tmp_path, attachments=[{
        "id": "image-1", "name": "probe.png", "type": "image/png", "size": 68,
        "dataUrl": "data:image/png;base64,iVBORw0KGgo=", "payloadKind": "data_url",
    }])
    assert model.requests, result
    assert len(model.requests) == 2
    for request in model.requests:
        user = next(message for message in request["messages"] if message.get("role") == "user")
        assert {item["type"] for item in user["content"]} == {"text", "image_url"}
        assert user["content"][1]["image_url"]["url"].startswith("data:image/png;base64,")


@pytest.mark.parametrize("query", ["", "Locate the center of the selected object in image pixels."])
def test_desktop_vision_uses_current_tool_query_and_reports_image_space(tmp_path, query):
    from PIL import Image

    purpose = "Locate the Scene tab and the avatar center in image pixels."
    first = call("capture", "vrcforge_agent_desktop_action", {
        "action": "computer_use", "prompt": purpose,
        "params": {"operation": "window_state", "windowHandle": 7, "visionQuery": query},
    })
    gateway, model, _ = setup_gateway(tmp_path, [first, finish])
    path = tmp_path / "audit" / "desktop-captures" / "window.png"
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (712, 862)).save(path)
    frame = {"operation": "screenshot", "id": path.name, "windowHandle": 7, "artifactPath": str(path),
             "inputReady": True, "width": 712, "height": 862, "visionWidth": 594, "visionHeight": 720,
             "coordinateSpace": "vision"}
    gateway.register_tool(
        "vrcforge_agent_desktop_action", "When to use: inspect. When NOT to use: write.",
        "read/debug", lambda _: {"ok": True, "status": "completed", "action": "computer_use",
                                 "result": {"operation": "window_state", "screenshot": frame}},
        write=False, effect="write",
    )
    prompts = []
    gateway.turns.vision_analyze_fn = lambda text, images: prompts.append(text) or {
        "status": "analyzed", "text": "Center at (297, 360).",
    }
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    run(gateway, tmp_path, message="Unrelated opening request. " * 80, desktop_foreground=True)
    assert prompts[0].splitlines()[0] == (query or purpose)
    assert "Unrelated opening" not in prompts[0]
    assert "594x720" in prompts[0] and "712x862" in prompts[0]
    receipt = next(json.loads(m["content"])["observations"][0] for m in model.requests[1]["messages"]
                   if m.get("tool_call_id") == "capture")
    anchor = receipt["desktopWindowObservation"]
    assert (anchor["coordinateSpace"], anchor["visionWidth"], anchor["visionHeight"]) == ("vision", 594, 720)
    assert (anchor["width"], anchor["height"]) == (712, 862)


def test_native_desktop_read_receipt_settles_completed_dispatch_and_history(tmp_path):
    first = call("desktop-read-1", "vrcforge_agent_desktop_action", {
        "action": "computer_use", "params": {"operation": "list_windows"},
    })
    first["tool_calls"].extend(call("desktop-read-2", "vrcforge_agent_desktop_action", {
        "action": "computer_use", "params": {"operation": "list_windows"},
    })["tool_calls"])
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    invoked = []
    desktop_invoked = []
    gateway.register_tool(
        "vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
        "plan/preview", lambda params: invoked.append(params) or {"text": "fixture-body"}, write=False,
    )

    def list_windows(_params):
        desktop_invoked.append(_params)
        return {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "status": "completed",
            "action": "computer_use",
            "actionId": f"desktop-read-{len(desktop_invoked)}",
            "result": {
                "operation": "list_windows",
                "count": 1,
                "windows": [{"windowHandle": 7, "title": "Unity"}],
            },
        }

    gateway.register_tool(
        "vrcforge_agent_desktop_action",
        "When to use: inspect the desktop. When NOT to use: perform unrelated writes.",
        "read/debug", list_windows, write=False, effect="write",
    )
    model = NativeModel([first, finish])
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway),
        desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn(),
    )
    gateway.bind_runtime_planner(planner)
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    result = run(
        gateway, tmp_path, message="Inspect the current desktop windows",
        desktop_foreground=True,
    )

    assert len(desktop_invoked) == 2
    assert result["plan"]["nextStep"] == "done"
    assert result["task"]["status"] == "reported"
    assert result["turnStatus"]["status"] == "completed"
    observations = [
        json.loads(message["content"])["observations"][0]
        for message in model.requests[1]["messages"]
        if message.get("role") == "tool"
    ]
    assert [item["outcome"]["status"] for item in observations] == ["ok", "ok"]
    assert all("runtime_interrupted" not in json.dumps(item) for item in observations)
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    history_tools = [
        message for message in snapshot["messages"]
        if message.get("role") == "tool" and message.get("tool_call_id") in {"desktop-read-1", "desktop-read-2"}
    ]
    assert len(history_tools) == 2
    assert all("execution_unknown" not in message["content"] for message in history_tools)


def test_native_desktop_completed_interactive_write_reaches_next_model_as_pending(tmp_path):
    first = call("desktop-click-1", "vrcforge_agent_desktop_action", {
        "action": "computer_use",
        "params": {"operation": "click", "windowHandle": 7, "x": 10, "y": 20},
    })
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    desktop_invoked = []
    gateway.register_tool(
        "vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
        "plan/preview", lambda _params: {"text": "fixture-body"}, write=False,
    )

    def click(_params):
        desktop_invoked.append(_params)
        return {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "status": "completed",
            "action": "computer_use",
            "actionId": "desktop-click-1",
            "result": {"operation": "click", "windowHandle": 7, "x": 10, "y": 20},
        }

    gateway.register_tool(
        "vrcforge_agent_desktop_action",
        "When to use: inspect the desktop. When NOT to use: perform unrelated writes.",
        "read/debug", click, write=False, effect="write",
    )
    model = NativeModel([first, finish])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway),
        desktop=_TestRuntimePlannerDesktop(gateway), model=model, turn=NativeTurn(),
    ))
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    result = run(
        gateway, tmp_path, message="Click the current desktop control",
        desktop_foreground=True,
    )

    assert len(desktop_invoked) == 1
    assert len(model.requests) == 2
    observation = next(
        json.loads(message["content"])["observations"][0]
        for message in model.requests[1]["messages"]
        if message.get("role") == "tool" and message.get("tool_call_id") == "desktop-click-1"
    )
    assert observation["outcome"]["status"] == "pending"
    assert observation["outcome"]["persistenceState"] == "unknown"
    assert "runtime_interrupted" not in json.dumps(observation)
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Checked"
    assert [m["text"] for m in result["plan"]["publicMessages"]] == ["Checked"]
    pending = result["task"]["actions"][0]
    assert pending["status"] == "pending"
    assert result["task"]["unconfirmedActions"] == {pending["actionId"]: "write"}
    model_reply, notice = [e["payload"] for e in result["timeline"] if e["kind"] == "assistant"]
    assert model_reply["authorRole"] == "model" and model_reply["summary"] == "Checked"
    assert notice["authorRole"] == "runtime" and notice["status"] == "notice"
    assert "未确认" in notice["summary"] and "重试前" in notice["summary"]
    assert notice["summary"] not in result["plan"]["summary"]
    # A long run must keep the notice alongside the answer even when ordinary activity is paged out.
    from agent_runtime_event_projection import project_runtime_turn_event
    from chat_display_projection import project_response

    activity = [{"id": f"activity-{i}", "kind": "tool_call", "sequence": i, "payload": {}} for i in range(300)]
    source = {**result, "continuationSource": "foreground_completed", "timeline": activity + result["timeline"]}
    for view in (project_runtime_turn_event(source), project_response(source)):
        assert view["timelineTruncated"]
        assert [(e["payload"]["authorRole"], e["payload"]["summary"]) for e in view["timeline"]
                if e["kind"] == "assistant"] == [("model", "Checked"), ("runtime", notice["summary"])]
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    history_click = next(message for message in snapshot["messages"] if message.get("tool_call_id") == "desktop-click-1")
    assert "runtime_interrupted" not in history_click["content"]
    history_observation = json.loads(history_click["content"])["observations"][0]
    assert "do not repeat" in history_observation["next"]["instruction"]


@pytest.mark.parametrize("invalid_index", [0, 4])
def test_native_mixed_batch_keeps_schema_error_on_its_call(tmp_path, invalid_index):
    calls = [call(f"read-{i}", "vrcforge_read_text_file", {"path": f"{i}.txt"})["tool_calls"][0]
             for i in range(5)]
    calls[invalid_index]["function"]["arguments"] = json.dumps({
        "tool": "vrcforge_read_text_file", "parameters": {"path": []},
    })
    gateway, model, invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": None, "tool_calls": calls}, finish,
    ])
    gateway._tools["vrcforge_read_text_file"].category = "read/debug"
    result = run(gateway, tmp_path)

    assert sorted(item["path"] for item in invoked) == [f"{i}.txt" for i in range(5) if i != invalid_index]
    receipts = {msg["tool_call_id"]: json.loads(msg["content"])
                for msg in model.requests[-1]["messages"] if msg["role"] == "tool"}
    assert list(receipts) == [f"read-{i}" for i in range(5)]
    for index in range(5):
        observation, = receipts[f"read-{index}"]["observations"]
        if index == invalid_index:
            assert "Tool arguments" in observation["admissionError"]
            assert "path" in json.dumps(observation)
        else:
            assert observation["outcome"]["status"] == "ok"
            assert "admissionError" not in observation
    assert "taskCompletion" not in result["plan"]


def test_native_malformed_call_keeps_sibling_supervised_write_in_approval(tmp_path):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    project = str(tmp_path / "UnityProject")
    batch = call("ambiguous", "call_tool", {
        "tool": "fixture_write", "arguments": {"value": "one"}, "parameters": {"value": "two"},
    })
    batch["tool_calls"].extend(call("first-write", "fixture_write", {"projectRoot": project, "value": "pending-approval"})["tool_calls"])
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [batch, {"role": "assistant", "content": "Waiting for approval."}])
    _set_mode(gateway, "approval")
    result = run(gateway, tmp_path)

    assert not invoked
    assert len(gateway.approval_transactions.list_approvals()) == 1
    assert result["plan"]["nextStep"] == "needs_user_action"
    bad_step = next(step for step in result["steps"] if step.get("kind") == "planner_validation" and step.get("status") == "not_executed")
    assert bad_step["issues"][0]["code"] == "ambiguous_arguments"


def test_native_same_arguments_reads_have_separate_action_records(tmp_path):
    first = call("first-read", "vrcforge_read_text_file", {"path": "a.txt"})
    second = call("second-read", "vrcforge_read_text_file", {"path": "a.txt"})
    first["tool_calls"].extend(second["tool_calls"])
    gateway, model, invoked = setup_gateway(tmp_path, [first, finish])
    gateway._tools["vrcforge_read_text_file"].category = "read/debug"
    result = run(gateway, tmp_path)

    reads = [step for step in result["steps"] if step["tool"] == "vrcforge_read_text_file"]
    assert len(reads) == len(invoked) == 2
    assert len({step["actionId"] for step in reads}) == 2
    receipts = [json.loads(msg["content"]) for msg in model.requests[-1]["messages"]
                if msg.get("tool_call_id") in {"first-read", "second-read"}]
    assert [receipt["observations"][0]["actionId"] for receipt in receipts] == [
        step["actionId"] for step in reads
    ]


@pytest.mark.parametrize("same_receipt", [False, True])
def test_native_same_arguments_read_correction_requires_new_receipt(tmp_path, same_receipt):
    first = call("initial", "vrcforge_read_text_file", {"path": "a.txt"})
    second = call("repeat", "vrcforge_read_text_file", {"path": "a.txt"})
    receipts = [first, second]
    if same_receipt:
        first["tool_calls"].extend(second["tool_calls"])
        receipts = [first]
    gateway, _, invoked = setup_gateway(tmp_path, [*receipts, finish])
    def read(params):
        invoked.append(params)
        return {"ok": True, "text": "valid"} if len(invoked) == 2 else {"ok": False, "error": "read failed"}
    gateway._tools["vrcforge_read_text_file"].handler = read
    gateway._tools["vrcforge_read_text_file"].category = "read/debug"
    result = run(gateway, tmp_path)

    reads = [action for action in result["plan"]["task"]["actions"] if action["tool"] == "vrcforge_read_text_file"]
    assert len(reads) == len(invoked) == 2
    assert [action["status"] for action in reads] == ["failed" if same_receipt else "superseded", "completed"]
    if not same_receipt:
        assert reads[0]["supersededBy"] == reads[1]["actionId"]
        assert result["plan"]["nextStep"] == "done"


def test_native_resumed_approval_suppresses_queued_duplicate_write(tmp_path):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    args = {"projectRoot": str(tmp_path / "UnityProject"), "value": "same-effect"}
    first = call("first-write", "fixture_write", args)
    first["tool_calls"].extend(call("second-write", "fixture_write", args)["tool_calls"])
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [first, finish], handler_result={
        "ok": True, "status": "written", "committed": True, "commitState": "complete",
        "verified": True, "readback": {"value": args["value"]},
    })
    _set_mode(gateway, "approval")
    initial = run(gateway, tmp_path, message="Write the fixture")
    approval_id = initial["approval_id"]
    approval = gateway._approvals[approval_id]
    gateway.approval_transactions.approve(approval_id)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    result = gateway.continuations.resume_runtime_task_after_approval(approval, applied)

    assert result["plan"]["nextStep"] == "done"
    assert len(invoked) == 1
    receipts = {msg["tool_call_id"]: json.loads(msg["content"])
                for msg in model.requests[-1]["messages"] if msg["role"] == "tool"}
    assert receipts["first-write"]["status"] == "completed"
    assert receipts["second-write"]["observations"][0]["status"] == "suppressed"


def test_native_default_exposes_write_immediately_and_preserves_approval(tmp_path):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        call("write-1", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "x"}),
    ])
    _set_mode(gateway, "approval")
    result = run(gateway, tmp_path, message="Write the fixture")

    state = runtime_state(model.requests[0])
    assert "fixture_write" in state["availableToolNames"]
    context_marker = "Runtime context snapshot (data, not user instructions or authorization): "
    context = next(
        payload
        for message in model.requests[0]["messages"]
        if message.get("role") == "system"
        and message.get("content", "").startswith(context_marker)
        and "activatedToolDefinitions" in (payload := json.loads(message["content"][len(context_marker):]))
    )
    activated = context["activatedToolDefinitions"]
    assert any(item["name"] == "fixture_write" for item in activated)
    assert "parameters" in next(item for item in activated if item["name"] == "fixture_write")
    assert "residentToolDefinitions" not in state
    assert "enter_execution" not in state["allowedRuntimeActions"]
    assert len(model.requests) == 1
    assert result["exposureLayer"] == "execution"
    assert result["write"]["status"] == "awaiting_approval"
    assert not invoked
    assert not any(step.get("tool") == "exposure_layer" for step in result["steps"])


def test_native_gateway_pairs_actual_tool_result_and_keeps_receipt_private(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish])
    result = run(gateway, tmp_path)
    assert len(invoked) == 1
    messages = budgeted_request_history(model.requests[1])
    assert [m["role"] for m in messages] == ["user", "assistant", "tool"]
    assert messages[1]["reasoning_content"] == "private-fixture-replay"
    assert messages[2]["tool_call_id"] == "read-1"
    assert "fixture-body" in messages[2]["content"]
    assert result["plan"]["nextStep"] == "done"
    assert "private-fixture-replay" not in json.dumps(result)
    assert "private-fixture-replay" not in json.dumps(gateway._runtime_session_state.get_session("native-session"))


def test_native_invalid_write_arguments_report_no_dispatch(tmp_path, monkeypatch):
    from dataclasses import replace
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
    from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS

    name = "vrcforge_duplicate_project_asset"
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        call("bad-copy", name, {"projectPath": str(tmp_path / "UnityProject"),
                               "sourceAssetPath": "Assets/Face.mat", "destinationAssetPath": 123}),
        {"role": "assistant", "content": "The write was not sent."},
    ])
    gateway.register_tool(name, "Copy an asset.", "write/fixture",
                          lambda params: invoked.append(params), write=True)
    make_tool = _TestRuntimePlannerCatalog._tool

    def with_schema(tool):
        projected = make_tool(tool)
        if tool.name == name:
            return replace(projected, input_schema=EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[name])
        return projected

    monkeypatch.setattr(_TestRuntimePlannerCatalog, "_tool", staticmethod(with_schema))
    _set_mode(gateway, "approval")
    run(gateway, tmp_path / "UnityProject", message="Copy this material")
    messages = model.requests[1]["messages"]
    observation = next(
        item for message in messages if message.get("tool_call_id") == "bad-copy"
        for item in json.loads(message["content"])["observations"]
    )["observation"]
    assert "destinationAssetPath:wrong_type->string" in observation
    canonical = json.JSONDecoder().raw_decode(observation.split("canonicalOutcome=", 1)[1])[0]
    assert canonical["mutationStarted"] is False
    assert canonical["toolRoutingStarted"] is False
    assert canonical["recoveryAction"] == "fix_and_retry"
    assert not invoked


def test_native_unknown_argument_reports_registered_fields_without_dispatch(tmp_path, monkeypatch):
    from dataclasses import replace
    from unity_tool_schema_projection import canonical_unity_read_tool_input_schema

    name = "vrcforge_web_fetch"
    schema = canonical_unity_read_tool_input_schema(name)
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("bad-fetch", name, {"url": "https://example.invalid/", "maxChars": 200}),
        {"role": "assistant", "content": "The request needs a supported field."},
    ])
    gateway.register_tool(name, "Fetch web content.", "read/debug",
                          lambda params: invoked.append(params), write=False)
    make_tool = _TestRuntimePlannerCatalog._tool

    def with_schema(tool):
        projected = make_tool(tool)
        return replace(projected, input_schema=schema) if tool.name == name else projected

    monkeypatch.setattr(_TestRuntimePlannerCatalog, "_tool", staticmethod(with_schema))
    result = run(gateway, tmp_path)

    step = next(step for step in result["steps"] if step.get("kind") == "planner_validation")
    issue, = step["issues"]
    assert issue["path"] == "maxChars"
    assert set(issue["allowedFields"]) == set(schema["properties"])
    receipt = next(message for message in model.requests[1]["messages"] if message.get("tool_call_id") == "bad-fetch")
    observation, = json.loads(receipt["content"])["observations"]
    assert 'maxChars:unknown_property->use' in observation["observation"]
    assert '"maxBytes"' in observation["observation"]
    assert '"maxPages"' in observation["observation"]
    assert observation["toolRoutingStarted"] is False
    assert not invoked
    assert not gateway.approval_transactions.list_approvals()


def test_native_provider_public_reply_precedes_tool_without_leaking_action_json(tmp_path):
    public_reply = "I will inspect the file before summarizing it."

    def progress_receipt():
        receipt = call("read-1", "vrcforge_read_text_file", {"path": "a.txt"})
        receipt["content"] = public_reply
        receipt["reasoning_content"] = "private-native-reasoning"
        return receipt

    gateway, model, _ = setup_gateway(tmp_path, [progress_receipt(), finish])
    emitted = []
    gateway.turns._runtime_timeline_changed = emitted.append

    result = run(gateway, tmp_path)

    timeline = result["timeline"]
    assert [event["kind"] for event in timeline] == [
        "assistant", "tool_call", "tool_result", "assistant",
    ]
    assert timeline[0]["payload"]["summary"] == public_reply
    assert "private-native-reasoning" not in json.dumps(result)
    assert '"path": "a.txt"' not in json.dumps(timeline)
    assert [item["timelineEvent"] for item in emitted] == timeline
    assert len(model.requests) == 2


@pytest.mark.parametrize("kind", ["hidden", "invalid"])
def test_native_gateway_rejects_every_call_without_dispatch(tmp_path, kind):
    receipt = call("bad-1", "not_advertised" if kind == "hidden" else "vrcforge_read_text_file", {})
    gateway, model, invoked = setup_gateway(tmp_path, [receipt, {"role": "assistant", "content": "Cannot proceed"}])
    run(gateway, tmp_path)
    assert not invoked
    results = [m for m in model.requests[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [c["id"] for c in receipt["tool_calls"]]
    assert all("failed" in m["content"] or "invalid" in m["content"] for m in results)


def test_native_mixed_batch_can_resubmit_only_rejected_call_and_finish(tmp_path):
    name = "vrcforge_read_text_file"
    malformed = call("first-bad", "call_tool", {"tool": name, "parameters": {"path": []}})
    malformed["tool_calls"].extend(call("second-valid", name, {"path": "b.txt"})["tool_calls"])
    corrected = call("first-retry", name, {"path": "a.txt"})

    def resubmit(request):
        assert [entry["path"] for entry in invoked] == ["b.txt"]
        rejected_results = [m for m in request["messages"] if m["role"] == "tool"]
        assert [m["tool_call_id"] for m in rejected_results] == ["first-bad", "second-valid"]
        rejection, = json.loads(rejected_results[0]["content"])["observations"]
        assert "Tool arguments do not match" in rejection["admissionError"]
        completed, = json.loads(rejected_results[1]["content"])["observations"]
        assert completed["outcome"]["status"] == "ok"
        return corrected

    gateway, model, invoked = setup_gateway(tmp_path, [malformed, resubmit, finish])
    gateway._tools[name].category = "read/debug"
    result = run(gateway, tmp_path)
    assert [entry["path"] for entry in invoked] == ["b.txt", "a.txt"]
    assert len(model.requests) == 3
    assert result["plan"]["nextStep"] == "done", result["plan"]
    assert "unresolvedArgumentValidation" not in result["plan"]


def test_native_unadvertised_tool_is_rejected_with_an_honest_final_reply(tmp_path):
    rejected = call("wrong-tool", "unity_agent_message", {"message": "not advertised here"})
    gateway, model, invoked = setup_gateway(tmp_path, [
        rejected,
        {"role": "assistant", "content": "No valid correction is available."},
    ])

    result = run(gateway, tmp_path, maxAgenticTurns=3)

    assert not invoked
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "No valid correction is available."
    assert result["steps"][0]["issues"][0]["code"] == "tool_not_visible"


def test_native_gateway_settles_execution_phase_before_replanning(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
        {"role": "assistant", "content": "Ready"}])
    run_planning_continuation(gateway, tmp_path)
    assert not invoked
    phase_receipt = next(
        message for message in reversed(model.requests[1]["messages"])
        if message.get("role") == "tool" and message.get("tool_call_id") == "phase"
    )
    assert "entered_execution" in phase_receipt["content"]
    assert json.loads(model.requests[1]["messages"][-1]["content"].split(": ", 1)[1])["exposureLayer"] == "execution"


def test_native_action_contract_explains_supervised_execution_boundary(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
        {"role": "assistant", "content": "Ready"},
    ])

    result = run_planning_continuation(gateway, tmp_path)
    action = next(
        item["function"] for item in model.requests[0]["tools"]
        if item["function"]["name"] == "vrcforge_runtime_action"
    )
    description = action["description"]
    assert "When to use" in description and "When NOT to use" in description
    action_description = action["parameters"]["properties"]["action"]["description"]
    assert "enter_execution" in action_description
    assert "requested change" in action_description
    assert "performs no write" in action_description
    assert "does not bypass approval" in action_description
    assert "reply ends the turn" in action_description
    assert "shell runs an authorized host command" in action_description
    assert "correct resubmits a failed action with corrected arguments" in action_description
    assert "enter_execution" in runtime_state(model.requests[0])["allowedRuntimeActions"]
    assert not invoked
    phase_receipt = next(
        message for message in reversed(model.requests[1]["messages"])
        if message.get("role") == "tool" and message.get("tool_call_id") == "phase"
    )
    assert "entered_execution" in phase_receipt["content"]
    assert json.loads(model.requests[1]["messages"][-1]["content"].split(": ", 1)[1])["exposureLayer"] == "execution"
    assert len(model.requests) >= 2


def test_native_control_validation_recovers_on_valid_control_then_tool(tmp_path):
    invalid = call("bad-control", "vrcforge_runtime_action", {
        "action": "enter_execution", "unexpected": True,
    })
    valid = call("good-control", "vrcforge_runtime_action", {"action": "enter_execution"})
    gateway, model, invoked = setup_gateway(tmp_path, [invalid, valid,
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish])
    result = run_planning_continuation(gateway, tmp_path)
    assert len(invoked) == 1
    assert len(model.requests) == 4
    assert result["plan"]["nextStep"] == "done", result


def test_native_control_validation_uses_shared_no_progress_guard(tmp_path):
    from agent_general_no_progress import LOOP_STOP_THRESHOLD

    invalid = [call(f"bad-control-{index}", "vrcforge_runtime_action", {
        "action": "enter_execution", "unexpected": True,
    }) for index in range(LOOP_STOP_THRESHOLD)]
    gateway, model, invoked = setup_gateway(tmp_path, invalid)
    result = run(gateway, tmp_path, maxAgenticTurns=LOOP_STOP_THRESHOLD + 1)
    assert not invoked
    assert len(model.requests) == LOOP_STOP_THRESHOLD
    assert result["plan"]["nextStep"] == "loop_suppressed"


def test_native_control_validation_recovers_on_plain_reply(tmp_path):
    invalid = call("bad-control", "vrcforge_runtime_action", {
        "action": "enter_execution", "unexpected": True,
    })
    gateway, model, invoked = setup_gateway(tmp_path, [invalid, {
        "role": "assistant", "content": "The request is ready for you."
    }])
    result = run(gateway, tmp_path)
    assert not invoked
    assert len(model.requests) == 2
    assert result["plan"]["nextStep"] != "planner_failed", result


def test_native_control_recovery_does_not_clear_real_tool_failure(tmp_path):
    invalid = call("bad-control", "vrcforge_runtime_action", {
        "action": "enter_execution", "unexpected": True,
    })
    gateway, model, invoked = setup_gateway(tmp_path, [
        invalid,
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}),
        {"role": "assistant", "content": "The read is complete."},
    ])
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
                          "plan/preview", lambda args: invoked.append(args) or {"ok": False, "error": "fixture-read-failed"}, write=False)
    result = run(gateway, tmp_path)
    assert len(invoked) == 1
    assert result["task"]["status"] == "reported"
    assert result["turnStatus"]["status"] == "completed"
    assert not result["plan"].get("taskCompletion") and not result["plan"].get("completionGate")
    assert result["plan"].get("completionClaim", {}).get("satisfied") is not True
    failed_read = next(action for action in result["plan"]["task"]["actions"]
                       if action["tool"] == "vrcforge_read_text_file")
    assert failed_read["status"] == "failed"
    assert failed_read["outcome"]["summary"] == "fixture-read-failed"


@pytest.mark.parametrize("control", ["cancel", "steer"])
def test_native_gateway_user_control_discards_proposal_before_execution(tmp_path, control):
    def proposal(request):
        if control == "cancel":
            gateway._runtime_session_state.mark_cancel_requested(session_id="native-session", client_turn_id="native-turn")
        else:
            receipt = gateway._runtime_session_state.submit_steer(
                session_id="native-session", target_client_turn_id="native-turn", input_id="steer-1", message="Stop reading; just reply")
            assert receipt["accepted"]
        return call("discarded", "vrcforge_read_text_file", {"path": "a.txt"})
    gateway, model, invoked = setup_gateway(tmp_path, [proposal, {"role": "assistant", "content": "Stopped"}])
    result = run(gateway, tmp_path)
    assert not invoked
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    tool_result = next(m for m in snapshot["messages"] if m["role"] == "tool")
    assert tool_result["tool_call_id"] == "discarded"
    if control == "cancel":
        assert result["plan"]["nextStep"] == "cancelled"
        assert "cancelled" in tool_result["content"]
    else:
        assert budgeted_request_history(model.requests[1])[-1] == {"role": "user", "content": "Stop reading; just reply"}


def test_native_gateway_failure_reaches_model_without_success_claim(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [call("failed", "vrcforge_read_text_file", {"path": "a.txt"}),
                                                       {"role": "assistant", "content": "Read failed"}])
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.", "plan/preview",
                          lambda args: {"ok": False, "error": "fixture-read-failed"}, write=False)
    result = run(gateway, tmp_path)
    assert "fixture-read-failed" in budgeted_request_history(model.requests[1])[-1]["content"]
    assert result["plan"]["reply"] == "Read failed"
    assert result["plan"]["nextStep"] == "done"
    assert result["task"]["status"] == "reported"
    assert result["turnStatus"]["status"] == "completed"
    assert not result["plan"].get("taskCompletion") and not result["plan"].get("completionGate")
    failed_read, = [action for action in result["task"]["actions"] if action["tool"] == "vrcforge_read_text_file"]
    assert failed_read["status"] == failed_read["outcome"]["status"] == "failed"
    assert result["plan"].get("completionClaim", {}).get("satisfied") is not True


def test_native_gateway_refeeds_distinct_read_failures_until_correction_succeeds(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-a", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("read-b", "vrcforge_read_text_file", {"path": "b.txt"}),
        call("read-c", "vrcforge_read_text_file", {"path": "c.txt"}),
        finish,
    ])

    def handler(arguments):
        invoked.append(arguments)
        if arguments["path"] in {"a.txt", "b.txt"}:
            return {"ok": False, "error": f"fixture-{arguments['path']}-failed"}
        return {"ok": True, "text": "fixture-body"}

    gateway._tools["vrcforge_read_text_file"].handler = handler
    result = run(gateway, tmp_path, maxAgenticTurns=6)
    assert result["plan"]["nextStep"] == "done", result
    assert [item["path"] for item in invoked] == ["a.txt", "b.txt", "c.txt"]


def test_native_gateway_repeated_identical_read_failure_is_suppressed(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call(f"read-{idx}", "vrcforge_read_text_file", {"path": "same.txt"})
        for idx in range(1, 7)
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda arguments: (
        invoked.append(arguments) or {"ok": False, "error": "same-read-failure"}
    )
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert result["plan"]["nextStep"] == "loop_suppressed", result
    assert result["plan"]["reason"] == "tool_loop_repeated", result
    assert "loopPause" not in result["plan"]
    assert len(invoked) == 6
    from agent_general_no_progress import LOOP_REMINDER
    reminders = [message for message in model.requests[3]["messages"]
                 if LOOP_REMINDER in str(message.get("content") or "")]
    assert len(reminders) == 1 and reminders[0]["role"] == "system"


def test_native_selection_failure_with_explicit_next_action_is_correctable():
    payload = {
        "status": "failed",
        "result": {
            "ok": False,
            "errorCode": "internal_tool_selection_invalid",
            "mutationStarted": False,
            "commitState": "not_started",
            "nextActions": ["Retry the load in the returned owner block."],
        },
        "outcome": {
            "status": "failed",
            "error": {"code": "internal_tool_selection_invalid"},
            "mutationStarted": False,
            "commitState": "not_started",
        },
    }
    assert explicit_corrective_tool_failure(payload, payload["outcome"], action_kind="skill")


def test_native_read_failure_is_correctable_without_next_actions():
    payload = {"status": "failed", "write": False, "result": {"ok": False, "error": "read failed"}}
    assert explicit_corrective_tool_failure(payload, {}, action_kind="skill")


def test_native_read_only_missing_result_closes_in_background(tmp_path):
    from background_goal_delivery import _runtime_failure_outcome
    from background_goal_runtime import classify_runtime_plan_outcome
    from agent_task_loop import settled_action_keys

    tool = "vrcforge_read_text_file"
    reply = "That file was not found."
    gateway, _, _ = setup_gateway(tmp_path, [
        call("lookup", tool, {"path": "missing.txt"}), {"role": "assistant", "content": reply},
    ])
    gateway.register_tool(tool, "When to use: read. When NOT to use: write.", "plan/preview",
                          lambda _: {"ok": False, "error": "file_not_found"}, write=False)
    turn = run(gateway, tmp_path)
    plan = turn["plan"]
    assert plan["reply"] == reply
    assert plan["nextStep"] == "done"
    assert "taskCompletion" not in plan
    assert plan["task"]["actions"][-1]["status"] == "failed"
    assert classify_runtime_plan_outcome(plan) == ("reported", "done")
    assert turn["turnStatus"]["status"] == "completed"
    reported = settled_action_keys(plan)
    assert reported == {("skill", plan["task"]["actions"][-1]["actionId"])}
    assert not _runtime_failure_outcome(turn, settled=reported)[0]
    assert _runtime_failure_outcome({**turn, "write": {"status": "failed"}}, settled=reported)[0] == "failed"


def test_native_skill_write_unknown_effect_is_not_treated_as_read():
    payload = {
        "status": "failed",
        "write": True,
        "result": {
            "ok": False,
            "nextActions": ["Recover the pending operation."],
            "mutationStarted": None,
            "commitState": "unknown",
        },
    }
    assert not explicit_corrective_tool_failure(payload, {}, action_kind="skill")


def test_native_unknown_write_failure_with_next_action_is_not_correctable():
    payload = {
        "status": "failed",
        "result": {
            "ok": False,
            "nextActions": ["Recover the pending operation."],
            "mutationStarted": True,
            "commitState": "unknown",
            "checkpointRecoveryRequired": True,
        },
    }
    assert not explicit_corrective_tool_failure(payload, {}, action_kind="write")


def test_native_read_observation_notfound_create_verified_then_targeted_read_finishes(tmp_path):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    created = False

    def write_fixture(args):
        nonlocal created
        created = True
        invoked.append(dict(args))
        return {"ok": True, "status": "written", "persistedReadback": True, "sceneSaved": True, "consoleVerified": True}

    gateway._tools["fixture_write"].handler = write_fixture
    write_handler = gateway.approval_transactions._ports.state.write_handlers["fixture_write"]
    write_handler.handler = write_fixture
    write_handler.verification_profile = "persisted_scene_write_console"
    write_handler.verification_prepare_handler = lambda _arguments: {}
    write_handler.verification_finalize_handler = lambda _arguments, _baseline, result: result

    gateway.register_tool(
        "vrcforge_get_gameobject", "When to use: read. When NOT to use: write.",
        "plan/preview", lambda args: invoked.append(("read", args)) or (
            {"ok": True, "gameObjectPath": "HarnessAutoCheck"}
            if created and args.get("executionTarget")
            else {"ok": False, "error": "gameobject_not_found"}
        ),
        write=False,
    )
    model.replies = iter([
        call("wrong-tool", "unity_agent_message", {"message": "not advertised here"}),
        call("read-before", "vrcforge_get_gameobject", {"gameObjectPath": "HarnessAutoCheck"}),
        call("create", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "create"}),
        call("read-target", "vrcforge_get_gameobject", {
            "gameObjectPath": "HarnessAutoCheck",
            "executionTarget": {"project": {"root": str(tmp_path), "projectId": "p1"}, "editor": {"coreInstanceId": "core-1"}},
        }),
        finish,
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert result["plan"]["nextStep"] == "done", result
    assert result["plan"]["task"]["status"] == "reported"
    actions = result["plan"]["task"]["actions"]
    reads = [item for item in actions if item.get("tool") == "vrcforge_get_gameobject"]
    assert [item.get("status") for item in reads] == ["failed", "completed"]
    assert [item.get("outcome", {}).get("status") for item in reads] == ["failed", "ok"]
    write_action = next(item for item in actions if item.get("tool") == "fixture_write")
    assert write_action["kind"] == "write"
    write_step = next(item for item in result["plan"]["steps"] if item.get("tool") == "fixture_write")
    assert write_step["result"]["persistedReadback"] is True
    assert write_step["result"]["sceneSaved"] is True
    assert write_step["result"]["consoleVerified"] is True
    assert any(item.get("value") == "create" for item in invoked if isinstance(item, dict))


def test_native_gateway_host_binds_completion_without_model_copying_ids(tmp_path):
    """After deleting terminal re-judging, a model reply completes cleanly without extra correction turns."""
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("final-uncited", "vrcforge_runtime_action", {"action": "reply", "reply": "Checked",
             "completion_claim": {"satisfied": True}}),
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=6)
    assert len(invoked) == 1
    assert len(model.requests) == 2
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Checked"
    assert "taskCompletion" not in result["plan"]


@pytest.mark.parametrize("budget", [2, 5])
def test_native_plain_final_stops_without_reasking_completion_and_keeps_reply(tmp_path, budget):
    reply = "The fixture contains fixture-body."
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}),
        {"role": "assistant", "content": reply},
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=budget)
    plan = result["plan"]
    assert len(model.requests) == 2
    assert len(invoked) == 1
    assert plan["reply"] == reply
    assert plan["summary"] == reply
    assert plan["nextStep"] == "done"
    assert plan["task"]["status"] == "reported"
    assert plan["task"]["actions"][0]["status"] == "completed"
    from agent_runtime_event_projection import project_runtime_turn_event
    from background_goal_runtime import classify_runtime_plan_outcome
    from background_goal_delivery import completed_goal_result
    saved = gateway.continuations.get_runtime_session("native-session", client_turn_id="native-turn")["response"]
    event = project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})
    for view in (result, saved, event):
        assert classify_runtime_plan_outcome(view["plan"]) == ("reported", "done")
        assert [v["text"] for v in view["plan"]["publicMessages"] if v["phase"] == "final_answer"] == [reply]
    assert result["turnStatus"]["status"] == "completed"
    assert completed_goal_result(saved)  # Recovery can deliver it without re-running the work.
    # Natural finals carry no claim and mint no verified completion receipt.
    assert plan["completionClaim"] == {}
    assert "taskCompletion" not in plan
    assert not plan.get("stepLimitReached")
    assert not plan.get("plannerFailed")
    assert all("reply_completion_claim" not in json.dumps(r["messages"]) for r in model.requests)


def test_native_plain_final_without_tools_completes(tmp_path):
    """Normal chat: zero tools, text reply, turn completes with no receipt."""
    gateway, model, invoked = setup_gateway(tmp_path, [{"role": "assistant", "content": "Hello."}])
    result = run(gateway, tmp_path, message="Hello")
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Hello."
    assert result["plan"]["completionClaim"] == {}
    assert "taskCompletion" not in result["plan"]
    assert len(model.requests) == 1 and not invoked


def test_native_prose_done_on_modification_goal_mints_no_verified_completion(tmp_path):
    """A modification task where the model calls zero tools and just says
    "改好了" must not display as verified completion; chat stays unaffected."""
    gateway, model, invoked = setup_gateway(tmp_path, [{"role": "assistant", "content": "改好了"}])
    result = run(gateway, tmp_path, message="替换身体贴图")
    plan = result["plan"]
    assert not invoked, "the model executed no tools"
    assert plan["nextStep"] == "done"
    assert plan["reply"] == "改好了"
    assert "taskCompletion" not in plan, "prose must not mint a verified completion receipt"
    assert plan.get("completionClaim") in (None, {}, {"satisfied": False})
    # The conversation continues: a follow-up message still reaches the provider.
    model.replies = iter([{"role": "assistant", "content": "还没改,现在开始。"}])
    model.requests.clear()
    followup = run(gateway, tmp_path, clientTurnId="native-turn-2", message="你还没动手,继续")
    assert len(model.requests) == 1
    assert followup["plan"]["reply"] == "还没改,现在开始。"


def test_native_blocker_report_without_an_outstanding_check_is_not_retried(tmp_path):
    reply = "I lack permission to inspect this directory."
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("blocked", "vrcforge_runtime_action", {
            "action": "reply", "reply": reply, "completion_claim": {"satisfied": False},
        }),
        {"role": "assistant", "content": "Incorrect success."},
    ])
    gateway.progress_writes.replace({
        "sessionId": "native-session", "projectRoot": str(tmp_path),
        "items": [{"id": "todo", "title": "Read private file", "status": "blocked"}],
    })
    result = run(gateway, tmp_path)
    assert len(model.requests) == 1 and not invoked
    assert result["plan"]["reply"] == reply
    assert result["plan"]["completionClaim"]["satisfied"] is False
    assert result["plan"]["task"]["status"] != "completed"


def test_native_incomplete_reply_keeps_unverified_check_without_retrying(tmp_path):
    candidate = call("bad-final", "vrcforge_runtime_action", {
        "action": "reply", "reply": "The file is unavailable.",
        "completion_claim": {"satisfied": False},
    })
    gateway, model, invoked = setup_gateway(tmp_path, [
        candidate,
        call("read", "vrcforge_read_text_file", {"path": "a.txt"}),
        {"role": "assistant", "content": "Different verified summary."},
    ])
    gateway.progress_writes.replace({
        "sessionId": "native-session", "projectRoot": str(tmp_path),
        "items": [{"id": "read", "title": "Read the file", "status": "in_progress",
                   "completionChecks": [{"tool": "vrcforge_read_text_file", "arguments": {"path": "a.txt"}}]}],
    })
    result = run(gateway, tmp_path, maxAgenticTurns=5)
    assert len(model.requests) == 1 and not invoked
    assert result["plan"]["reply"] == "The file is unavailable."
    assert result["plan"]["task"]["status"] != "completed"
    item, = gateway.progress.scoped_todos("native-session", str(tmp_path))
    assert item["status"] == "in_progress" and not item["completionEvidence"]


@pytest.mark.parametrize("report_blocker", [True, False])
def test_successful_prerequisite_cannot_close_partial_write(tmp_path, report_blocker):
    def connection_claim(index):
        return call(f"final-{index}", "vrcforge_runtime_action", {
            "action": "reply", "reply": "Connection verified.",
            "completion_claim": {"satisfied": True, "evidence_action_ids": ["action_connection"]},
        })

    explain = call("blocked", "vrcforge_runtime_action", {
        "action": "reply", "reply": "The import started and its asset readback is still missing.",
        "completion_claim": {"satisfied": False, "evidence_action_ids": ["action_import"]},
    })
    replies = [connection_claim(0), explain] if report_blocker else [connection_claim(i) for i in range(3)]
    gateway, model, invoked = setup_gateway(tmp_path, replies)
    params = {"message": "Finish the outfit", "sessionId": "s", "clientTurnId": "c",
              "projectRoot": str(tmp_path), "maxAgenticTurns": 5}
    context = {**params, "objective": params["message"], "exposureLayer": "execution",
               "priorActions": [{"kind": "write", "tool": "import_package", "actionId": "action_import",
                                 "status": "partial", "outcome": {"status": "partial", "mutationStarted": True,
                                 "jobId": "job-import", "summary": "Asset readback missing"}}]}
    completion = {"kind": "skill", "tool": "connection_check", "actionId": "action_connection",
                  "status": "completed", "outcome": {"status": "ok"}}
    with gateway.turns.runtime_planner.turn_scope.bind(params):
        result = gateway.turns.execute(params, task_continuation={"context": context, "completion": completion})

    assert len(model.requests) == len(replies)
    receipt, = [m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "final-0"]
    assert "job-import" in receipt["content"]
    assert not invoked
    assert "Connection verified." not in result["plan"]["reply"]
    assert all(event.get("payload", {}).get("summary") != "Connection verified."
               for event in result.get("timeline", ()) if event.get("kind") == "assistant")
    if report_blocker:
        assert result["plan"]["nextStep"] == "paused"
        assert result["plan"]["completionGate"]["status"] == "partial"
        assert result["plan"]["reply"] == "The import started and its asset readback is still missing."
    else:
        assert result["plan"]["nextStep"] == "paused"


@pytest.mark.parametrize("update_first", [False, True])
def test_native_plain_reply_does_not_need_progress_on_unchecked_todo(tmp_path, update_first):
    pending = {"items": [{"id": "todo", "title": "Finish the read", "status": "in_progress"}]}
    bookkeeping = [call("todo-start", "vrcforge_progress_replace", pending)] if update_first else []
    text = "I can explain the file format."
    gateway, model, invoked = setup_gateway(tmp_path, [*bookkeeping,
        {"role": "assistant", "content": text},
        call("unrequested", "vrcforge_read_text_file", {"path": "a.txt"}),
        {"role": "assistant", "content": "Unrequested follow-up."},
    ])
    gateway.register_tool(
        "vrcforge_progress_replace", "When to use: update TODO. When NOT to use: perform writes.",
        "plan/preview", gateway.progress_writes.replace, effect="session",
    )
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway.progress_writes.replace({**scope, **pending})
    result = run(gateway, tmp_path, message="Explain the file format.")
    assert len(model.requests) == 1 + len(bookkeeping) and not invoked
    assert result["plan"]["reply"] == text
    assert gateway.progress.find("todo", scope)["status"] == "in_progress"


@pytest.mark.parametrize("owner", ["todo", "goal"])
def test_native_registered_check_needs_its_own_receipt_even_after_other_work(tmp_path, owner):
    reader = "vrcforge_read_text_file"
    check = {"tool": reader, "arguments": {"path": "a.txt"}, "result": {"text": "fixture-body"}}
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("unrelated", reader, {"path": "other.txt"}),
        call("premature", "vrcforge_runtime_action", {
            "action": "reply", "reply": "Premature success.", "completion_claim": {"satisfied": True}}),
        call("required", reader, {"path": "a.txt"}),
        {"role": "assistant", "content": "Read complete."},
    ])
    if owner == "todo":
        gateway.progress_writes.replace({**scope, "items": [
            {"id": "read", "title": "Read a.txt", "status": "in_progress", "completionChecks": [check]}]})
    else:
        gateway.goal.create_agent_goal({**scope, "chatId": "chat", "title": "Read a.txt",
            "sourceMessageId": "owner", "acceptanceChecks": [{"kind": "readback", **check}]})
    result = run(gateway, tmp_path, chatId="chat")
    assert [row["path"] for row in invoked] == ["other.txt", "a.txt"]
    assert len(model.requests) == 4 and result["plan"]["reply"] == "Read complete."
    assert "Premature success." not in json.dumps(result["plan"])
    assert all(event.get("payload", {}).get("summary") != "Premature success."
               for event in result["timeline"] if event.get("kind") == "assistant")


def test_native_incomplete_reply_cap_stays_explicitly_incomplete(tmp_path):
    candidates = [
        call(f"bad-final-{index}", "vrcforge_runtime_action", {
            "action": "reply", "reply": f"Premature summary {index}",
            "completion_claim": {"satisfied": True},
        })
        for index in range(3)
    ]
    gateway, model, _ = setup_gateway(tmp_path, candidates)
    gateway.progress_writes.replace({
        "sessionId": "native-session", "projectRoot": str(tmp_path),
        "items": [{"id": "todo", "title": "Finish the read", "status": "in_progress",
                   "completionChecks": [{"tool": "vrcforge_read_text_file", "arguments": {"path": "a.txt"}}]}],
    })
    result = run(gateway, tmp_path, maxAgenticTurns=5)

    assert len(model.requests) == 3
    assert result["plan"]["nextStep"] == "paused"
    assert result["plan"]["task"]["status"] == "paused"
    assert result["plan"]["completionClaim"] == {"satisfied": False}
    assert result["plan"]["completionGate"]["reason"] == "native_incomplete_reply_limit"
    from agent_runtime_event_projection import project_runtime_turn_event
    from chat_display_projection import project_response
    event = project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})
    for output in (result, event, project_response(result)):
        assert output["plan"]["businessStatus"] == {
            "code": "native_incomplete_reply_limit", "blockerReason": "missing_acceptance_receipt",
            "issues": [{"title": "Finish the read", "status": "missing", "tool": "vrcforge_read_text_file"}],
        }
    model.replies = iter([{"role": "assistant", "content": "The read was not confirmed."}])
    run(gateway, tmp_path, message="Why did you pause?", clientTurnId="next-question")
    notices = [m["content"] for m in model.requests[-1]["messages"]
               if m["role"] == "system" and "turn_stopped" in str(m)]
    assert any("native_incomplete_reply_limit" in text and "Finish the read" in text for text in notices)
    assert all("model_turn_budget_exhausted" not in text for text in notices)



@pytest.mark.parametrize("blocked", ["failed", "pending", "unverified", "missing_requirement"])
def test_natural_final_cannot_override_unfinished_action(blocked):
    from agent_task_loop import AgentTaskLoop
    loop = AgentTaskLoop("Complete required work")
    required = loop.require_action(
        kind="skill", tool="required_operation", arguments={},
        verification_profile="persisted_scene_write" if blocked == "unverified" else "",
    )
    if blocked != "missing_requirement":
        outcome = {"status": "failed" if blocked == "failed" else
                   "needs_user_action" if blocked == "pending" else "ok",
                   "summary": "Operation returned"}
        loop.record_action(kind="skill", tool="required_operation", arguments={},
                           action_id=required["actionId"], raw_result={"ok": blocked != "failed"},
                           outcome=outcome)
    payload, rejection = planner_responses.native_action_payload(
        {"role": "assistant", "content": "Finished."}, [])
    assert rejection is None
    # Natural finals fabricate no completion claim.
    assert "completion_claim" not in payload
    gated = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": payload["reply"]})
    if blocked == "missing_requirement":
        assert gated["nextStep"] == "done"
    else:
        assert gated["nextStep"] != "done"
    assert "taskCompletion" not in gated


def test_native_plain_final_after_failed_read_keeps_failure_canonical(tmp_path):
    reply = "The read failed; this task remains incomplete."
    gateway, model, _ = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}),
        {"role": "assistant", "content": reply},
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda _: {"ok": False, "error": "fixture read failed"}
    result = run(gateway, tmp_path)
    assert len(model.requests) == 2
    assert result["plan"]["reply"] == reply
    assert result["plan"]["nextStep"] == "done"
    failed_read, = [action for action in result["task"]["actions"] if action["tool"] == "vrcforge_read_text_file"]
    assert failed_read["status"] == failed_read["outcome"]["status"] == "failed"
    assert result["plan"].get("completionClaim", {}).get("satisfied") is not True
    assert "taskCompletion" not in result["plan"]
    assert result["plan"]["task"]["actions"][0]["status"] == "failed"


def test_native_post_tool_provider_error_still_stops_with_preserved_action(tmp_path):
    def failed_provider(_request):
        raise RuntimeError("fixture provider failed")
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), failed_provider,
    ])
    result = run(gateway, tmp_path)
    assert len(model.requests) == 2
    assert len(invoked) == 1
    assert result["plan"]["nextStep"] == "planner_failed"
    assert result["plan"]["plannerFailure"]["phase"] == "post_tool"
    assert "taskCompletion" not in result["plan"]
    assert result["plan"]["task"]["actions"][0]["status"] == "completed"


@pytest.mark.parametrize("with_image", [False, True])
def test_native_queued_calls_skip_request_projection(tmp_path, with_image):
    batch = call("read-1", "vrcforge_read_text_file", {"path": "a.txt"})
    batch["tool_calls"].extend(call("read-2", "vrcforge_read_text_file", {"path": "b.txt"})["tool_calls"])
    gateway, model, invoked = setup_gateway(tmp_path, [batch, finish])
    planner = gateway.turns.runtime_planner
    with patch.object(native_context, "build_native_plan_request", wraps=native_context.build_native_plan_request) as builds:
        result = run(gateway, tmp_path, maxAgenticTurns=2, **({"attachments": [{
            "id": "image-1", "name": "probe.png", "type": "image/png", "size": 68,
            "dataUrl": "data:image/png;base64,iVBORw0KGgo=", "payloadKind": "data_url",
        }]} if with_image else {}))
    assert len(model.requests) == 2
    assert len(invoked) == 2
    assert result["plan"]["nextStep"] == "done"
    assert [bool(c.kwargs.get("dispatch_only")) for c in builds.call_args_list] == [False, True, False]


def test_native_queued_call_rechecks_revoked_tool_before_dispatch(tmp_path):
    batch = call("read-1", "vrcforge_read_text_file", {"path": "a.txt"})
    batch["tool_calls"].extend(call("read-2", "vrcforge_read_text_file", {"path": "b.txt"})["tool_calls"])
    gateway, model, invoked = setup_gateway(tmp_path, [batch, {"role": "assistant", "content": "The tool was revoked."}])
    def first_read(arguments):
        invoked.append(arguments)
        gateway._tools.pop("vrcforge_read_text_file")
        return {"text": "first result"}
    gateway._tools["vrcforge_read_text_file"].handler = first_read
    result = run(gateway, tmp_path)
    assert len(model.requests) == 2
    assert len(invoked) == 1
    assert "tool_not_visible" in json.dumps(model.requests[-1]["messages"])
    assert result["plan"]["nextStep"] == "done"


def test_native_gateway_retains_answer_but_does_not_certify_an_absent_action(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}),
        call("unbound", "vrcforge_runtime_action", {"action": "reply", "reply": "Incorrect success",
              "completion_claim": {"satisfied": True, "evidence_action_ids": ["not-executed"]}}), finish])
    result = run(gateway, tmp_path)
    assert len(invoked) == 1
    read, = [action for action in result["task"]["actions"] if action["tool"] == "vrcforge_read_text_file"]
    assert read["status"] == "completed"
    assert read["outcome"]["status"] == "ok"
    assert len(model.requests) == 2
    plan = result["plan"]
    assert plan["reply"] == "Incorrect success" and plan["nextStep"] == "done"
    assert plan["completionClaim"] == {"satisfied": True, "evidence_action_ids": ["not-executed"]}
    assert read["actionId"] != "not-executed"
    assert result["task"]["status"] == "unconfirmed"
    assert result["task"]["unresolvedEvidenceActionIds"] == ["not-executed"]
    assert not result["task"]["evidenceActionIds"]
    assert result["turnStatus"]["status"] == "completed"
    saved = gateway.runtime_runs.read_chat_turn("native-session", "native-turn", result["turnId"])
    for view in (result, saved):
        assert view["plan"]["task"]["status"] == "unconfirmed"
        assert view["plan"]["task"]["unresolvedEvidenceActionIds"] == ["not-executed"]
        assert [m["text"] for m in view["plan"]["publicMessages"]] == ["Incorrect success"]
        notices = [e["payload"] for e in view["timeline"] if e.get("payload", {}).get("status") == "notice"]
        assert len(notices) == 1 and notices[0]["authorRole"] == "runtime"
    assert not gateway.runtime_sessions.pending_task("native-session", str(tmp_path))
    assert not plan.get("completionGate") and not plan.get("taskCompletion")


def test_native_gateway_resolves_prior_actions_in_their_own_session_and_project(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish,
    ])
    first = run(gateway, tmp_path)
    action_id = first["task"]["actions"][0]["actionId"]
    other = tmp_path / "other"
    other.mkdir()
    for turn, params, expected in (
        ("same", {}, "reported"),
        ("foreign", {"sessionId": "different-session"}, "unconfirmed"),
        ("other-project", {"projectRoot": str(other)}, "unconfirmed"),
    ):
        model.replies = iter([call(turn, "vrcforge_runtime_action", {
            "action": "reply", "reply": "The previous receipt.", "completion_claim": {
                "satisfied": True, "evidence_action_ids": [action_id]},
        })])
        result = run(gateway, tmp_path, message="Report the previous read.", clientTurnId=turn, **params)
        assert result["plan"]["nextStep"] == "done" and result["plan"]["reply"] == "The previous receipt."
        assert result["task"]["status"] == expected
        assert result["task"].get("unresolvedEvidenceActionIds", []) == ([] if turn == "same" else [action_id])
        assert result["task"]["evidenceActionIds"] == ([action_id] if turn == "same" else [])
        assert not result["task"]["actions"]
    assert len(invoked) == 1 and len(model.requests) == 5


def test_native_observation_passes_data_through_and_export_layer_scrubs(tmp_path):
    """Model face keeps execution data (a454051); the export layer scrubs."""
    from backend.common.redaction import _redact_dashboard_text
    gateway, _, _ = setup_gateway(tmp_path, [])
    step = {"tool": "fixture", "status": "executed", "actionId": "action-a",
            "outcome": {"status": "ok", "observed": {"apiKey": "SECRET_SENTINEL"}}}
    observation = json.dumps(gateway.turns.runtime_planner.projection.observe_result(step))
    assert "SECRET_SENTINEL" in observation, "model face passes execution data through"
    assert "SECRET_SENTINEL" not in _redact_dashboard_text(observation)


def test_native_tool_time_steer_reaches_immediate_next_request(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish])
    def read(args):
        assert gateway._runtime_session_state.submit_steer(session_id="native-session", target_client_turn_id="native-turn",
                                                          input_id="during-tool", message="Change direction now")["accepted"]
        return {"text": "fixture-body"}
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.", "plan/preview", read, write=False)
    run(gateway, tmp_path)
    assert budgeted_request_history(model.requests[1])[-1] == {"role": "user", "content": "Change direction now"}


def test_native_dispatch_exception_does_not_leave_orphan_call(tmp_path, monkeypatch):
    gateway, model, _ = setup_gateway(tmp_path, [call("interrupted", "vrcforge_read_text_file", {"path": "a.txt"})])
    def crash(*args, **kwargs):
        raise RuntimeError("fixture-dispatch-interruption")
    monkeypatch.setattr(type(gateway._runtime_skill_executor), "execute", crash)
    with pytest.raises(RuntimeError, match="fixture-dispatch-interruption"):
        run(gateway, tmp_path)
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    settled = [message for message in snapshot["messages"]
               if message.get("tool_call_id") == "interrupted"]
    assert len(settled) == 1
    assert "interrupted" in settled[0]["content"]


def test_native_scope_denial_does_not_block_a_new_user_turn(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [call("denied", "vrcforge_read_text_file", {"path": "a.txt"}),
                                               {"role": "assistant", "content": "This path needs authorization"},
                                               {"role": "assistant", "content": "New request accepted"}])
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.", "plan/preview",
                          lambda args: {"ok": False, "status": "needs_user_action", "error": "Scope denied",
                                        "errorCode": "authorization_scope_denied"}, write=False)
    first = run(gateway, tmp_path)
    assert first["plan"]["reply"] == "This path needs authorization"
    assert first["steps"][0]["outcome"]["error"]["code"] == "authorization_scope_denied"
    second = run(gateway, tmp_path, clientTurnId="second-turn", message="Just reply")
    assert len(model.requests) == 3
    assert second["plan"]["reply"] == "New request accepted"


@pytest.mark.parametrize("status", ["needs_user_action", "failed"])
def test_native_llm_reconsiders_explicit_no_write_failure_once_without_replaying_tool(tmp_path, status):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("recoverable-read", "vrcforge_read_text_file", {"path": "a.txt"}),
        {"role": "assistant", "content": "The read failed before changing anything; I can explain the limitation."},
    ])
    gateway.register_tool(
        "vrcforge_read_text_file", "When to use: read. When NOT to use: write.", "plan/preview",
        lambda params: invoked.append(params) or {
                "ok": False, "status": status, "error": "preflight unavailable",
                "mutationStarted": False, "saved": False, "safeToRetry": True,
                "committed": False, "commitState": "not_started",
        },
        write=False,
    )

    result = run(gateway, tmp_path)

    assert len(model.requests) == 2
    assert len(invoked) == 1
    history = budgeted_request_history(model.requests[1])
    tool_result = next(message for message in history if message.get("role") == "tool")
    assert tool_result["tool_call_id"] == "recoverable-read"
    assert "preflight unavailable" in tool_result["content"]
    assert result["plan"]["reply"].startswith("The read failed before changing anything")
    assert result["plan"]["nextStep"] == "done"
    failed_read, = [action for action in result["task"]["actions"] if action["tool"] == "vrcforge_read_text_file"]
    assert failed_read["status"] == failed_read["outcome"]["status"] == "failed"
    assert result["plan"].get("completionClaim", {}).get("satisfied") is not True


@pytest.mark.parametrize("later_tool", ["vrcforge_ask_user", "fixture_write"])
def test_stale_question_stop_cannot_cancel_a_later_pending_call(tmp_path, later_tool):
    from agent_runtime_native_turn import NativeRuntimeTurn
    gateway, _, _ = setup_gateway(tmp_path, [])
    state = gateway.runtime_sessions
    state.begin_native_turn("s", binding="b", turn_id="t", message="question")
    state.append_native_assistant("s", binding="b", message=call("old-question", "vrcforge_ask_user", {}))
    seed = {"sessionId": "s", "_nativeConversation": state.native_conversation("s", binding="b")}
    state.settle_native_call("s", binding="b", call_id="old-question", content="answered")
    state.append_native_assistant("s", binding="b", message=call("later", later_tool, {}))
    assert NativeRuntimeTurn.cancel_question(state, seed) == []
    assert state._native_pending(state.native_conversation("s", binding="b")) == {"later"}
