"""Batch approvals use the live transaction owner, with only the Unity boundary simulated."""
from copy import deepcopy
import json
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.approval.policy import saves_scene
from backend.approval.review import AssignmentReview, review_auto_approval
from backend.unity import transaction, scene_authoring
from backend.unity.footprint import created_asset_hashes
from backend.unity.transaction_contract import CORE, NAME, OPERATIONS
from tests.test_followup_write_scope import _active_context
from tests.test_unity_edit_transaction import transaction_service


def writer(step, op, **arguments):
    return {"id": step, "tool": OPERATIONS[op][0], "arguments": arguments}


def materials():
    return [{"id": i, "tool": NAME, "arguments": {"steps": [
        {"id": i, "op": "material", "args": {"path": f"Assets/{i}.mat", "shader": "Standard"}},
    ]}} for i in ("x", "y")]


@pytest.mark.parametrize("grouped", [False, True])
def test_review_keeps_rotation_witness_local_but_retains_user_edits(grouped):
    scene = {"digest": "scene-evidence", "dirty": False, "transformState": "binary-rotation-evidence"}
    edit = {"id": "change", "after": {"values": {"transformState": "requested-value"}}}
    scope = {"memory": {"scene": scene}, "diff": [edit]}
    record = {"targetTool": NAME, "arguments": {"_authoring": {"scope": scope}},
              "preview": {"scope": scope}, "taskContext": {"objective": "Edit the selected field"}}
    if grouped:
        record["taskContext"]["_batchWrites"] = [edit]
        record["preview"]["writeGroup"] = {"writers": [edit]}
    prompts = []
    review_auto_approval(record, lambda text: prompts.append(text) or '{"decision":"manual"}')
    prompt, = prompts
    assert "binary-rotation-evidence" not in prompt
    reviewed = json.loads(prompt.splitlines()[-1])["preview"]["scope"]
    assert reviewed["diff"] == [edit]
    assert reviewed["memory"]["scene"] == {"digest": "scene-evidence", "dirty": False}
    assert scene["transformState"] == "binary-rotation-evidence"


def test_scene_save_uses_the_authoritative_file_scope():
    scope = {"scene": "Assets/R.unity", "existing": ["Assets/R.unity", "Assets/R.unity.meta"]}
    args = {"_authoring": {"scope": scope}}
    assert saves_scene(NAME, args)
    scope["existing"] = ["Assets/Elsewhere.mat"]
    assert not saves_scene(NAME, args)


def explicit(key, *rows):
    return {"id": key, "tool": NAME, "arguments": {"steps": list(rows)}}


def test_compile_exact_arguments_and_typed_output(tmp_path):
    from backend.unity.batch_writes import compile_writes, write_owners
    obj = {"id": "root", "op": "create", "args": {"name": "Node", "primitive": "Sphere"}}
    slot = {"id": "slot", "op": "slot", "args": {
        "target": {"$ref": "root.object"}, "material": {"$from": "m", "pointer": "/material"}}}
    component = {"id": "p", "op": "component", "args": {"target": "existing", "type": "Light"}}
    src = [explicit("first", component),
           explicit("m", {"id": "m", "op": "material", "args": {
               "path": "Assets/Q.mat", "shader": "S", "values": {"Color": {"Tint": [0, 1, 0, 1]}}}}),
           explicit("last", obj, slot)]
    before = deepcopy(src)
    assert compile_writes(src, tmp_path) == {"projectPath": str(tmp_path), "steps": [
        component, {"id": "m", "op": "material", "args": {"path": "Assets/Q.mat", "shader": "S",
                                                                       "values": {"Color": {"Tint": [0, 1, 0, 1]}}}},
        obj, {"id": "slot", "op": "slot", "args": {
            "target": {"$ref": "root.object"}, "material": {"$ref": "m.material"}}},
    ]}
    assert write_owners(src) == {"p": "first", "m": "m", "root": "last", "slot": "last"}
    assert before == src


@pytest.mark.parametrize("reference", [
    {"$ref": "x.material"}, {"$ref": "inner.object"}, {"$ref": "future.object"},
    {"$from": "earlier", "pointer": "/object"}, {"$from": "inner", "pointer": "/object"},
    {"$from": "x", "pointer": "/material/more"},
    {"$from": {"$from": "x", "pointer": "/material"}, "pointer": "/object"},
    {"$from": "x", "pointer": "/material", "$ref": "inner.object"},
])
def test_no_accidental_rebinding_across_explicit_groups(tmp_path, reference):
    from backend.unity.batch_writes import BatchWriteError, compile_writes
    first = explicit("earlier", {"id": "inner", "op": "create", "args": {"name": "Other"}})
    last = explicit("last", {"id": "p", "op": "properties", "args": {
        "edits": [{"target": "component", "values": {"nested": reference}}]}},
        {"id": "future", "op": "create", "args": {"name": "Later"}})
    with pytest.raises(BatchWriteError) as error:
        compile_writes([materials()[0], first, last], tmp_path)
    assert error.value.step_id == "last"
    assert error.value.field == "arguments.steps[0].args.edits[0].values.nested"


def test_deferred_output_cannot_rebind_to_a_different_transactions_child(tmp_path):
    from backend.unity.batch_writes import BatchWriteError, compile_writes

    first = explicit("a", {"id": "b", "op": "create", "args": {"name": "Other"}})
    second = explicit("b", {"id": "c", "op": "create", "args": {"name": "Requested"}})
    last = explicit("use", {"id": "set", "op": "properties", "args": {
        "target": {"$from": "b", "pointer": "/object"}}})
    with pytest.raises(BatchWriteError, match="earlier transaction"):
        compile_writes([first, second, last], tmp_path)


@pytest.mark.parametrize("last, field", [
    (writer("end", "component", globalObjectId="id", componentType="Light"), "tool"),
    (writer("end", "active", globalObjectId="id", active=True), "tool"),
    (writer("end", "create", name="Test", projectPath="elsewhere"), "arguments.projectPath"),
    (writer("end", "create", name="Test"), "tool"),
    (writer("end", "instantiate", name="N", assetPath="Assets/X.prefab"), "tool"),
    (writer("end", "material", materialPath="Assets/M.mat", shaderName={"$from": "x", "pointer": "/material"}),
     "tool"),
    ({"id": "end", "tool": "vrcforge_import_outfit_package", "arguments": {}}, "tool"),
    (explicit("end"), "arguments.steps"),
    (explicit("end", {"id": "y", "op": "create", "args": {"name": "N"}}), "arguments.steps[0].id"),
])
def test_refuse_entire_group(tmp_path, last, field):
    from backend.unity.batch_writes import BatchWriteError, compile_writes
    with pytest.raises(BatchWriteError) as error:
        compile_writes([*materials(), last], tmp_path)
    assert (error.value.step_id, error.value.field) == ("end", field)


def test_capacity_is_not_a_split_point(tmp_path):
    from backend.unity.batch_writes import BatchWriteError, compile_writes
    src = [explicit(str(i), {"id": f"material{i}", "op": "material",
                             "args": {"path": f"Assets/{i}.mat", "shader": "S"}}) for i in range(33)]
    with pytest.raises(BatchWriteError) as error:
        compile_writes(src, tmp_path)
    assert error.value.step_id == "32"
    native = compile_writes(src[:-1], tmp_path)
    assert compile_writes([{"id": "one", "tool": NAME, "arguments": native}], tmp_path) == native
    with pytest.raises(BatchWriteError, match="at most 32"):
        compile_writes([materials()[0], explicit("all", *native["steps"])], tmp_path)


@pytest.fixture
def group(transaction_service, monkeypatch):
    from backend.approval import transaction_recovery
    from backend.unity.batch_writes import compile_writes
    gateway, project = transaction_service
    monkeypatch.setattr(transaction_recovery, "load_unity_mcp_core_connection",
                        lambda root: SimpleNamespace(instance_id="first", project_id="project"))
    owner = gateway.approval_transactions
    steps = materials()
    args = compile_writes(steps, project)
    state = {"preview": [], "checkpoint": [], "apply": [], "review": [], "decision": "allow_auto",
             "source": steps, "args": args, "owner": owner, "project": project, "gateway": gateway,
             "context": {**_active_context(project), "_batchWrites": steps}}

    def preview(params, name, plan):
        assert name == CORE and plan["preview"]
        state["preview"].append(plan)
        diff = [{"id": row["id"], "op": row["op"], "before": {}, "after": row["args"]} for row in plan["steps"]]
        return {"ok": True, "preview": True, "scope": {
            "project": str(project), "existing": [], "directories": [], "objects": {}, "diff": diff,
            "memory": {"assets": {}}, "files": {},
            "absent": [row["args"]["path"] + suffix for row in plan["steps"] for suffix in ("", ".meta")],
        }}

    def checkpoint(root, checkpoint_files):
        assert root == project
        state["checkpoint"].append(checkpoint_files)
        return {"ok": True, "saved": False}

    def apply(name, params, plan):
        assert name == NAME and not plan["preview"]
        current_approved_unity_execution().claim(CORE, plan, project).complete()
        state["apply"].append(plan)
        if "result" in state:
            return state["result"]
        for path in plan["scope"]["absent"]:
            (project / path).write_text("simulated", encoding="utf-8")
        return {"ok": True, "verified": True, "mutationStarted": True, "changed": True,
                "verifiedSteps": [row["id"] for row in plan["steps"]],
                "persistedFiles": created_asset_hashes(project, plan["scope"]["absent"]),
                "stepsCompleted": len(plan["steps"]), "readback": {"changed": True}}

    def review(prompt):
        state["review"].append(json.loads(prompt.splitlines()[-1]))
        if state["decision"] == "manual":
            if state.get("mode") == "roslyn_full_auto":
                return '{"decision":"deny","reason":"The second writer is outside this choice."}'
            return '{"decision":"manual","reason":"The second writer is outside this choice."}'
        if state["decision"] == "unavailable":
            raise TimeoutError("isolated reviewer failure")
        return json.dumps({"decision": state["decision"]})

    def run(mode="roslyn_full_auto", enabled=True):
        state["mode"] = mode
        config = gateway.external_config.ensure_config()
        config.execution_mode = mode
        config.auto_checkpoints_enabled = enabled
        gateway.external_config.save_config(config)
        return owner._execute_write_request(NAME, args, "batch", task_context=state["context"],
                                            assignment_review=AssignmentReview())

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", preview)
    monkeypatch.setattr(transaction.checkpoint_io, "prepare_unity_checkpoint_sync", checkpoint)
    monkeypatch.setattr(scene_authoring, "_invoke", apply)
    owner.auto_approval_reviewer = lambda record: review_auto_approval(record, review)
    state["run"] = run
    return state


@pytest.mark.parametrize("mode", ["auto", "roslyn_full_auto"])
def test_one_review_approval_checkpoint_and_dispatch(group, mode):
    result = group["run"](mode)
    assert result["status"] == "done", result.get("error") or result.get("reason")
    assert len(group["preview"]) == len(group["review"]) == len(group["checkpoint"]) == len(group["apply"]) == 1
    preview = group["review"][0]["preview"]
    assert preview["scope"] == group["apply"][0]["scope"]
    assert "_authoring" not in group["review"][0]["arguments"]
    rows = preview["writeGroup"]["writers"]
    assert [(row["id"], row["tool"], row["arguments"]["path"]) for row in rows] == [
        (step["id"], OPERATIONS["material"][0], step["arguments"]["steps"][0]["args"]["path"])
        for step in group["source"]]
    assert group["checkpoint"][0] == preview["scope"]["absent"]
    assert result["approval"]["checkpoint"]["id"]
    assert len(group["owner"]._ports.state.approvals) == 1


def test_new_work_in_same_turn_needs_one_fresh_review_for_the_whole_group(group):
    from backend.agent.todo_gate_hooks import current_write_scope

    context = group["context"]
    request = context["currentWriteRequest"]
    live = {**request["openWork"][0], "ownerTaskId": context["taskId"]}
    extra = {**live, "progressId": "extra", "instanceId": "new"}
    context["currentWriteRequest"] = current_write_scope(request, context, [live, extra])
    work, = context["currentWriteRequest"]["openWork"]
    assert work["progressId"] == live["progressId"]
    assert work["instanceId"] == live["instanceId"]
    assert all(row.get("progressId") != "extra" for row in context["currentWriteRequest"]["openWork"])
    result = group["run"]()
    assert result["status"] == "done"
    assert len(group["review"]) == len(group["checkpoint"]) == len(group["apply"]) == 1
    assert len(group["owner"]._ports.state.approvals) == 1
    review, = group["review"]
    work, = review["unfinishedAssignment"]["openWork"]
    assert (work["progressId"], work["instanceId"]) == (live["progressId"], live["instanceId"])
    assert all(row.get("progressId") != "extra" for row in review["unfinishedAssignment"]["openWork"])
    assert [w["id"] for w in review["preview"]["writeGroup"]["writers"]] == ["x", "y"]
    assert len(group["apply"]) == len(group["checkpoint"]) == 1


@pytest.mark.parametrize("change", [{"replacesClientTurnId": "edited"}, {"openWork": []},
                                   {"replacesClientTurnId": "edited", "openWork": [
                                       {"progressId": "extra", "instanceId": "new",
                                        "title": "Unrequested task", "status": "in_progress"}]},
                                   {"text": "Only the first choice.", "question": "Which variant?"},
                                   {"text": "First only", "question": "Which variant?", "questionKind": "decision",
                                    "inputId": "question-answer:q", "answerTaskId": "task", "answerAction": "option",
                                    "selectedOptionId": "one", "questionOptions": [{"id": "one", "label": "First only"}]}])
@pytest.mark.parametrize(("mode", "expected_status"), [
    ("roslyn_full_auto", "not_executed"), ("auto", "awaiting_approval"),
])
def test_no_auto_dispatch_for_unselected_or_retired_context(group, change, mode, expected_status):
    group["context"]["currentWriteRequest"].update(change)
    group["decision"] = "manual"
    result = group["run"](mode=mode)
    assert result["status"] == expected_status
    assert len(group["review"]) == 1 and not group["checkpoint"] and not group["apply"]
    if "text" not in change:
        assert "unfinishedAssignment" not in group["review"][0]
    if mode == "roslyn_full_auto":
        assert not result.get("approvalId")
        assert not any(row["status"] == "pending" for row in group["owner"].list_approvals())
        events = [json.loads(line) for line in group["gateway"].audit.path.read_text(encoding="utf-8").splitlines()]
        [scope_check] = [row for row in events if row.get("event") == "write_scope_checked"]
        assert scope_check["permissionMode"] == mode
        assert scope_check["reviewerDecision"] == "deny"
    else:
        group["owner"].reject(result["approvalId"])
        assert group["owner"].apply_approved({"approval_id": result["approvalId"]})["status"] == "denied"
    assert not group["apply"]


@pytest.mark.parametrize("fault", ["disabled", "disallowed", "drift"])
def test_refuse_before_preview_or_write(group, fault):
    if fault == "disallowed":
        group["context"]["skillPolicy"] = {"disallowedTools": [OPERATIONS["material"][0]]}
    if fault == "drift":
        group["source"][1]["arguments"]["steps"][0]["args"]["path"] = "Assets/Other.mat"
    result = group["run"](enabled=fault != "disabled")
    assert result["status"] in {"not_executed", "denied"}
    assert not group["preview"] and not group["review"] and not group["checkpoint"] and not group["apply"]


@pytest.mark.parametrize("fault", ["failure", "stop", "disconnect", "rollback_failed", "drift"])
def test_unconfirmed_recovery_is_never_reported_as_restored(group, fault):
    core = {"ok": False, "error": fault}
    if fault == "drift":
        core.update(mutationStarted=False, failedStep="x")
    elif fault != "disconnect":
        failed = fault == "rollback_failed"
        core.update(mutationStarted=True, failedStep="y", cancelled=fault == "stop",
                    rolledBack=not failed, rollbackErrors=["conflict"] if failed else [],
                    checkpointRecoveryRequired=failed, status="rollback_failed" if failed else "rolled_back")
    group["result"] = core
    result = group["run"]()
    assert len(group["apply"]) == 1
    active = group["gateway"].checkpoint_recovery.list_interrupted_apply_recoveries()
    if fault == "drift":
        assert result["status"] == "not_executed" and active["activeCount"] == 0
    else:
        assert result["status"] in {"unknown", "partial", "rollback_failed"}, result["status"]
        assert active["activeCount"] == 1
        recovery, = group["owner"]._ports.checkpoint.active_apply_recoveries()
        assert "restoreOwner" not in recovery
        assert recovery["checkpointId"] == result["outcome"]["checkpointId"]
        assert result["outcome"]["recoveryId"] == recovery["id"]
        assert result["outcome"]["safeToRetry"] is False
        if fault in {"failure", "stop"}:
            assert result["result"]["coreReportedRolledBack"] and not result["result"]["recoveryVerified"]
            assert result["result"]["failedStep"] == "y"


@pytest.mark.parametrize("revoke_container", [False, True])
def test_revocation_after_human_approval_blocks_before_checkpoint(group, revoke_container):
    from backend.tools.contracts import AgentGatewayError
    from internal_tool_blocks import internal_tool_block_for_name
    owner, gateway = group["owner"], group["gateway"]
    result = group["run"]("approval")
    assert result["status"] == "awaiting_approval" and not group["review"]
    owner.approve(result["approvalId"])
    gateway.runtime_sessions.begin_native_turn(group["context"]["sessionId"], binding="fixture",
                                               turn_id="turn", message="Apply this group")
    block = internal_tool_block_for_name(NAME if revoke_container else group["source"][0]["tool"], "unity")
    gateway.runtime_sessions.unload_internal_tool_block(group["context"]["sessionId"], block)
    with pytest.raises(AgentGatewayError, match="outside active tool scope"):
        owner.apply_approved({"approval_id": result["approvalId"]})
    assert not group["checkpoint"] and not group["apply"]


def test_changed_writer_policy_cannot_reuse_a_review(group, monkeypatch):
    from backend.tools.contracts import AgentGatewayError
    owner = group["owner"]
    result = group["run"]("approval")
    owner.approve(result["approvalId"])
    handler = owner.registered_write_handler(OPERATIONS["material"][0])
    monkeypatch.setattr(handler, "manual_approval_resolver",
                        lambda values, _: "Changed" if values["path"] == "Assets/y.mat" else "")
    with pytest.raises(AgentGatewayError, match="y.tool"):
        owner.apply_approved({"approval_id": result["approvalId"]})
    assert not group["apply"]


def test_pending_group_keeps_read_evidence_and_cannot_use_model_context(group):
    before = [{"stepId": "before", "result": {"verified": True}}]
    group["context"]["_batchReadReceipts"] = before
    group["args"]["_batchWrites"] = [{"tool": "other"}]
    group["decision"] = "manual"
    result = group["run"]()
    assert result["status"] == "not_executed"
    assert not result.get("approvalId")
    assert not any(row["status"] == "pending" for row in group["owner"].list_approvals())
    [review] = group["review"]
    assert review["permissionMode"] == "roslyn_full_auto"
    assert review["userObjective"] == group["context"]["objective"]
    assert not group["apply"]


def test_lost_connection_after_claim_does_not_retry_or_settle(group, monkeypatch):
    def disconnect(name, params, plan):
        current_approved_unity_execution().claim(CORE, plan, group["project"]).complete()
        group["apply"].append(plan)
        raise ConnectionError("lost response")

    monkeypatch.setattr(scene_authoring, "_invoke", disconnect)
    result = group["run"]()
    assert result["status"] in {"unknown", "partial"}
    assert len(group["apply"]) == 1
    active, = group["owner"]._ports.checkpoint.active_apply_recoveries()
    assert active["checkpointId"] == result["outcome"]["checkpointId"]
    assert "restoreOwner" not in active
    assert result["outcome"]["recoveryId"] == active["id"]
    assert result["outcome"]["restoreRequiresApproval"] is True


def test_group_never_substitutes_undo_for_the_checkpoint(group, monkeypatch):
    monkeypatch.setattr(transaction.checkpoint_io, "prepare_unity_checkpoint_sync",
                        lambda *a, **kw: {"ok": True, "checkpointStrategy": "unity_undo"})
    result = group["run"]()
    assert not group["apply"]
    assert result["status"] == "not_executed"


def test_mismatched_preview_blocks_before_review(group, monkeypatch):
    original = transaction.asset_previews._invoke_authoritative_unity_preview

    def changed_scope(*args):
        card = deepcopy(original(*args))
        card["scope"]["diff"][1]["after"]["path"] = "Assets/Other.mat"
        return card

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", changed_scope)
    result = group["run"]()
    assert result["status"] == "not_executed" and "y.arguments" in result["error"]
    assert not group["review"] and not group["checkpoint"] and not group["apply"]


def test_several_explicit_groups_preserve_each_owner_policy_and_once_only_approval(group):
    from backend.unity.batch_writes import compile_writes
    first, second = group["args"]["steps"]
    third = {"id": "z", "op": "material", "args": {"path": "Assets/z.mat", "shader": "Standard"}}
    group["source"][:] = [explicit("ab", first, second), explicit("c", third)]
    group["args"].update(compile_writes(group["source"], group["project"]))
    result = group["run"]()
    assert result["status"] == "done", result.get("error")
    assert len(group["preview"]) == len(group["checkpoint"]) == len(group["apply"]) == len(group["review"]) == 1
    writers = group["review"][0]["preview"]["writeGroup"]["writers"]
    assert [(row["id"], row["sourceStepId"]) for row in writers] == [("x", "ab"), ("y", "ab"), ("z", "c")]
    assert writers[2]["arguments"]["path"] == "Assets/z.mat"


def test_merged_inner_tool_not_authorized_by_outer_transaction(group):
    from backend.unity.batch_writes import compile_writes
    slot = {"id": "assign", "op": "slot", "args": {
        "target": "renderer", "material": {"$from": "y", "pointer": "/material"}}}
    group["source"].append(explicit("use", slot))
    group["args"].update(compile_writes(group["source"], group["project"]))
    group["context"]["skillPolicy"] = {"disallowedTools": [OPERATIONS["slot"][0]]}
    result = group["run"]()
    assert result["status"] in {"denied", "not_executed"} and "assign.tool" in result["error"]
    assert not group["preview"] and not group["review"] and not group["apply"]


def test_read_only_skill_blocks_the_transaction_before_any_preview(group):
    group["context"]["skillPolicy"] = {"permissionMode": "read_only"}
    result = group["run"]()
    assert result["status"] in {"denied", "not_executed"}
    assert not group["preview"] and not group["review"] and not group["checkpoint"] and not group["apply"]


def test_relabelled_inner_operation_cannot_reuse_approval(group):
    from backend.tools.contracts import AgentGatewayError
    row = group["args"]["steps"][1]
    group["source"][1] = explicit("original", row)
    result = group["run"]("approval")
    owner = group["owner"]
    owner.approve(result["approvalId"])
    record = owner._ports.state.approvals[result["approvalId"]]
    record["taskContext"]["_batchWrites"][1]["id"] = "different"
    with pytest.raises(AgentGatewayError, match="y.tool"):
        owner.apply_approved({"approval_id": result["approvalId"]})
    assert not group["checkpoint"] and not group["apply"]
