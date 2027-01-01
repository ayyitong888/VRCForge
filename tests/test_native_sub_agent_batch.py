from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.host import composition as server
from backend.agent import loop as turn_loop
from agent_task_loop import canonical_action_id
from background_goal_runtime import RuntimeLaneBudget
from sub_agent_collaboration_service import (
    SubAgentCollaborationPorts,
    SubAgentCollaborationService,
    SubAgentExecutionPorts,
)
from sub_agent_delegate import build_sub_agent_roles
from sub_agent_tasks import SubAgentTaskRegistry
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, finish, setup_gateway


def _unity_project(tmp_path):
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)
    return project


def _install_production_delegate(gateway, handler, capabilities):
    gateway.turns.runtime_planner._catalog = server.create_runtime_planner_catalog()
    gateway.register_tool(
        "vrcforge_delegate_subagent", "When to use: delegate a read. When NOT to use: write.",
        "plan/preview", handler, effect="session", capabilities=capabilities,
    )


def _register_production_call_user(gateway, production_tool):
    gateway.register_tool(
        production_tool.name, production_tool.description, production_tool.category,
        gateway.continuations.call_user, effect=production_tool.effect,
        capabilities=production_tool.capabilities,
    )


@pytest.mark.parametrize("delivery", [
    "reverse", "together", "failed", "paused", "stop", "capacity", "stop_launch",
    "restart_pending", "restart_capacity", "restart_claimed", "chain_stop",
    "same_arguments", "same_arguments_reverse", "same_arguments_restart", "same_arguments_legacy",
])
def test_orchestrator_waits_for_both_supervised_workers(tmp_path, monkeypatch, delivery):
    batch = call("call-first", "delegate_subagent", {"role": "llm_worker", "task": "first"})
    same_arguments = delivery.startswith("same_arguments")
    project = _unity_project(tmp_path)
    second = call("call-second", "delegate_subagent", {
        "role": "llm_worker", "task": "first" if same_arguments else "second",
    })
    batch["tool_calls"].extend(second["tool_calls"])
    single_child = delivery in {"capacity", "restart_capacity", "stop_launch"}
    stopped = delivery in {"stop", "stop_launch"}
    restart_pending = delivery in {"restart_pending", "restart_capacity", "same_arguments_restart", "same_arguments_legacy"}
    summary = (
        "Parent reported the available findings and the unresolved child."
        if delivery in {"failed", "paused", "capacity", "restart_capacity"} or same_arguments else
        "Parent consolidated the two reports."
    )
    requires_handoff = delivery in {"paused", "capacity", "restart_capacity"}
    handoff = {
        "completedWork": summary,
        "userAction": "Confirm how to continue with the unresolved read.",
        "afterUserAction": "Continue the read using the confirmed approach.",
    }
    if requires_handoff:
        final = call("partial-parent", "call_user", {"question": "How should I continue?", **handoff})
    elif delivery == "failed" or same_arguments:
        final = call("partial-parent", "vrcforge_runtime_action", {
            "action": "reply", "reply": summary, "completion_claim": {"satisfied": False},
        })
    else:
        final = {"role": "assistant", "content": summary}
    if delivery == "chain_stop":
        final = call("chain-first", "delegate_subagent", {"role": "llm_worker", "task": "chain-first"})
        final["tool_calls"].extend(
            call("chain-second", "delegate_subagent", {
                "role": "llm_worker", "task": "chain-second",
            })["tool_calls"]
        )
    gateway, model, _ = setup_gateway(tmp_path, [batch, final])
    call_user_tool = server.AGENT_GATEWAY._tools["vrcforge_call_user"]
    if requires_handoff:
        _register_production_call_user(gateway, call_user_tool)
    started = {name: threading.Event() for name in ("first", "second", "chain-first", "chain-second")}
    release = {name: threading.Event() for name in started}
    delivered = []
    launch_return = threading.Event()
    launch_return.set()
    stop_identity = []
    launching = threading.Event()

    task_names = {}

    def worker(params, cancellation):
        name = params["task"]
        if same_arguments:
            name = params["_taskSeed"]["_nativeCallId"].removeprefix("call-")
        started[name].set()
        assert release[name].wait(5)
        if (delivery == "failed" or same_arguments) and name == "first":
            return {"ok": False, "error": "first missing", "summaryText": "first finding"}
        if delivery == "paused" and name == "first":
            return {"ok": False, "status": "paused", "resumable": True, "summaryText": "first finding"}
        return {"ok": True, "summaryText": name + " finding"}

    def deliver(event):
        delivered.append(gateway.continuations.resume_runtime_task_after_sub_agent(event))

    roles = build_sub_agent_roles()
    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "sub-agents",
        gateway=SubAgentExecutionPorts(
            execute=gateway.runtime_skills.execute,
            run_sub_agent_llm=gateway.continuations.run_sub_agent_llm,
            wait_runtime_session_idle=gateway.continuations.wait_runtime_session_idle,
        ),
        lane_budget=RuntimeLaneBudget(),
        build_roles=lambda: roles,
        build_handlers=lambda _ports: {"llm_readonly": worker, "llm_worker": worker},
        task_finished=deliver,
    ))
    registry = service._registry
    if delivery in {"capacity", "restart_capacity"}:
        registry.max_concurrent = 1
    if restart_pending:
        monkeypatch.setattr(registry, "_wait_parent_idle", lambda *_args, **_kwargs: False)
    if delivery == "restart_claimed":
        record = registry._record_parent_delivery_locked

        def interrupt_delivery_record(task, status, **details):
            if status == "delivered":
                raise OSError("Process exited before its delivery receipt.")
            return record(task, status, **details)

        monkeypatch.setattr(registry, "_record_parent_delivery_locked", interrupt_delivery_record)
    delegate_capabilities = server.AGENT_GATEWAY._tools["vrcforge_delegate_subagent"].capabilities
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "scope", gateway.turns.scope)
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=registry.active_parent_task_ids, cancel_task=registry.cancel_task,
        parent_delivery_pending=registry.parent_delivery_pending,
    )
    def delegate(params):
        result = server.SUB_AGENT_ACTIONS.delegate(params)
        if same_arguments:
            task_names[result["taskId"]] = params["_taskSeed"]["_nativeCallId"].removeprefix("call-")
        if delivery == "stop_launch" and params["task"] == "first":
            seed = params["_taskSeed"]
            stop_identity.append({key: seed[key] for key in ("sessionId", "turnId", "clientTurnId")})
            launching.set()
            assert launch_return.wait(5)
        return result

    _install_production_delegate(gateway, delegate, delegate_capabilities)
    try:
        identity = {"sessionId": "batch-parent", "clientTurnId": "batch-input"}
        request = {
            **identity,
            "projectRoot": str(project),
            "message": "Run the independent reads.",
            "agentMode": "orchestrator",
        }
        if delivery == "stop_launch":
            launch_return.clear()
            with ThreadPoolExecutor(max_workers=1) as pool:
                original_future = pool.submit(gateway.turns.run_turn, request)
                assert launching.wait(5)
                assert gateway.turns.cancellation.request_runtime_cancel(stop_identity[0])["dispatchStopped"]
                launch_return.set()
                original = original_future.result(5)
            assert original["plan"]["nextStep"] == "cancelled"
        else:
            with monkeypatch.context() as initial_patch:
                if delivery == "same_arguments_legacy":
                    legacy_id = canonical_action_id(
                        "skill", "vrcforge_delegate_subagent", {"role": "llm_worker", "task": "first"},
                    )
                    initial_patch.setattr(turn_loop, "native_call_action_id", lambda *_: legacy_id)
                original = gateway.turns.run_turn(request)
            assert original["plan"].get("reason") == "sub_agent_pending", original["plan"]
        assert started["first"].wait(2)
        if not single_child:
            assert started["second"].wait(2)
        tasks = registry.list_tasks()["tasks"]
        assert len(tasks) == (1 if single_child else 2)
        if not single_child:
            assert tasks[0]["dispatchBatchId"] and tasks[0]["dispatchBatchId"] == tasks[1]["dispatchBatchId"]
        threads = {task_names.get(task["id"], task["task"]): registry._threads[task["id"]] for task in tasks}
        if delivery in {"reverse", "same_arguments_reverse"}:
            release["second"].set()
            threads["second"].join(3)
            assert len(model.requests) == 1 and not delivered
        if delivery == "stop":
            assert gateway.turns.cancellation.request_runtime_cancel({**identity, "turnId": original["turnId"]})["ok"]
        release["first"].set()
        release["second"].set()
        for thread in threads.values():
            thread.join(5)
        assert all(not thread.is_alive() for thread in threads.values())
        if delivery == "chain_stop":
            assert len(delivered) == 1 and len(model.requests) == 2
            current = delivered[0]
            assert current["plan"]["reason"] == "sub_agent_pending"
            assert started["chain-first"].wait(2) and started["chain-second"].wait(2)
            chained = [task for task in registry.list_tasks()["tasks"] if task["task"].startswith("chain-")]
            assert len(chained) == 2 and all(task["parentTurnId"] == current["turnId"] for task in chained)
            chain_threads = [registry._threads[task["id"]] for task in chained]
            stop = gateway.turns.cancellation.request_runtime_cancel({
                key: current[key] for key in ("sessionId", "turnId", "clientTurnId")
            })
            assert set(stop["cancelledSubAgentTaskIds"]) == {task["id"] for task in chained}
            release["chain-first"].set()
            release["chain-second"].set()
            for thread in chain_threads:
                thread.join(5)
            assert len(model.requests) == len(delivered) == 2
            assert delivered[-1]["plan"]["nextStep"] == "cancelled"
            return
        if restart_pending or delivery == "restart_claimed":
            registry.shutdown()
            recovered_gateway, recovered_model, _ = setup_gateway(tmp_path, [final])
            if requires_handoff:
                monkeypatch.setattr(server, "AGENT_GATEWAY", recovered_gateway)
                recovered_gateway.turns.runtime_planner._catalog = server.create_runtime_planner_catalog()
                _register_production_call_user(recovered_gateway, call_user_tool)
            registry = SubAgentTaskRegistry(
                tmp_path / "sub-agents", roles, {"llm_readonly": worker},
                task_finished=lambda event: delivered.append(
                    recovered_gateway.continuations.resume_runtime_task_after_sub_agent(event),
                ),
                wait_parent_idle=recovered_gateway.continuations.wait_runtime_session_idle,
                reconcile_on_init=False,
            )
            assert registry.reconcile_startup()
            if delivery == "restart_claimed":
                assert len(delivered) == 1 and len(model.requests) == 2
                assert not recovered_model.requests
                assert len(registry.interrupted_parent_continuations()) == 1
                assert {task["parentContinuationStatus"] for task in registry.list_tasks()["tasks"]} == {"interrupted"}
                return
            assert len(model.requests) == 1
            model = recovered_model
        assert len(delivered) == 1
        assert len(model.requests) == (1 if stopped or restart_pending else 2)
        for task in registry.list_tasks()["tasks"]:
            assert task["parentContinuationStatus"] == "delivered"
        if stopped:
            assert delivered[0]["plan"]["nextStep"] == "cancelled"
            return
        output = [message for message in model.requests[-1]["messages"] if message["role"] == "tool"]
        outputs_by_id = {message["tool_call_id"]: json.loads(message["content"]) for message in output}
        assert len(output) == len(outputs_by_id) == 2
        assert set(outputs_by_id) == {"call-first", "call-second"}
        assert "first finding" in json.dumps(outputs_by_id["call-first"])
        assert outputs_by_id["call-first"]["status"] == (
            "failed" if same_arguments else delivery if delivery in {"failed", "paused"} else "completed"
        )
        if single_child:
            assert "concurren" in json.dumps(outputs_by_id["call-second"]).lower()
        else:
            assert "second finding" in json.dumps(outputs_by_id["call-second"])
        if same_arguments:
            first, second = (outputs_by_id[f"call-{name}"] for name in ("first", "second"))
            assert first["actionId"] != second["actionId"]
            assert "second finding" not in json.dumps(first)
            assert "first finding" not in json.dumps(second)
            report = delivered[0]["plan"]
            assert report["nextStep"] == "done" and report["completionClaim"]["satisfied"] is False
            assert report["task"]["status"] == "incomplete"
            assert report["taskCompletion"] == {"taskId": report["task"]["taskId"], "status": "incomplete"}
            by_id = {a["actionId"]: a["status"] for a in report["task"]["actions"]}
            assert by_id == {first["actionId"]: "failed", second["actionId"]: "completed"}
        plan = delivered[0]["plan"]
        if requires_handoff:
            assert plan["nextStep"] == "needs_user_action"
            assert plan["businessStatus"]["userActionSummary"] == handoff
        else:
            assert plan["reply"] == summary
    finally:
        launch_return.set()
        for gate in release.values():
            gate.set()
        registry.shutdown(timeout_seconds=5)


@pytest.mark.parametrize("failed_binding", [False, True])
def test_native_execute_keeps_main_write_approved_while_read_runs(tmp_path, monkeypatch, failed_binding):
    project = _unity_project(tmp_path)
    package = project / "sample.unitypackage"
    package.touch()
    batch = call("child-read", "vrcforge_delegate_subagent", {
        "role": "llm_readonly", "task": "Inspect the local package files.",
        "params": {"packagePath": str(package)},
    })
    if failed_binding:
        binding = call("failed-bind", "vrcforge_bind_execution_target", {"projectPath": str(project), "scope": "avatar"})
        batch["tool_calls"][:0] = binding["tool_calls"]
    batch["tool_calls"].extend(call("main-write", "fixture_write", {
        "projectRoot": str(project), "value": "approval required",
    })["tool_calls"])
    def finish_after_approval(request):
        messages = request["messages"]
        report, = [m["content"] for m in messages
                   if m["role"] == "system" and "Background package finding." in m["content"]]
        finding = json.loads(json.loads(report.partition(": ")[2])["text"])
        written = next(m for m in messages if m.get("tool_call_id") == "main-write")
        write_id = json.loads(written["content"])["observations"][0]["actionId"]
        return call("final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "Inspected and applied.",
            "completion_claim": {"satisfied": True, "evidence_action_ids": [finding["actionId"], write_id]},
        })

    gateway, model, writes = _write_gateway_for_mode(tmp_path, [batch, finish_after_approval])
    _set_mode(gateway, "approval")
    if failed_binding:
        binding_error = "VRCForge MCP Core is installed but not ready in the selected Unity project; its runtime descriptor is missing."
        gateway.register_tool(
            "vrcforge_bind_execution_target",
            "When to use: attempt binding. When NOT to use: write.",
            "read/debug",
            lambda _args: {"ok": False, "status": "failed", "error": binding_error},
            effect="session",
        )
    started = threading.Event()
    release = threading.Event()
    delivered = []

    def worker(_params, cancellation):
        started.set()
        assert release.wait(5) and not cancellation.is_set()
        return {"ok": True, "summaryText": "Background package finding."}

    service = SubAgentCollaborationService(SubAgentCollaborationPorts(
        artifact_dir=tmp_path / "sub-agents",
        gateway=SubAgentExecutionPorts(
            execute=gateway.runtime_skills.execute,
            run_sub_agent_llm=gateway.continuations.run_sub_agent_llm,
            wait_runtime_session_idle=gateway.continuations.wait_runtime_session_idle,
        ),
        lane_budget=RuntimeLaneBudget(),
        build_roles=build_sub_agent_roles,
        build_handlers=lambda _ports: {"llm_readonly": worker},
        task_finished=delivered.append,
    ))
    registry = service._registry
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "tasks", service)
    monkeypatch.setattr(server.SUB_AGENT_ACTIONS, "scope", gateway.turns.scope)
    gateway.bind_runtime_subagent_control(
        active_parent_task_ids=registry.active_parent_task_ids,
        cancel_task=registry.cancel_task,
        parent_delivery_pending=registry.parent_delivery_pending,
        read_background_task=registry.read_background_task,
    )
    gateway.register_tool(
        "vrcforge_delegate_subagent", "When to use: delegate a read. When NOT to use: write.",
        "plan/preview", server.SUB_AGENT_ACTIONS.delegate, effect="session",
    )
    try:
        result = gateway.turns.run_turn({
            "sessionId": "execute-parent", "clientTurnId": "execute-input", "projectRoot": str(project),
            "agentMode": "execute",
            "message": "Inspect the package while I prepare the approved write.",
        })
        assert started.wait(2)
        task, = registry.list_tasks()["tasks"]
        thread = registry._threads[task["id"]]
        assert thread.is_alive(), "Main waited for the independent read before reaching its write approval."
        assert result["plan"]["nextStep"] == "needs_user_action", result["plan"]
        approvals = gateway.approval_transactions.list_approvals()
        assert len(approvals) == 1
        assert approvals[0]["targetTool"] == "fixture_write"
        assert not writes
        assert not delivered
        expected_tools = (["vrcforge_bind_execution_target"] if failed_binding else []) + [
            "vrcforge_delegate_subagent", "fixture_write",
        ]
        assert [step["tool"] for step in result["steps"]] == expected_tools, result["steps"]
        if failed_binding:
            assert "runtime descriptor is missing" in json.dumps(result["steps"][0])
            assert result["steps"][0]["status"] == "failed"
        assert result["steps"][-1]["status"] == "awaiting_approval"
        assert result["steps"][-1]["outcome"]["persistenceState"] == "not_started"
        release.set()
        thread.join(5)
        assert not thread.is_alive()
        assert registry.get_task(task["id"])["task"]["status"] == "completed"
        assert not delivered
        assert len(model.requests) == 1
        approval_id = approvals[0]["id"]
        approval = gateway._approvals[approval_id]
        gateway.approval_transactions.approve(approval_id)
        applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        assert applied["status"] == "done"
        resumed = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
        assert resumed["plan"]["nextStep"] == "done"
        actions = resumed["plan"]["task"]["actions"]
        finding, = [row for row in actions if row["tool"] == "vrcforge_read_subagent"]
        launch = next(row for row in actions if row["tool"] == "vrcforge_delegate_subagent")
        assert launch["completionReadActionId"] == finding["actionId"]
        assert finding["childReceipt"] == {"taskId": task["id"], "status": "completed"}
        assert len(model.requests) == 2 and len(writes) == 1
    finally:
        release.set()
        service.shutdown(timeout_seconds=5)
