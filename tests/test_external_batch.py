"""An actual external gateway and registry, with a temporary project and a controlled Unity peer."""
from dataclasses import replace

import pytest

from backend.application.external_batch import NAME
from backend.host import composition
from tests.test_batch_scene_operations import editor, props
from tests.test_batch_writes import group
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
        return receipt(**identity, nextAction=target(project, jobs[0]))

    def status(values):
        assert not any(lock.locked() for lock in owner._project_write_locks.values())
        job = values["jobId"]
        calls.append(job)
        result = receipt("completed", **identity, jobId=job, taskIndex=jobs.index(job), runStatus="completed",
                         readback={"jobId": job}, coverageComplete=True)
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
    assert [o.get("waitStatus") for o in result["observations"][1:]] == ["reading", "completed"]
    assert call(gateway, batchId=result["batchId"]) == result
    assert calls == ["start", *jobs]
