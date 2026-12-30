"""Goal and project evidence follow the native call that produced the result."""
from threading import Barrier

import pytest

from backend.unity.transaction_contract import NAME
from general_agent_tools import read_text_file
from tests.test_batch_writes import group
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch, read
from tests.test_native_multi_call_admission import _receipt
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from tests.test_unity_edit_transaction import transaction_service


def _goal(gateway, project, tool, arguments, expected):
    gateway.goal.create_agent_goal({
        "chatId": "owner", "sessionId": "native-session", "projectRoot": str(project),
        "sourceMessageId": "request", "title": "Check the result",
        "acceptanceChecks": [{"kind": "readback", "tool": tool, "arguments": arguments, "result": expected}],
    })


def _assert_accepted(gateway, project, **selector):
    saved, = gateway.goal.project_goals().values()
    handoff, = gateway.goal.handoff_acceptances("native-session", str(project))
    assert (saved["acceptanceReceipts"], handoff["receiptIds"]) == ({"0": "proof"}, ["proof"])
    if selector:
        assert saved["acceptanceReceiptSteps"] == {"0": selector}
        assert handoff["receiptSteps"] == [{"receiptId": "proof", **selector}]
    else:
        assert "acceptanceReceiptSteps" not in saved and "receiptSteps" not in handoff


@pytest.mark.parametrize("batched", [False, True])
def test_only_second_call_meets_file_readback(tmp_path, batched):
    tool = "vrcforge_read_text_file"
    other, actual = tmp_path / "other.txt", tmp_path / "actual.txt"
    other.write_text("unrelated", encoding="utf-8")
    actual.write_text("verified", encoding="utf-8")
    target = {"path": str(actual)}
    proof = (batch(read(str(other)), read(str(actual), "verify"), call_id="proof")
             if batched else call("proof", tool, target))
    gateway, _, _ = setup_gateway(tmp_path, [
        _receipt(call("lead", tool, {"path": str(other)}), proof), finish,
    ])
    gateway.register_tool(tool, "Read a local file.", "read/debug",
                          lambda p: read_text_file(p["path"], allowed_roots=[tmp_path]), effect="read")
    _goal(gateway, tmp_path, tool, target, {"text": "verified"})
    run(gateway, tmp_path, chatId="owner")
    _assert_accepted(gateway, tmp_path, **({"stepId": "verify"} if batched else {}))


@pytest.mark.parametrize("batched", [False, True])
def test_parallel_project_reads_retain_original_ids_without_a_goal(tmp_path, batched):
    tool = "vrcforge_get_asset_info"
    paths = [{"assetPath": f"Assets/{name}.prefab"} for name in ("Other", "Actual")]
    proof_id = "proof/read/7"  # A provider ID is opaque even when it resembles a buffer key.
    if batched:
        proof = batch(*({"tool": tool, "arguments": args} for args in paths), call_id=proof_id)
        lead = call("lead", "vrcforge_read_text_file", {"path": "other.txt"})
    else:
        lead, proof = call("lead", tool, paths[0]), call(proof_id, tool, paths[1])
    gateway, _, _ = setup_gateway(tmp_path, [_receipt(lead, proof), finish])
    pair = Barrier(2)

    def inspect(args):
        pair.wait(3)
        return {"ok": True, "assetPath": args["assetPath"]}

    gateway.register_tool(tool, "Read asset info.", "read/debug", inspect, effect="read")
    result = run(gateway, tmp_path)
    owners = [(s["receiptId"], s.get("stepId")) for s in result["steps"] if s["tool"] == tool]
    assert owners == ([(proof_id, "1"), (proof_id, "2")] if batched else [("lead", None), (proof_id, None)])


def test_one_approved_transaction_preserves_all_source_steps(group, monkeypatch):
    gateway, model = setup_group(group, monkeypatch, "auto", call_id="proof")
    lead = call("lead", "vrcforge_read_text_file", {"path": "other.txt"})
    model.replies = iter([_receipt(lead, next(model.replies)), finish])
    project = group["project"]
    _goal(gateway, project, NAME, {"projectPath": str(project)}, {"verified": True})
    result = run(gateway, project, chatId="owner", message="Create both materials as proposed.")
    assert len(group["apply"]) == 1
    _assert_accepted(gateway, project, stepIds=["x", "y"])
    step, = [s for s in result["steps"] if s["tool"] == NAME]
    assert (step["receiptId"], step["stepIds"]) == ("proof", ["x", "y"])
