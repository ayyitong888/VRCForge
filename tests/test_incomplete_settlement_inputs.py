"""Malformed runtime receipts must not settle an open TODO or authorize Core calls."""

import pytest

from backend.tasks.progress import ProgressEvidence
from backend.tools.contracts import AgentGatewayError
from tests.test_todo_dual_gates_and_epoch import AVATAR, SCOPE, progress
from unity_mcp_tool_contract import (
    CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE, core_tool_contract_blocker,
)


@pytest.mark.parametrize("observed", [{}, {"avatarPath": AVATAR}, {"readbackVerified": False},
                                      {"readbackVerified": "true"}, {"readbackVerified": 1}])
def test_explicit_readback_check_stays_open_without_a_matching_receipt(progress, observed):
    domain, owner, _ = progress
    rule = {"tool": "vrcforge_gesture_manager_set_parameter", "arguments": {"avatarPath": AVATAR},
            "result": {"readbackVerified": True}}
    domain.update("a", {**SCOPE, "completionChecks": [rule]}, ProgressEvidence())
    domain.advance(*SCOPE.values(), [{**rule, "id": "switch", "result": observed}])
    assert not domain.find("a", SCOPE)["completionEvidence"]
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        owner.update("a", {**SCOPE, "status": "completed"})


@pytest.mark.parametrize("version", [None, "", "   ", "bad", "199.0", False, True, {}, [], 199.0, -1])
def test_invalid_core_contract_always_blocks_normal_calls(version):
    assert core_tool_contract_blocker(version) == (CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE)
