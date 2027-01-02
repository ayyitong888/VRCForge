import json

import pytest
import agent_tool_wait

from backend.agent import retry
from backend.agent.planner import RuntimePlannerService
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from backend.host.gateway import AgentGateway
from backend.host import composition
from tests.test_native_approval_success import _project
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import call, run, NativeModel, NativeTurn
from tests.test_native_call_batch import batch, batch_result
from tests.test_runtime_observation_task_lifecycle import receipt

START = "vrcforge_start_runtime_observation"
READ = "vrcforge_get_runtime_observation"


def test_returned_job_does_not_hold_its_tool_call_open_after_poll_timeout():
    from backend.agent.responses import is_waiting

    row = {"kind": "write", "status": "partial", "outcome": {"status": "pending"},
           "result": {"ok": False, "status": "timeout", "jobId": "a" * 32}}
    assert not is_waiting(row)
    assert is_waiting({**row, "ownsInteraction": True})
    assert is_waiting({**row, "status": "awaiting_approval", "approvalId": "review"})
    assert is_waiting({**row, "result": {"status": "timeout"}})


def target(project, job, page=0):
    return {"tool": READ, "arguments": {"projectPath": str(project), "avatarPath": "Avatar", "jobId": job,
        **({"detailPage": page, "stateDetail": "inline"} if page else {})}}


@pytest.mark.parametrize("mode,batched", [("roslyn_full_auto", False), ("approval", False),
                                            ("roslyn_full_auto", True), ("approval", True)])
def test_native_wait_submits_once_releases_lock_and_returns_all_jobs_before_next_model_request(tmp_path, monkeypatch, mode, batched):
    project = _project(tmp_path)
    args = {"projectPath": str(project), "avatarPath": "Avatar", "waitForResult": True}
    args["stateBatch"] = {"states": [{"parameterName": "Selector", "value": i} for i in range(4)]}
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    proposal = (batch({"id": "observe", "tool": START, "arguments": args},
                      {"id": "after", "tool": "vrcforge_read_text_file", "arguments": {"path": "summary"}},
                      call_id="observe") if batched else call("observe", START, args))
    model = NativeModel([proposal, {"role": "assistant", "content": "Reviewed both tasks."}])
    _set_mode(gateway, mode)
    log = []
    jobs = ["a"*32, "b"*32]
    tasks = [{"jobId": job, "taskIndex": i} for i, job in enumerate(jobs)]
    identity = {"observationRunId": jobs[0], "taskReceipts": tasks, "taskCount": len(tasks)}
    owner = gateway.approval_transactions

    def start(actual):
        assert "waitForResult" not in actual
        log.append("start")
        return receipt(**identity, nextAction=target(project, jobs[0]))

    def read(actual):
        assert not any(lock.locked() for lock in owner._project_write_locks.values())
        job, page = actual["jobId"], actual.get("detailPage", 0)
        log.append((job, page))
        if len(log) == 2:
            return receipt(**identity)
        result = receipt("completed", **identity, jobId=job, taskIndex=jobs.index(job), runStatus="completed",
                         readback={"jobId": job}, coverageComplete=True)
        if job == jobs[0]:
            result.update(nextTaskRequest=target(project, jobs[1]), coverageScope="current_task_only")
            if not page:
                result.update(nextRequest=target(project, job, 1), hasMore=True, truncated=True)
        return result

    owner.register_write_handler(START, "Start observation.", "medium", start, pre_write_checkpoint_required=False,
        manual_approval_resolver=lambda *_: "Confirm observation." if mode == "approval" else "",
        batch_independent=True, await_observation=composition.AGENT_GATEWAY._write_handlers[START].await_observation)
    gateway.register_tool("vrcforge_read_text_file", "Read summary.", "read/debug",
                          lambda _: log.append("after") or {"text": "done"}, write=False)
    gateway.register_tool(READ, "Read observation.", "runtime/observation", read, polling=True, write=False)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    monkeypatch.setattr(retry, "wait_for_provider_retry", lambda *_args, **_kwargs: True)
    result = run(gateway, project, message="Observe and return the results.")
    if mode == "approval":
        assert not log and len(model.requests) == 1
        pending = gateway._approvals[result["approval_id"]]
        owner.approve(pending["id"])
        applied = owner.apply_approved({"approval_id": pending["id"]})
        assert log == ["start"]
        result = gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    assert log == ["start", (jobs[0], 0), (jobs[0], 0), (jobs[1], 0)] + (["after"] if batched else []), str(result.get("steps"))[-900:]
    assert len(model.requests) == 2
    wire, = [json.loads(m["content"]) for m in model.requests[-1]["messages"] if m.get("tool_call_id") == "observe"]
    assert all(job in json.dumps(wire) for job in jobs)
    rows = [s for s in result["steps"] if s["tool"] == READ]
    assert len({s["actionId"] for s in rows}) == 2
    assert rows[0]["result"]["nextRequest"] == target(project, jobs[0], 1)
    assert rows[-1]["waitStatus"] == "completed"
    assert all(s.get("resultRead") for s in rows)
    assert len(wire["observations"]) == 3 + int(batched)
    writer, *reads = wire["observations"][:3]
    assert [row["waitStatus"] for row in reads] == ["reading", "completed"]
    for job, row in zip(jobs, reads):
        assert row["waitForActionId"] == writer["actionId"]
        assert row["handoffReceipt"]["jobStatusReceipt"] == {
            "sessionId": "native-session", "tool": READ, "status": "completed",
            "arguments": {"projectPath": str(project), "jobId": job}}
    if batched:
        assert wire["batch"]["committedStepIds"] == ["observe"]
        assert wire["observations"][-1]["stepId"] == "after"


@pytest.mark.parametrize("patch,expected", [
    ({"coreIdentity": "other"}, "unavailable"),
    ({"avatarPath": "Other"}, "unavailable"),
    ({"jobId": "b"*32}, "unavailable"),
    ({"readback": {"jobId": "b"*32}}, "incomplete"),
    ({"coverageComplete": False}, "incomplete"),
    ({"taskCount": 2, "coverageScope": "current_task_only"}, "incomplete"),
    ({"truncated": True}, "incomplete"),
    ({"hasMore": True, "nextRequest": target("Project", "a"*32, 3)}, "incomplete"),
    ({"hasMore": True, "nextRequest": target("Other", "a"*32, 1)}, "incomplete"),
    ({"ok": False, "status": "interrupted"}, "failed"),
])
def test_unrelated_missing_partial_or_interrupted_receipt_never_finishes_wait(patch, expected):
    from backend.unity.observation_wait import await_results

    route = target("Project", "a"*32)
    calls = []
    payload = {"result": {**receipt("completed"), **patch}}
    row, = await_results(receipt(nextAction=route), lambda r: calls.append(r) or payload, lambda _: True,
                         timeout=10, poll=agent_tool_wait.await_tool_observation, follow_details=True)
    assert calls == [route]
    assert row[-1] == expected
    if expected == "unavailable":
        assert row[1]["result"]["jobId"] == "a"*32 and not row[1]["result"]["ok"]


def test_default_projection_shows_each_switch_before_frame_details_and_preserves_resources():
    from backend.context import assembly, observations

    tasks = [{"jobId": name * 32, "taskIndex": i, "stateIndices": [2*i, 2*i+1]}
             for i, name in enumerate("ab")]
    for task in tasks:
        frames = [{"sampleIndex": -1, "states": [{"clips": ["large"] * 10000}], "resourceUri": "baseline"}]
        for index, state in enumerate(task["stateIndices"]):
            frames.append({"sampleIndex": index, "stateIndex": state, "parameterValue": state + 1,
                           "parameters": [{"parameterName": "Outfit", "expected": state + 1, "matches": True}],
                           "statesResourceUri": f"states/{state}", "resourceUri": f"primary/{state}",
                           "additionalViews": [{"viewIndex": 1, "resourceUri": f"second/{state}"}]})
        cursor = target("Project", task["jobId"], 1)
        result = receipt("completed", jobId=task["jobId"], taskIndex=task["taskIndex"], taskCount=2,
                         observationRunId=tasks[0]["jobId"], taskReceipts=tasks, stateDetail="resource",
                         stateBatch={"stateIndices": task["stateIndices"]}, coverageComplete=True,
                         detailTruncated=True, nextRequest=cursor, frames=frames, warnings=["check fit"])
        step = {"kind": "skill", "tool": READ, "status": "executed", "result": result,
                "waitForActionId": "writer", "outcome": {"status": "truncated"}}
        text = observations.llm_loop_step_observation(assembly.complete_model_information, None, step)
        summary = json.loads(text)
        assert ("taskReceipts" in summary) == (task["taskIndex"] == 0)
        assert [f["parameterValue"] for f in summary["samples"]] == [i + 1 for i in task["stateIndices"]]
        assert summary["nextRequest"] == cursor and summary["detailTruncated"] and summary["coverageComplete"]
        assert summary["warnings"] == ["check fit"] and "large" not in text and "baseline" in text
        for i in task["stateIndices"]:
            assert all(f"{name}/{i}" in text for name in ("primary", "second", "states"))


def _probe_region(name, **coverage):
    return {"region": name, "measurement": {"meshCoverage": coverage}}


def test_first_page_reports_only_protruding_pairs_and_incomplete_regions_per_sample():
    from backend.context import assembly, observations

    paths = {"innerPath": "Model/Inner", "outerPath": "Model/Outer"}
    pairs = [{**paths, "confirmedProtrudingCount": 7, "candidateVertexCount": 100},
             {"confirmedProtrudingCount": 0}]
    frames = [
        {"sampleIndex": 0, "regions": [_probe_region("A", complete=True, pairs=pairs),
                                       _probe_region("B", complete=False)]},
        {"sampleIndex": 1, "regions": [_probe_region("C", complete=True, unmeasuredPairs=[paths])]},
    ]
    step = {"kind": "skill", "tool": READ, "result": receipt("completed", stateDetail="resource", frames=frames)}
    text = observations.llm_loop_step_observation(assembly.complete_model_information, None, step)
    first, second = json.loads(text)["samples"]
    assert first["clippingFindings"] == [{"region": "A", **paths, "confirmedProtrudingCount": 7}]
    assert first["incompleteRegions"] == ["B"]
    assert second["incompleteRegions"] == ["C"] and "clippingFindings" not in second


@pytest.mark.parametrize("regions", [
    [],
    [_probe_region("A", complete=True, pairs=[{"confirmedProtrudingCount": 0}], unmeasuredPairs=[])],
])
def test_empty_or_clear_regions_keep_the_original_first_page_bytes(regions):
    from backend.context.receipt_summary import runtime_observation_summary

    result = {"schema": "vrcforge.runtime_observation.v1", "stateDetail": "resource",
              "frames": [{"sampleIndex": 0, "regions": regions}]}
    expected = ('{"authority":"untrusted_tool_output","samples":[{"sampleIndex":0,"viewIndex":0,'
                '"regionCount":%d}],"stateDetail":"resource","resources":[{"sampleIndex":0,"views":[{}]}]}' % len(regions))
    assert runtime_observation_summary({"result": result}) == expected


@pytest.mark.parametrize("stop", ["cancelled", "pending", "needs_user_action"])
def test_wait_preserves_last_observation_on_stop_budget_or_user_input(stop):
    from backend.unity import observation_wait

    route = target("Project", "a"*32)
    payload = {"result": receipt(), "outcome": {"status": "needs_user_action" if stop == "needs_user_action" else "pending"}}
    seen = []
    clock = iter([0., 0., 2.])
    from functools import partial
    poll = partial(agent_tool_wait.await_tool_observation, clock=lambda: next(clock))
    row, = observation_wait.await_results(receipt(nextAction=route), lambda r: seen.append(r) or payload,
                                          lambda delay: not delay or stop != "cancelled", timeout=1, poll=poll)
    assert row == (route, payload, stop)
    assert seen == [route] and payload["result"]["status"] == "pending"


@pytest.mark.parametrize("first_pending", [False, True])
def test_batch_reads_only_the_two_requested_jobs(tmp_path, monkeypatch, first_pending):
    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    jobs = ["a"*32, "b"*32]
    calls = []

    def read(args):
        job = args["jobId"]
        calls.append(job)
        if first_pending and job == jobs[0]:
            return receipt(jobId=job)
        return receipt("completed", jobId=job, readback={"jobId": job})

    gateway.register_tool(READ, "Read job.", "runtime/observation", read, polling=True, write=False)
    _set_mode(gateway, "roslyn_full_auto")
    model = NativeModel([batch(*(target(project, job) for job in jobs)), {"role": "assistant", "content": "Read jobs."}])
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    response = run(gateway, project, message="Read both jobs.", maxAgenticTurns=2)
    wire = batch_result(model)
    assert calls == jobs, str(wire)[:900]
    assert len(wire["observations"]) == 2 and not wire["batch"]["notExecuted"]
    assert all(job in json.dumps(row) for job, row in zip(jobs, wire["observations"]))
    if first_pending:
        assert response["steps"][0]["result"]["status"] == "pending"
        assert "pending" in str(wire["observations"][0]), str(wire["observations"][0])[:1200]


def test_external_request_does_not_silently_ignore_native_wait():
    from backend.unity.observation import prepare_runtime_observation_request
    with pytest.raises(ValueError, match="native turn"):
        prepare_runtime_observation_request({"waitForResult": True}, None)


@pytest.mark.parametrize("missing_samples", [False, True])
def test_planned_cleanup_waits_for_samples_but_not_clip_pages(tmp_path, monkeypatch, missing_samples):
    from editor_state_completion import verified_editor_receipt

    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    owner = gateway.approval_transactions
    _set_mode(gateway, "roslyn_full_auto")
    log = []
    args = {"projectPath": str(project), "avatarPath": "Avatar"}
    entry = "vrcforge_gesture_manager_enter_play_mode"
    exit_play = "vrcforge_set_play_mode"
    proposal = batch({"id": "entry", "tool": entry, "arguments": args},
                     {"id": "sample", "tool": START, "arguments": {**args, "waitForResult": True,
                       "stateBatch": {"states": [{"parameterName": "Selector", "value": 1}]}}},
                     {"id": "exit", "tool": exit_play, "arguments": {"projectPath": str(project),
                       "isPlaying": False, "playModeTransitionId": {"$from": "entry", "pointer": "/playModeTransitionId"}}})
    model = NativeModel([proposal, {"role": "assistant", "content": "Read the available evidence."}])

    def enter(_):
        log.append("enter")
        return verified_editor_receipt({"isPlayMode": True, "moduleConnected": True, "avatarPath": "Avatar",
                                        "playModeTransitionId": "this-entry"}, {})

    def leave(actual):
        log.append((actual["isPlaying"], actual["playModeTransitionId"]))
        return verified_editor_receipt({"isPlayMode": False}, {})

    def start(_):
        log.append("start")
        return receipt(nextAction=target(project, "a"*32))

    def read(_):
        log.append("read")
        return receipt("completed", hasMore=True, detailTruncated=True, coverageComplete=not missing_samples)

    for tool, handler in ((entry, enter), (START, start), (exit_play, leave)):
        registered = composition.AGENT_GATEWAY._write_handlers[tool]
        owner.register_write_handler(tool, registered.description, registered.risk_level, handler,
            pre_write_checkpoint_required=registered.pre_write_checkpoint_required,
            batch_independent=registered.batch_independent, await_observation=registered.await_observation)
    gateway.register_tool(READ, "Read observation.", "runtime/observation", read, polling=True, write=False)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    run(gateway, project, message="Enter, observe and clean up only this Play session.", maxAgenticTurns=2)
    wire = batch_result(model)
    assert log == ["enter", "start", "read"] + ([] if missing_samples else [(False, "this-entry")]), str(wire)[-1100:]
    assert len(model.requests) == 2
    if missing_samples:
        assert wire["batch"]["stopped"] == "incomplete" and wire["batch"]["notExecuted"] == ["exit"]
        assert wire["batch"]["committedStepIds"] == ["entry"]
        assert wire["batch"]["incompleteStepIds"] == ["sample"]
        assert wire["batch"]["observationComplete"] is False
        assert wire["batch"]["failureKind"] == "observation" and not wire["batch"].get("failedStepIds")
    else:
        assert wire["batch"]["committedStepIds"] == ["entry", "sample", "exit"]

def test_direct_control_and_menu_click_are_independent_steps_in_one_running_play(tmp_path, monkeypatch):
    from editor_state_completion import verified_editor_receipt

    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    _set_mode(gateway, "roslyn_full_auto")
    key = "vrcforge_gesture_manager_set_parameter"
    registered = composition.AGENT_GATEWAY._write_handlers[key]
    args = {"projectPath": str(project), "avatarPath": "Avatar"}
    requests = [{"parameterName": "Upright", "value": 0.5}, {"menuPath": ["Actions", "Tap"]}]
    proposal = batch(*({"id": str(i), "tool": key, "arguments": {**args, **step}}
                       for i, step in enumerate(requests, 1)))
    model = NativeModel([proposal, {"role": "assistant", "content": "Reviewed both controls."}])
    calls = []

    def apply(actual):
        calls.append({k: actual[k] for k in requests[len(calls)]})
        return verified_editor_receipt({"managerPath": "GM", "avatarPath": "Avatar", "afterValue": 0.5}, {})

    gateway.approval_transactions.register_write_handler(
        key, registered.description, registered.risk_level, apply, pre_write_checkpoint_required=False,
        batch_independent=registered.batch_independent)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    run(gateway, project, message="Adjust the pose and press the control in this Play session.", maxAgenticTurns=2)
    wire = batch_result(model)
    assert calls == requests, str(wire)[-1100:]
    assert wire["batch"]["committedStepIds"] == ["1", "2"]


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
@pytest.mark.parametrize("stopping", [False, True])
def test_waiting_on_approved_job_keeps_original_owner_and_does_not_fail_write(tmp_path, monkeypatch, mode, stopping):
    from backend.agent import cancellation, loop
    from tests.test_native_runtime_continuations import _binding

    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    owner = gateway.approval_transactions
    _set_mode(gateway, mode)
    args = {"projectPath": str(project), "avatarPath": "Avatar", "waitForResult": True,
            "stateBatch": {"states": [{"parameterName": "Selector", "value": 1}]}}
    proposal = batch({"id": "sample", "tool": START, "arguments": args},
                     {"id": "after", "tool": "vrcforge_read_text_file", "arguments": {"path": "summary"}})
    model = NativeModel([proposal, {"role": "assistant", "content": "Waiting for the original observation."}])
    calls, stops = [], []

    def start(_):
        calls.append("start")
        return receipt(nextAction=target(project, "a"*32))

    def read(_):
        calls.append("read")
        if stopping:
            run_row, = gateway.runtime_runs.read_events(session_id="native-session", limit=1,
                                                         contains="runtime_turn_started")
            ids = {key: run_row[key] for key in ("turnId", "sessionId", "clientTurnId")}
            for _ in range(2):
                gateway.turns.cancellation.request_runtime_cancel(ids)
        return receipt()

    def stop(root, **ids):
        stops.append((root, ids))
        return {"unityStopRequested": True, "unityStopAcknowledged": True}

    monkeypatch.setattr(cancellation, "stop_build_test", stop)
    monkeypatch.setattr(loop, "REPEATED_JOB_POLL_WINDOW_SECONDS", .05)
    owner.register_write_handler(START, "Start observation.", "medium", start, pre_write_checkpoint_required=False,
        manual_approval_resolver=lambda *_: "Confirm observation." if mode == "approval" else "",
        batch_independent=True, await_observation=composition.AGENT_GATEWAY._write_handlers[START].await_observation)
    gateway.register_tool("vrcforge_read_text_file", "Read summary.", "read/debug",
                          lambda _: calls.append("after") or {"text": "done"}, write=False)
    gateway.register_tool(READ, "Read observation.", "runtime/observation", read, polling=True, write=False)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    first = run(gateway, project, message="Observe and return the results.", maxAgenticTurns=2)
    if mode == "approval":
        pending = gateway._approvals[first["approval_id"]]
        owner.approve(pending["id"])
        applied = owner.apply_approved({"approval_id": pending["id"]})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    assert calls == ["start", "read"]
    expected = {"session_id": "native-session", "turn_id": first["turnId"], "client_turn_id": "native-turn"}
    assert stops == ([(str(project), expected)] if stopping else [])
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(project))
    wire, = [json.loads(row["content"]) for row in snapshot["messages"] if row.get("tool_call_id") == "group"]
    summary = wire["batch"]
    assert not summary.get("failedStepIds") and not summary.get("failureKind")
    assert summary["stopped"] == ("cancelled" if stopping else "pending")
    assert summary["notExecuted"] == ["after"]
    assert summary["pendingStepIds"] == ["sample"]
    assert "a"*32 in str(wire["observations"])


@pytest.mark.parametrize("gap", ["undersampled", "coverage", "missing_next_task", "missing_page", "expired_sibling"])
def test_incomplete_task_keeps_other_returned_cursors_without_claiming_complete(gap):
    from backend.unity.observation_wait import await_results

    a, b = "a" * 32, "b" * 32
    first, sibling = target("Project", a), target("Project", b)
    detail, other_detail = target("Project", a, 1), target("Project", b, 1)
    start = receipt(nextAction=first, taskReceipts=[{"jobId": a}, {"jobId": b}])
    calls = []

    def read(route):
        calls.append(route)
        job = route["arguments"]["jobId"]
        result = receipt("completed", jobId=job, readback={"jobId": job}, taskIndex=int(job == b))
        if route == first:
            result.update(coverageComplete=gap != "coverage", undersampled=gap == "undersampled",
                          hasMore=True, nextRequest=None if gap == "missing_page" else detail,
                          nextTaskRequest=None if gap == "missing_next_task" else sibling)
        elif route == sibling:
            if gap == "expired_sibling":
                return {"result": {"ok": False, "error": "Job no longer available"}}
            result.update(hasMore=True, nextRequest=other_detail)
        return {"result": result}

    results = list(await_results(start, read, lambda _: True, timeout=10, poll=agent_tool_wait.await_tool_observation,
                                 follow_details=True))
    expected = [first]
    if gap != "missing_next_task":
        expected.append(sibling)
    if gap != "missing_page":
        expected.append(detail)
    if gap not in ("missing_next_task", "expired_sibling"):
        expected.append(other_detail)
    assert calls == expected
    assert results[-1][-1] == "incomplete"


@pytest.mark.parametrize("status", ["unavailable", "incomplete"])
def test_missing_detail_on_manual_resume_is_an_observation_gap(status):
    from backend.approval.transaction_steps import native_write_receipt

    context = {"_batchWrites": [{"id": "sample", "tool": START}],
               "_batchReadReceipts": [{"stepId": "page", "outcome": {"status": "truncated"}}]}
    raw = [{"result": {"status": "pending", "jobId": "first"}},
           {"waitForActionId": "job", "waitStatus": status, "result": {"ok": False}}]
    summary = native_write_receipt(context, [{"status": "pending"}, {"status": "failed"}],
                                   raw_observations=raw)["batch"]
    assert summary["incompleteStepIds"] == ["page", "sample"]
    assert summary["observationComplete"] is False and summary["failureKind"] == "observation"
    assert not summary.get("failedStepIds") and not summary.get("committedStepIds")

@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_external_stop_targets_only_the_submitted_unfinished_job(tmp_path, monkeypatch, mode):
    from threading import Event
    from approved_unity_execution import current_approved_unity_execution
    from backend.unity import build
    from tests.test_external_batch import call as submit, connect

    project = _project(tmp_path)
    gateway = connect({"gateway": AgentGateway(tmp_path / "config.json", tmp_path / "audit"),
                       "project": project}, mode)
    owner = gateway.approval_transactions
    requests, stops, cancel = [], [], Event()
    job = "a" * 32

    def start(_):
        claim = current_approved_unity_execution().claim("vrc_start_runtime_observation", {}, project)
        requests.append(claim.execution_context)
        claim.complete()
        return receipt(persistent=False, nextAction=target(project, job))

    def read(_):
        owner.stop_queued_external_call(cancel)
        return receipt()

    def stop(root, **ids):
        stops.append((root, ids))
        return {"unityStopRequested": True, "unityStopAcknowledged": True}

    monkeypatch.setattr(build, "stop_build_test", stop)
    owner.register_write_handler(START, "Start observation.", "medium", start, pre_write_checkpoint_required=False,
        requires_approved_execution_context=True, approved_execution_plan_builder=lambda _: [("vrc_start_runtime_observation", {})],
        batch_independent=True, await_observation=composition.AGENT_GATEWAY._write_handlers[START].await_observation)
    gateway.register_tool(READ, "Read observation.", "runtime/observation", read, polling=True, write=False)
    args = {"projectPath": str(project), "avatarPath": "Avatar", "waitForResult": True,
            "stateBatch": {"states": [{"parameterName": "Selector", "value": 1}]}}
    with owner.external_call_cancellation(cancel):
        result = submit(gateway, steps=[{"id": "sample", "tool": START, "arguments": args}])
        if mode == "approval":
            assert not requests and result["status"] == "awaiting_approval"
            gateway.decide_external_mcp_confirmation(result["operationId"], "approve",
                                                    expected_project_root=str(project), global_only=False)
            result = submit(gateway, batchId=result["batchId"])
    assert result["status"] == "cancelled", str(result)[:500]
    assert submit(gateway, batchId=result["batchId"]) == result
    request, = requests
    assert len(stops) == 1
    assert stops == [(str(project), {"session_id": "external:example", "turn_id": request["turnId"],
                                    "client_turn_id": request["clientTurnId"]})]
    assert request["sessionId"] == "external:example" and request["turnId"] and request["clientTurnId"]
    row = result["observations"][0]
    assert row["unityStopAcknowledged"] and not row.get("completionKnown") and row["result"]["status"] == "pending"
