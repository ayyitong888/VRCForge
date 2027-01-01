"""An actual external gateway and registry, with a temporary project and a controlled Unity peer."""
from dataclasses import replace

import pytest

from backend.application.external_batch import NAME
from backend.host import composition
from tests.test_batch_scene_operations import editor, props
from tests.test_batch_writes import group
from tests.test_editor_menu_dispatch_lifecycle import MENU, dispatch_case
from tests.test_native_permission_modes import _set_mode
from tests.test_supervised_batch import supervised
from tests.test_unity_edit_transaction import transaction_service


READ = "vrcforge_list_execution_targets"


def connect(state, mode):
    gateway = state["gateway"]
    _set_mode(gateway, mode)
    gateway.workspace_guard.set_connected_projects_provider(lambda: [str(state["project"])])
    gateway.external_catalog.unity_status = dict
    return gateway


def call(gateway, *, owner="external:example", **arguments):
    with gateway.resources.resource_context(owner):
        return gateway.external_tools.call_external_mcp_tool(NAME, arguments)


def test_public_reader_dependencies_and_session_isolation(group):
    gateway = connect(group, "approval")
    requests = []

    def read(args):
        requests.append(args.copy())
        offset = args.get("offset", 0)
        return {"ok": True, "offset": offset + 1}

    gateway._tools[READ] = replace(composition.AGENT_GATEWAY._tools[READ], handler=read)
    first = call(gateway, steps=[
        {"id": "a", "tool": READ, "arguments": {}},
        {"id": "b", "tool": READ, "arguments": {"offset": {"$from": "a", "pointer": "/offset"}}},
    ])
    assert first["status"] == "done", first
    assert [row["result"]["offset"] for row in first["observations"]] == [1, 2]
    assert call(gateway, batchId=first["batchId"]) == first
    assert call(gateway, owner="external:other", batchId=first["batchId"])["status"] == "not_executed"
    assert len(requests) == 2
    assert not group["checkpoint"]


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_three_registered_members_share_one_external_checkpoint(supervised, mode):
    gateway = connect(supervised, mode)
    result = call(gateway, steps=supervised["source"])
    if mode == "approval":
        assert result["status"] == "awaiting_approval", str(result)[:1100]
        assert not supervised["apply"]
        gateway.decide_external_mcp_confirmation(result["operationId"], "approve",
                                                expected_project_root=str(supervised["project"]), global_only=False)
        result = call(gateway, batchId=result["batchId"])
    assert result["status"] == "done", str(result)[:1500]
    assert result["batch"]["committedStepIds"] == ["part0", "part1", "part2"]
    assert len(set(supervised["checkpoint"])) == 1
    assert call(gateway, batchId=result["batchId"]) == result
    assert supervised["apply"] == ["Root/part0", "Root/part1", "Root/part2"]
    assert not supervised["owner"]._ports.checkpoint.active_apply_recoveries()


def test_declined_second_group_leaves_first_intact_without_starting_third(supervised, monkeypatch):
    editor(supervised, monkeypatch)
    gateway = connect(supervised, "approval")
    steps = [dict(row, atomicityGroup=row["id"]) for row in props()]
    first = call(gateway, steps=steps, batchId="client-request")
    assert first["status"] == "awaiting_approval"
    assert call(gateway, batchId="client-request")["operationId"] == first["operationId"]
    assert not supervised["calls"]
    gateway.decide_external_mcp_confirmation(first["operationId"], "approve",
                                            expected_project_root=str(supervised["project"]), global_only=False)
    with gateway.resources.resource_context("external:example"):
        direct = gateway.external_tools.call_external_mcp_tool(first["confirmation"]["targetTool"],
                                                              {"confirmation": first["confirmation"]})
        assert direct["status"] not in {"done", "ok"}
    assert not supervised["calls"]
    second = call(gateway, batchId="client-request")
    assert second["status"] == "awaiting_approval", (second.get("reason"), second.get("batch"), str(second["observations"][-1].get("errorDetails"))[:800])
    assert second["operationId"] != first["operationId"]
    gateway.decide_external_mcp_confirmation(second["operationId"], "reject",
                                            expected_project_root=str(supervised["project"]), global_only=False)
    final = call(gateway, batchId="client-request")
    assert final["status"] == "denied"
    assert final["batch"]["committedStepIds"] == ["Lamp"]
    assert final["batch"]["notExecuted"] == ["Book", "Clock"]
    assert final["mutationStarted"] is True
    assert [args["name"] for _, args in supervised["calls"]] == ["Lamp"]
    assert final["observations"][0]["checkpointId"]


def test_batch_cannot_use_internal_controls_or_private_transaction_inputs(group):
    gateway = connect(group, "roslyn_full_auto")
    for args in ({"steps": [{"tool": "vrcforge_progress_update", "arguments": {}}]},
                 {"steps": [{"tool": "vrcforge_execute_transaction", "arguments": {"members": []}}]},
                 {"steps": [{"planRef": "native-preview"}]},
                 {"steps": [{"tool": NAME, "arguments": {}}]},
                 {"steps": group["source"], "progressDelta": {"progressId": "x", "status": "completed"}}):
        assert call(gateway, **args)["status"] == "not_executed"
    assert not group["apply"] and not group["checkpoint"]


def test_empty_and_partial_reads_keep_their_own_receipts(group):
    gateway = connect(group, "approval")
    reads = []
    def read(args):
        offset = args.get("offset", 0)
        reads.append(offset)
        if offset == 0:
            return {"ok": True, "items": ["a"], "offset": 0, "hasMore": True, "nextOffset": 1, "truncated": True}
        return {"ok": True, "items": [] if offset == 1 else ["b"]}

    gateway._tools[READ] = replace(composition.AGENT_GATEWAY._tools[READ], handler=read)
    reply = call(gateway, steps=[{"id": str(i), "tool": READ, "arguments": {"offset": i}} for i in range(3)])
    assert sorted(reads) == [0, 1, 2]
    assert reply["observations"][0]["result"]["nextOffset"] == 1
    assert reply["observations"][1]["result"]["items"] == []
    assert reply["observations"][2]["result"]["items"] == ["b"]
    assert reply["batch"]["incompleteStepIds"] == ["0"]
    assert not group["checkpoint"]


def test_adjacent_previews_never_become_a_shared_apply(supervised, monkeypatch):
    editor(supervised, monkeypatch)
    gateway = connect(supervised, "roslyn_full_auto")
    steps = props()
    for step in steps:
        step["arguments"]["preview"] = True
    reply = call(gateway, steps=steps)
    assert reply["status"] == "done", str(reply)[:520]
    assert [row["result"]["preview"] for row in reply["observations"]] == [True, True, True]
    assert not reply["batch"].get("committedStepIds")
    assert not supervised["calls"] and not supervised["checkpoint"]


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_external_wait_uses_registered_job_and_releases_project_before_read(group, mode):
    from tests.test_runtime_observation_wait import READ as STATUS, START, receipt, target

    gateway = connect(group, mode)
    owner = gateway.approval_transactions
    project = group["project"]
    jobs = ["a" * 32, "b" * 32]
    identity = {"observationRunId": jobs[0], "taskCount": 2,
                "taskReceipts": [{"jobId": job, "taskIndex": i} for i, job in enumerate(jobs)]}
    calls = []

    def start(values):
        assert "waitForResult" not in values
        calls.append("start")
        return receipt(**identity, persistent=False, nextAction=target(project, jobs[0]))

    def status(values):
        assert not any(lock.locked() for lock in owner._project_write_locks.values())
        job = values["jobId"]
        calls.append(job)
        result = receipt("completed", **identity, jobId=job, taskIndex=jobs.index(job), runStatus="completed",
                         readback={"jobId": job}, coverageComplete=True, persistent=False, committed=True,
                         commitState="runtime_observed")
        if job == jobs[0]:
            result.update(nextTaskRequest=target(project, jobs[1]), coverageScope="current_task_only")
        return result

    owner.register_write_handler(START, "Start observation.", "medium", start, pre_write_checkpoint_required=False,
        batch_independent=True, await_observation=composition.AGENT_GATEWAY._write_handlers[START].await_observation)
    gateway.register_tool(STATUS, "Read observation.", "runtime/observation", status, polling=True, write=False)
    args = {"avatarPath": "Avatar", "waitForResult": True, "projectPath": str(project),
            "stateBatch": {"states": [{"parameterName": "Selector", "value": i} for i in range(4)]}}
    result = call(gateway, steps=[{"id": "sample", "tool": START, "arguments": args}])
    if mode == "approval":
        assert not calls and result["status"] == "awaiting_approval", str(result)[:400]
        gateway.decide_external_mcp_confirmation(result["operationId"], "approve",
                                                expected_project_root=str(project), global_only=False)
        result = call(gateway, batchId=result["batchId"])
    assert calls == ["start", *jobs], (result["status"], str(result.get("reason"))[:250])
    assert result["status"] == "done"
    assert result["committed"] is True and result["persistenceState"] == "not_applicable"
    assert result["cleanupState"] == "not_applicable"
    start_row = result["observations"][0]
    assert start_row["status"] == "done" and start_row["jobStatus"] == "completed"
    assert start_row["jobId"] == jobs[0] and start_row["result"]["status"] == "pending"
    assert [o.get("waitStatus") for o in result["observations"][1:]] == ["reading", "completed"]
    assert call(gateway, batchId=result["batchId"]) == result
    assert calls == ["start", *jobs]


@pytest.mark.parametrize("missing_page", [False, True])
def test_direct_wait_reports_verified_job_separately_from_detail_coverage(group, missing_page):
    from operation_context import public_tool_receipt
    from tests.test_runtime_observation_wait import READ as STATUS, START, receipt, target

    gateway = connect(group, "roslyn_full_auto")
    project, job = group["project"], "a" * 32
    def start(_):
        return receipt(persistent=False, committed=False, nextAction=target(project, job))

    def read(args):
        if args.get("detailPage"):
            return {"ok": False, "error": "Detail no longer available"}
        return receipt("completed", persistent=False, committed=True, commitState="runtime_observed",
                       restoration=[{"restored": True}], hasMore=missing_page, nextRequest=target(project, job, 1))

    gateway.approval_transactions.register_write_handler(
        START, "Start observation.", "medium", start, pre_write_checkpoint_required=False,
        batch_independent=True, await_observation=composition.AGENT_GATEWAY._write_handlers[START].await_observation)
    gateway.register_tool(STATUS, "Read observation.", "runtime/observation", read, polling=True, write=False)
    args = {"avatarPath": "Avatar", "waitForResult": True, "projectPath": str(project),
            "stateBatch": {"states": [{"parameterName": "Selector", "value": 1}]}}
    with gateway.resources.resource_context("external:review"):
        receipt_row = gateway.external_tools.call_external_mcp_tool(START, args)
    result = public_tool_receipt(receipt_row, write=True, tool=START)
    expected = "partial" if missing_page else "done"
    assert result["status"] == result["outcome"]["status"] == expected
    assert result["jobStatus"] == "completed" and result["completionKnown"] is True
    assert result["committed"] is True and result["persistenceState"] == "not_applicable"
    assert result["waitStatus"] == ("unavailable" if missing_page else "completed")
    assert not result.get("nextAction") and "poll" not in result["outcome"]["summary"].lower()
    assert result["result"]["status"] == "pending"
    assert result["observations"][0]["result"]["restoration"] == [{"restored": True}]


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_bound_status_reader_inherits_writer_block_and_consumes_approval_once(group, mode):
    gateway = connect(group, mode)
    project = str(group["project"])
    writer = composition.AGENT_GATEWAY._write_handlers["vrcforge_setup_outfit"]
    reader = writer.handler.status_reader
    calls, job = [], "d" * 32

    def read(args):
        calls.append("poll")
        assert args["jobId"] == job and args["setupOutfitPollRequestTimeoutSeconds"] == 8
        return {"ok": True, "jobId": job, "status": "completed", "outfitGlobalObjectId": "object",
                "committed": True, "commitState": "complete", "checkpointRecoveryRequired": False,
                "inMemoryReadback": True, "readbackVerified": True}

    def start(args):
        calls.append("apply")
        return {"ok": True, "status": "pending", "mutationStarted": True, "jobId": job,
                "pending": True, "pollTimeoutSeconds": 2, "pollIntervalSeconds": 0,
                "nextAction": {"tool": reader.name, "arguments": {"jobId": job, "projectPath": project,
                                                                  "setupOutfitPollRequestTimeoutSeconds": 8}}}

    gateway.register_tool(reader.name, reader.description, reader.category, read, polling=True, write=False)
    registered = gateway._tools[reader.name]
    gateway.approval_transactions.register_write_handler(
        writer.name, writer.description, writer.risk_level, replace(writer.handler, execute=start, status_reader=registered),
        await_observation=writer.await_observation, batch_independent=True, pre_write_checkpoint_required=False)
    gateway._tools[READ] = replace(composition.AGENT_GATEWAY._tools[READ], handler=lambda _: {"ok": True})
    steps = [{"id": "before", "tool": READ, "arguments": {}},
             {"id": "edit", "tool": writer.name, "arguments": {"projectPath": project, "avatarPath": "Avatar",
                                                                 "outfitPath": "Avatar/Part"}},
             {"id": "after", "tool": READ, "arguments": {}}]
    result = call(gateway, steps=steps, projectPath=project)
    if mode == "approval":
        assert result["status"] == "awaiting_approval" and not calls, str(result)[:380]
        gateway.decide_external_mcp_confirmation(result["operationId"], "approve",
                                                  expected_project_root=project, global_only=False)
        result = call(gateway, batchId=result["batchId"])
    assert result["status"] == "done", (result["status"], result.get("reason"), str(result.get("batch"))[:330])
    assert result["batch"]["committedStepIds"] == ["edit"] and not result["batch"]["notExecuted"]
    assert result["committed"] is True and result["persistenceState"] == "in_memory"
    assert [row["tool"] for row in result["observations"]] == [READ, writer.name, reader.name, READ]
    assert call(gateway, batchId=result["batchId"]) == result
    assert calls == ["apply", "poll"]


@pytest.mark.parametrize("refresh", [False, True])
def test_observed_import_subjob_never_confirms_whole_package(group, refresh):
    from backend.application.external_batch import observe

    gateway = connect(group, "roslyn_full_auto")
    writer = composition.AGENT_GATEWAY._write_handlers["vrcforge_import_outfit_package"]
    project, job = str(group["project"]), "c" * 32
    reader = "vrcforge_get_refresh_asset_database_status" if refresh else "vrcforge_get_unitypackage_import_status"
    route = {"tool": reader, "arguments": {"projectPath": project, "jobId": job}}
    initial = {"nextAction": route, "mutationStarted": True, "checkpointRecoveryRequired": True,
               "commitState": "unknown", "status": "timeout"}
    terminal = {"ok": True, "projectPath": project, "status": "completed", "committed": True,
                "commitState": "complete"}
    if refresh:
        initial["assetDatabaseRefresh"] = {"job_id": job}
        terminal.update(job_id=job, tool="vrc_refresh_asset_database")
    else:
        initial["jobId"] = terminal["jobId"] = job
    gateway.register_tool(reader, "Read submitted job.", "read/debug", lambda _: terminal, polling=True, write=False)
    with gateway.resources.resource_context("external:review"):
        result = observe(gateway.external_tools, writer, {"result": initial, "status": "unknown",
                         "operationId": "import", "checkpointId": "prior"}, project, "example")
    assert result["jobStatus"] == "completed" and result["status"] == result["waitStatus"] == "partial"
    assert result["checkpointId"] == "prior" and result["checkpointRecoveryRequired"] is True
    assert result.get("committed") is not True

@pytest.mark.parametrize("resume", ["ready", "other_scope", "hidden", "cancelled", "reader_replaced"])
def test_resumed_wait_keeps_original_dispatch_without_reapproval_or_repetition(group, monkeypatch, resume):
    from threading import Event
    import agent_tool_wait
    from backend.tools.contracts import AgentGatewayError
    from tests.test_runtime_observation_wait import READ as STATUS, START, receipt, target

    gateway = connect(group, "roslyn_full_auto")
    owner, project, job = gateway.approval_transactions, group["project"], "a" * 32
    calls = []

    def start(_):
        calls.append("start")
        return receipt(nextAction=target(project, job), persistent=False, committed=False)

    def read(_):
        calls.append("read")
        if len(calls) == 2:
            return receipt(persistent=False, committed=False)
        return receipt("completed", persistent=False, committed=True)

    owner.register_write_handler(START, "Start observation.", "medium", start, pre_write_checkpoint_required=False,
        batch_independent=True, await_observation=composition.AGENT_GATEWAY._write_handlers[START].await_observation)
    gateway.register_tool(STATUS, "Read job.", "runtime/observation", read, polling=True, write=False)
    args = {"avatarPath": "Avatar", "waitForResult": True, "projectPath": str(project),
            "stateBatch": {"states": [{"parameterName": "Selector", "value": 1}]}}
    with monkeypatch.context() as m:
        m.setattr(agent_tool_wait, "await_tool_observation", lambda read, *a, **kw: (read(), True))
        first = call(gateway, steps=[{"id": "sample", "tool": START, "arguments": args}])
    assert first["status"] == "pending" and calls == ["start", "read"]
    batch_id = first["batchId"]
    stop = Event()
    if resume == "other_scope":
        with pytest.raises(AgentGatewayError):
            call(gateway, batchId=batch_id, projectPath=str(project.parent))
        assert call(gateway, batchId=batch_id, owner="external:other")["status"] == "not_executed"
    elif resume == "hidden":
        gateway._write_handlers.pop(START)
    elif resume == "cancelled":
        stop.set()
    elif resume == "reader_replaced":
        gateway._tools[STATUS] = replace(gateway._tools[STATUS], requires_user_activation=True)
    with owner.external_call_cancellation(stop):
        result = call(gateway, batchId=batch_id)
    assert result["observations"][0]["operationId"] == first["operationId"]
    assert result["batch"]["notExecuted"] == []
    if resume == "reader_replaced":
        assert result["status"] == "unavailable" and calls == ["start", "read"]
    elif resume in {"hidden", "cancelled"}:
        assert result["status"] == ("partial" if resume == "hidden" else "cancelled")
        assert result["batch"]["pendingStepIds"] == ["sample"]
        assert calls == ["start", "read"]
    else:
        assert result["status"] == "done"
        assert [r["waitStatus"] for r in result["observations"][1:]] == ["pending", "completed"]
        assert calls == ["start", "read", "read"]
    assert call(gateway, batchId=batch_id) == result


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
@pytest.mark.parametrize("tail", ["", "write", "dependency", "stop", "stop_before_write"])
def test_finished_inspection_cannot_settle_pending_invocation(dispatch_case, mode, tail):
    from threading import Event

    gateway, owner, args, _, calls, checkpoints = dispatch_case
    connect({"gateway": gateway, "project": args["projectPath"]}, mode)
    stop = Event()

    def inspect(values):
        calls.append(values.get("offset", 0))
        if tail == "stop" or (tail == "stop_before_write" and values.get("offset") == 1):
            stop.set()
        return {"ok": True, "offset": 1}

    gateway._tools[READ] = replace(composition.AGENT_GATEWAY._tools[READ], handler=inspect)
    steps = [{"id": "invoke", "tool": MENU, "arguments": args},
             {"id": "inspect", "tool": READ, "arguments": {}},
             {"id": "page", "tool": READ, "arguments": {"offset": {"$from": "inspect", "pointer": "/offset"}}}]
    skipped = []
    if tail == "dependency":
        skipped.extend([
            {"id": "unverified", "tool": READ, "arguments": {"offset": {"$from": "invoke", "pointer": "/offset"}}},
            {"id": "later", "tool": READ, "arguments": {}},
        ])
    if tail:
        skipped.extend([{"id": "edit", "tool": MENU, "arguments": {**args, "menuItemPath": "Window/Other"}},
                        {"id": "after", "tool": READ, "arguments": {}}])
    with owner.external_call_cancellation(stop):
        result = call(gateway, steps=steps + skipped)
        if mode == "approval":
            assert result["status"] == "awaiting_approval", str(result)[:600]
            gateway.decide_external_mcp_confirmation(result["operationId"], "approve",
                                                     expected_project_root=args["projectPath"], global_only=False)
            result = call(gateway, batchId=result["batchId"])
    expected = "cancelled" if tail in {"stop", "stop_before_write"} else "pending"
    if tail == "stop":
        skipped.insert(0, steps[-1])
    assert len(checkpoints) == 1
    assert result["batch"]["pendingStepIds"] == ["invoke"] and not result["batch"].get("committedStepIds")
    assert result["batch"]["notExecuted"] == [step["id"] for step in skipped]
    assert result["batch"].get("stopped") == (expected if tail else None)
    assert result["status"] == result["outcome"]["status"] == expected and not result.get("committed")
    assert call(gateway, batchId=result["batchId"]) == result
    assert calls == ([MENU, 0] if tail == "stop" else [MENU, 0, 1])


def test_pending_invocation_allows_real_preview_but_not_a_templated_apply(dispatch_case, monkeypatch):
    from pathlib import Path
    from tests.test_supervised_batch import asset

    gateway, owner, args, _, calls, checkpoints = dispatch_case
    state = {"gateway": gateway, "owner": owner, "project": Path(args["projectPath"])}
    connect(state, "roslyn_full_auto")
    editor(state, monkeypatch)
    preview, apply, _ = props()
    asset(state["project"], preview["arguments"]["assetPath"], "a" * 32)
    preview["arguments"]["preview"] = True
    apply["arguments"]["name"] = {"$from": preview["id"], "pointer": "/name"}
    result = call(gateway, steps=[{"id": "invoke", "tool": MENU, "arguments": args}, preview, apply])
    assert result["batch"]["notExecuted"] == [apply["id"]], str(result)[:800]
    assert result["observations"][-1]["result"]["preview"] is True
    assert result["status"] == "pending" and result["batch"]["pendingStepIds"] == ["invoke"]
    assert calls == [MENU] and len(checkpoints) == 1 and not state["calls"]


@pytest.mark.parametrize("stop_during_readback", [False, True])
def test_external_gm_entry_settles_after_approved_plan(group, monkeypatch, stop_during_readback):
    import json
    from pathlib import Path
    from threading import Event

    from approved_unity_execution import current_approved_unity_execution
    from backend.common.values import McpResult
    from backend.unity import observation
    from unity_mcp_core_client import bind_runtime_core_dispatch

    gateway = connect(group, "approval")
    name = "vrcforge_gesture_manager_enter_play_mode"
    writer = composition.AGENT_GATEWAY._write_handlers[name]
    assert writer.requires_approved_execution_context
    assert writer.verification_finalize_handler is observation.gesture_manager_enter_play_mode_finalize
    gateway._write_handlers[name] = writer
    project, stop = group["project"], Event()
    pending = json.loads((Path(__file__).parent / "fixtures" / "gesture_manager_pending_receipt.json").read_text())
    plans, reads = [], []

    def invoke(_settings, tool, arguments, **_kwargs):
        plan = current_approved_unity_execution()
        plan.claim(tool, arguments, project).complete()
        plans.append(plan)
        return McpResult(0, "", "", {"data": pending})

    def status(arguments):
        assert current_approved_unity_execution() is None
        reads.append(arguments["avatarPath"])
        if stop_during_readback:
            stop.set()
            return pending
        return {"ok": True, "isPlayMode": True, "managers": [
            {"avatarPath": "Avatar", "managerPath": "GM", "moduleConnected": True}]}

    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _request: None)
    monkeypatch.setattr(observation, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(observation, "gesture_manager_status_sync", status)
    proposal = call(gateway, steps=[{"id": "enter", "tool": name,
                                    "arguments": {"avatarPath": "Avatar", "projectPath": str(project)}}])
    assert proposal["status"] == "awaiting_approval" and not plans
    gateway.decide_external_mcp_confirmation(proposal["operationId"], "approve",
                                            expected_project_root=str(project), global_only=False)
    with gateway.approval_transactions.external_call_cancellation(stop), bind_runtime_core_dispatch(
            lambda *, write, settlement_read: settlement_read or not stop.is_set()):
        result = call(gateway, batchId=proposal["batchId"])
    assert len(plans) == 1 and plans[0].consumed
    assert reads == ["Avatar"], result["status"]
    row = result["observations"][0]
    assert row["result"]["enterPlayModePending"] is True and row["result"]["moduleConnected"] is False
    if stop_during_readback:
        assert result["status"] == row["waitStatus"] == "cancelled"
        assert row["outcome"]["status"] == "pending"
        assert result["mutationStarted"] is True and not result["batch"]["notExecuted"]
        assert result["batch"]["pendingStepIds"] == ["enter"]
        assert result["batch"]["stopped"] == "cancelled" and not result["batch"].get("failedStepIds")
        assert not row.get("completionVerification", {}).get("moduleConnected")
    else:
        assert result["status"] == row["outcome"]["status"] == "done"
        assert row["completionVerification"]["moduleConnected"] is True
    assert call(gateway, batchId=proposal["batchId"]) == result
    assert len(plans) == 1
