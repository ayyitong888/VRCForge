import pytest

from agent_task_loop import AgentTaskLoop
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call


@pytest.mark.parametrize("alternative", [{}, {"boneIndex": 178}, {"componentIndex": 1},
                                          {"targetBonePath": "Avatar/Hips/Other"}])
def test_rejected_property_proposal_does_not_block_verified_alternative(tmp_path, alternative):
    project = str(tmp_path / "UnityProject")
    target = {"projectPath": project, "gameObjectPath": "Avatar/Tail"}
    property_args = {**target, "componentType": "UnityEngine.SkinnedMeshRenderer",
                     "serializedPropertyPath": "m_Bones.Array.data[177]", "value": "Avatar/Hips/Tail"}
    remap_args = {**target, "componentIndex": 0, "boneIndex": 177,
                  "expectedCurrentBonePath": "Donor/Hips/Tail", "targetBonePath": "Avatar/Hips/Tail",
                  "expectedMeshName": "Tail", "preview": False, **alternative}
    failed = {"ok": False, "status": "not_executed", "error": "Serialized property path was rejected.",
              "mutationStarted": False, "committed": False, "checkpointRecoveryRequired": False}
    success = {"ok": True, "status": "done", "mutationStarted": True, "committed": True,
               "readbackVerified": True, "persistenceState": "in_memory",
               "readback": {"gameObjectPath": target["gameObjectPath"], "targetBonePath": remap_args["targetBonePath"]}}
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [
        call("generic", "vrcforge_set_property", property_args),
        call("specific", "vrcforge_remap_skinned_mesh_bone", remap_args),
        call("report", "vrcforge_runtime_action", {"action": "reply", "reply": "Tail rebound.",
                                                  "completion_claim": {"satisfied": True}}),
    ])
    for tool, receipt in (("vrcforge_set_property", failed), ("vrcforge_remap_skinned_mesh_bone", success)):
        def handler(_args, receipt=receipt):
            return receipt
        gateway.register_tool(tool, "When to use: bind. When NOT to use: inspect.", "write/fixture", handler, write=True)
        gateway.approval_transactions.register_write_handler(tool, "Bind a component.", "medium", handler)
    _set_mode(gateway, "roslyn_full_auto")
    result = gateway.runtime_message({"message": "Bind the tail.", "sessionId": "tail", "projectRoot": project,
                                      "maxAgenticTurns": 5})
    assert [s["outcome"]["status"] for s in result["steps"]] == ["not_executed", "done"]
    if alternative:
        assert result["plan"]["nextStep"] == "tool_failed"
        assert gateway.runtime_sessions.pending_obligations("tail")
    else:
        assert result["plan"]["nextStep"] == "done", result["plan"].get("businessStatus")
        assert gateway.runtime_sessions.pending_obligations("tail") == []


@pytest.mark.parametrize("status", ["failed", "unknown", "partial"])
def test_verified_assignment_cannot_resolve_an_earlier_execution_risk(status):
    loop = AgentTaskLoop("Bind the renderer")
    args = {"projectPath": "project", "gameObjectPath": "Avatar", "boneIndex": 1,
            "targetBonePath": "Avatar/Bone"}
    for action_id, outcome in [
        ("uncertain", {"status": status, "mutationStarted": True, "checkpointRecoveryRequired": True}),
        ("verified", {"status": "done", "verification": {"state": "passed", "checks": []}}),
    ]:
        loop.record_action(kind="write", tool="vrcforge_remap_skinned_mesh_bone", arguments=args,
                           action_id=action_id, raw_result=outcome, outcome=outcome)
    assert loop.action_blocks_completion("uncertain")


@pytest.mark.parametrize("observed", ["done", "not_executed"])
def test_reconciled_transport_error_uses_only_its_own_execution_readback(observed):
    loop = AgentTaskLoop("Bind two slots")
    tool = "vrcforge_remap_skinned_mesh_bone"
    for execution in ("first", "second"):
        loop.record_action(kind="write", tool=tool, arguments={}, raw_result={}, action_id=execution,
                           outcome={"status": "unknown", "executionId": execution})
    resolved = loop.reconcile_write_notice({
        "status": observed, "autoReconcileStatus": observed, "executionId": "first",
        "targetTool": tool, "readback": {"currentBonePath": "Avatar/Bone"}, "what": "Slot read back.",
    })
    assert resolved and resolved[0] == "first" and resolved[1]["status"] == observed
    assert loop.action_blocks_completion("second")
    assert loop.action_blocks_completion("first") == (observed == "not_executed")
