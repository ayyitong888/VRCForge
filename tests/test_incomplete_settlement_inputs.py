"""Malformed runtime receipts must not settle an open TODO or authorize Core calls."""

import pytest

from backend.tasks.progress import ProgressEvidence
from backend.tools.contracts import AgentGatewayError
from tests.test_todo_dual_gates_and_epoch import (
    RENDERER, SCOPE, apply, attempt, capture, check, progress, read, step,
)
from unity_mcp_tool_contract import (
    CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE, core_tool_contract_blocker,
)


def _damage(receipt, field, invalid, variant):
    if variant == "empty":
        receipt["result"] = {}
    elif variant == "missing":
        del receipt["result"][field]
    else:
        receipt["result"][field] = invalid
    return receipt


def _switch(ref, before, after):
    return step("vrcforge_gesture_manager_set_parameter", ref, {
        "parameterName": "Outfit",
        "managerPath": "Manager",
        "beforeValue": before,
        "afterValue": after,
        "readbackVerified": True,
    }, write=True)


@pytest.mark.parametrize("variant", ["empty", "missing", "malformed"])
@pytest.mark.parametrize(("kind", "history", "field", "invalid"), [
    pytest.param("post_write_readback", lambda: [apply(), read()], "blendshapes",
                 [{"rendererPath": RENDERER, "blendshapeName": "Fit", "currentWeight": "37.5"}],
                 id="write-readback"),
    pytest.param("wardrobe_roundtrip_readback",
                 lambda: [apply(), _switch("away", 2, 3), capture("after-away"),
                          _switch("back", 3, 2), capture("after-back")],
                 "captureId", True, id="wardrobe-roundtrip"),

])
def test_incomplete_receipt_leaves_harness_check_open(progress, kind, history, field, invalid, variant):
    domain, owner, _ = progress
    rule = check(kind)
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [rule]})
    before = domain.find("a", SCOPE)
    steps = history()
    _damage(steps[-1], field, invalid, variant)

    with pytest.raises(AgentGatewayError, match=kind):
        attempt(domain, owner, steps)

    assert domain.find("a", SCOPE) == before


def test_roundtrip_cannot_verify_nonnumeric_parameter_values(progress):
    domain, owner, _ = progress
    domain.update("a", SCOPE, ProgressEvidence(),
                  harness={"harnessChecks": [check("wardrobe_roundtrip_readback")]})
    steps = [apply(), _switch("away", "first", "second"), capture("after-away"),
             _switch("back", "second", "first"), capture("after-back")]
    with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
        attempt(domain, owner, steps)
    assert domain.find("a", SCOPE)["status"] == "in_progress"


@pytest.mark.parametrize("version", [None, "", "   ", "bad", "199.0", False, True, {}, [], 199.0, -1])
def test_invalid_core_contract_always_blocks_normal_calls(version):
    assert core_tool_contract_blocker(version) == (CORE_CONTRACT_UNKNOWN_CAUSE, CORE_CONTRACT_UNKNOWN_MESSAGE)
