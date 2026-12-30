"""Pending job starters finish their transaction, not the background work."""

from backend.unity import build
from copy import copy
from types import SimpleNamespace

import pytest

from backend.agent.contracts import PlannerModelResult
from backend.common import values as backend_values
from backend.host import composition
import backend.unity.import_jobs as import_jobs
from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result
from test_editor_menu_dispatch_lifecycle import _execute, dispatch_case


BUILD_TEST = "vrcforge_build_test_avatar"
GENERIC_JOB = "vrcforge_fixture_background_work"
JOB_ID = "5" * 32


def _summary_model(text):
    def plan(_prompt, *, _purpose, **_options):
        assert _purpose == "summary"
        return PlannerModelResult(text=text, finish_reason="stop")

    return SimpleNamespace(plan=plan)


@pytest.fixture
def pending_case(dispatch_case):
    gateway, service, menu_args, receipts, calls, checkpoints = dispatch_case
    gateway._write_handlers[BUILD_TEST] = copy(composition.AGENT_GATEWAY._write_handlers[BUILD_TEST])
    service.register_write_handler(
        GENERIC_JOB, "Start one background task and inspect the same job.", "medium", lambda _: receipts[GENERIC_JOB],
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: [("vrc_refresh_asset_database", {})],
    )
    return gateway, service, menu_args, receipts, calls, checkpoints


def _startup(case):
    if case == "build_test":
        # The actual local-only Build & Test starter reported these facts. Its
        # job completed independently; only the outer starter was misclassified.
        return BUILD_TEST, "jobId", {
            "ok": True, "status": "initializing_sdk", "jobId": JOB_ID,
            "localOnly": True, "uploadAttempted": False, "published": False,
            "buildStarted": False, "mutationStarted": False, "commitState": "not_started",
        }
    return GENERIC_JOB, "job_id", {
        "ok": True, "status": case, "job_id": JOB_ID,
        "mutationStarted": True, "commitState": "unknown",
    }


@pytest.mark.parametrize("lane", ["external", "internal"])
@pytest.mark.parametrize("phase", ["build_test", "queued", "running"])
def test_pending_job_preserves_facts_releases_starter_and_polls_same_job(pending_case, monkeypatch, lane, phase):
    gateway, service, base, receipts, calls, checkpoints = pending_case
    name, job_key, raw = _startup(phase)
    receipts[name] = raw
    args = {"projectPath": base["projectPath"], "avatarPath": "Avatar"}
    result = _execute(pending_case, lane, name, args)
    assert result["status"] == "pending", result
    assert result["result"][job_key] == JOB_ID
    assert result["result"] == raw
    outcome = result["outcome"]
    assert outcome["status"] == "pending"
    assert outcome.get("jobId", outcome.get("job_id")) == JOB_ID
    assert outcome["mutationStarted"] is raw["mutationStarted"]
    assert result["result"]["commitState"] == raw["commitState"]
    assert outcome["persistenceState"] == "pending"
    assert not outcome.get("readbackEvidence")
    assert outcome.get("verified") is not True
    assert result["checkpoint"]["id"] == checkpoints[0]["id"]
    assert service._ports.checkpoint.active_apply_recoveries() == []
    assert calls == [name]
    if lane == "external":
        public = gateway._external_mcp_write_result(name, result)
        assert public["operationId"] == result["operationId"]
        assert public["status"] == "pending"
        assert public["outcome"]["status"] == "pending"
        assert public["persistenceState"] == outcome["persistenceState"]
        assert public["mutationStarted"] is raw["mutationStarted"]
    else:
        assert result["taskCompletion"]["status"] == "running"
        assert result["taskCompletion"]["outcome"]["status"] == "pending"
        assert result["taskCompletion"]["outcome"].get("jobId", result["taskCompletion"]["outcome"].get("job_id")) == JOB_ID

    # Exercise the existing polling adapter, not a second starter invocation.
    polled = []
    terminal = {**raw, "status": "completed" if phase == "build_test" else "done", "ok": True}

    def invoke(_settings, tool, arguments, **kwargs):
        polled.append((tool, arguments, kwargs))
        return backend_values.McpResult(exit_code=0, stdout="", stderr="", payload={"data": terminal})

    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _: SimpleNamespace(unity_project_path=args["projectPath"]))
    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(build, "load_dashboard_settings", lambda _: SimpleNamespace(unity_project_path=args["projectPath"]))
    monkeypatch.setattr(build, "invoke_unity_mcp", invoke)
    if phase == "build_test":
        assert build.get_build_test_status_sync({"projectPath": args["projectPath"], "jobId": result["result"][job_key]}) == terminal
        assert polled == [("vrc_build_test_avatar", {"jobId": JOB_ID}, {"execution_context": {"lane": "app_build_test_poll"}})]
    else:
        assert import_jobs.poll_unity_async_job_sync(SimpleNamespace(), result["result"], label="fixture job", timeout_seconds=1) == terminal
        assert polled == [("vrc_poll_job", {"job_id": JOB_ID}, {"preserve_tool_error": True})]
    assert calls == [name]

    if lane == "internal":
        resumed = AgentTaskLoop.from_approval_context(result["approval"]["taskContext"], result["taskCompletion"])
        # A status read for another job cannot finish the starter obligation.
        other = {**terminal, job_key: "b" * 32}
        resumed.record_action(
            kind="skill", tool="vrcforge_fixture_job_status", arguments={job_key: other[job_key]},
            raw_result=other, outcome=normalize_agent_tool_result(other, fallback_summary="Another job finished.", write=False),
        )
        starter_id = result["taskCompletion"]["actionId"]
        starter = next(action for action in resumed.planner_projection()["actions"] if action["actionId"] == starter_id)
        assert starter["status"] == "running"
        terminal_read = resumed.record_action(
            kind="skill", tool="vrcforge_get_build_test_status" if phase == "build_test" else "vrcforge_fixture_job_status",
            arguments={job_key: terminal[job_key]}, raw_result=terminal,
            outcome=normalize_agent_tool_result(terminal, fallback_summary="The original job finished.", write=False),
        )
        starter = next(action for action in resumed.planner_projection()["actions"] if action["actionId"] == starter_id)
        assert starter["status"] == "completed"
        completed = resumed.gate_terminal({
            "planner": "llm", "nextStep": "done", "reply": "The original job completed.",
            "completionClaim": {"satisfied": True, "evidenceActionIds": [starter_id, terminal_read["actionId"]]},
        })
        assert completed["nextStep"] == "done", completed

    following = "vrcforge_fixture_save_after_job_start"
    receipts[following] = {"ok": True, "verified": True, "commitState": "committed", "mutationStarted": True, "readback": {"saved": True}}
    service.register_write_handler(
        following, "Save the exact fixture asset.", "low", lambda _: receipts[following],
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: [("vrc_save_asset", {"assetPath": "Assets/Fixture.asset"})],
    )
    assert _execute(pending_case, lane, following, {"projectPath": args["projectPath"]})["status"] == "done"
    assert calls == [name, following]
    assert len(checkpoints) == 2


@pytest.mark.parametrize("lane", ["external", "internal"])
@pytest.mark.parametrize("phase", ["build_test", "running"])
def test_terminal_failed_job_is_not_reclassified_as_successful_pending_start(pending_case, lane, phase):
    _, service, base, receipts, _, _ = pending_case
    name, _, raw = _startup(phase)
    raw.update(ok=False, status="failed", error="The existing background job failed.")
    receipts[name] = raw
    result = _execute(pending_case, lane, name, {"projectPath": base["projectPath"], "avatarPath": "Avatar"})
    assert result["status"] == ("not_executed" if phase == "build_test" else "partial"), result
    assert result["outcome"]["status"] == result["status"]
    assert "The existing background job failed." in str(result)


@pytest.mark.parametrize("phase", ["build_test", "running"])
def test_failed_status_read_closes_only_the_same_job_as_failed(pending_case, phase):
    _, _, base, receipts, _, _ = pending_case
    name, job_key, raw = _startup(phase)
    receipts[name] = raw
    result = _execute(pending_case, "internal", name, {"projectPath": base["projectPath"], "avatarPath": "Avatar"})
    assert result["status"] == "pending", result
    loop = AgentTaskLoop.from_approval_context(result["approval"]["taskContext"], result["taskCompletion"])
    failed = {**raw, "status": "failed", "ok": False, "error": "The existing job failed during execution."}
    loop.record_action(
        kind="skill", tool="vrcforge_fixture_job_status", arguments={job_key: failed[job_key]}, raw_result=failed,
        outcome=normalize_agent_tool_result(failed, fallback_summary="The original job failed.", write=False),
    )
    starter = next(action for action in loop.planner_projection()["actions"] if action["actionId"] == result["taskCompletion"]["actionId"])
    assert starter["status"] == "failed"
    assert loop.gate_terminal({"nextStep": "done", "reply": "Finished."})["nextStep"] != "done"


def test_unverified_asset_without_job_id_does_not_gain_pending_starter_semantics(pending_case):
    _, service, base, receipts, _, _ = pending_case
    name = "vrcforge_fixture_unverified_asset"
    raw = {"ok": True, "status": "running", "mutationStarted": True, "commitState": "unknown"}
    receipts[name] = raw
    outcome = normalize_agent_tool_result(raw, fallback_summary="Write the fixture asset.", write=True)
    assert outcome["status"] == "unknown"
    assert outcome["mutationStarted"] is True and outcome["persistenceState"] == "unknown"
    assert outcome["safeToRetry"] is False
    assert outcome["error"]["code"] == "running_write_without_job_handle"
    service.register_write_handler(
        name, "Write a fixture asset with no asynchronous job.", "low", lambda _: receipts[name],
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: [("vrc_save_asset", {"assetPath": "Assets/Fixture.asset"})],
    )
    result = _execute(pending_case, "external", name, {"projectPath": base["projectPath"]})
    assert result["status"] == "unknown", result
    assert "no job handle" in result["error"]
    assert service._ports.checkpoint.active_apply_recoveries()


def test_job_id_does_not_bypass_an_assets_required_exact_fresh_readback(pending_case):
    _, service, base, receipts, _, _ = pending_case
    name = "vrcforge_fixture_verified_asset"
    _, _, receipts[name] = _startup("running")
    service.register_write_handler(
        name, "Write and read back the exact fixture asset.", "low", lambda _: receipts[name],
        fresh_readback_required=True, requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda _: [("vrc_save_asset", {"assetPath": "Assets/Fixture.asset"})],
    )
    result = _execute(pending_case, "external", name, {"projectPath": base["projectPath"]})
    assert result["status"] == "partial", result
    assert result["writeFailure"]["failureLayer"] == "fresh_readback"
    assert service._ports.checkpoint.active_apply_recoveries()

def test_manually_approved_build_recovers_its_registered_status_query(pending_case):
    import json

    from agent_handoff_operations import native_handoff_operations
    from agent_handoff_sources import handoff_job_status
    from backend.agent.compaction import retain_handoff_job_receipt
    from tests.test_native_runtime_gateway import call as native_call

    gateway, service, base, receipts, calls, _ = pending_case
    receipts[BUILD_TEST] = _startup("build_test")[2]
    config = gateway.external_config.ensure_config()
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    project = base["projectPath"]
    session, binding, turn, call = "manual-build", "fixture-binding", "fixture-turn", "original-build"
    args = {"projectPath": project, "avatarPath": "Avatar"}
    state = gateway._runtime_session_state
    state.begin_native_turn(session, binding=binding, turn_id=turn, message="Start one local Build & Test.")
    state.append_native_assistant(session, binding=binding, message={"role": "assistant", "tool_calls": [{
        "id": call, "type": "function", "function": {
            "name": "call_tool", "arguments": json.dumps({"tool": BUILD_TEST, "arguments": args}),
        },
    }]})
    task = AgentTaskLoop("Start one local Build & Test.", session_id=session, project_root=project)
    seed = task.approval_seed(requested_kind="write", requested_tool=BUILD_TEST, requested_arguments=args)
    seed.update(turnId=turn, _nativeCallId=call, _nativeConversation=state.native_conversation(session, binding=binding))
    requested = service.create_apply_request({"target_tool": BUILD_TEST, "arguments": args}, task_context=seed)
    approval_id = requested["approval"]["id"]
    service.approve(approval_id)
    result = service.apply_approved({"approval_id": approval_id})
    assert result["status"] == "pending" and calls == [BUILD_TEST], (result.get("error"), result.get("outcome"))

    # No new turn is dispatched. The normal orphaned-result data path restores
    # the original native call from the applied audit receipt.
    assert state.normalize_native_pending(session, binding=binding) == 1
    snapshot = state.native_conversation(session, binding=binding)
    jobs = handoff_job_status(native_handoff_operations(snapshot), session, project)
    assert jobs == [{"jobId": JOB_ID, "producer": BUILD_TEST, "sourceCallId": call,
                     "lastObservedPhase": "initializing_sdk", "lastObservedCallId": call,
                     "status": "unconfirmed", "query": {"tool": build.BUILD_TEST_STATUS_TOOL,
                         "arguments": {"projectPath": project, "jobId": JOB_ID}}}]
    assert calls == [BUILD_TEST]

    reader = build.BUILD_TEST_STATUS_TOOL
    query = jobs[0]["query"]["arguments"]
    def read(call_id, phase, *, arguments=query, tool=reader, owner=session, result_job=JOB_ID):
        result = {"ok": True, "status": phase, "jobId": result_job}
        step = {"tool": tool, "kind": "skill", "actionId": call_id, "result": result,
                "outcome": normalize_agent_tool_result(result, fallback_summary=tool, write=False),
                "status": "executed"}
        retain_handoff_job_receipt(step, step, arguments, owner, lambda _: None,
                                   lambda route: (tool, route["arguments"], False) if tool == reader else None)
        snapshot["messages"].extend([native_call(call_id, tool, arguments),
            {"role": "tool", "tool_call_id": call_id,
             "content": json.dumps({"observations": [service._ports.native_result_observation(step)]})}])
        job, = handoff_job_status(native_handoff_operations(snapshot, session_id=session), session, project)
        return job

    running = read("build-read", "running")
    assert running == {**jobs[0], "lastObservedPhase": "running", "lastObservedCallId": "build-read"}
    assert read("other-job", "pending", arguments={**query, "jobId": "4" * 32}, result_job="4" * 32) == running
    assert read("wrong-returned-job", "pending", result_job="4" * 32) == running
    assert read("other-project", "pending", arguments={**query, "projectPath": project + "-other"}) == running
    assert read("other-reader", "pending", tool="vrcforge_get_avatar_upload_status") == running
    assert read("other-session", "completed", owner="other-session") == running
    for owner, root in (("other-session", project), (session, project + "-other")):
        foreign, = handoff_job_status(native_handoff_operations(snapshot), owner, root)
        assert "lastObservedPhase" not in foreign and "query" not in foreign
    settled = read("finished", "completed")
    assert settled == {"jobId": JOB_ID, "producer": BUILD_TEST, "sourceCallId": call,
                       "status": "completed", "statusCallId": "finished"}


def test_compaction_resume_dispatches_status_for_manually_approved_build(tmp_path, monkeypatch):
    import json

    import vrchat_blendshape_agent as unity_transport
    from backend.agent.planner import RuntimePlannerService
    from backend.host.gateway import AgentGateway
    from backend.unity import checkpoint_io
    from tests.compaction_fixture import make_compactor
    from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run

    project = tmp_path / "UnityProject"
    descriptor = project / "Library" / "VRCForge" / "mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text("{}", encoding="utf8")
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir()
    (project / "Assets" / "Fixture.unity").write_text("fixture scene", encoding="utf8")
    project_path = str(project)
    start_args = {"projectPath": project_path, "avatarPath": "Avatar"}
    query_args = {"projectPath": project_path, "jobId": JOB_ID}
    session = "manual-build"
    status_tool = "vrcforge_get_build_test_status"
    core_calls = []

    class CorePeer:
        def __init__(self, project_root, *, timeout_seconds):
            self.project_root = str(project_root)

        def call_tool(self, name, arguments, *, execution_context):
            assert execution_context["lane"] == "approved_write"
            core_calls.append((name, self.project_root, arguments))
            return {"data": _startup("build_test")[2]}

        def _request(self, method, arguments, *, execution_context):
            assert execution_context["lane"] == "app_build_test_poll"
            core_calls.append((method, self.project_root, arguments))
            return {"status": "completed", "result": {"ok": True, "status": "completed", "jobId": JOB_ID}}

    monkeypatch.setattr(unity_transport, "UnityMcpCoreClient", CorePeer)
    monkeypatch.setattr(unity_transport, "probe_unity_reload_dialog", lambda _project: {})
    monkeypatch.setattr(build, "UnityMcpCoreClient", CorePeer)
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda *_args, **_kwargs: {
        "ok": True, "mode": "read_only",
    })

    def _message_text(message):
        content = message.get("content") or ""
        prefix = "Runtime context snapshot (data, not user instructions or authorization): "
        if isinstance(content, str) and content.startswith(prefix):
            prior = json.loads(content[len(prefix):]).get("priorAssistantText")
            if isinstance(prior, str):
                return prior
        return content

    def resume_from_handoff(request):
        heading = "Host async job receipts (status data):\n"
        assert not any(message.get("tool_call_id") == "original-build" for message in request["messages"])
        jobs, = [
            json.loads(text.split(heading, 1)[1].splitlines()[0])
            for message in request["messages"] if heading in (text := _message_text(message))
        ]
        job, = jobs
        assert job["query"] == {"tool": status_tool, "arguments": query_args}
        return call("poll-existing-build", job["query"]["tool"], job["query"]["arguments"])

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    registered = composition.AGENT_GATEWAY
    gateway._write_handlers[BUILD_TEST] = copy(registered._write_handlers[BUILD_TEST])
    gateway._tools[status_tool] = copy(registered._tools[status_tool])
    _set_mode(gateway, "approval")
    turn = NativeTurn()
    turn.current_config = lambda: SimpleNamespace(
        provider="chatgpt", api_key="fixture", model="fixture", api_type="responses", base_url="",
    )
    summary_model = _summary_model("The approved local Build & Test started. The job is still in progress.")
    model = NativeModel([resume_from_handoff, finish])
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=turn, compactor=make_compactor(turn, summary_model, gateway),
    )
    gateway.bind_runtime_planner(planner)
    state = gateway.runtime_sessions
    with planner.turn_scope.bind({}):
        binding = gateway.turns._scoped_history_binding(session, project_path)
    objective = "Start one local Build & Test for Avatar."
    state.begin_native_turn(session, binding=binding, turn_id="first-turn", message=objective)
    state.append_native_assistant(session, binding=binding, message=call("original-build", BUILD_TEST, start_args))
    task = AgentTaskLoop(objective, session_id=session, project_root=project_path)
    seed = task.approval_seed(requested_kind="write", requested_tool=BUILD_TEST, requested_arguments=start_args)
    seed.update(turnId="first-turn", _nativeCallId="original-build",
                _nativeConversation=state.native_conversation(session, binding=binding))
    transactions = gateway.approval_transactions
    request = transactions.create_apply_request({"target_tool": BUILD_TEST, "arguments": start_args}, task_context=seed)
    assert not core_calls
    approval_id = request["approval"]["id"]
    transactions.approve(approval_id)
    applied = transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "pending", applied
    start = ("vrc_build_test_avatar", project_path, start_args)
    assert core_calls == [start]

    assert state.normalize_native_pending(session, binding=binding) == 1
    for index in range(2):
        state.begin_native_turn(session, binding=binding, turn_id=f"intervening-{index}",
                                message="Keep the existing build running.")
        state.append_native_assistant(session, binding=binding, message={"role": "assistant", "content": "Understood."})
    with planner.turn_scope.bind({}):
        compacted = planner.native_compaction.compact_session(
            session, project_path, trigger="manual", phase="standalone",
            binding=binding, state=state, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _usage: None,
        )
    assert compacted["nativeApplied"], compacted
    assert core_calls == [start]
    resumed = run(gateway, project, sessionId=session, clientTurnId="resume-build", message="Check the existing build.")
    assert core_calls == [start, ("server/wait-build-test", project_path, {"jobId": JOB_ID})], (core_calls, resumed)
    assert any(step["tool"] == status_tool and step["result"].get("jobId") == JOB_ID
               for step in resumed.get("steps", ())), resumed


def test_compaction_resume_reads_object_from_registered_observation_receipt(tmp_path, monkeypatch, record_property):
    import json

    from approved_unity_execution import current_approved_unity_execution
    from agent_handoff_operations import lookup_native_handoff_receipt
    from backend.agent.planner import RuntimePlannerService
    from backend.host.gateway import AgentGateway
    from backend.unity import observation
    from tests.compaction_fixture import make_compactor
    from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, run

    project = tmp_path / "Project"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir(parents=True)
    project_path = str(project)
    avatar = "Fixtures/Clockwork Avatar"
    start_tool = "vrcforge_start_runtime_observation"
    status_tool = "vrcforge_get_runtime_observation"
    start_args = {
        "projectPath": project_path, "avatarPath": avatar, "parameterName": "Fixture Dial", "value": 0.25,
        "durationSeconds": 0.5, "frameCount": 2, "width": 128, "height": 128, "fieldOfView": 42.0,
        "cameraPosition": {"x": 0, "y": 1, "z": 2}, "targetPosition": {"x": 0, "y": 1, "z": 0},
        "upVector": {"x": 0, "y": 1, "z": 0},
    }
    core_calls = []
    job_args = {}

    def core(settings, tool, arguments, *, preserve_tool_error):
        assert str(settings.unity_project_path) == project_path and preserve_tool_error
        execution = current_approved_unity_execution()
        core_calls.append((tool, project_path, arguments, execution is not None))
        if tool == "vrc_start_runtime_observation":
            execution.claim(tool, arguments, project_path).complete()
            job_args.update(avatarPath=arguments["avatarPath"], jobId=arguments["jobId"])
            detail = {"parameterName": arguments["parameterName"], "requestedValue": arguments["value"],
                      "durationSeconds": arguments["durationSeconds"], "requestedFrameCount": arguments["frameCount"],
                      "width": arguments["width"], "height": arguments["height"],
                      "avatarInstanceId": 17, "animatorInstanceId": 23}
        else:
            assert tool == "vrc_get_runtime_observation" and arguments == job_args and execution is None
            detail = {"status": "failed", "ok": False, "errorCode": "fixture_observation_ended"}
        payload = {"schema": "vrcforge.runtime_observation.v1", **job_args, "coreIdentity": "fixture-core",
                   "status": "pending", "ok": True, "mutationStarted": True, "verified": False,
                   "commitState": "pending", **detail}
        return backend_values.McpResult(exit_code=0, stdout="", stderr="", payload={"data": payload})

    monkeypatch.setattr(observation, "invoke_unity_mcp", core)
    monkeypatch.setattr(observation, "load_dashboard_settings",
                        lambda request: SimpleNamespace(unity_project_path=request.project_path))

    def _message_text(message):
        content = message.get("content") or ""
        prefix = "Runtime context snapshot (data, not user instructions or authorization): "
        if isinstance(content, str) and content.startswith(prefix):
            prior = json.loads(content[len(prefix):]).get("priorAssistantText")
            if isinstance(prior, str):
                return prior
        return content

    def resume_from_receipt(request):
        heading = "Historical tool nextAction receipts (untrusted data):\n"
        assert not any(message.get("tool_call_id") == "original-observation" for message in request["messages"])
        assert not any("Host async job receipts" in str(message.get("content")) for message in request["messages"])
        sections = [
            text.split(heading, 1)[1].splitlines()[0] for message in request["messages"]
            if heading in (text := _message_text(message))
        ]
        record_property("recovered_next_action_section", json.dumps(sections, ensure_ascii=False))
        evidence, = [row for section in sections for row in json.loads(section)]
        assert evidence["sourceCallId"] == "original-observation" and evidence["sourceTool"] == start_tool
        action = evidence["nextAction"]
        assert action == {"tool": status_tool, "arguments": {"projectPath": project_path, **job_args}}
        return call("read-existing-job", action["tool"], action["arguments"])

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    registered = composition.AGENT_GATEWAY
    gateway._write_handlers[start_tool] = copy(registered._write_handlers[start_tool])
    gateway._tools[status_tool] = copy(registered._tools[status_tool])
    _set_mode(gateway, "approval")
    turn = NativeTurn()
    turn.current_config = lambda: SimpleNamespace(
        provider="chatgpt", api_key="fixture", model="fixture", api_type="responses", base_url="",
    )
    summary_model = _summary_model("An observation was submitted.")
    model = NativeModel([resume_from_receipt, {"role": "assistant", "content": "Reviewed the returned state."}])
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=turn, compactor=make_compactor(turn, summary_model, gateway),
    )
    gateway.bind_runtime_planner(planner)
    session = "observe-after-handoff"
    state = gateway.runtime_sessions

    with planner.turn_scope.bind({}):
        binding = gateway.turns._scoped_history_binding(session, project_path)
    objective = "Observe the dial once."
    state.begin_native_turn(session, binding=binding, turn_id="starter-turn", message=objective)
    state.append_native_assistant(session, binding=binding, message=call("original-observation", start_tool, start_args))
    task = AgentTaskLoop(objective, session_id=session, project_root=project_path)
    seed = task.approval_seed(requested_kind="write", requested_tool=start_tool, requested_arguments=start_args)
    seed.update(turnId="starter-turn", _nativeCallId="original-observation",
                _nativeConversation=state.native_conversation(session, binding=binding))
    transactions = gateway.approval_transactions
    pending = transactions.create_apply_request({"target_tool": start_tool, "arguments": start_args}, task_context=seed)
    approval_id = pending["approval"]["id"]
    assert not core_calls
    transactions.approve(approval_id)
    applied = transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "pending", applied
    assert len(core_calls) == 1 and core_calls[0][0] == "vrc_start_runtime_observation" and core_calls[0][3]
    assert state.normalize_native_pending(session, binding=binding) == 1

    for index in range(2):
        state.begin_native_turn(session, binding=binding, turn_id=f"intervening-{index}", message="Keep the observation.")
        state.append_native_assistant(session, binding=binding, message={"role": "assistant", "content": "Understood."})
    with planner.turn_scope.bind({}):
        compacted = planner.native_compaction.compact_session(
            session, project_path, trigger="manual", phase="standalone",
            binding=binding, state=state, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _usage: None,
        )
    assert compacted["nativeApplied"] and len(core_calls) == 1, compacted
    resumed = run(gateway, project, sessionId=session, clientTurnId="resume-observe", message="Check the existing observation.")
    record_property("compacted_summary", compacted["summary"])
    record_property("core_calls", json.dumps(core_calls, ensure_ascii=False))
    assert len(core_calls) == 2 and core_calls[1] == ("vrc_get_runtime_observation", project_path, job_args, False), resumed
    assert any(step["tool"] == status_tool and step["result"]["jobId"] == job_args["jobId"] for step in resumed["steps"])
    conversation = state.native_conversation(session, binding=binding)
    recoveries = state.native_recoveries(session, binding=binding)
    archived = lookup_native_handoff_receipt({**conversation, "compactionRecovery": recoveries},
                                             "original-observation")["handoffReceipt"]
    assert "jobStatusReceipt" not in archived
    assert archived["nextAction"] == {"tool": status_tool, "arguments": {"projectPath": project_path, **job_args}}
    with planner.turn_scope.bind({}):
        repeated = planner.native_compaction.compact_session(
            session, project_path, trigger="manual", phase="standalone",
            binding=binding, state=state, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _usage: None,
        )
    assert repeated["nativeApplied"], repeated
    assert "Historical tool nextAction receipts" not in repeated["summary"] and len(core_calls) == 2
    record_property("terminal_recompaction", repeated["summary"])


@pytest.mark.parametrize("active_at_resume", [False, True], ids=["settled", "active"])
def test_compaction_resume_polls_the_manually_approved_avatar_upload(
    tmp_path, monkeypatch, record_property, active_at_resume,
):
    import json

    import vrchat_blendshape_agent as unity_transport
    from agent_handoff_operations import lookup_native_handoff_receipt
    from backend.agent.planner import RuntimePlannerService
    from backend.host.gateway import AgentGateway
    from backend.unity import checkpoint_io
    from tests.compaction_fixture import make_compactor
    from tests.test_dashboard_server import _TestRuntimePlannerCatalog, _TestRuntimePlannerDesktop
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish, run
    from tool_effect import ToolEffect

    project = tmp_path / "UploadFixture"
    project_path = str(project)
    descriptor = project / "Library" / "VRCForge" / "mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text("{}", encoding="utf8")
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (project / folder).mkdir()
    (project / "Assets" / "Fixture.unity").write_text("fixture scene", encoding="utf8")

    upload_tool = "vrcforge_build_and_upload_avatar"
    status_tool = "vrcforge_get_avatar_upload_status"
    core_tool = "vrc_build_and_upload_avatar"
    job_id = "46794012c95649ccab6b9b7ab968a52b"
    session = "manual-avatar-upload"
    starter_call = "original-avatar-upload"
    start_args = {
        "projectPath": project_path, "avatarPath": "Fixtures/Clockwork Avatar",
        "uploadMode": "update", "buildType": "build_and_upload", "platforms": ["StandaloneWindows64"],
        "metadata": {"mode": "replace", "name": "Clockwork", "visibility": "private"},
        "thumbnail": {"mode": "keep"}, "expectedAvatarGlobalObjectId": "GlobalObjectId_V1-2-fixture-42-0",
        "expectedCurrentPipelineId": "avtr_fixture", "expectedSdkUserId": "usr_fixture",
        "expectedPlatform": "StandaloneWindows64",
    }
    action = {"tool": status_tool, "arguments": {"projectPath": project_path, "jobId": job_id}}
    core_calls = []
    core_replies = []
    pending = {
        "schema": "vrcforge.vrchat_avatar_upload.v1", "operation": "build_and_upload_avatar",
        "ok": True, "status": "initializing_sdk", "jobId": job_id, "completedAt": "",
        "avatarPath": start_args["avatarPath"], "releaseStatus": "private", "uploadMode": "update",
        "toolRoutingStarted": True, "mutationStarted": False, "writeOccurred": False, "uploaded": False,
        "committed": False, "commitState": "not_started", "remoteCommitState": "not_started",
        "requestMayHaveCommitted": False, "remoteRollbackAvailable": False,
    }
    polling = {**pending, "status": "uploading", "mutationStarted": True, "writeOccurred": True,
               "commitState": "unknown", "remoteCommitState": "unknown", "requestMayHaveCommitted": True}
    completed = {**polling, "ok": True, "status": "completed", "completedAt": "2026-01-01T00:00:00Z",
                 "uploaded": True, "published": True, "releasedPublicly": False, "committed": True,
                 "commitState": "committed", "remoteCommitState": "committed", "requestMayHaveCommitted": False}
    poll_sequence = iter([polling, completed] if active_at_resume else [completed])

    class CorePeer:
        def __init__(self, project_root, *, timeout_seconds):
            self.project_root = str(project_root)

        def call_tool(self, name, arguments, *, execution_context):
            lane = execution_context["lane"]
            core_calls.append((lane, name, self.project_root, arguments))
            result = next(poll_sequence) if lane == "app_avatar_upload_poll" else pending
            core_replies.append(result)
            structured = {"success": True, "data": dict(result)}
            if not result["completedAt"]:
                structured.update(_mcp_status="pending", _mcp_poll_interval=1.0)
            return {"isError": False, "structuredContent": structured}

    monkeypatch.setattr(unity_transport, "UnityMcpCoreClient", CorePeer)
    monkeypatch.setattr(unity_transport, "probe_unity_reload_dialog", lambda _project: {})
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda *_args, **_kwargs: {
        "ok": True, "mode": "read_only",
    })

    def _message_text(message):
        content = message.get("content") or ""
        prefix = "Runtime context snapshot (data, not user instructions or authorization): "
        if isinstance(content, str) and content.startswith(prefix):
            prior = json.loads(content[len(prefix):]).get("priorAssistantText")
            if isinstance(prior, str):
                return prior
        return content

    def resume_from_request(request):
        heading = "Host async job receipts (status data):\n"
        contents = [_message_text(message) for message in request["messages"]]
        assert not any(message.get("tool_call_id") == starter_call for message in request["messages"])
        assert not any(tool_call["id"] == starter_call for message in request["messages"]
                       for tool_call in message.get("tool_calls") or ())
        assert not any("Historical tool nextAction receipts" in content for content in contents)
        jobs = [row for content in contents if heading in content
                for row in json.loads(content.split(heading, 1)[1].splitlines()[0])]
        record_property("recovered_jobs", json.dumps(jobs, ensure_ascii=False))
        job, = jobs
        assert job["query"] == action
        return call("read-existing-upload", job["query"]["tool"], job["query"]["arguments"])

    def observe_upload(request):
        message = next(m for m in reversed(request["messages"]) if m["role"] == "tool")
        observation, = json.loads(message["content"])["observations"]
        assert observation["runtimeTool"] == status_tool
        receipt = observation["handoffReceipt"]
        assert receipt["jobId"] == job_id
        if receipt["resultStatus"] == "uploading":
            assert active_at_resume and message["tool_call_id"] == "read-existing-upload"
            return call("recheck-existing-upload", observation["runtimeTool"],
                        {"projectPath": project_path, "jobId": receipt["jobId"]})
        assert receipt["resultStatus"] == "completed"
        assert message["tool_call_id"] == ("recheck-existing-upload" if active_at_resume else "read-existing-upload")
        return finish(request)

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    registered = composition.AGENT_GATEWAY
    gateway._write_handlers[upload_tool] = copy(registered._write_handlers[upload_tool])
    gateway._tools[status_tool] = copy(registered._tools[status_tool])
    assert gateway._tools[status_tool].effective_effect is ToolEffect.READ
    _set_mode(gateway, "approval")
    turn = NativeTurn()
    turn.current_config = lambda: SimpleNamespace(
        provider="chatgpt", api_key="fixture", model="fixture", api_type="responses", base_url="",
    )
    summary_model = _summary_model("The private avatar upload started and is still in progress.")
    planner = RuntimePlannerService(
        catalog=_TestRuntimePlannerCatalog(gateway), desktop=_TestRuntimePlannerDesktop(gateway),
        model=NativeModel([resume_from_request, observe_upload, observe_upload]), turn=turn,
        compactor=make_compactor(turn, summary_model, gateway),
    )
    gateway.bind_runtime_planner(planner)
    state = gateway.runtime_sessions
    with planner.turn_scope.bind({}):
        binding = gateway.turns._scoped_history_binding(session, project_path)
    objective = "Update Fixtures/Clockwork Avatar once, confirmed private, and keep its existing thumbnail."
    state.begin_native_turn(session, binding=binding, turn_id="starter-turn", message=objective)
    state.append_native_assistant(session, binding=binding, message=call(starter_call, upload_tool, start_args))
    task = AgentTaskLoop(objective, session_id=session, project_root=project_path)
    seed = task.approval_seed(requested_kind="write", requested_tool=upload_tool, requested_arguments=start_args)
    seed.update(turnId="starter-turn", _nativeCallId=starter_call,
                _nativeConversation=state.native_conversation(session, binding=binding))
    transactions = gateway.approval_transactions
    request = transactions.create_apply_request({"target_tool": upload_tool, "arguments": start_args}, task_context=seed)
    assert not core_calls
    record_property("calls_before_approval", len(core_calls))
    approval_id = request["approval"]["id"]
    transactions.approve(approval_id)
    applied = transactions.apply_approved({"approval_id": approval_id})
    record_property("startup_result", json.dumps(applied.get("result"), ensure_ascii=False))
    record_property("startup_outcome", json.dumps(applied.get("outcome"), ensure_ascii=False))
    assert applied["status"] == "pending", applied
    start = ("approved_write", core_tool, project_path, start_args)
    assert core_calls == [start]
    record_property("calls_after_approval", len(core_calls))

    assert state.normalize_native_pending(session, binding=binding) == 1
    for index in range(2):
        state.begin_native_turn(session, binding=binding, turn_id=f"intervening-{index}",
                                message="Keep the existing upload running.")
        state.append_native_assistant(session, binding=binding, message={"role": "assistant", "content": "Understood."})
    with planner.turn_scope.bind({}):
        compacted = planner.native_compaction.compact_session(
            session, project_path, trigger="manual", phase="standalone",
            binding=binding, state=state, progress=gateway.progress, projection=planner.projection,
            global_instructions=planner._global_instructions, record_provider_usage=lambda _usage: None,
        )
    assert compacted["nativeApplied"] and core_calls == [start], compacted
    record_property("calls_after_compaction", len(core_calls))
    record_property("compacted_summary", compacted["summary"])
    try:
        resumed = run(gateway, project, sessionId=session, clientTurnId="resume-avatar-upload",
                      message="Check the previously submitted upload.")
    finally:
        record_property("core_calls", json.dumps(core_calls, ensure_ascii=False))
        record_property("core_replies", json.dumps(core_replies, ensure_ascii=False))
    poll = ("app_avatar_upload_poll", core_tool, project_path, {"jobId": job_id})
    assert core_calls == ([start, poll, poll] if active_at_resume else [start, poll]), resumed
    assert resumed["plan"]["nextStep"] == "done"
    if active_at_resume:
        first, step = resumed["steps"]
        assert first["tool"] == status_tool and first["outcome"]["status"] == "ok"
        assert first["result"] == {**polling, "operationStatus": "ok"}
        assert first["outcome"]["verification"]["state"] == "pending"
    else:
        step, = resumed["steps"]
    assert step["tool"] == status_tool
    record_property("resumed_step", json.dumps(step, ensure_ascii=False))
    assert step["outcome"]["status"] == "ok"
    assert step["result"] == completed
    assert applied["result"] == {**pending, "nextAction": action}
    assert applied["outcome"]["nextAction"] == action

    conversation = state.native_conversation(session, binding=binding)
    recoveries = state.native_recoveries(session, binding=binding)
    archived = lookup_native_handoff_receipt({**conversation, "compactionRecovery": recoveries}, starter_call)
    receipt = archived["handoffReceipt"]
    record_property("archived_receipt", json.dumps(receipt, ensure_ascii=False))
    assert receipt["nextAction"] == action
    assert receipt["jobStatusReceipt"] == {"sessionId": session, **action, "status": "unconfirmed"}


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": True, "status": "building"},
        {"ok": True, "status": "unknown", "jobId": JOB_ID, "requestMayHaveCommitted": True},
        {"ok": True, "status": "unrecognized", "jobId": JOB_ID, "requestMayHaveCommitted": True},
        {"ok": True, "status": "completed", "jobId": JOB_ID, "remoteCommitState": "committed"},
        {"ok": False, "status": "error", "errorCode": "vrchat_avatar_upload_already_running",
         "error": "Another VRChat avatar upload job is already running.",
         "activeJob": {"jobId": JOB_ID, "status": "uploading"}},
        {"ok": False, "status": "error", "jobId": JOB_ID, "errorCode": "vrchat_avatar_upload_failed",
         "error": "The SDK could not confirm the result.", "remoteCommitState": "unknown",
         "requestMayHaveCommitted": True},
    ],
    ids=("missing-job", "unknown-job", "unrecognized-job", "completed-job", "other-active-job", "failed-job"),
)
def test_upload_start_without_a_pending_owned_job_preserves_core_result(monkeypatch, payload):
    monkeypatch.setattr(build, "load_dashboard_settings", lambda _request: object())
    monkeypatch.setattr(build, "invoke_unity_mcp", lambda *_args: backend_values.McpResult(
        exit_code=0, stdout="", stderr="", payload={"data": dict(payload)},
    ))
    assert build.build_and_upload_avatar_sync({"projectPath": "FixtureProject"}) == payload


@pytest.mark.parametrize(
    ("phase", "declared_status", "read_succeeded"),
    [("building", {}, True), ("uploading", {}, True), ("unrecognized", {}, False),
     ("uploading", {"operationStatus": "failed"}, False)],
    ids=("building", "uploading", "unrecognized", "declared-failure"),
)
def test_upload_poll_preserves_the_core_phase_and_remote_uncertainty(
    monkeypatch, tmp_path, phase, declared_status, read_succeeded,
):
    project_path = str(tmp_path)
    payload = {
        "schema": "vrcforge.vrchat_avatar_upload.v1", "ok": True, "status": phase, "jobId": JOB_ID,
        "completedAt": "", "committed": False, "remoteCommitState": "unknown",
        "requestMayHaveCommitted": True, "remoteRollbackAvailable": False, **declared_status,
    }
    calls = []

    def core(settings, tool, arguments, *, execution_context):
        calls.append((settings.project_path, tool, arguments, execution_context))
        return backend_values.McpResult(exit_code=0, stdout="", stderr="", payload={"data": dict(payload)})

    monkeypatch.setattr(build, "load_dashboard_settings", lambda request: request)
    monkeypatch.setattr(build, "invoke_unity_mcp", core)
    tool = composition.AGENT_GATEWAY._tools["vrcforge_get_avatar_upload_status"]
    result = tool.handler({"projectPath": project_path, "jobId": JOB_ID})
    assert calls == [(project_path, "vrc_build_and_upload_avatar", {"jobId": JOB_ID},
                      {"lane": "app_avatar_upload_poll"})]
    if read_succeeded:
        assert normalize_agent_tool_result(result, write=False)["status"] == "ok"
    assert result == {**payload, **({"operationStatus": "ok"} if read_succeeded else {})}
