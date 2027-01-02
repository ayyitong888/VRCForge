"""Exercise an actual provider envelope through planner, approval and checkpoint dispatch."""
import json

import pytest

from backend.agent.planner import RuntimePlannerService
from backend.host import composition
from backend.unity.transaction_contract import NAME, OPERATIONS, PREVIEW
from tests.test_batch_writes import group
from tests.test_dashboard_server import _TestRuntimePlannerDesktop
from tests.test_native_call_batch import batch, batch_result
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import NativeModel, NativeTurn, finish, run
from tests.test_unity_edit_transaction import transaction_service


def setup_group(group, monkeypatch, mode, *, propose=None, **options):
    gateway, project = group["gateway"], group["project"]
    _set_mode(gateway, mode)
    gateway._tools[PREVIEW] = composition.AGENT_GATEWAY._tools[PREVIEW]
    gateway.register_tool("vrcforge_read_text_file", "Read fixture.", "read/debug",
                          lambda _: {"path": "Assets/x.mat"}, write=False)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    steps = [{"id": "source", "tool": "vrcforge_read_text_file", "arguments": {"path": "manifest"}}]
    for entry in group["source"]:
        args = {"mode": "apply", "projectPath": str(project), **entry["arguments"]}
        if entry["id"] == "x":
            args["steps"][0]["args"]["path"] = {"$from": "source", "pointer": "/path"}
        steps.append({"id": entry["id"], "tool": "unity_execute_transaction", "arguments": args})
    if propose:
        propose(steps)
    model = NativeModel([batch(*steps, **options), finish])
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(), desktop=_TestRuntimePlannerDesktop(gateway),
        model=model, turn=NativeTurn(),
    ))
    return gateway, model


@pytest.mark.parametrize("mode", ["auto", "roslyn_full_auto"])
def test_mixed_batch_reaches_one_protected_group(group, monkeypatch, mode):
    gateway, model = setup_group(group, monkeypatch, mode)
    result = run(gateway, group["project"], message="Create both materials as proposed.",
                 history=[{"role": "user", "content": "Check the material targets."}], maxAgenticTurns=2)
    assert len(group["apply"]) == 1, (str(result)[-500:], str(batch_result(model))[:950])
    assert len(group["review"]) == int(mode == "auto")
    assert len(group["preview"]) == len(group["checkpoint"]) == 1
    approved, = group["owner"]._ports.state.approvals.values()
    assert approved["status"] == "applied"
    writers = approved["preview"]["writeGroup"]["writers"]
    assert [(w["id"], w["tool"], w["arguments"]["path"]) for w in writers] == [
        ("x", OPERATIONS["material"][0], "Assets/x.mat"),
        ("y", OPERATIONS["material"][0], "Assets/y.mat"),
    ]
    assert len(model.requests) == 2
    content = batch_result(model)
    assert content["observations"][0]["stepId"] == "source"
    assert content["observations"][-1]["stepIds"] == ["x", "y"]
    assert not content["batch"]["notExecuted"]


@pytest.mark.parametrize("mode", ["approval", "auto"])
def test_rejected_group_preserves_read_receipt_and_unexecuted_writers(group, monkeypatch, mode):
    from tests.test_native_runtime_continuations import _binding

    if mode == "auto":
        group["decision"] = "manual"
    gateway, model = setup_group(group, monkeypatch, mode)
    result = run(gateway, group["project"], message="Keep the current version.",
                 history=[{"role": "user", "content": "Review the two variants."}], maxAgenticTurns=2)
    assert not group["apply"] and not group["checkpoint"]
    assert len(group["review"]) == int(mode == "auto")
    assert len(model.requests) == 1, str(batch_result(model))[:1000]
    approvals = group["owner"]._ports.state.approvals
    pending, = approvals.values()
    assert pending["targetTool"] == NAME
    assert [row["id"] for row in pending["taskContext"]["_batchWrites"]] == ["x", "y"]
    assert pending["taskContext"]["_batchReadReceipts"][0]["stepId"] == "source"
    group["owner"].reject(pending["id"])
    gateway.continuations.resume_runtime_task_after_approval(
        pending, {"status": "rejected", "taskCompletion": {
            "status": "failed", "outcome": {"status": "failed", "summary": "rejected"}}}, rejected=True,
    )
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(group["project"]))
    receipt = json.loads(next(m["content"] for m in snapshot["messages"] if m.get("tool_call_id") == "group"))
    assert "batch" in receipt, receipt
    assert receipt["observations"][0]["stepId"] == "source"
    assert receipt["observations"][-1]["stepIds"] == ["x", "y"]
    assert receipt["batch"]["notExecuted"] == ["x", "y"]
    assert not group["apply"] and not group["checkpoint"]


def test_group_progress_only_after_manual_apply_and_verified_resume(group, monkeypatch):
    from tests.test_native_operation_projection import DELTA, create_todo

    gateway, model = setup_group(group, monkeypatch, "approval", progressDelta=DELTA)
    status = create_todo(gateway, group["project"])
    project = str(group["project"])
    goal = gateway.goal.create_agent_goal({
        "chatId": "chat", "sessionId": "native-session", "projectRoot": project,
        "title": "Create both materials.", "sourceMessageId": "native-turn",
        "acceptanceChecks": [{"kind": "readback", "tool": NAME, "arguments": {"projectPath": project},
                              "result": {"verified": True}}],
    })["goal"]
    result = run(gateway, group["project"], chatId="chat", message="Create both materials.")
    approval_id = result["approval_id"]
    assert not group["apply"] and status() == "pending"
    owner = group["owner"]
    pending = gateway._approvals[approval_id]
    owner.approve(approval_id)
    applied = owner.apply_approved({"approval_id": approval_id})
    resumed = gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    write_step, = [step for step in resumed["steps"] if step["tool"] == NAME]
    assert (write_step["receiptId"], write_step["stepIds"]) == ("group", ["x", "y"])
    assert len(group["checkpoint"]) == len(group["apply"]) == 1
    assert status() == "completed"
    receipt = batch_result(model)
    assert receipt["observations"][0]["stepId"] == "source"
    assert receipt["observations"][-1]["stepIds"] == ["x", "y"]
    assert receipt["batch"] == {"count": 3, "notExecuted": [], "committedStepIds": ["x", "y"]}
    saved = gateway.goal.project_goals()[goal["goalId"]]
    assert saved["acceptanceReceipts"] == {"0": "group"}
    assert saved["acceptanceReceiptSteps"] == {"0": {"stepIds": ["x", "y"]}}


def test_manual_batch_resume_runs_post_write_observation_once(group, monkeypatch):
    from tests.test_native_runtime_continuations import _binding

    def append_observation(steps):
        steps.append({"id": "verify", "tool": "vrcforge_read_text_file",
                      "arguments": {"path": {"$from": "source", "pointer": "/path"}}})

    gateway, model = setup_group(group, monkeypatch, "approval", propose=append_observation)
    result = run(gateway, group["project"], message="Create both materials and inspect the result.")
    approval_id = result["approval_id"]
    pending = gateway._approvals[approval_id]
    assert pending["taskContext"].get("_batchResume"), pending["taskContext"].keys()
    assert len(pending["taskContext"]["_batchResume"]["steps"]) == 4, pending["taskContext"]["_batchResume"]
    group["owner"].approve(approval_id)
    applied = group["owner"].apply_approved({"approval_id": approval_id})
    resumed = gateway.continuations.resume_runtime_task_after_approval(pending, applied)

    assert len(group["apply"]) == 1
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(group["project"]))
    receipt = json.loads(next(m["content"] for m in snapshot["messages"] if m.get("tool_call_id") == "group"))
    assert [row.get("stepId") for row in receipt["observations"] if row.get("stepId")] == ["source", "verify"], (
        receipt, {key: resumed.get(key) for key in ("status", "steps", "continuation", "result")}, len(model.requests))
    assert "Assets/x.mat" in json.dumps(receipt["observations"][-1])
    assert receipt["batch"] == {"count": 4, "notExecuted": [], "committedStepIds": ["x", "y"]}


@pytest.mark.parametrize("budget", [128_000, 1_000])
def test_manual_compaction_preserves_paused_batch_through_both_approvals(group, monkeypatch, budget):
    from dataclasses import replace
    import hashlib
    from types import SimpleNamespace
    from backend.context.native import build_native_plan_request, retained_tool_definitions
    from tests.test_native_context_compaction import Compactor
    from tests.test_native_runtime_continuations import _binding

    def interleave(steps):
        steps.insert(2, {"id": "verify", "tool": "vrcforge_read_text_file",
                         "arguments": {"path": {"$from": "source", "pointer": "/path"}}})

    gateway, model = setup_group(group, monkeypatch, "approval", propose=interleave)
    planner, state = gateway.turns.runtime_planner, gateway.runtime_sessions
    session, project = "native-session", str(group["project"])
    reads = []
    gateway._tools["vrcforge_read_text_file"].handler = lambda args: reads.append(args["path"]) or {"path": "Assets/x.mat"}
    catalog = planner._catalog

    def selected_catalog(layer, **options):
        # Outside the always-callable directory, both operations require live selections.
        live = catalog.read(layer, **options)
        tools = tuple(replace(t, block="custom/batch")
                      if t.runtime_name in (NAME, PREVIEW, "vrcforge_read_text_file") else t
                      for t in live.visible_tools)
        return replace(live, visible_tools=tools)

    monkeypatch.setattr(planner, "_catalog", SimpleNamespace(read=selected_catalog))
    state.load_internal_tool_block(session, "custom/batch")
    result = run(gateway, group["project"], message="Make the two materials with a read between them.")
    pending = gateway._approvals[result["approval_id"]]
    with planner.turn_scope.bind({}):
        compact = replace(planner.native_compaction, compactor=Compactor(), work_context_budget=budget)
        outcome = compact.compact_session(
            session, project, binding=_binding(project), state=state, progress=gateway.progress,
            projection=planner.projection, global_instructions=None, trigger="manual", phase="standalone",
            record_provider_usage=None,
        )
        assert outcome["ok"], outcome
        snapshot = state.native_conversation(session, binding=_binding(project))
        assert state._native_pending(snapshot) == {"group"}
        projected, _ = build_native_plan_request(
            planner.projection, snapshot["messages"], exposure_layer="execution",
            observe={"internalToolSelections": state.internal_tool_selections(session)},
            project_context_active=True, project_path=project, internal_tool_blocks=state.internal_tool_blocks(session),
            global_instructions="", project_instructions="",
        )
    for step in ("x", "y"):
        assert pending["taskContext"]["_batchWrites"][0]["id"] == step
        group["owner"].approve(pending["id"])
        applied = group["owner"].apply_approved({"approval_id": pending["id"]})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
        if step == "x":
            assert reads == ["manifest", "Assets/x.mat"]
            pending, = [row for row in gateway._approvals.values() if row["status"] == "pending"]

    assert reads == ["manifest", "Assets/x.mat"] and len(group["apply"]) == 2
    # Tiny windows send an archive pointer while the session keeps the exact call and result.
    messages = state.native_conversation(session, binding=_binding(project))["messages"]
    receipt, = [json.loads(row["content"]) for row in messages if row.get("tool_call_id") == "group"]
    assert receipt["batch"] == {"count": 4, "notExecuted": [], "committedStepIds": ["x", "y"]}
    before, resumed = model.requests
    requests = (before, projected, resumed)
    assert len({hashlib.sha256(json.dumps(req["tools"], separators=(",", ":")).encode()).digest()
                for req in requests}) == 1
    for request in requests:
        definitions = retained_tool_definitions(request["messages"])
        assert definitions["unity_execute_transaction"]["batchMode"] == "transaction_only"


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_write_read_write_uses_ordered_separate_protection_and_never_replays(group, monkeypatch, mode):
    def interleave(steps):
        steps.insert(2, {"id": "inspect", "tool": "vrcforge_read_text_file",
                         "arguments": {"path": {"$from": "source", "pointer": "/path"}}})

    gateway, model = setup_group(group, monkeypatch, mode, propose=interleave)
    reads = []

    def inspect(args):
        reads.append((args["path"], len(group["apply"])))
        return {"path": "Assets/x.mat"}

    gateway._tools["vrcforge_read_text_file"].handler = inspect
    run(gateway, group["project"], message="Create the two materials with an inspection between them.")
    if mode == "approval":
        for expected in range(2):
            pending, = [item for item in gateway._approvals.values() if item["status"] == "pending"]
            assert len(group["apply"]) == expected
            group["owner"].approve(pending["id"])
            applied = group["owner"].apply_approved({"approval_id": pending["id"]})
            gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    assert reads == [("manifest", 0), ("Assets/x.mat", 1)]
    assert len(group["apply"]) == len(group["checkpoint"]) == 2
    receipt = batch_result(model)
    assert [item.get("stepId") or item["stepIds"] for item in receipt["observations"]] == [
        "source", ["x"], "inspect", ["y"]]
    assert receipt["batch"]["committedStepIds"] == ["x", "y"]
    assert receipt["batch"]["notExecuted"] == []


@pytest.mark.parametrize("pending", [False, True])
def test_steer_cancels_remaining_batch_preserving_the_write_receipt(pending):
    from types import SimpleNamespace
    from backend.agent.batch_resume import cancel_approved_batch_resume

    class State:
        result = None

        def settle_native_call(self, session, *, binding, call_id, content):
            self.result = (session, binding, call_id, json.loads(content))

    plan = {"schema": "vrcforge.call_batch.resume.v1", "callId": "group", "nextIndex": 2,
            "steps": [{"id": "source"}, {"id": "write"}, {"id": "verify"}],
            "committedStepIds": [], "currentGroupStepIds": ["write"]}
    receipt = {"observations": [{"stepId": "source"}, {"stepIds": ["write"]}],
               "batch": {"count": 2, "notExecuted": []}}
    if pending:
        receipt["batch"]["pendingStepIds"] = ["write"]
    state = State()
    turn = SimpleNamespace(
        _batch_resume={"plan": plan, "receipt": receipt},
        _batch_resume_call={"id": "group"}, _state=state, _session_id="session", _binding="binding",
    )

    assert cancel_approved_batch_resume(turn, "user_steer")
    session, binding, call_id, settled = state.result
    assert (session, binding, call_id) == ("session", "binding", "group")
    assert settled["observations"] == receipt["observations"]
    state_key = "pendingStepIds" if pending else "committedStepIds"
    assert settled["batch"] == {"count": 3, "notExecuted": ["verify"], state_key: ["write"],
                                 "stopped": "user_steer", "failureKind": "interrupted"}
    assert turn._batch_resume is None and turn._batch_resume_call is None


def test_no_prefix_commit_when_last_writer_cannot_round_trip(group, monkeypatch):
    def incompatible(steps):
        steps[-1]["arguments"]["projectPath"] = str(group["project"].parent / "DifferentProject")

    gateway, model = setup_group(group, monkeypatch, "auto", propose=incompatible)
    run(gateway, group["project"], maxAgenticTurns=2)
    assert not any(group[key] for key in ("apply", "checkpoint", "review", "preview"))
    assert "steps[2].arguments.projectPath" in json.dumps(batch_result(model))


def test_explicit_operation_requires_each_live_endpoint_even_for_a_deferred_output(tmp_path):
    from backend.agent.batch_arguments import BatchError, parse_batch, write_group
    from tests.test_native_operation_projection import projected

    _, tools = projected("execution")
    root = str(tmp_path)
    steps = [
        {"id": "paint", "tool": "unity_execute_transaction",
         "arguments": {"mode": "apply", "projectPath": root, "steps": [
             {"id": "paint", "op": "material", "args": {"path": "Assets/P.mat", "shader": "Standard"}},
         ]}},
        {"id": "apply", "tool": "unity_execute_transaction",
         "arguments": {"mode": "apply", "projectPath": root, "steps": [
             {"id": "slot", "op": "slot", "args": {"target": "renderer-id", "index": 0,
              "material": {"$from": "paint", "pointer": "/material"}}},
         ]}},
    ]
    parsed, _ = parse_batch(json.dumps({"steps": steps}), tools, None)
    action, original = write_group(parsed, tools, None, {}, root)
    assert action["write_params"]["steps"][1]["args"]["material"] == {"$ref": "paint.material"}
    assert [item["id"] for item in original] == ["paint", "apply"]
    without_slot = [t for t in tools if t.runtime_name != OPERATIONS["slot"][0]]
    with pytest.raises(BatchError, match="tool_not_visible") as error:
        write_group(parsed, without_slot, None, {}, root)
    assert error.value.issues[0]["path"] == "steps[1].arguments.steps[0].op"


def test_deferred_output_does_not_turn_a_preview_alias_into_a_writer():
    from backend.agent.batch_arguments import BatchError, parse_batch
    from tests.test_call_batch_exposure import LIVE, PREVIEW, WRITE, project

    _, tools = project()
    proposed = [{"id": "a", "tool": WRITE.name, "arguments": {"mode": "apply"}},
                {"tool": PREVIEW.runtime_name, "arguments": {
                    "mode": "apply", "key": {"$from": "a", "pointer": "/output"}}}]
    with pytest.raises(BatchError, match="tool_not_visible") as error:
        parse_batch(json.dumps({"steps": proposed}), tools, LIVE)
    assert error.value.issues[0]["path"] == "steps[1].tool"


@pytest.mark.parametrize("event", ["stop", "steer", "revoke"])
def test_interruption_before_a_write_group_never_opens_the_transaction(group, monkeypatch, event):
    from tests.test_native_runtime_continuations import _binding

    gateway, model = setup_group(group, monkeypatch, "roslyn_full_auto")

    def interrupt(_):
        if event == "stop":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        elif event == "steer":
            gateway.runtime_sessions.submit_steer(session_id="native-session", target_client_turn_id="native-turn",
                                                  input_id="new-input", message="Hold off on changes.")
        else:
            group["owner"]._ports.state.write_handlers.pop(OPERATIONS["material"][0])
        return {"path": "Assets/x.mat"}

    gateway._tools["vrcforge_read_text_file"].handler = interrupt
    run(gateway, group["project"], message="Create both materials.", maxAgenticTurns=2,
        history=[{"role": "user", "content": "Review the two variants."}])
    assert not any(group[key] for key in ("apply", "checkpoint", "review", "preview"))
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(group["project"]))
    assert not gateway.runtime_sessions._native_pending(snapshot)
    receipt = next(row for row in snapshot["messages"] if row.get("tool_call_id") == "group")
    content = json.loads(receipt["content"])
    assert content["batch"]["notExecuted"] == ["x", "y"]
    assert content["observations"][0]["stepId"] == "source"
    if event == "steer":
        assert any("Hold off on changes." in str(msg.get("content")) for msg in model.requests[-1]["messages"])


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_missing_post_write_output_keeps_independent_read_and_its_evidence(group, monkeypatch, mode):
    def observations(steps):
        steps.extend([
            {"id": "missing", "tool": "vrcforge_read_text_file",
             "arguments": {"path": {"$from": "source", "pointer": "/absent"}}},
            {"id": "dependent", "tool": "vrcforge_read_text_file",
             "arguments": {"path": {"$from": "missing", "pointer": "/path"}}},
            {"id": "independent", "tool": "vrcforge_read_text_file", "arguments": {"path": "other"}},
        ])

    gateway, model = setup_group(group, monkeypatch, mode, propose=observations)
    seen = []

    def read(args):
        seen.append(args["path"])
        return {"path": "Assets/x.mat" if args["path"] == "manifest" else "other-file"}

    gateway._tools["vrcforge_read_text_file"].handler = read
    result = run(gateway, group["project"], message="Create the materials and inspect both files.")
    if mode == "approval":
        pending = gateway._approvals[result["approval_id"]]
        group["owner"].approve(pending["id"])
        applied = group["owner"].apply_approved({"approval_id": pending["id"]})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    receipt = batch_result(model)
    assert len(group["apply"]) == 1 and seen == ["manifest", "other"], str(receipt)[-720:]
    assert receipt["batch"]["committedStepIds"] == ["x", "y"]
    assert receipt["batch"]["observationComplete"] is False
    assert receipt["batch"]["notExecuted"] == ["missing", "dependent"]
    assert receipt["batch"]["blockedSteps"]["missing"]["path"] == "steps[3].arguments.path"
    assert receipt["observations"][-1]["stepId"] == "independent"
    assert "other-file" in json.dumps(receipt["observations"][-1])


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
@pytest.mark.parametrize("read_after", [False, True])
def test_partial_page_survives_approval_and_reopened_native_history(group, monkeypatch, mode, read_after):
    from tests.test_native_call_batch import read
    from tests.test_native_runtime_continuations import _binding

    def arrange(steps):
        steps.insert(0, read("list", "page"))
        if read_after:
            steps.append(read("confirm", "check"))

    gateway, model = setup_group(group, monkeypatch, mode, propose=arrange)
    paths = []
    def inspect(args):
        paths.append(args["path"])
        if args["path"] == "list":
            return {"ok": True, "items": ["first"], "hasMore": True, "nextOffset": 1, "truncated": True}
        return {"path": "Assets/x.mat"}
    gateway._tools["vrcforge_read_text_file"].handler = inspect
    result = run(gateway, group["project"], message="Read one page and make the two materials.")
    if mode == "approval":
        approval_id = result["approval_id"]
        pending = gateway._approvals[approval_id]
        group["owner"].approve(approval_id)
        applied = group["owner"].apply_approved({"approval_id": approval_id})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    assert len(group["apply"]) == len(group["checkpoint"]) == 1
    assert paths == ["list", "manifest"] + (["confirm"] if read_after else [])
    from tests.test_mcp_write_transaction_contract import _gateway
    reopened = _gateway(group["project"].parent)
    snapshot = reopened.runtime_sessions.native_conversation("native-session", binding=_binding(group["project"]))
    saved = json.loads(next(m["content"] for m in snapshot["messages"] if m.get("tool_call_id") == "group"))
    for receipt in (batch_result(model), saved):
        assert receipt["batch"]["committedStepIds"] == ["x", "y"]
        assert receipt["batch"].get("incompleteStepIds") == ["page"], receipt["batch"]
        assert receipt["observations"][0]["stepId"] == "page"
        page, = receipt["observations"][0]["sourceCompleteness"]
        assert page["facts"]["nextOffset"] == 1 and page["facts"]["hasMore"] is True


@pytest.mark.parametrize("confirmed", [False, True])
def test_child_report_cannot_turn_an_unconfirmed_guess_into_a_write_proposal(group, monkeypatch, confirmed):
    from backend.agent.child_results import query_receipt

    def use_finding(steps):
        steps[0].update(tool="vrcforge_read_subagent", arguments={"taskId": "child"})
        steps[1]["arguments"]["steps"][0]["args"]["path"]["pointer"] = "/summary" if confirmed else "/task/summary"

    gateway, model = setup_group(group, monkeypatch, "approval", propose=use_finding)
    finding = query_receipt({"ok": True, "taskId": "child", "status": "completed", "summary": "Assets/x.mat",
                             "plannerEvidence": {"evidenceCoverage": {"sourceIncomplete": not confirmed}}})
    gateway.register_tool("vrcforge_read_subagent", "Read the assigned report.", "read/debug",
                          lambda _: finding, write=False)
    request = run(gateway, group["project"], message="Propose creating both materials.", maxAgenticTurns=2)
    assert bool(request.get("approval_id")) is confirmed
    if confirmed:
        assert len(group["preview"]) == 1
        group["owner"].reject(request["approval_id"])
    else:
        assert not group["preview"] and not gateway._approvals
        assert batch_result(model)["batch"]["notExecuted"] == ["x", "y"]
    assert not group["checkpoint"] and not group["apply"]


@pytest.mark.parametrize("approve", [True, False])
def test_step_progress_is_bound_to_a_real_write_after_independent_preview(group, monkeypatch, approve):
    from dataclasses import replace
    from tests.test_native_operation_projection import DELTA, create_todo

    def add_preview(steps):
        steps.insert(0, {"id": "look", "tool": "unity_execute_transaction",
                         "arguments": {"mode": "preview", "projectPath": str(group["project"]),
                                       "steps": [{"id": "p", "op": "create", "args": {"name": "New"}}]}})
    gateway, _ = setup_group(group, monkeypatch, "approval", propose=add_preview,
                             progressDelta={**DELTA, "stepId": "y"})
    gateway._tools[PREVIEW] = replace(gateway._tools[PREVIEW], handler=lambda _: {"ok": True, "diff": [1]})
    status = create_todo(gateway, group["project"])
    request = run(gateway, group["project"], message="Preview a separate change, then create the materials.")
    approval_id = request["approval_id"]
    assert not group["apply"] and status() == "pending"
    if approve:
        pending = gateway._approvals[approval_id]
        group["owner"].approve(approval_id)
        applied = group["owner"].apply_approved({"approval_id": approval_id})
        gateway.continuations.resume_runtime_task_after_approval(pending, applied)
        assert len(group["apply"]) == 1 and status() == "completed"
    else:
        group["owner"].reject(approval_id)
        assert not group["apply"] and status() == "pending"
