from test_external_mcp_apply_recovery import _gateway, _project, _prepared

from backend.tools.contracts import AgentGatewayError


def test_prior_recovery_stays_discoverable_while_independent_write_proceeds(tmp_path):
    gateway = _gateway(tmp_path)
    project = _project(tmp_path)
    service = gateway.approval_transactions
    recovery = service._start_apply_recovery(
        {"id": "prior", "targetTool": "vrcforge_refresh_unity_asset_database"},
        {"projectRoot": str(project)},
        {"ok": True, "id": "prior-checkpoint", "projectRoot": str(project)},
    )
    target = project / "Assets" / "independent.txt"

    def write_independent(_arguments):
        target.write_bytes(b"verified")
        return {"ok": True, "status": "done", "persistenceState": "persisted",
                "readback": {"text": target.read_text(encoding="utf-8")}}

    name = "vrcforge_test_unrelated_write"
    service.register_write_handler(name, "Independent fixture write.", "medium", write_independent,
                                   pre_write_checkpoint_required=False)
    result = service.execute_prepared_external_mcp_write(_prepared(service, name, project))
    assert result["status"] == "done"
    assert result["outcome"]["readback"] == {"text": "verified"}
    assert target.read_bytes() == b"verified"

    recoveries = gateway.checkpoint_recovery.list_interrupted_apply_recoveries(
        {"projectRoot": str(project), "includeResolved": False})
    assert recoveries["blockingWrites"] is False and recoveries["activeCount"] == 1
    assert [row["id"] for row in recoveries["recoveries"]] == [recovery["id"]]
    preview = gateway.checkpoint_recovery.preview_interrupted_apply_recovery(
        {"projectRoot": str(project), "recoveryId": recovery["id"]})
    assert preview["recovery"]["status"] == "applying"
    assert preview["restoreRequest"]["arguments"] == {
        "checkpointId": "prior-checkpoint", "recoveryId": recovery["id"], "preview": False,
    }


def test_unrelated_transaction_error_does_not_invent_recovery(tmp_path):
    gateway = _gateway(tmp_path)
    result = gateway._external_mcp_no_write_error("vrcforge_test", "transaction_start", AgentGatewayError("Other write active", status_code=409))
    assert "blockingRecoveries" not in result
    assert "recoveryDiscovery" not in result
