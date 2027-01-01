"""Exercise the real turn loop, registry threads and authenticated tool bindings offline."""
import json
import threading
import time

import pytest

from backend.application.subagents import SubAgentActions
from background_goal_runtime import RuntimeLaneBudget
from sub_agent_collaboration_service import (
    SubAgentCollaborationPorts, SubAgentCollaborationService, SubAgentExecutionPorts,
)
from sub_agent_delegate import build_sub_agent_roles
from tests.test_native_runtime_gateway import call, setup_gateway


@pytest.mark.parametrize("ending", ["notify", "read", "stop", "stop_during_dispatch"])
def test_main_progresses_during_read_and_consumes_one_result(tmp_path, ending):
    started, release, done = threading.Event(), threading.Event(), threading.Event()
    times, reports, deliveries = {}, [], []
    dispatch = call("delegate", "vrcforge_delegate_subagent", {"role": "llm_readonly", "task": "Inspect a package"})
    identity = {"sessionId": "main", "clientTurnId": "prepare"}

    def decide(request):
        assert started.wait(2)
        times["main_request"] = time.monotonic()
        receipt = next(m for m in request["messages"] if m.get("tool_call_id") == "delegate")
        assert "running" in receipt["content"] and task_id() in receipt["content"]
        return call("local", "vrcforge_read_text_file", {"path": "independent.txt"})

    def finish(request):
        reports.append(json.dumps(request["messages"]))
        return {"role": "assistant", "content": "Local inspection complete."}

    def read_result(request):
        return call("check", "vrcforge_read_subagent", {"taskId": task_id(), "waitSeconds": 2})

    gateway, model, _ = setup_gateway(tmp_path, [
        dispatch, decide, *([read_result] if ending == "read" else []), finish,
    ])

    def worker(params, cancellation):
        times["start"] = time.monotonic()
        started.set()
        if ending.startswith("stop"):
            assert cancellation.wait(4)
        else:
            assert release.wait(4)
        times["end"] = time.monotonic()
        done.set()
        report = "DISTINCT_CHILD_FINDING"
        if ending == "notify":
            report += " detail" * 300 + "notification-tail"
        return {"ok": True, "summaryText": report[:1000], "finalReport": report}

    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children",
        gateway=SubAgentExecutionPorts(execute=gateway.runtime_skills.execute,
                                      run_sub_agent_llm=gateway.continuations.run_sub_agent_llm,
                                      wait_runtime_session_idle=gateway.continuations.wait_runtime_session_idle),
        lane_budget=RuntimeLaneBudget(), build_roles=build_sub_agent_roles,
        build_handlers=lambda ports: {"llm_readonly": worker}, task_finished=deliveries.append,
    ))
    actions = SubAgentActions(service, gateway.turns.scope, tuple(build_sub_agent_roles()))

    def task_id():
        return service.list_tasks()["tasks"][0]["id"]

    def local(params):
        times["local"] = time.monotonic()
        if ending == "stop":
            cancel = gateway.turns.cancellation.request_runtime_cancel(identity)
            assert cancel["cancelledSubAgentTaskIds"] == [task_id()]
        elif ending == "read":
            return {"text": "Local work finished"}
        else:
            release.set()
        assert done.wait(2)
        thread = service._registry._threads.get(task_id())
        if thread is not None:
            thread.join(2)
        return {"text": "Local work finished"}

    gateway._tools["vrcforge_read_text_file"].handler = local
    def delegate(params):
        if ending == "stop_during_dispatch":
            gateway.turns.cancellation.request_runtime_cancel(identity)
        receipt = actions.delegate(params)
        assert started.wait(2)
        return receipt

    gateway.register_tool("vrcforge_delegate_subagent", "Delegate a read.", "plan/preview", delegate, effect="session")
    if ending == "read":
        def read(params):
            release.set()
            return actions.read(params)
        gateway.register_tool("vrcforge_read_subagent", "Read a task.", "read/debug", read, write=False)
    try:
        gateway.bind_runtime_subagent_control(
            active_parent_task_ids=service.active_parent_task_ids, cancel_task=service.cancel_task,
            parent_delivery_pending=service.parent_delivery_pending, read_background_task=service.read_background_task,
        )
        result = gateway.turns.run_turn({**identity, "message": "Prepare and inspect independently.", "maxAgenticTurns": 6})
        if ending == "stop_during_dispatch":
            assert done.wait(2) and "main_request" not in times
        else:
            assert "main_request" in times and "local" in times, result["plan"]
            assert times["start"] <= times["main_request"] <= times["local"] < times["end"]
        assert result["plan"]["nextStep"] == ("cancelled" if ending.startswith("stop") else "done"), result["plan"]
        if not ending.startswith("stop"):
            assert "DISTINCT_CHILD_FINDING" in reports[-1]
            actions = result["plan"]["task"]["actions"]
            finding, = [row for row in actions if row["tool"] == "vrcforge_read_subagent"]
            assert actions[0]["completionReadActionId"] == finding["actionId"]
            assert finding["childReceipt"] == {"taskId": task_id(), "status": "completed"}
            assert finding["actionId"] in reports[-1]
            if ending == "notify":
                assert "no new user authorization" in reports[-1]
                assert "previewTruncated" in reports[-1] and "notification-tail" not in reports[-1]
                assert "nextRequest" in reports[-1] and "vrcforge_read_subagent" in reports[-1]
            assert len(model.requests) == (4 if ending == "read" else 3)
    finally:
        release.set()
        service.shutdown(timeout_seconds=5)
    task = service.get_task(task_id())["task"]
    assert task["status"] == ("cancelled" if ending.startswith("stop") else "completed")
    assert not task["canResume"] and not deliveries
    assert not service.active_parent_task_ids("main") and not service.parent_delivery_pending("main")
    assert not any(thread.is_alive() for thread in service._registry._threads.values())


def test_explicit_status_reads_return_first_snapshot_before_local_work(tmp_path, monkeypatch):
    from backend.agent import retry
    from tests.test_runtime_observation_task_lifecycle import receipt
    from tests.test_native_runtime_gateway import run

    poll = "vrcforge_get_runtime_observation"
    args = {"jobId": "a" * 32}
    gateway, _, invoked = setup_gateway(tmp_path, [
        call("poll", poll, args),
        call("local", "vrcforge_read_text_file", {"path": "package.txt"}),
        call("poll-again", poll, args),
        {"role": "assistant", "content": "Inspected the completed job."},
    ])
    order = []

    def status(params):
        order.append(len(invoked))
        return receipt("completed" if len(order) > 1 else "pending")

    monkeypatch.setattr(retry, "wait_for_provider_retry", lambda *args, **kwargs: True)
    gateway.register_tool(poll, "Observe a job.", "read/debug", status, polling=True, write=False)
    result = run(gateway, tmp_path)
    assert order == [0, 1]
    assert result["plan"]["nextStep"] == "done"


def test_batch_reads_each_owned_report_and_uses_only_confirmed_findings(tmp_path):
    from tests.test_native_call_batch import batch, batch_result, read
    from tests.test_native_operation_projection import DELTA, create_todo
    from tests.test_native_runtime_gateway import run

    release = threading.Event()
    running = threading.Event()
    deliveries = []
    long_report = "First section. " + ("detail " * 2800) + "Final finding."

    def worker(params, _cancel):
        name = params["task"]
        if name == "busy":
            running.set()
            assert release.wait(8)
        if name == "missing":
            return {"ok": False, "status": "failed", "error": "Missing notes.md", "errorCode": "missing_file"}
        report = long_report if name == "long" else f"{name}.txt"
        coverage = {"sourceIncomplete": True} if name == "partial" else {}
        return {"ok": True, "summaryText": report[:1000], "finalReport": report,
                "plannerEvidence": {"evidenceCoverage": coverage}, "rawResult": {"private": "PRIVATE_SCAN"}}

    gateway, model, invoked = setup_gateway(tmp_path, [])
    ports = SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "children", gateway=gateway, lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles, build_handlers=lambda _: {"llm_readonly": worker},
        task_finished=deliveries.append,
    )
    service = SubAgentCollaborationService(ports)
    actions = SubAgentActions(service, gateway.turns.scope, tuple(build_sub_agent_roles()))
    gateway.register_tool("vrcforge_read_subagent", "Read.", "read/debug", actions.read, write=False)
    todo = create_todo(gateway, tmp_path)
    ids = {}
    try:
        for name in ("missing", "partial", "busy", "long", "ready"):
            ids[name] = service.create_task(
                role="llm_readonly", task=name, display_name=name, parent_session_id="native-session",
                project_path=str(tmp_path), params={"_taskSeed": {"_backgroundRead": True}},
            )["task"]["id"]
            if name == "busy":
                assert running.wait(2)
            else:
                service._registry._threads[ids[name]].join(3)

        def read_page(request):
            rows = {row["stepId"]: row for row in batch_result(model)["observations"]}
            return call("page", "vrcforge_read_tool_result", {
                "resultRef": rows["long"]["handoffReceipt"]["resultRef"], "jsonPointer": "/summary",
            })

        def read_tail(request):
            message = next(m for m in request["messages"] if m.get("tool_call_id") == "page")
            cursor = json.loads(message["content"])["observations"][0]["next"]
            return call("tail", cursor["tool"], cursor["arguments"])

        model.replies = iter([batch(
            *[{"id": name, "tool": "vrcforge_read_subagent", "arguments": {"taskId": task_id}}
              for name, task_id in ids.items()],
            *[read({"$from": name, "pointer": "/summary"}, "use-" + name)
              for name in ("missing", "partial", "busy", "ready")], progressDelta=DELTA,
        ), read_page, read_tail, {"role": "assistant", "content": "One source was missing."}])
        result = run(gateway, tmp_path, maxAgenticTurns=4)
        receipt = batch_result(model)
        assert [row["stepId"] for row in receipt["observations"]] == [*ids, "use-ready"]
        assert receipt["batch"]["notExecuted"] == ["use-missing", "use-partial", "use-busy"]
        assert [item["path"] for item in invoked] == ["ready.txt"]
        assert todo() == "pending"
        assert receipt["observations"][0]["progressDelta"] == {"applied": False, "reason": "unconfirmed"}
        assert len(model.requests) == 4 and not deliveries
        wire = json.dumps(receipt)
        assert "Missing notes.md" in wire and "sourceIncomplete" in wire and "PRIVATE_SCAN" not in wire
        assert "Final finding." not in wire and "hasMore" in wire
        pages = [step["result"] for step in result["steps"][-2:]]
        assert not pages[-1]["hasMore"]
        assert "".join(page["items"][0]["value"] for page in pages) == long_report
        assert [row["childReceipt"]["status"] for row in result["plan"]["task"]["actions"]
                if "childReceipt" in row] == ["failed", "partial", "running", "completed", "completed"]
    finally:
        release.set()
        service.shutdown(timeout_seconds=5)

    reopened = SubAgentCollaborationService(ports)
    try:
        owner = {"session_id": "native-session", "project_path": str(tmp_path)}
        assert reopened.read_background_task(ids["long"], **owner)["summary"] == long_report
        partial = reopened.read_background_task(ids["partial"], **owner)
        assert partial["plannerEvidence"]["evidenceCoverage"]["sourceIncomplete"]
        assert not reopened.read_background_task(ids["long"], session_id="other", project_path=str(tmp_path))["ok"]
        assert not deliveries
    finally:
        reopened.shutdown(timeout_seconds=5)
