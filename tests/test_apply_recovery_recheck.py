from functools import partial
import json
from types import SimpleNamespace
from hashlib import sha256

import pytest

from backend.common import values as backend_values
from backend.reflection.scheduler import memory_review_background_blocker
from backend.host import composition as server
from apply_recovery_recheck import probe_recovery_recheck
from fastapi.testclient import TestClient
from tests.test_phase1_7_interrupted_recovery_settlement import _make_gateway, _make_project


SCENE = "Assets/Example.unity"
ATTACHMENT = "Packages/com.example/Runtime/A.cs"
SCENE_GUID = "a" * 32
ATTACHMENT_GUID = "b" * 32
HASH = "c" * 64


def asset(path, guid, *, dirty=False, file_identity=HASH):
    return {"ok": True, "assetPath": path, "guid": guid, "recoveryEvidence": {
        "diskReadable": True, "diskGuid": guid, "dirty": dirty, "bytes": 42,
        "sha256": HASH, "metaSha256": HASH, "fileIdentity": file_identity, "metaIdentity": HASH,
    }}


def recovery_record(project, *, full_scope=True):
    return {
        "id": "recovery-1", "createdAt": "2026-01-01T00:00:00+00:00",
        "projectRoot": str(project), "targetTool": "vrcforge_save_new_scene",
        "status": "partial", "resolution": "write_partial_failure", "needsUserAttention": True,
        "error": "The original write did not verify an asset.",
        "affectedTargets": [SCENE], "unverifiedTargets": [ATTACHMENT],
        "resultSummary": {"saved": True, "oldProof": "keep"},
        "sceneSaveEvidence": {"path": SCENE, "guid": SCENE_GUID, "fileIdentity": HASH, "metaIdentity": HASH},
        "readbackHint": {"sceneSaveAssetGuids": [ATTACHMENT_GUID]} if full_scope else {},
    }


@pytest.mark.parametrize("full_scope,dirty,different_scene,expected", [
    (True, False, False, "verified"),
    (False, False, False, "unverified"),
    (True, True, False, "unverified"),
    (True, False, True, "unverified"),
])
def test_scene_recheck_verifies_every_approved_asset(tmp_path, full_scope, dirty, different_scene, expected):
    calls = []

    def read(args):
        calls.append(args)
        return (asset(SCENE, SCENE_GUID, file_identity="d" * 64 if different_scene else HASH)
                if args.get("assetPath") == SCENE else asset(ATTACHMENT, ATTACHMENT_GUID, dirty=dirty))

    result = probe_recovery_recheck(
        recovery_record(tmp_path, full_scope=full_scope), read_asset=read, read_archive=None,
    )
    assert result["status"] == expected and len(result["evidence"]["targets"]) == 2
    assert all(row["projectPath"] == str(tmp_path) and row["includeRecoveryEvidence"] is True for row in calls)
    assert result["evidence"]["scopeComplete"] == full_scope


def test_checkpoint_fallback_requires_and_reads_the_full_exact_asset_scope(tmp_path):
    path = "Assets/Main.asset"
    side_effect = "Assets/Dependent.asset"
    recovery = {"affectedTargets": [path], "projectRoot": str(tmp_path), "checkpointId": "checkpoint"}
    calls = []
    archive = {"ok": True, "checkpointId": "checkpoint", "archivedDigests": {
        item: HASH for item in (path, path + ".meta", side_effect, side_effect + ".meta")
    }}

    def read(args):
        calls.append(args["assetPath"])
        return asset(args["assetPath"], "d" * 32, dirty=args["assetPath"] == side_effect)

    result = probe_recovery_recheck(recovery, read_asset=read, read_archive=lambda _: archive)
    assert result["status"] == "unverified" and result["evidence"]["scopeComplete"] is True
    assert set(calls) == {path, side_effect}
    verified = probe_recovery_recheck(recovery, read_asset=lambda args: asset(args["assetPath"], "d" * 32),
                                      read_archive=lambda _: archive)
    assert verified["status"] == "verified"
    archive["archivedDigests"][side_effect] = "e" * 64
    result = probe_recovery_recheck(recovery, read_asset=lambda args: asset(args["assetPath"], "d" * 32),
                                    read_archive=lambda _: archive)
    assert result["status"] == "unverified"
    assert [row["path"] for row in result["evidence"]["targets"] if not row["verified"]] == [side_effect]


def test_checkpoint_recheck_reads_the_original_archive_bytes(tmp_path):
    project = _make_project(tmp_path)
    owner = _make_gateway(tmp_path).checkpoint_recovery
    files = {"Assets/Main.asset": b"original data", "Assets/Main.asset.meta": b"original meta"}
    for path, content in files.items():
        (project / path).write_bytes(content)
    checkpoint = owner._create_archive_checkpoint(
        project, {"id": "test-archive", "projectRoot": str(project), "targetTool": "fixture",
                  "createdAt": "2026-01-01T00:00:00+00:00"}, exact_files=list(files),
    )
    assert checkpoint["ok"]
    (project / "Assets/Main.asset").write_bytes(b"changed data")
    scope = owner.read_recheck_archive_scope({"checkpointId": checkpoint["id"], "projectRoot": str(project)})
    assert scope["ok"] and scope["archivedDigests"] == {path: sha256(data).hexdigest() for path, data in files.items()}
    assert (project / "Assets/Main.asset").read_bytes() == b"changed data"


@pytest.mark.parametrize("historical_status", ["partial", "unknown"])
def test_app_route_persists_each_recheck_without_rewriting_scene_save_history(tmp_path, monkeypatch, historical_status):
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    owner = gateway.checkpoint_recovery
    recovery = {**recovery_record(project), "status": historical_status}
    owner._append_apply_recovery_entry(recovery)
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    blocker = partial(
        memory_review_background_blocker,
        backend_owner_lease=SimpleNamespace(owned=True),
        approval_transactions=gateway.approval_transactions, checkpoint_recovery=owner,
        desktop=gateway.desktop, runtime_lane_budget=SimpleNamespace(snapshot=lambda: {"interactive": 0}),
        runtime_sessions=gateway.runtime_sessions,
    )
    monkeypatch.setattr("backend.application.recoveries.build_agent_connection_request", lambda params: params)
    bindings = server.RECHECK_INTERRUPTED_APPLY_RECOVERY.keywords
    monkeypatch.setitem(bindings, "load_settings", lambda params: params)
    monkeypatch.setitem(bindings, "approval_transactions", gateway.approval_transactions)
    monkeypatch.setitem(bindings, "read_archive", owner.read_recheck_archive_scope)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda result: result.payload["data"])
    calls = []
    asset_dirty = True

    def invoke(settings, tool, params, **_):
        assert settings["projectPath"] == str(project) and tool == "vrc_get_asset_info"
        calls.append(params)
        answer = (asset(SCENE, SCENE_GUID) if params.get("assetPath") == SCENE
                  else asset(ATTACHMENT, ATTACHMENT_GUID, dirty=asset_dirty))
        return SimpleNamespace(exit_code=0, payload={"data": answer})

    monkeypatch.setattr("backend.application.recoveries.invoke_unity_mcp", invoke)
    client = TestClient(server.app)
    def recheck():
        response = client.post(f"/api/app/recoveries/{recovery['id']}/recheck")
        assert response.status_code == 200, response.text
        return response.json()

    first = recheck()
    assert first["settled"] is False and first["recheck"]["status"] == "unverified"
    assert owner._active_apply_recoveries()[0]["lastRecheck"] == first["recheck"]
    assert blocker() == "active_project_recovery"
    asset_dirty = False
    second = recheck()
    assert second["settled"] is False and second["recheck"]["status"] == "verified"
    assert len(calls) == 4
    row = owner._active_apply_recoveries()[0]
    assert row["resultSummary"] == recovery["resultSummary"]
    assert row["createdAt"] == recovery["createdAt"]
    assert row["status"] == historical_status and row["error"] == recovery["error"]
    assert row["unverifiedTargets"] == recovery["unverifiedTargets"]
    assert row["lastRecheck"] == second["recheck"] and row["needsUserAttention"] is False
    assert blocker() == ""
    log_entries = [
        json.loads(line)
        for line in owner.apply_recovery_log_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len([entry for entry in log_entries if "lastRecheck" in entry]) == 2

    owner.dismiss_apply_recovery_reminder(recovery["id"])
    asset_dirty = True
    third = recheck()
    assert third["recheck"]["status"] == "unverified"
    row = owner._active_apply_recoveries()[0]
    assert row["reminderDismissed"] is True and row["needsUserAttention"] is False
    assert row["status"] == historical_status and row["error"] == recovery["error"]
    assert blocker() == "active_project_recovery"


def test_recheck_does_not_reopen_record_changed_during_probe(tmp_path):
    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    owner = gateway.checkpoint_recovery
    row = recovery_record(project)
    owner._append_apply_recovery_entry(row)

    def probe(_):
        owner._append_apply_recovery_entry({"id": row["id"], "status": "restored", "resolution": "checkpoint_restored"})
        return {"status": "verified", "evidence": {"basis": "test"}}

    response = gateway.approval_transactions.recheck_apply_recovery(row["id"], probe)
    assert response["settled"] is False and response["recheck"]["status"] == "unavailable"
    assert owner._coalesced_apply_recoveries(include_resolved=True)[0]["status"] == "restored"


def test_agent_recheck_tool_is_read_only_and_settles_verified_recovery(tmp_path, monkeypatch):
    from hashlib import sha256

    project = _make_project(tmp_path)
    gateway = _make_gateway(tmp_path)
    owner = gateway.checkpoint_recovery
    asset_path = "Assets/Main.asset"
    data = b"verified data"
    meta = b"verified meta"
    (project / asset_path).write_bytes(data)
    (project / f"{asset_path}.meta").write_bytes(meta)
    checkpoint = owner._create_archive_checkpoint(
        project,
        {"id": "ckpt-agent-recheck", "projectRoot": str(project), "targetTool": "vrcforge_set_material_texture",
         "createdAt": "2026-01-01T00:00:00+00:00"},
        exact_files=[asset_path, f"{asset_path}.meta"],
    )
    assert checkpoint["ok"]
    recovery = {
        "id": "rec-agent-recheck",
        "checkpointId": checkpoint["id"],
        "projectRoot": str(project),
        "targetTool": "vrcforge_set_material_texture",
        "status": "unknown",
        "affectedTargets": [asset_path],
        "needsUserAttention": True,
    }
    owner._append_apply_recovery_entry(recovery)
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    server.register_agent_gateway_tools()
    tool = gateway._tools["vrcforge_recheck_interrupted_apply_recovery"]
    assert tool.write is False and tool.effect == "read"
    monkeypatch.setattr("backend.application.recoveries.build_agent_connection_request", lambda params: params)
    bindings = server.RECHECK_INTERRUPTED_APPLY_RECOVERY.keywords
    monkeypatch.setitem(bindings, "load_settings", lambda params: params)
    monkeypatch.setitem(bindings, "approval_transactions", gateway.approval_transactions)
    monkeypatch.setitem(bindings, "read_archive", owner.read_recheck_archive_scope)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda result: result.payload["data"])
    readback_asset = {
        "ok": True,
        "assetPath": asset_path,
        "guid": SCENE_GUID,
        "recoveryEvidence": {
            "diskReadable": True,
            "diskGuid": SCENE_GUID,
            "dirty": False,
            "bytes": len(data),
            "sha256": sha256(data).hexdigest(),
            "metaSha256": sha256(meta).hexdigest(),
            "fileIdentity": HASH,
            "metaIdentity": HASH,
        },
    }
    monkeypatch.setattr(
        "backend.application.recoveries.invoke_unity_mcp",
        lambda *_args, **_kwargs: SimpleNamespace(exit_code=0, payload={"data": readback_asset}),
    )
    result = tool.handler({"recoveryId": recovery["id"]})
    assert result["ok"] is True
    assert result["settled"] is True
    assert result["recheck"]["status"] == "verified"
    assert owner._active_apply_recoveries() == []
