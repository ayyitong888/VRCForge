from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    prepared_call,
    prepared_evidence,
)
from approved_unity_execution import (
    bind_approved_unity_execution,
    create_approved_unity_execution_plan,
    current_approved_unity_execution,
)
from test_avatar_tuning_state_service import _prepared_service


def _arguments() -> dict:
    return {
        "avatar": "Avatar/Path",
        "adjustments": [
            {
                "renderer_path": "Face",
                "blendshape_name": "Smile",
                "target_weight": 50,
                "previous_weight": 1,
            }
        ],
    }


def test_manual_owner_freezes_live_weight_without_second_export(tmp_path: Path) -> None:
    service, _stores, undo, live = _prepared_service(tmp_path)
    prepared, _preview = service.prepare_manual_apply(_arguments(), None)

    assert build_prepared_execution_plan(prepared) == [
        (
            "vrc_apply_blendshapes",
            {
                "avatarPath": "Avatar/Path",
                "adjustments": [
                    {
                        "rendererPath": "Face",
                        "blendshapeName": "Smile",
                        "targetWeight": 50.0,
                        "expectedWeight": 10.0,
                    }
                ],
                "saveAssets": True,
            },
        )
    ]
    assert prepared_evidence(prepared)["undoItems"][0]["targetWeight"] == 10.0

    live["weight"] = 11.0
    service.execute_manual_apply(prepared)
    assert live["context_calls"] == 1
    assert len(live["unity_calls"]) == 1
    undo_items, _undo_evidence = undo.capture("Avatar/Path")
    assert undo_items[0]["targetWeight"] == 10.0


def test_manual_owner_verifies_in_fresh_read_context_after_approved_write(
    tmp_path: Path,
) -> None:
    service, stores, undo, live = _prepared_service(tmp_path)
    prepared, _preview = service.prepare_manual_apply(_arguments(), None)

    def verify(_context, changes):
        # This models the live export verifier: it cannot use the one-use
        # approved write capability, but it can read independently after the
        # service switches to its fresh context.
        assert current_approved_unity_execution() is None
        return [{**change, "verified": True, "verificationStatus": "verified"} for change in changes]

    service = type(service)(
        stores=stores,
        undo=undo,
        ports=replace(service._ports, verify_live_changes=verify),
    )
    plan = create_approved_unity_execution_plan(
        {
            "lane": "approved_write",
            "approvalId": "approval-test",
            "checkpointId": "checkpoint-test",
            "projectRoot": str(tmp_path),
            "targetTool": "vrcforge_apply_blendshapes",
        },
        [
            ("vrc_apply_blendshapes", prepared_call(prepared)[1]),
        ],
    )

    with bind_approved_unity_execution(plan):
        result = service.execute_manual_apply(prepared)
        assert current_approved_unity_execution() is plan

    assert result["verifiedChanges"][0]["verified"] is True
    assert result["verifiedChanges"][0]["verificationStatus"] == "verified"
    assert len(live["unity_calls"]) == 1
    assert plan.consumed is False


def test_manual_owner_rejects_reserved_and_mock_input(tmp_path: Path) -> None:
    service, _stores, _undo, live = _prepared_service(tmp_path)
    with pytest.raises(RuntimeError, match="reserved"):
        service.prepare_manual_apply(
            {**_arguments(), PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: {}},
            None,
        )
    live["mock"] = True
    with pytest.raises(RuntimeError, match="preview-only"):
        service.prepare_manual_apply(_arguments(), None)


def test_undo_owner_keeps_stack_on_fake_unity_failure_then_consumes(tmp_path: Path) -> None:
    service, _stores, undo, live = _prepared_service(tmp_path)
    applied, _preview = service.prepare_manual_apply(_arguments(), None)
    service.execute_manual_apply(applied)
    undo_prepared, _preview = service.prepare_manual_undo(
        {"avatar_path": "Avatar/Path"},
        None,
    )

    live["unity_error"] = "Core failed"
    with pytest.raises(RuntimeError, match="Core failed"):
        service.execute_manual_undo(undo_prepared)
    assert undo.depth("Avatar/Path") == 1

    live["unity_error"] = None
    result = service.execute_manual_undo(undo_prepared)
    assert result["undoDepth"] == 0
    assert undo.depth("Avatar/Path") == 0


@pytest.mark.parametrize("mode", ["verified", "mismatch", "rolled_back"])
def test_manual_batch_one_call_reports_each_key_and_recovery(tmp_path, mode):
    service, _, _, live = _prepared_service(tmp_path)
    args = _arguments()
    args["adjustments"].extend([
        {"renderer_path": "Face", "blendshape_name": "Blink", "target_weight": 65},
        {"renderer_path": "Face", "blendshape_name": "Missing", "target_weight": 25},
    ])
    prepared, _ = service.prepare_manual_apply(args, None)
    tool, request = prepared_call(prepared)
    rows = request["adjustments"]
    assert [row["blendshapeName"] for row in rows] == ["Smile", "Blink"]
    reads = []

    def verify(context, changes):
        reads.append(changes)
        return [{**row, "verified": mode == "verified" or i == 0,
                 "actualWeight": row["targetWeight"] if mode == "verified" or i == 0 else 42}
                for i, row in enumerate(changes)]

    service._ports = replace(service._ports, verify_live_changes=verify)
    if mode == "rolled_back":
        data = {"commitState": "rolled_back", "committed": False, "restored": True,
                "adjustmentResults": [
                    {**rows[0], "actualWeight": 50, "currentWeight": 10, "verificationStatus": "verified"},
                    {**rows[1], "actualWeight": 42, "currentWeight": 20, "verificationStatus": "mismatch"}]}
        live["unity_result"] = {"payload": {"isError": True, "structuredContent": {"success": False, "data": data}}}
    result = service.execute_manual_apply(prepared)
    assert [(name, call) for _, name, call in live["unity_calls"]] == [(tool, request)]
    from backend.host.composition import AGENT_GATEWAY
    external = AGENT_GATEWAY._external_mcp_write_result("vrcforge_apply_blendshapes", {
        "status": "done" if mode == "verified" else "rolled_back" if mode == "rolled_back" else "partial",
        "result": result,
    })
    field = "adjustmentResults" if mode == "rolled_back" else "verifiedChanges"
    assert external["result"][field] == result[field]
    assert external["result"]["skippedAdjustments"] == result["skippedAdjustments"]
    assert result["ok"] is (mode == "verified")
    assert [r["blendshapeName"] for r in result["skippedAdjustments"]] == ["Missing"]
    if mode == "rolled_back":
        assert not reads and result["committed"] is False and result["restored"] is True
        assert result["adjustmentResults"] == data["adjustmentResults"]
    else:
        assert len(reads) == 1
        assert [r["verified"] for r in result["verifiedChanges"]] == [True, mode == "verified"]
        if mode == "mismatch":
            assert result["committed"] is True and result["readbackVerified"] is False
