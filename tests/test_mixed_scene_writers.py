"""Registered scene writers compose under one supervised approval and recovery owner."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.host import composition
from backend.unity import asset_previews, import_jobs, scene
from backend.unity.transaction_contract import NAME
from tests.test_batch_writes import group
from tests.test_prepared_add_outfit_workflow import _mcp
from tests.test_supervised_batch import SCENE, asset, set_members, supervised
from tests.test_unity_edit_transaction import transaction_service  # noqa: F401


UNPACK = "vrcforge_unpack_prefab"
BLEND = "vrcforge_apply_blendshapes"
PREFAB = "Assets/Outfit.prefab"
OBJECT = "Root/Outfit"
RENDERER = "Root/Face"
OBJECT_ID = "GlobalObjectId_V1-2-123-456-0"
RENDERER_ID = "GlobalObjectId_V1-2-789-101-0"
PREFAB_GUID = "a" * 32


def register(state, tool):
    handler = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(tool)
    state["owner"]._ports.state.write_handlers[tool] = replace(handler)


def assert_group_committed(state, result, tool_name):
    assert result["status"] == "done", str(result.get("error") or result.get("reason") or result)[:700]
    approval, = state["owner"]._ports.state.approvals.values()
    assert approval["permissionMode"] == "roslyn_full_auto" and not state["review"]
    assert state["checkpoint"] == [approval["checkpoint"]["id"]]
    assert [name for name, _ in state["calls"]] == [tool_name]
    assert not state["owner"]._ports.checkpoint.active_apply_recoveries()
    members = result["result"]["readback"]["members"]
    assert len(members) == 1 and members[0]["tool"] in {UNPACK, BLEND}
    return members[0]


def test_registered_unpack_prefab_has_one_approved_identity_bound_readback(supervised, monkeypatch):
    state = supervised
    register(state, UNPACK)
    asset(state["project"], PREFAB, "prefab-v1")
    args = {"projectPath": str(state["project"]), "gameObjectPath": OBJECT, "avatarPath": "Root",
            "scenePath": SCENE, "globalObjectId": OBJECT_ID, "mode": "completely"}
    set_members(state, [{"id": "unpack", "tool": UNPACK, "arguments": args}])
    state["calls"] = []
    previews = []

    def preview(params, tool, request):
        assert tool == "vrc_unpack_prefab" and request["preview"] is True
        previews.append(dict(request))
        return {"ok": True, "action": "unpack_prefab", "preview": True,
                "gameObjectPath": OBJECT, "unpackMode": "completely", "globalObjectId": OBJECT_ID,
                "prefabGuid": PREFAB_GUID, "scenePath": SCENE, "prefabPath": PREFAB}

    settings = SimpleNamespace(unity_mcp_timeout_seconds=30)

    def invoke(_settings, tool, request):
        assert tool == "vrc_unpack_prefab" and request["preview"] is False
        assert (request["expectedGlobalObjectId"], request["expectedPrefabGuid"], request["expectedScenePath"]) == (
            OBJECT_ID, PREFAB_GUID, SCENE)
        current_approved_unity_execution().claim(tool, request, state["project"]).complete()
        state["calls"].append((tool, request))
        state["apply"].append("unpack")
        active, = state["owner"]._ports.checkpoint.active_apply_recoveries()
        assert active["transactionOperation"]["current"]["id"] == "unpack"
        state["checkpoint"].append(active["checkpointId"])
        return _mcp({"ok": True, "preview": False, "verified": True, "changed": True,
                     "mutationStarted": True, "committed": True, "commitState": "committed",
                     "sceneSaved": False, "saved": False, "inMemoryReadback": True,
                     "persistedReadback": False, "readbackVerified": True,
                     "previousGlobalObjectId": OBJECT_ID, "prefabGuid": PREFAB_GUID, "scenePath": SCENE,
                     "readback": {"persisted": False, "inMemory": True, "data": {
                         "gameObjectPath": OBJECT, "globalObjectId": OBJECT_ID,
                         "unpacked": True, "isPartOfAnyPrefab": False}}})

    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", preview)
    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(import_jobs, "load_dashboard_settings", lambda _: settings)
    member = assert_group_committed(state, state["run"](), "vrc_unpack_prefab")
    assert len(previews) == 2
    assert all(row["expectedGlobalObjectId"] == OBJECT_ID for row in previews)
    assert member["readback"]["gameObjectPath"] == OBJECT
    assert member["readback"]["globalObjectId"] == OBJECT_ID
    assert member["persistence"] == "memory"
    assert state["apply"] == ["unpack"]


def test_registered_blendshape_batch_uses_prepared_core_call_and_independent_readback(supervised, monkeypatch):
    state = supervised
    register(state, BLEND)
    asset(state["project"], SCENE, "scene-v1")
    args = {"projectPath": str(state["project"]), "avatarPath": "Root", "avatar": "Root",
            "adjustments": [{"renderer_path": RENDERER, "blendshape_name": "Smile", "target_weight": 55}]}
    set_members(state, [{"id": "shapes", "tool": BLEND, "arguments": args}])
    state["calls"] = []

    service = composition.AVATAR_TUNING_PREPARED
    context = SimpleNamespace(
        settings=SimpleNamespace(unity_mcp_timeout_seconds=30), avatar_name="Root", avatar_path="Root",
        allowed_targets={(RENDERER, "Smile"): {"currentWeight": 10.0}}, locked_blendshapes=[],
        using_mock_execute=False, selected_avatar={"avatarName": "Root", "avatarPath": "Root"},
    )
    applied = []

    def invoke(settings, tool, request):
        assert tool == "vrc_apply_blendshapes"
        assert request["avatarPath"] == "Root" and request["saveAssets"] is True
        assert request["adjustments"] == [{"rendererPath": RENDERER, "blendshapeName": "Smile",
                                            "targetWeight": 55.0, "expectedWeight": 10.0}]
        current_approved_unity_execution().claim(tool, request, state["project"]).complete()
        applied.append(request)
        state["calls"].append((tool, request))
        state["apply"].append("shapes")
        active, = state["owner"]._ports.checkpoint.active_apply_recoveries()
        assert active["transactionOperation"]["current"]["id"] == "shapes"
        state["checkpoint"].append(active["checkpointId"])
        return _mcp({"ok": True, "verified": True, "appliedAdjustments": request["adjustments"]})

    ports = replace(
        service._ports,
        resolve_live_context=lambda _args, _avatar: context,
        resolve_write_settings=lambda _args: context.settings,
        serialize_avatar=lambda live: {"avatarName": live.avatar_name, "avatarPath": live.avatar_path},
        invoke_unity=invoke,
        serialize_result=lambda result: result.payload,
        verify_live_changes=lambda _live, changes: [
            {"rendererPath": row["rendererPath"], "blendshapeName": row["blendshapeName"],
             "targetWeight": row["targetWeight"], "verified": True}
            for row in changes
        ],
        remember_avatar=lambda *_: None,
    )
    monkeypatch.setattr(service, "_ports", ports)
    monkeypatch.setattr(scene, "get_gameobject_sync", lambda _args: {
        "ok": True, "gameObjectPath": RENDERER, "globalObjectId": RENDERER_ID,
        "scenePath": SCENE, "hierarchyPathCount": 1,
    })
    member = assert_group_committed(state, state["run"](), "vrc_apply_blendshapes")
    assert applied and member["readback"]["verifiedChanges"] == [
        {"rendererPath": RENDERER, "blendshapeName": "Smile", "targetWeight": 55.0, "verified": True}]
    assert member["persistence"] == "memory"
    assert state["apply"] == ["shapes"]
