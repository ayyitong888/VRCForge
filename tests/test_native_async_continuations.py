from __future__ import annotations

import json
from pathlib import Path
from copy import deepcopy

import pytest

from tests.test_native_runtime_gateway import call, finish, setup_gateway
from agent_runtime_event_projection import project_runtime_turn_event
from agent_task_loop import prepare_sub_agent_task_continuation


def _start_background_shell(gateway, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, foreground=False):
    """Use the real gateway continuation path with only the process boundary faked."""

    calls: list[dict[str, object]] = []

    def fake_execute(params, agent_name="desktop-agent", **kwargs):
        calls.append({"params": dict(params), "kwargs": dict(kwargs)})
        return {
            "ok": True,
            "status": "running",
            "sessionId": "shell-async-1",
            "session": {"sessionId": "shell-async-1", "status": "running"},
        }

    monkeypatch.setattr(gateway.shell, "execute", fake_execute)
    first = gateway.turns.run_turn(
        {
            "message": "Run the background inspection.",
            "sessionId": "native-shell-session",
            "clientTurnId": "native-shell-turn",
            "projectRoot": str(tmp_path),
            "maxAgenticTurns": 5,
        },
        desktop_foreground=foreground,
    )
    assert first.get("shell", {}).get("status") == "running", first.get("plan")
    assert len(calls) == 1
    task_seed = calls[0]["kwargs"].get("task_context")
    assert isinstance(task_seed, dict)
    assert isinstance(task_seed.get("_nativeConversation"), dict)
    return calls, task_seed


def _finish_shell(gateway, task_seed: dict[str, object], *, cancelled=False, exit_code=0):
    gateway.shell._ports.session_finished(
        {
            "shellSessionId": "shell-async-1",
            "runtimeSessionId": "native-shell-session",
            "turnId": str(task_seed.get("turnId") or ""),
            "clientTurnId": "native-shell-turn",
            "status": "finished",
            "exitCode": exit_code,
            "timedOut": False,
            "cancelled": cancelled,
            "terminationFailed": False,
            "taskSeed": task_seed,
            "result": {"stdout": "background result", "stderr": "", "exitCode": exit_code},
        }
    )


def _ledger_json(gateway) -> str:
    return json.dumps(gateway.runtime_runs.list_runs(limit=100), ensure_ascii=False)


def test_subagent_terminal_projection_preserves_private_native_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gateway, _model, _ = setup_gateway(
        tmp_path,
        [
            call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
            call("shell-call", "vrcforge_runtime_action", {
                "action": "shell",
                "shell_command": "Get-ChildItem",
            }),
        ],
    )
    _calls, shell_seed = _start_background_shell(
        gateway,
        tmp_path,
        monkeypatch,
    )
    seed = deepcopy(shell_seed)
    seed.update(
        {
            "requestedTool": "vrcforge_delegate_subagent",
            "requestedKind": "skill",
            "requestedArguments": {"objective": "Inspect the background result."},
            "requestedActionId": "subagent-action-1",
        }
    )
    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "parentSessionId": seed["sessionId"],
            "subAgentTaskId": "subagent-1",
            "status": "completed",
            "summary": "Sub-agent completed.",
            "result": {"ok": True},
        },
    )
    assert prepared is not None
    context = prepared["taskContinuation"]["context"]
    assert context["_nativeConversation"] == seed["_nativeConversation"]
    assert "private-fixture-replay" not in json.dumps(prepared["params"])


@pytest.mark.parametrize("prior_status, owner, keep_waiting", [
    ("cancelled", "parent", False), ("running", "parent", True), ("cancelled", "other", True),
])
def test_restart_reconciles_only_the_cancelled_child_owned_by_this_parent(tmp_path, prior_status, owner, keep_waiting):
    gateway, _, _ = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "Received."},
    ])
    reference = {"id": "earlier-child", "parentSessionId": "parent", "status": "running"}
    prior = {"actionId": "prior", "tool": "vrcforge_delegate_subagent", "kind": "skill",
             "status": "running", "outcome": {"status": "ok", "references": {"task": reference}}}
    gateway.runtime_sessions.set_pending_obligations(
        "parent", [], project_root=str(tmp_path), task_id="original", receipts=[prior])
    gateway.bind_runtime_subagent_adoption(lambda task_id: {
        "ok": True, "task": {"id": task_id, "parentSessionId": owner, "status": prior_status}})
    result = gateway.turns.run_turn({"sessionId": "parent", "clientTurnId": "new-input",
                                     "projectRoot": str(tmp_path), "message": "Continue."})
    assert (result["plan"]["nextStep"] == "waiting_for_tool") == keep_waiting
    if not keep_waiting:
        assert result["plan"]["nextStep"] == "done"
        assert not gateway.runtime_sessions.pending_task("parent", str(tmp_path))
        restored = next(a for a in result["plan"]["task"]["actions"] if a["actionId"] == "prior")
        assert restored["status"] == "superseded"
        assert restored["outcome"]["status"] == "cancelled"


@pytest.mark.parametrize("prior_status, delivery_status, keep_waiting", [
    ("completed", "delivered", False),
    ("failed", "delivered", False),
    ("paused", "interrupted", False),
    ("completed", "pending", True),
    ("completed", "dispatching", True),
    ("waiting_for_approval", "", True),
])
def test_restored_running_child_reconciles_settled_terminal_states_only(
    tmp_path, prior_status, delivery_status, keep_waiting,
):
    gateway, _, _ = setup_gateway(tmp_path, [
        call("reply_1", "vrcforge_runtime_action", {
            "action": "reply", "reply": "All requested checks are complete.",
            "completion_claim": {"satisfied": True, "evidence_action_ids": []},
        }),
    ])
    reference = {"id": "earlier-child", "parentSessionId": "parent", "status": "running"}
    prior = {
        "actionId": "prior", "tool": "vrcforge_delegate_subagent", "kind": "skill",
        "status": "running", "outcome": {"status": "ok", "references": {"task": reference}},
    }
    gateway.runtime_sessions.set_pending_obligations(
        "parent", [], project_root=str(tmp_path), task_id="original", receipts=[prior],
    )
    gateway.bind_runtime_subagent_adoption(lambda task_id: {
        "ok": True,
        "task": {
            "id": task_id,
            "parentSessionId": "parent",
            "status": prior_status,
            "parentContinuationStatus": delivery_status,
            "summary": f"Child {prior_status}.",
        },
    })
    result = gateway.turns.run_turn({
        "sessionId": "parent", "clientTurnId": "new-input",
        "projectRoot": str(tmp_path), "message": "Continue.",
    })
    if keep_waiting:
        assert result["plan"]["nextStep"] == "waiting_for_tool"
        assert result["plan"]["reason"] == "sub_agent_pending"
        assert result["plan"]["reply"] == ""
    else:
        assert result["plan"]["nextStep"] == "done"
        assert result["plan"]["reply"] == "All requested checks are complete."
        assert not gateway.runtime_sessions.pending_task("parent", str(tmp_path))
        restored = next(a for a in result["plan"]["task"]["actions"] if a["actionId"] == "prior")
        assert restored["status"] == "superseded"
        assert restored["outcome"]["status"] == prior_status
        claim = result["plan"].get("completionClaim") or {}
        assert "prior" not in (claim.get("evidenceActionIds") or claim.get("evidence_action_ids") or [])


def test_settled_resume_subagent_in_task_ledger_does_not_block_later_reply(tmp_path):
    final_text = "The requested changes have been accepted."
    gateway, _, _ = setup_gateway(tmp_path, [
        call("reply_final", "vrcforge_runtime_action", {
            "action": "reply",
            "reply": final_text,
            "completion_claim": {"satisfied": True, "evidence_action_ids": []},
        }),
    ])
    task_id = "resumed-child"
    prior = {
        "actionId": "resume-action",
        "kind": "skill",
        "tool": "vrcforge_resume_subagent",
        "status": "running",
        "outcome": {
            "status": "ok",
            "summary": "The existing sub-agent session is continuing with the new question.",
            "references": {
                "task": {
                    "id": task_id,
                    "parentSessionId": "parent",
                    "parentTurnId": "previous-turn",
                    "parentClientTurnId": "turn-parent-0",
                },
                "taskId": task_id,
            },
        },
    }
    gateway.runtime_sessions.set_pending_obligations(
        "parent", [], project_root=str(tmp_path), task_id="parent-task", receipts=[prior],
    )
    gateway.bind_runtime_subagent_adoption(lambda req_id: {
        "ok": True,
        "task": {
            "id": req_id,
            "parentSessionId": "parent",
            "status": "completed",
            "parentContinuationStatus": "delivered",
            "summary": "Import complete.",
        },
    })
    result = gateway.turns.run_turn({
        "sessionId": "parent",
        "clientTurnId": "turn-parent-final",
        "projectRoot": str(tmp_path),
        "message": "Accepted.",
    })
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == final_text
    assert result["turnStatus"]["status"] == "completed"
    assert not gateway.runtime_sessions.pending_task("parent", str(tmp_path))
    restored = next(a for a in result["plan"]["task"]["actions"] if a["actionId"] == "resume-action")
    assert restored["status"] == "superseded"
    assert restored["outcome"]["status"] == "completed"


@pytest.mark.parametrize("project_type", ["general", "unity"])
def test_desktop_is_available_after_successive_child_returns_only_to_the_parent_app(tmp_path, monkeypatch, project_type):
    from desktop_worker import EmbeddedDesktopWorker

    monkeypatch.setattr(EmbeddedDesktopWorker, "available", True)
    gateway, _, _ = setup_gateway(tmp_path, [
        call("first", "vrcforge_delegate_subagent", {"task": "Inspect the installation."}),
        call("second", "vrcforge_delegate_subagent", {"task": "Find the installer."}),
        call("windows", "vrcforge_agent_desktop_action", {
            "action": "computer_use", "params": {"operation": "list_windows"},
        }),
        finish,
    ])
    seeds, dispatched = [], []

    def delegate(params):
        seeds.append(params["_taskSeed"])
        return {"ok": True, "status": "running", "subAgentTaskId": f"child-{len(seeds)}"}

    def inspect(params):
        dispatched.append((params["params"]["operation"], gateway.desktop.unity_desktop_turn_active()))
        return {"ok": True, "status": "completed", "action": "computer_use",
                "result": {"operation": "list_windows", "windows": []}}

    gateway.register_tool("vrcforge_delegate_subagent", "Delegate a read.", "plan/preview", delegate, effect="session")
    gateway.register_tool("vrcforge_agent_desktop_action", "Inspect a window.", "supervised-write",
                          inspect, write=False, effect="write")
    gateway.turns.run_turn({
        "sessionId": "parent", "clientTurnId": "request", "projectRoot": str(tmp_path),
        "_projectType": project_type, "_projectContextActive": project_type == "unity",
        "message": "Find the installed window and inspect it.",
    }, desktop_foreground=True)
    for n in (1, 2):
        assert not gateway.desktop.computer_use_turn_active() and not dispatched
        gateway.continuations.resume_runtime_task_after_sub_agent({
            "subAgentTaskId": f"child-{n}", "parentSessionId": "parent", "status": "completed",
            "taskSeed": seeds[n - 1], "result": {"ok": True, "summaryText": "Located."},
        })
    assert dispatched == [("list_windows", project_type == "unity")]
    assert not gateway.desktop.computer_use_turn_active()


def test_subagent_waits_are_recoverable_activity_until_the_parent_finishes(tmp_path):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("delegate-one", "vrcforge_delegate_subagent", {"task": "Read fixture one."}),
        call("delegate-two", "vrcforge_delegate_subagent", {"task": "Read fixture two."}),
        {"role": "assistant", "content": "Both fixture reads are complete."},
    ])
    seeds = []

    def delegate(params):
        seeds.append(params["_taskSeed"])
        return {"ok": True, "status": "running", "subAgentTaskId": f"child-{len(seeds)}"}

    gateway.register_tool("vrcforge_delegate_subagent", "Delegate a read.", "plan/preview", delegate, effect="session")

    def child_finished(n):
        seed = seeds[n - 1]
        return gateway.continuations.resume_runtime_task_after_sub_agent({
            "subAgentTaskId": f"child-{n}", "parentSessionId": seed["sessionId"],
            "status": "completed", "summary": f"Read fixture {n}.", "taskSeed": seed,
            "result": {"ok": True, "summaryText": f"Finding {n}"},
        })

    route = {"provider": "fixture", "model": "worker", "thinkingLevel": "high"}
    first = gateway.turns.run_turn({
        "sessionId": "parent", "clientTurnId": "user-turn", "projectRoot": str(tmp_path),
        "message": "Read two fixtures using specialists.", "agentMode": "execute", "subAgentRoute": route,
    })
    second = child_finished(1)
    assert [seed["subAgentRoute"] for seed in seeds] == [route, route]
    for waiting in (first, second):
        assert waiting["turnStatus"]["status"] == "running"
        assert waiting["plan"]["nextStep"] == "waiting_for_tool"
        assert waiting["plan"]["businessStatus"] == {"code": "sub_agent_pending"}
        assert not waiting["plan"]["reply"]
        assert "completedAt" not in waiting
        assert gateway.runtime_runs.read_terminal_continuation(
            session_id="parent", client_turn_id=waiting["clientTurnId"],
        ) is None
    assert second["parentClientTurnId"] == first["clientTurnId"]
    assert second["parentTurnId"] == first["turnId"]
    restored = gateway.runtime_runs.list_runtime_continuations()
    assert [item["continuationSource"] for item in restored] == ["sub_agent_waiting", "sub_agent_waiting"]
    assert all(item["status"] == "parked" and "completedAt" not in item for item in restored)

    final = child_finished(2)
    assert final["parentClientTurnId"] == second["clientTurnId"]
    assert final["parentTurnId"] == second["turnId"]
    assert final["completedAt"] and final["plan"]["reply"] == "Both fixture reads are complete."
    assert len(model.requests) == 3 and child_finished(2) is None
    events = gateway.runtime_runs.read_events(limit=0)
    assert [(row["event"], row["turnId"]) for row in events if row["event"] in {
        "runtime_turn_parked", "runtime_turn_completed",
    }] == [("runtime_turn_parked", first["turnId"]), ("runtime_turn_parked", second["turnId"]),
           ("runtime_turn_completed", final["turnId"])]
    finals = [row["timelineEvent"]["payload"]["summary"] for row in events
              if row.get("timelineEvent", {}).get("payload", {}).get("phase") == "final_answer"]
    assert finals == ["Both fixture reads are complete."]
    assert gateway.runtime_runs.list_runtime_continuations()[-1] == project_runtime_turn_event(final)


@pytest.mark.parametrize("tool,arguments", [
    ("vrcforge_delegate_subagent", {"task": "Inspect the fixture."}),
    ("vrcforge_resume_subagent", {"taskId": "child", "task": "Continue the inspection."}),
])
def test_parent_finishes_read_after_child_pauses(tmp_path, tool, arguments):
    gateway, model, reads = setup_gateway(tmp_path, [
        call("inspect", tool, arguments),
        call("parent-read", "vrcforge_read_text_file", {"path": "sample.txt"}),
        finish,
    ])
    seeds = []

    def dispatch(params):
        seeds.append(params["_taskSeed"])
        return {"ok": True, "status": "running", "subAgentTaskId": "child"}

    gateway.register_tool(tool, "When to use: inspect. When NOT to use: write.",
                          "plan/preview", dispatch, effect="session")
    first = gateway.turns.run_turn({
        "sessionId": "parent", "clientTurnId": "inspect-turn", "projectRoot": str(tmp_path),
        "message": "Inspect the fixture.",
    })
    assert first["plan"]["nextStep"] == "waiting_for_tool"
    assert not reads
    resumed = gateway.continuations.resume_runtime_task_after_sub_agent({
        "parentSessionId": "parent", "subAgentTaskId": "child", "taskSeed": seeds[0],
        "status": "paused", "summary": "Inspection paused.",
        "result": {"ok": False, "status": "paused", "reason": "model_turn_budget_exhausted",
                   "resumable": True, "finalReport": "Only the header was checked."},
    })
    assert "Only the header was checked." in json.dumps(model.requests[1], default=str)
    assert [read["path"] for read in reads] == ["sample.txt"]
    task = resumed["plan"]["task"]
    child = next(action for action in task["actions"] if action["tool"] == tool)
    assert child["status"] == "paused"
    assert child["actionId"] == seeds[0]["requestedActionId"]
    assert task["status"] == "reported"
    assert resumed["turnStatus"]["status"] == "completed"


@pytest.mark.parametrize("child_status", ["failed", "paused"])
def test_child_result_then_second_delegation_preserves_wait_without_fabricating_write(tmp_path, child_status):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("delegate-first", "vrcforge_delegate_subagent", {"task": "Read the first fixture."}),
        call("delegate-second", "vrcforge_delegate_subagent", {"task": "Read the second fixture."}),
    ])
    seeds = []
    phases = []
    gateway.turns._runtime_status_changed = phases.append

    def delegate(params):
        seeds.append(params["_taskSeed"])
        return {"ok": True, "status": "running", "subAgentTaskId": f"child-{len(seeds)}"}

    gateway.register_tool("vrcforge_delegate_subagent",
                          "When to use: read with a specialist. When NOT to use: write files.",
                          "plan/preview", delegate, effect="session")
    parent = {"sessionId": "parent", "clientTurnId": "long:" + "p" * 230, "projectRoot": str(tmp_path)}
    first = gateway.turns.run_turn({**parent, "message": "Ask the specialists to read two fixtures."})
    assert first["plan"]["nextStep"] == "waiting_for_tool", first
    assert first["plan"]["reason"] == "sub_agent_pending"
    assert not first["plan"].get("reply")
    assert first["plan"]["businessStatus"]["code"] == "sub_agent_pending"
    assert not any(event.get("kind") == "assistant" and event.get("payload", {}).get("phase") == "final_answer"
                   for event in first["timeline"])
    assert len(seeds) == 1
    child = {
        "subAgentTaskId": "child-1",
        "parentSessionId": "parent",
        "status": child_status,
        "summary": "The first inspection stopped.",
        "taskSeed": seeds[0],
        "result": {"ok": False, "error": "Fixture error"},
    }
    if child_status == "paused":
        child["result"] = {
            "ok": False, "status": "paused", "reason": "model_turn_budget_exhausted", "resumable": True,
            "remainingTask": "Read back the unverified binding.",
            "finalReport": "Verified before pause: fixture-evidence-marker.",
        }
    resumed = gateway.continuations.resume_runtime_task_after_sub_agent(child)
    assert resumed is not None
    assert resumed["parentClientTurnId"] == first["clientTurnId"]
    assert resumed["parentTurnId"] == first["turnId"]
    # Usage snapshots share the status stream but do not change the turn phase.
    assert all("phase" in event or "contextUsage" in event for event in phases)
    preparing = next(p for p in phases if p.get("phase") == "preparing" and p["turnId"] == resumed["turnId"])
    assert preparing["parentClientTurnId"] == first["clientTurnId"]
    assert preparing["parentTurnId"] == first["turnId"]
    assert gateway.runtime_runs.read_terminal_continuation(session_id="parent", client_turn_id=resumed["clientTurnId"]) is None
    receipt = next(item for item in gateway.runtime_runs.list_runtime_continuations()
                   if item["clientTurnId"] == resumed["clientTurnId"])
    assert receipt["continuationSource"] == "sub_agent_waiting"
    assert receipt["parentClientTurnId"] == first["clientTurnId"]
    assert receipt["parentTurnId"] == first["turnId"]
    assert resumed["plan"]["nextStep"] == "waiting_for_tool"
    assert resumed["plan"]["reason"] == "sub_agent_pending"
    assert resumed["turnStatus"]["status"] == "running"
    assert not resumed["plan"].get("reply")
    assert resumed["plan"]["businessStatus"]["code"] == "sub_agent_pending"
    assert "write" not in resumed
    assert "resumedApprovalId" not in resumed
    assert len(seeds) == 2
    assert seeds[1]["usageParentTurnId"] == resumed["turnId"]
    assert seeds[1]["clientTurnId"] == resumed["clientTurnId"]
    assert len(model.requests) == 2
    assert gateway.continuations.resume_runtime_task_after_sub_agent(child) is None
    snapshot = gateway.runtime_sessions.native_conversation("parent", binding=seeds[0]["_nativeConversation"]["binding"])
    assert len([item for item in snapshot["messages"]
                if item.get("role") == "tool" and item.get("tool_call_id") == "delegate-first"]) == 1
    assert "delegate-first" not in gateway.runtime_sessions._native_pending(snapshot)
    if child_status == "paused":
        assert "model_turn_budget_exhausted" in json.dumps(model.requests[1], default=str)
        assert "Read back the unverified binding" in json.dumps(model.requests[1], default=str)
    run = gateway.runtime_runs.list_runs(session_id="parent", client_turn_id=resumed["clientTurnId"])["runs"][0]
    assert run["status"] == "parked"
    assert run["writeStatus"] == "none"
    assert run["reason"] == "sub_agent_pending"


@pytest.mark.parametrize("foreground", [False, True])
def test_native_shell_completion_resumes_same_call_once_and_keeps_snapshot_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreground
) -> None:
    def after_shell(request):
        assert gateway.desktop.computer_use_turn_active() is foreground
        return finish(request)

    gateway, model, _ = setup_gateway(
        tmp_path,
        [
            call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
            call("shell-call", "vrcforge_runtime_action", {
                "action": "shell",
                "shell_command": "Get-ChildItem",
            }),
            after_shell,
        ],
    )
    calls, task_seed = _start_background_shell(gateway, tmp_path, monkeypatch, foreground=foreground)

    _finish_shell(gateway, task_seed)
    _finish_shell(gateway, task_seed)
    assert not gateway.desktop.computer_use_turn_active()

    # A terminal callback must settle the original native tool call and replay
    # the same turn exactly once; an interrupted continuation means the private
    # native receipt was lost before resumption.
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    assert len(calls) == 1
    assert 2 <= len(model.requests) <= 3
    assert "background result" in json.dumps(snapshot)
    public = _ledger_json(gateway)
    assert "private-fixture-replay" not in public
    assert "_nativeConversation" not in public
    assert "runtime_shell_continuation_interrupted" not in public


def test_native_shell_stop_path_settles_call_without_resampling_and_allows_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway, model, _ = setup_gateway(
        tmp_path,
        [
            call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
            call("shell-call", "vrcforge_runtime_action", {
                "action": "shell",
                "shell_command": "Get-ChildItem", "shell_params": {"background": True},
            }),
            {"role": "assistant", "content": "The next turn can continue."},
        ],
    )
    for name in ("Assets", "Packages", "ProjectSettings"):
        (tmp_path / name).mkdir(exist_ok=True)
    calls = []

    def launch(**kwargs):
        calls.append(kwargs)
        return {"ok": True, "status": "running", "sessionId": "shell-async-1"}

    monkeypatch.setattr(gateway.shell._sessions, "execute", launch)
    first = gateway.turns.run_turn({
        "message": "Run the background inspection.", "sessionId": "native-shell-session",
        "clientTurnId": "native-shell-turn", "projectRoot": str(tmp_path), "maxAgenticTurns": 5,
    })
    assert first.get("shell", {}).get("status") == "running", first.get("plan")
    assert calls[0]["completion_context"]["taskSeed"]["_nativeCallId"] == "shell-call"
    cancelled_owners: list[str] = []
    monkeypatch.setattr(
        gateway.shell,
        "cancel_owner",
        lambda owner_id: (cancelled_owners.append(owner_id) or ["shell-async-1"]),
    )

    cancelled = gateway.turns.cancellation.request_runtime_cancel(
        {"sessionId": "native-shell-session", "clientTurnId": "native-shell-turn", "reason": "user_stop"}
    )
    assert cancelled["status"] == "cancel_requested"
    assert cancelled["cancelledShellSessionIds"] == ["shell-async-1"]
    assert cancelled_owners
    requests_before_completion = len(model.requests)
    for _ in range(2):
        calls[0]["on_finished"]({
            **calls[0]["completion_context"], "shellSessionId": "shell-async-1",
            "status": "finished", "exitCode": 0, "cancelled": True, "result": {"exitCode": 0},
        })

    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    assert len(calls) == 1
    assert len(model.requests) == requests_before_completion
    shell_results = [
        item for item in snapshot["messages"]
        if item.get("role") == "tool" and item.get("tool_call_id") == "shell-call"
    ]
    assert len(shell_results) == 1
    assert json.loads(shell_results[0]["content"])["cancelled"] is True
    assert "failed" in shell_results[0]["content"]

    next_turn = gateway.turns.run_turn(
        {
            "message": "Continue after the stop.",
            "sessionId": "native-shell-session",
            "clientTurnId": "native-shell-next",
            "projectRoot": str(tmp_path),
            "maxAgenticTurns": 5,
        }
    )
    assert next_turn["plan"]["reply"] == "The next turn can continue."
    assert len(model.requests) == requests_before_completion + 1


@pytest.mark.parametrize(
    ("cancelled", "exit_code", "expected_fragment"),
    [(True, 0, "failed"), (False, 1, "failed")],
)
def test_native_shell_cancel_and_failure_resume_with_matched_result_without_replay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancelled: bool,
    exit_code: int,
    expected_fragment: str,
) -> None:
    gateway, model, _ = setup_gateway(
        tmp_path,
        [
            call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
            call("shell-call", "vrcforge_runtime_action", {
                "action": "shell",
                "shell_command": "Get-ChildItem",
            }),
            finish,
        ],
    )
    calls, task_seed = _start_background_shell(gateway, tmp_path, monkeypatch)
    _finish_shell(gateway, task_seed, cancelled=cancelled, exit_code=exit_code)
    _finish_shell(gateway, task_seed, cancelled=cancelled, exit_code=exit_code)

    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    assert len(calls) == 1
    assert len(model.requests) == (2 if cancelled else 4)
    tool_results = [
        item for item in snapshot["messages"]
        if item.get("role") == "tool" and item.get("tool_call_id") == "shell-call"
    ]
    assert len(tool_results) == 1
    assert expected_fragment in tool_results[0]["content"]
    if cancelled:
        assert '"status": "cancelled"' in _ledger_json(gateway)
    assert "_nativeConversation" not in _ledger_json(gateway)
