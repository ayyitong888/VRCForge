import pytest

from agent_task_loop import AgentTaskLoop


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
