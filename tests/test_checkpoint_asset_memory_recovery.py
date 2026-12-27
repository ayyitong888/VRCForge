"""Production checkpoint service and registered pre-write preparation, with Core I/O replaced."""
from backend.unity import checkpoint_footprint, checkpoint_io

from backend.unity import animation
import pytest
from test_agent_checkpoint_recovery_service import _gateway


@pytest.mark.parametrize("mode", ["verified", "missing", "mismatch", "legacy"])
def test_zero_disk_diff_needs_exact_asset_reload_receipt(tmp_path, monkeypatch, mode):
    gateway = _gateway(tmp_path)
    service = gateway.checkpoint_recovery
    baseline = [{"assetPath": "Assets/Menu.asset", "assetGuid": "a" * 32, "serializedState": {"name": "Menu"}}]
    menu = tmp_path / baseline[0]["assetPath"]
    menu.parent.mkdir()
    menu.write_bytes(b"Menu")
    checkpoint = service._create_archive_checkpoint(tmp_path, {
        "id": "memory", "projectRoot": str(tmp_path), "targetTool": "vrcforge_manage_expression_menu",
        "unityPrepare": {} if mode == "legacy" else {"assetBaselineRequired": True, "assetBaseline": baseline},
    })
    cls = type(service)
    monkeypatch.setattr(cls, "_load_checkpoint", lambda *_: checkpoint)
    monkeypatch.setattr(cls, "_checkpoint_available", lambda *_: {"ok": True})
    monkeypatch.setattr(cls, "_restore_archive_checkpoint", lambda *_: {"ok": True, "restoredFiles": [], "deletedFiles": []})
    monkeypatch.setattr(cls, "_cleanup_checkpoint_restore_unity_caches", lambda *_: {})
    monkeypatch.setattr(cls, "_build_checkpoint_rollback_coverage_audit", lambda *a, **kw: {"ok": True})
    service.checkpoint_restore_prepare_handler = lambda _, *, checkpoint_files=None: {"ok": True, "scenes": []}
    seen = []
    def reload(_, context):
        seen.append(context)
        if mode == "missing": return {"ok": True}
        return {"ok": True, "assetBaselineVerified": True, "assetReadback": [
            {"assetPath": "Assets/Other.asset" if mode == "mismatch" else "Assets/Menu.asset",
             "assetGuid": "a" * 32, "verified": True}]}
    service.checkpoint_restore_handler = reload
    resolved = []
    monkeypatch.setattr(type(gateway.approval_transactions), "_resolve_apply_recoveries_for_checkpoint",
                        lambda *a, **kw: resolved.append(True) or [])
    from backend.host import composition as server
    from backend.approval.transactions import _domain_write_receipt
    from agent_tool_result_contract import normalize_agent_tool_result
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    server.register_agent_gateway_tools()
    registered = gateway._write_handlers["vrcforge_restore_checkpoint"]
    result = registered.handler({"checkpointId": "memory", "preview": False})
    receipt = _domain_write_receipt({"result": result})
    outcome = normalize_agent_tool_result({"ok": result["ok"], "result": result}, write=True, fallback_summary="Checkpoint restore")
    if mode == "verified":
        assert receipt.get("verified") is True
        assert receipt.get("commitState") == "committed"
        assert outcome["committed"] is True
        assert outcome.get("recovery") in (None, False)
    else:
        assert receipt.get("verified") is not True
        assert outcome.get("commitState") not in {"committed", "no_change"}
    assert result["ok"] is (mode == "verified")
    assert bool(resolved) is (mode == "verified")
    if mode != "legacy": assert seen[0]["assetBaseline"] == baseline
    if mode != "verified": assert result["checkpointRecoveryRequired"] is True


def test_registered_menu_checkpoint_uses_preview_exact_paths(tmp_path, monkeypatch):
    from backend.host import composition as server
    handler = server.AGENT_GATEWAY._write_handlers["vrcforge_manage_expression_menu"]
    assert handler.checkpoint_prepare_handler is checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync
    seen = []
    monkeypatch.setattr(animation, "manage_expression_menu_sync", lambda arguments, preview: {
        "ok": True, "plan": {"checkpointAssetPaths": ["Assets/ExactSubmenu.asset"]}})
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda root, paths, *, checkpoint_files: seen.append((paths, checkpoint_files)) or {"ok": True, "assetBaseline": [{"assetPath": "Assets/ExactSubmenu.asset"}]})
    result = handler.checkpoint_prepare_handler(tmp_path, {"_checkpointTargetTool": "vrcforge_manage_expression_menu", "menuPath": "logical/name"})
    assert seen == [(["Assets/ExactSubmenu.asset"], ["Assets/ExactSubmenu.asset"])]
    assert result["assetBaselineRequired"] is True


def test_menu_checkpoint_refuses_missing_preview_footprint(tmp_path, monkeypatch):
    from backend.host import composition as server
    monkeypatch.setattr(animation, "manage_expression_menu_sync", lambda *a, **kw: {"ok": True, "plan": {"rootMenuPath": "Assets/Root.asset"}})
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda *a: pytest.fail("must not guess the target from root or logical path"))
    assert checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, {"_checkpointTargetTool": "vrcforge_manage_expression_menu"})["ok"] is False

@pytest.mark.parametrize("reload_ok", [True, False])
def test_archive_restore_without_asset_baseline_reports_its_settlement(tmp_path, monkeypatch, reload_ok):
    from agent_tool_result_contract import normalize_agent_tool_result

    gateway = _gateway(tmp_path)
    service = gateway.checkpoint_recovery
    project = tmp_path / "project"
    assets = project / "Assets"
    assets.mkdir(parents=True)
    (assets / "Keep.txt").write_bytes(b"before")
    checkpoint = service._create_archive_checkpoint(project, {
        "id": "remove-temp", "createdAt": "2026-09-01T00:00:00Z", "projectRoot": str(project), "targetTool": "vrcforge_duplicate_project_asset",
    })
    assert checkpoint["ok"], checkpoint
    extra = [assets / "Temporary.mat", assets / "Temporary.mat.meta"]
    for path in extra:
        path.write_text("created after checkpoint", encoding="utf-8")
    service.checkpoint_restore_prepare_handler = lambda _, **kwargs: {"ok": True, "scenes": []}
    service.checkpoint_restore_handler = lambda *_: {"ok": reload_ok}
    from backend.host import composition as server
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    server.register_agent_gateway_tools()
    handler = gateway._write_handlers["vrcforge_restore_checkpoint"].handler
    result = handler({"checkpointId": checkpoint["id"], "preview": False})
    outcome = normalize_agent_tool_result({"ok": result["ok"], "result": result}, write=True, fallback_summary="Checkpoint restore")
    assert (assets / "Keep.txt").read_bytes() == b"before"
    assert all(not path.exists() for path in extra), result
    assert result["deletedFiles"] == ["Assets/Temporary.mat", "Assets/Temporary.mat.meta"]
    if reload_ok:
        assert outcome["status"] == "pending"
        assert outcome["next"] and not outcome.get("persistedReadback")
        assert outcome["committed"] is True
        assert result["commitState"] == "committed"
        assert outcome["verification"]["state"] != "verified"
        assert not outcome.get("recovery", {}).get("required")
    else:
        assert outcome["status"] == "rollback_failed"
        assert outcome["mutationStarted"] is True
        assert result["partialRestore"] and result["commitState"] == "partial"
        assert outcome["checkpointRecoveryRequired"] is True
