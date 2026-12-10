from __future__ import annotations

from backend.unity import backup
from backend.unity import checkpoint_footprint

import ast
import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.workspace import selection as workspace_selection
from backend.common import values as backend_values
from backend.host import composition
import backend.unity.outfits as outfits
import backend.unity.scene as scene
import backend.unity.inspection as unity_inspection
from backend.host.gateway import AgentGateway
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    prepared_evidence,
)
from unity_execution_plans_workflows import build_workflow_execution_plan
from vrchat_blendshape_agent import UnityMcpError
from tests.external_mcp_approval_support import review_external_proposal


GUID = "a" * 32
DEPENDENCY_HASH = "b" * 32
DEPENDENCY_HASHES = {
    "Assets/Outfits/Hoodie.prefab": DEPENDENCY_HASH,
    "Assets/Outfits/Hoodie.mat": "c" * 32,
}
WARDROBE_FINGERPRINT = "c" * 64
ROOT = Path(__file__).resolve().parents[1]


def _patch_outfit_core(monkeypatch, invoke):
    for module in (composition, outfits, scene, unity_inspection, backup):
        monkeypatch.setattr(module, "invoke_unity_mcp", invoke)


def _patch_outfit_settings(monkeypatch, load_settings):
    for module in (composition, scene, unity_inspection, backup):
        monkeypatch.setattr(module, "load_dashboard_settings", load_settings)


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    return project


def _mcp(payload: dict) -> backend_values.McpResult:
    return backend_values.McpResult(0, "", "", {"data": payload})


def _read_mock(project: Path, state: dict[str, bool], write_calls: list[tuple[str, dict]]):
    def invoke(_settings, tool: str, arguments: dict, **_kwargs):
        if tool == "vrc_get_asset_info":
            return _mcp({
                "ok": True,
                "assetPath": "Assets/Outfits/Hoodie.prefab",
                "guid": GUID,
                "dependencyHash": DEPENDENCY_HASH,
                "assetDependencyHashes": DEPENDENCY_HASHES,
                "name": "Hoodie",
                "assetType": "UnityEngine.GameObject",
                "prefabAssetType": "Regular",
                "isPrefab": True,
            })
        if tool == "vrc_get_gameobject":
            path = arguments["gameObjectPath"]
            if path == "Avatar/Hoodie":
                if not state["created"]:
                    return _mcp({"ok": False, "error": "not found"})
                if state.get("target_missing"):
                    return _mcp({"ok": False, "error": "not found after instantiate"})
                return _mcp({
                    "ok": True,
                    "gameObjectPath": path,
                    "globalObjectId": "gid-outfit",
                    "scenePath": "Assets/Scenes/SampleScene.unity",
                    "hierarchyPathCount": 1,
                    "children": [],
                })
            children = [{"gameObjectPath": "Avatar/Hoodie"}] if state["target_drift"] else []
            return _mcp({
                "ok": True,
                "gameObjectPath": "Avatar",
                "globalObjectId": "gid-avatar",
                "scenePath": "Assets/Scenes/SampleScene.unity",
                "hierarchyPathCount": 1,
                "children": children,
            })
        if tool == "vrc_scan_wardrobe":
            outfits = [{"value": 0, "onObjects": []}, {"value": 2, "onObjects": ["Old"]}]
            if state["wardrobe_added"]:
                outfits.append({"value": 3, "onObjects": ["Hoodie"]})
            return _mcp({
                "ok": True,
                "avatarPath": "Avatar",
                "avatarName": "Avatar",
                "fxControllerPath": "Assets/FX.controller",
                "fingerprint": ("d" * 64) if state["wardrobe_added"] else WARDROBE_FINGERPRINT,
                "wardrobes": [{"parameterName": "Clothes", "outfits": outfits}],
                "wardrobeCandidates": [],
            })
        if tool == "vrc_setup_outfit" and "jobId" in arguments:
            scene_saved = state.get("setup_scene_saved", True)
            return _mcp({
                "ok": True,
                "status": "completed",
                "outfitGlobalObjectId": "gid-outfit",
                "inMemoryReadback": not scene_saved,
                "readbackVerified": state["created"],
                "persistedReadback": scene_saved,
                "committed": True,
                "commitState": "complete",
                "checkpointRecoveryRequired": False,
                "sceneSaved": scene_saved,
            })
        if tool == "vrc_setup_outfit":
            state["setup_scene_saved"] = arguments.get("saveScene") is not False
        write_calls.append((tool, arguments))
        if tool == "vrc_instantiate_prefab":
            if state.get("instantiate_failure"):
                return _mcp({"ok": False, "status": "not_executed", "mutationStarted": False,
                             "committed": False, "error": "synthetic instantiate failure"})
            state["created"] = True
            return _mcp({
                "ok": True,
                "assetPath": arguments["assetPath"],
                "gameObjectPath": arguments["expectedResultPath"],
                "prefabGuid": arguments["expectedPrefabGuid"],
                "scenePath": arguments["expectedScenePath"],
                "parentGlobalObjectId": arguments["expectedParentGlobalObjectId"],
                "globalObjectId": "gid-outfit",
                "continuationRegistered": bool(arguments.get("approvedContinuationTools")),
                "continuationCount": len(arguments.get("approvedContinuationTools") or []),
                "sceneSaved": True,
                "persistedReadback": True,
                "readbackVerified": True,
                "verified": True,
                "readback": {"persisted": True, "gameObjectPath": arguments["expectedResultPath"]},
            })
        if tool == "vrc_unpack_prefab":
            return _mcp({
                "ok": True,
                "gameObjectPath": arguments["gameObjectPath"],
                "globalObjectId": "gid-outfit",
                "unpacked": True,
                "continuationConsumed": bool(arguments.get("approvedObjectReceiptNonce")),
                "sceneSaved": True,
                "persistedReadback": True,
                "verified": True,
            })
        if tool == "vrc_setup_outfit":
            return _mcp({
                "ok": True,
                "pending": True,
                "status": "pending",
                "jobId": "1" * 32,
                "outfitGlobalObjectId": "gid-outfit",
                "continuationConsumed": False,
                "sceneSaved": False,
            })
        if tool == "vrc_add_wardrobe_outfit":
            state["wardrobe_added"] = True
            return _mcp({
                "ok": True,
                "parameterName": arguments["parameterName"],
                "outfitName": arguments["outfitName"],
                "assignedValue": arguments["expectedAssignedValue"],
                "continuationConsumed": bool(arguments.get("approvedObjectReceiptNonce")),
                "wardrobeFingerprint": "d" * 64,
                "sceneSaved": True,
                "persistedReadback": True,
                "verified": True,
            })
        raise AssertionError(tool)

    return invoke


def test_add_outfit_preparer_freezes_exact_calls_and_executor_checks_readback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, _read_mock(project, state, write_calls))
    arguments = {
        "projectPath": str(project),
        "avatarPath": "Avatar",
        "assetPath": "Assets/Outfits/Hoodie.prefab",
        "outfitName": "Hoodie",
        "parameterName": "Clothes",
    }

    prepared, preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(arguments, None)
    calls = build_prepared_execution_plan(prepared)

    assert preview["ok"] is True
    assert [tool for tool, _arguments in calls] == [
        "vrc_instantiate_prefab",
        "vrc_setup_outfit",
        "vrc_add_wardrobe_outfit",
    ]
    assert calls[0][1]["expectedParentGlobalObjectId"] == "gid-avatar"
    assert calls[0][1]["expectedResultPath"] == "Avatar/Hoodie"
    assert "approvedObjectReceiptNonce" not in calls[0][1]
    assert all(row["targetGlobalObjectId"] == "" for _, row in calls[1:])
    assert calls[-1][1]["value"] == 3
    assert calls[-1][1]["expectedAssignedValue"] == 3
    assert "expectedWardrobeFingerprint" not in calls[-1][1]

    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is True
    assert result["outfitPath"] == "Avatar/Hoodie"
    assert result["mutationStarted"] is True
    assert result["commitState"] == "complete"
    assert result["checkpointRecoveryRequired"] is False
    assert result["verified"] is True
    assert result["readback"] == result["finalObject"]
    assert result["persistedReadback"] is False
    from agent_tool_result_contract import normalize_agent_tool_result
    outcome = normalize_agent_tool_result(result,write=True,fallback_summary="Add Outfit did not complete")
    assert outcome["committed"] is True
    assert outcome["recovery"] is False
    assert [tool for tool, _arguments in write_calls] == [tool for tool, _arguments in calls]


def test_add_outfit_does_not_claim_persistence_when_setup_did_not_save_scene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    state = {
        "created": False,
        "wardrobe_added": False,
        "target_drift": False,
        "setup_scene_saved": False,
    }
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, _read_mock(project, state, []))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "saveScene": False,
        },
        None,
    )

    assert "readFactsSha256" not in prepared_evidence(prepared)
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is True
    assert result["verified"] is True
    assert result["sceneSaved"] is False
    assert result["persistedReadback"] is False


@pytest.mark.parametrize("external", [False, True])
def test_add_outfit_receipt_completes_internal_and_external_transactions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    external: bool,
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, _read_mock(project, state, []))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {"projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab"},
        None,
    )

    gateway = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    service.checkpoint_prepare_handler = lambda _root, **_kwargs: {"ok": True}
    service.register_write_handler(
        "vrcforge_add_outfit",
        "Install the fixture outfit.",
        "high",
        lambda _arguments: composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared),
        external_mcp_capability="fixture_add_outfit_v1",
        pre_write_checkpoint_required=True,
    )
    arguments = {"projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab"}

    if external:
        gateway.external_catalog.register_external_mcp_unity_tool(
            "vrcforge_add_outfit", "integrations/modular-avatar"
        )
        proposal = gateway.external_tools.call_external_mcp_tool("vrcforge_add_outfit", arguments)
        result = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_add_outfit",
            {
                **arguments,
                "confirmation": review_external_proposal(gateway, proposal),
            },
        )
    else:
        request = service.create_apply_request(
            {"target_tool": "vrcforge_add_outfit", "arguments": arguments}
        )
        service.approve(request["approval"]["id"])
        result = service.apply_approved({"approval_id": request["approval"]["id"]})

    assert result["status"] == "done", result
    assert state["created"] and state["wardrobe_added"]
    assert "The external Unity write returned success without explicit verification." not in str(result)
    assert "gid-outfit" in str(result)


@pytest.mark.parametrize("failure", ["target_missing", "instantiate_failure"])
@pytest.mark.parametrize("external", [False, True])
def test_add_outfit_transaction_keeps_missing_object_and_core_failure_failed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    external: bool,
) -> None:
    project = _project(tmp_path)
    state = {
        "created": False,
        "wardrobe_added": False,
        "target_drift": False,
        failure: True,
    }
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, _read_mock(project, state, []))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {"projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab"},
        None,
    )

    gateway = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    service.checkpoint_prepare_handler = lambda _root, **_kwargs: {"ok": True}
    service.register_write_handler(
        "vrcforge_add_outfit",
        "Install the fixture outfit.",
        "high",
        lambda _arguments: composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared),
        external_mcp_capability="fixture_add_outfit_v1",
        pre_write_checkpoint_required=True,
    )
    arguments = {"projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab"}

    if external:
        gateway.external_catalog.register_external_mcp_unity_tool(
            "vrcforge_add_outfit", "integrations/modular-avatar"
        )
        proposal = gateway.external_tools.call_external_mcp_tool("vrcforge_add_outfit", arguments)
        result = gateway.external_tools.call_external_mcp_tool(
            "vrcforge_add_outfit",
            {
                **arguments,
                "confirmation": review_external_proposal(gateway, proposal),
            },
        )
    else:
        request = service.create_apply_request(
            {"target_tool": "vrcforge_add_outfit", "arguments": arguments}
        )
        service.approve(request["approval"]["id"])
        result = service.apply_approved({"approval_id": request["approval"]["id"]})

    if failure == "target_missing":
        assert result["status"] == "partial"
        assert state["created"] is True
        assert "identity" in result["why"]
    else:
        assert result["status"] == "not_executed"
        assert state["created"] is False and state["wardrobe_added"] is False
        assert "synthetic instantiate failure" in result["why"]


def test_add_outfit_target_drift_stops_before_any_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, _read_mock(project, state, write_calls))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab", "outfitName": "Hoodie",
    }, None)
    state["target_drift"] = True

    with pytest.raises(Exception, match="target already exists"):
        composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)
    assert write_calls == []


def test_missing_verified_wardrobe_requires_separate_approval(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    invoke = _read_mock(project, state, write_calls)

    def no_wardrobe(settings, tool, arguments, **kwargs):
        if tool == "vrc_scan_wardrobe":
            return _mcp({"ok": True, "fingerprint": WARDROBE_FINGERPRINT, "wardrobes": [], "wardrobeCandidates": [{"parameterName": "MaybeClothes"}]})
        return invoke(settings, tool, arguments, **kwargs)

    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, no_wardrobe)
    result = composition.PREPARED_ADD_OUTFIT_PREVIEW.preview({
        "projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab", "outfitName": "Hoodie",
    })
    assert result["ok"] is False
    assert "does not prove absence" in result["error"]
    assert "vrcforge_preview_add_wardrobe_outfit" in result["error"]
    assert "manageWardrobe=false" in result["error"]
    assert "Do not repeat" in result["error"]
    assert write_calls == []


def test_add_outfit_handler_requires_prepared_one_use_context() -> None:
    handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_add_outfit"]  # noqa: SLF001
    assert handler.handler.__self__ is composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE
    assert handler.handler.__func__ is type(
        composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE
    ).execute
    assert handler.request_preparer.__self__ is composition.PREPARED_ADD_OUTFIT_PREPARER
    assert handler.request_preparer.__func__ is type(
        composition.PREPARED_ADD_OUTFIT_PREPARER
    ).prepare
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is build_prepared_execution_plan


def test_first_outfit_install_without_binding_does_not_require_a_strict_scan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    invoke = _read_mock(project, state, write_calls)

    def skeleton_only(settings, tool, arguments, **kwargs):
        assert tool != "vrc_scan_wardrobe", "Installation without binding must not depend on strict recognition"
        return invoke(settings, tool, arguments, **kwargs)

    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, skeleton_only)
    prepared, preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project), "avatarPath": "Avatar",
        "assetPath": "Assets/Outfits/Hoodie.prefab", "outfitName": "Hoodie",
        "manageWardrobe": False, "setupOutfit": False,
    }, None)
    assert preview["ok"] is True
    assert [tool for tool, _ in build_prepared_execution_plan(prepared)] == ["vrc_instantiate_prefab"]
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)
    assert result["ok"] is True
    assert [tool for tool, _ in write_calls] == ["vrc_instantiate_prefab"]
    assert state["created"] is True and state["wardrobe_added"] is False


def test_prepared_add_outfit_accepts_core_success_receipt_without_gateway_ok_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Core success payload has structured success but no historical ok key."""
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base = _read_mock(project, state, write_calls)

    def core_success_without_ok(settings, tool: str, arguments: dict, **kwargs):
        result = base(settings, tool, arguments, **kwargs)
        if tool == "vrc_instantiate_prefab":
            payload = copy.deepcopy(result.payload["data"])
            assert payload.pop("ok") is True
            return backend_values.McpResult(
                0,
                "",
                "",
                {
                    "structuredContent": {
                        "success": True,
                        "message": "Instantiated prefab.",
                        "data": payload,
                    }
                },
            )
        return result

    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, core_success_without_ok)
    prepared, preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "outfitName": "Hoodie",
            "manageWardrobe": False,
            "setupOutfit": False,
        },
        None,
    )

    assert preview["ok"] is True
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is True
    assert [tool for tool, _arguments in write_calls] == ["vrc_instantiate_prefab"]


def test_prepared_add_outfit_rejects_explicit_core_failure_even_with_domain_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit Core failure must not be converted into a successful alias."""
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base = _read_mock(project, state, write_calls)

    def core_failure_with_payload(settings, tool: str, arguments: dict, **kwargs):
        result = base(settings, tool, arguments, **kwargs)
        if tool == "vrc_instantiate_prefab":
            payload = copy.deepcopy(result.payload["data"])
            payload["ok"] = False
            return backend_values.McpResult(
                0,
                "",
                "",
                {
                    "structuredContent": {
                        "success": False,
                        "message": "Instantiate failed.",
                        "data": payload,
                    }
                },
            )
        return result

    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, core_failure_with_payload)
    prepared, preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "outfitName": "Hoodie",
            "manageWardrobe": False,
            "setupOutfit": False,
        },
        None,
    )

    assert preview["ok"] is True
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True
    assert result["steps"] == []
    assert result["error"] == "vrc_instantiate_prefab failed."
    assert [tool for tool, _arguments in write_calls] == ["vrc_instantiate_prefab"]


def test_prepared_core_payload_maps_structured_failure_without_domain_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failed_core(_settings, _tool: str, _arguments: dict, **_kwargs):
        return backend_values.McpResult(
            0,
            "",
            "",
            {"structuredContent": {"success": False, "data": {"error": "failed"}}},
        )

    _patch_outfit_core(monkeypatch, failed_core)
    payload = outfits._prepared_add_outfit_core_payload(  # noqa: SLF001
        SimpleNamespace(), "vrc_instantiate_prefab", {}, "test failure"
    )

    assert payload["success"] is False
    assert payload["ok"] is False


def test_prepared_core_payload_preserves_domain_ok_false_on_structured_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def domain_failure(_settings, _tool: str, _arguments: dict, **_kwargs):
        return backend_values.McpResult(
            0,
            "",
            "",
            {
                "structuredContent": {
                    "success": True,
                    "data": {"ok": False, "error": "domain rejected"},
                }
            },
        )

    _patch_outfit_core(monkeypatch, domain_failure)
    payload = outfits._prepared_add_outfit_core_payload(  # noqa: SLF001
        SimpleNamespace(), "vrc_instantiate_prefab", {}, "test domain failure"
    )

    assert payload["ok"] is False


def test_add_outfit_rejects_caller_supplied_continuation_nonce(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    _patch_outfit_core(monkeypatch, _read_mock(project, state, []))
    prepared, _ = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab",
        "__vrcforgeAddOutfitContinuationNonce": "ignored"}, None)
    assert all("approvedObjectReceiptNonce" not in row for _, row in build_prepared_execution_plan(prepared))


def test_add_outfit_optional_unpack_freezes_one_nonce_and_exact_order(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, _read_mock(project, state, write_calls))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project),
        "avatarPath": "Avatar",
        "assetPath": "Assets/Outfits/Hoodie.prefab",
        "outfitName": "Hoodie",
        "parameterName": "Clothes",
        "unpackPrefab": True,
    }, None)
    calls = build_prepared_execution_plan(prepared)
    assert [tool for tool, _arguments in calls] == [
        "vrc_instantiate_prefab", "vrc_unpack_prefab", "vrc_setup_outfit", "vrc_add_wardrobe_outfit",
    ]
    assert all(row["targetGlobalObjectId"] == "" for _,row in calls[1:])

    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)
    assert result["ok"] is True
    assert [tool for tool, _arguments in write_calls] == [tool for tool, _arguments in calls]


def test_add_outfit_unpack_uses_authoritative_asset_dependency_map_not_caller_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    _patch_outfit_core(monkeypatch, _read_mock(project, state, []))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project),
        "avatarPath": "Avatar",
        "assetPath": "Assets/Outfits/Hoodie.prefab",
        "outfitName": "Hoodie",
        "unpackPrefab": True,
        "assetDependencyHashes": {"Assets/forged.prefab": "d" * 32},
    }, None)
    unpack = next(arguments for tool, arguments in build_prepared_execution_plan(prepared)
                  if tool == "vrc_unpack_prefab")
    assert unpack["expectedAssetDependencyHashes"] == DEPENDENCY_HASHES


def test_setup_continuation_rejection_stops_wardrobe_and_requires_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base_invoke = _read_mock(project, state, write_calls)

    def reject_setup(settings, tool: str, arguments: dict, **kwargs):
        if tool == "vrc_setup_outfit":
            write_calls.append((tool, arguments))
            return _mcp({"ok": False, "error": "Approval-bound object continuation order drifted."})
        return base_invoke(settings, tool, arguments, **kwargs)

    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, reject_setup)
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab", "outfitName": "Hoodie",
    }, None)

    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)
    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True
    assert [tool for tool, _arguments in write_calls] == ["vrc_instantiate_prefab", "vrc_setup_outfit"]


@pytest.mark.parametrize(
    ("unpack_prefab", "setup_outfit", "manage_wardrobe"),
    [
        (False, False, False),
        (False, False, True),
        (False, True, False),
        (False, True, True),
        (True, False, False),
        (True, False, True),
        (True, True, False),
        (True, True, True),
    ],
)
def test_add_outfit_all_step_combinations_freeze_one_server_nonce_without_empty_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unpack_prefab: bool,
    setup_outfit: bool,
    manage_wardrobe: bool,
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    _patch_outfit_core(monkeypatch, _read_mock(project, state, write_calls))

    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "outfitName": "Hoodie",
            "parameterName": "Clothes",
            "unpackPrefab": unpack_prefab,
            "setupOutfit": setup_outfit,
            "manageWardrobe": manage_wardrobe,
        },
        None,
    )
    calls = build_prepared_execution_plan(prepared)
    expected_tools = ["vrc_instantiate_prefab"]
    if unpack_prefab:
        expected_tools.append("vrc_unpack_prefab")
    if setup_outfit:
        expected_tools.append("vrc_setup_outfit")
    if manage_wardrobe:
        expected_tools.append("vrc_add_wardrobe_outfit")

    assert [tool for tool, _arguments in calls] == expected_tools
    if unpack_prefab:
        assert next(arguments for tool, arguments in calls if tool == "vrc_unpack_prefab")["mode"] == "completely"
    assert "approvedObjectReceiptNonce" not in calls[0][1]
    assert "targetGlobalObjectId" not in calls[0][1]
    assert all(row["targetGlobalObjectId"] == "" for _, row in calls[1:])
    assert write_calls == []


def test_add_outfit_preparer_rejects_reserved_prepared_execution_key_before_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        composition.PREPARED_ADD_OUTFIT_STATE,
        "build",
        lambda _arguments: pytest.fail("reserved key must fail before state reads"),
    )
    with pytest.raises(RuntimeError, match="reserved prepared Unity execution key"):
        composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
            {PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: {}},
            None,
        )


@pytest.mark.parametrize("failure", ["ok_false", "transport", "receipt"])
def test_add_outfit_first_write_failures_require_recovery_with_no_completed_steps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base = _read_mock(project, state, write_calls)
    _patch_outfit_core(monkeypatch, base)
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "outfitName": "Hoodie",
            "setupOutfit": False,
            "manageWardrobe": False,
        },
        None,
    )

    def fail_first(settings, tool: str, arguments: dict, **kwargs):
        if tool != "vrc_instantiate_prefab":
            return base(settings, tool, arguments, **kwargs)
        if failure == "transport":
            write_calls.append((tool, arguments))
            raise UnityMcpError("first write transport failed")
        if failure == "ok_false":
            write_calls.append((tool, arguments))
            return _mcp({"ok": False, "error": "first write rejected"})
        result = base(settings, tool, arguments, **kwargs)
        payload = copy.deepcopy(result.payload["data"])
        payload["prefabGuid"] = "e" * 32
        return _mcp(payload)

    _patch_outfit_core(monkeypatch, fail_first)
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is False
    assert result["committed"] is (True if failure == "receipt" else None)
    assert result["commitState"] == ("partial" if failure == "receipt" else "unknown")
    assert state["created"] is (failure == "receipt")
    assert result["checkpointRecoveryRequired"] is True
    assert result["steps"] == []
    assert [tool for tool, _arguments in write_calls] == ["vrc_instantiate_prefab"]


@pytest.mark.parametrize(
    "drift",
    [
        "instantiate",
        "unpack",
        "setup_start",
        "setup_terminal",
        "wardrobe",
        "final_object",
        "final_wardrobe",
    ],
)
def test_add_outfit_receipt_and_final_readback_drift_always_requires_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base = _read_mock(project, state, write_calls)
    _patch_outfit_core(monkeypatch, base)
    _patch_outfit_settings(monkeypatch, lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30))
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "outfitName": "Hoodie",
            "parameterName": "Clothes",
            "unpackPrefab": True,
        },
        None,
    )

    def drift_one(settings, tool: str, arguments: dict, **kwargs):
        result = base(settings, tool, arguments, **kwargs)
        payload = copy.deepcopy(result.payload["data"])
        if drift == "instantiate" and tool == "vrc_instantiate_prefab":
            payload["parentGlobalObjectId"] = "gid-drift"
        elif drift == "unpack" and tool == "vrc_unpack_prefab":
            payload["unpacked"] = False
        elif (
            drift == "setup_start"
            and tool == "vrc_setup_outfit"
            and "jobId" not in arguments
        ):
            payload["outfitGlobalObjectId"] = "gid-other"
        elif (
            drift == "setup_terminal"
            and tool == "vrc_setup_outfit"
            and "jobId" in arguments
        ):
            payload["checkpointRecoveryRequired"] = True
        elif drift == "wardrobe" and tool == "vrc_add_wardrobe_outfit":
            payload["assignedValue"] = int(payload["assignedValue"]) + 1
        elif (
            drift == "final_object"
            and tool == "vrc_get_gameobject"
            and arguments.get("gameObjectPath") == "Avatar/Hoodie"
        ):
            payload["globalObjectId"] = "gid-drift"
        elif (
            drift == "final_wardrobe"
            and tool == "vrc_scan_wardrobe"
            and state["wardrobe_added"]
        ):
            payload["wardrobes"] = []
        return _mcp(payload)

    _patch_outfit_core(monkeypatch, drift_one)
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True


def test_add_outfit_query_only_uses_selected_project_without_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base = _read_mock(project, state, write_calls)
    searches: list[dict] = []

    def query_read(settings, tool: str, arguments: dict, **kwargs):
        if tool == "vrc_find_assets":
            searches.append(copy.deepcopy(arguments))
            return _mcp(
                {
                    "ok": True,
                    "assets": [
                        {
                            "assetPath": "Assets/Outfits/Hoodie.prefab",
                            "guid": GUID,
                            "name": "Hoodie",
                        }
                    ],
                }
            )
        return base(settings, tool, arguments, **kwargs)

    _patch_outfit_core(monkeypatch, query_read)
    monkeypatch.setattr(
        workspace_selection.DASHBOARD_STATE,
        "selected_project_path",
        str(project),
    )
    result = composition.PREPARED_ADD_OUTFIT_PREVIEW.preview(
        {
            "avatarPath": "Avatar",
            "assetQuery": "hoodie",
            "outfitName": "Hoodie",
            "manageWardrobe": False,
            "setupOutfit": False,
        }
    )

    assert result["ok"] is True
    assert result["plan"]["projectPath"] == str(project.resolve())
    assert result["plan"]["asset"]["assetPath"] == "Assets/Outfits/Hoodie.prefab"
    assert searches == [
        {
            "query": "hoodie",
            "typeName": "Prefab",
            "folder": "",
            "limit": 1,
        }
    ]
    assert write_calls == []


def test_add_outfit_setup_poll_uses_approved_settings_empty_overrides_and_peer_lane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    write_calls: list[tuple[str, dict]] = []
    base = _read_mock(project, state, write_calls)
    setup_calls: list[tuple[object, dict, dict]] = []

    def observe(settings, tool: str, arguments: dict, **kwargs):
        if tool == "vrc_setup_outfit":
            setup_calls.append((settings, copy.deepcopy(arguments), copy.deepcopy(kwargs)))
        return base(settings, tool, arguments, **kwargs)

    def settings_factory(_request):
        return SimpleNamespace(
            unity_mcp_timeout_seconds=30,
            connection_marker=object(),
        )

    _patch_outfit_core(monkeypatch, observe)
    _patch_outfit_settings(monkeypatch, settings_factory)
    prepared, _preview = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "assetPath": "Assets/Outfits/Hoodie.prefab",
            "outfitName": "Hoodie",
            "manageWardrobe": False,
        },
        None,
    )
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)

    assert result["ok"] is True
    assert len(setup_calls) == 2
    start_settings, start_arguments, start_kwargs = setup_calls[0]
    poll_settings, poll_arguments, poll_kwargs = setup_calls[1]
    assert start_settings.unity_mcp_timeout_seconds == 300
    assert start_arguments["outfitPath"] == "Avatar/Hoodie"
    assert start_kwargs == {}
    assert poll_settings.connection_marker is start_settings.connection_marker
    assert poll_settings.unity_mcp_timeout_seconds == 8
    assert poll_arguments == {"jobId": "1" * 32}
    assert poll_kwargs["execution_context"] == {"lane": "app_setup_outfit_poll"}


def test_add_outfit_owner_ports_are_narrow_and_registry_keeps_checkpoint_contract() -> None:
    source_path = ROOT / "prepared_add_outfit_workflow_service.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "invoke_unity_mcp" not in source
    assert "AgentGateway" not in source
    assert "dashboard_server" not in source
    class_names = {
        node.name
        for node in tree.body
        if isinstance(node, ast.ClassDef)
    }
    assert {
        "PreparedAddOutfitStateBuilder",
        "PreparedAddOutfitPreviewService",
        "PreparedAddOutfitPreparer",
        "PreparedAddOutfitApprovedWriteService",
    }.issubset(class_names)
    assert set(
        composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE._ports.__dataclass_fields__
    ) == {
        "state_builder",
        "digest",
        "verify_project_identity",
        "require_evidence",
        "load_settings",
        "instantiate",
        "unpack",
        "start_setup",
        "poll_setup",
        "add_wardrobe",
        "read_gameobject",
        "read_wardrobe",
        "log",
        "map_error",
        "handled_errors",
    }
    handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_add_outfit"]  # noqa: SLF001
    assert handler.handler.__self__ is composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE
    assert handler.request_preparer.__self__ is composition.PREPARED_ADD_OUTFIT_PREPARER
    assert handler.requires_approved_execution_context is True
    assert handler.checkpoint_prepare_handler is checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync
    assert handler.approved_execution_plan_builder is build_prepared_execution_plan
    with pytest.raises(ValueError, match="needs runtime readback"):
        build_workflow_execution_plan("vrcforge_add_outfit", {})

def test_real_handler_resumes_after_instantiate_using_verified_object(tmp_path, monkeypatch):
    project = _project(tmp_path)
    state = {"created": False, "wardrobe_added": False, "target_drift": False}
    writes = []
    transport = _read_mock(project, state, writes)
    def invoke(settings, tool, args, **kwargs):
        if tool == "vrc_setup_outfit" and state.get("interrupt"):
            raise RuntimeError("setup was not dispatched")
        from approved_unity_execution import current_approved_unity_execution
        active = current_approved_unity_execution()
        if active and tool == "vrc_setup_outfit" and "jobId" not in args:
            claim = active.claim(tool, args, project)
            payload = transport(settings, tool, args, **kwargs)
            claim.complete()
            return payload
        return transport(settings, tool, args, **kwargs)
    _patch_outfit_settings(monkeypatch, lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, invoke)
    prepared, _ = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({
        "projectPath": str(project), "assetPath": "Assets/Outfits/Hoodie.prefab", "avatarPath": "Avatar",
        "unpackPrefab": False, "manageWardrobe": False}, None)
    handler = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE
    state["interrupt"] = True
    first = handler.execute(prepared)
    assert [step["tool"] for step in first["steps"]] == ["vrc_instantiate_prefab"]
    state.update(interrupt=False, target_drift=True)
    from approved_unity_execution import create_approved_unity_execution_plan, bind_approved_unity_execution
    plan = create_approved_unity_execution_plan({"lane":"approved_write","approvalId":"one","targetTool":"vrcforge_add_outfit",
        "checkpointId":"point","projectRoot":str(project)},build_prepared_execution_plan(prepared),start_index=1)
    plan.completed_receipts = first["steps"]
    with bind_approved_unity_execution(plan):
        resumed = handler.execute(prepared)
    assert plan.consumed
    assert resumed["ok"] is True, resumed
    assert resumed["readback"]["globalObjectId"] == "gid-outfit"
    assert [name for name, _ in writes] == ["vrc_instantiate_prefab", "vrc_setup_outfit"]
    assert writes[-1][1]["targetGlobalObjectId"] == "gid-outfit"

def test_handler_resumes_a_started_setup_job_by_polling(tmp_path, monkeypatch):
    project = _project(tmp_path)
    writes = []
    state = {"created": False, "target_drift": False, "wardrobe_added": False}
    invoke = _read_mock(project, state, writes)
    def interrupted(settings, tool, args, **kw):
        if tool == "vrc_setup_outfit" and args.get("jobId") and not state.get("resume"):
            raise RuntimeError("poll disconnected")
        return invoke(settings, tool, args, **kw)
    _patch_outfit_settings(monkeypatch, lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    _patch_outfit_core(monkeypatch, interrupted)
    prepared, _ = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare({"projectPath": str(project),
        "assetPath": "Assets/Outfits/Hoodie.prefab", "avatarPath": "Avatar", "manageWardrobe": False}, None)
    handler = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE
    failed = handler.execute(prepared)
    assert failed["pendingSetup"]["jobId"]
    from approved_unity_execution import create_approved_unity_execution_plan, bind_approved_unity_execution
    calls = build_prepared_execution_plan(prepared)
    plan = create_approved_unity_execution_plan({"lane":"approved_write","approvalId":"one","targetTool":"vrcforge_add_outfit",
        "checkpointId":"point","projectRoot":str(project)},calls,start_index=len(calls))
    plan.completed_receipts, plan.pending_setup = failed["steps"], failed["pendingSetup"]
    state.update(resume=True, target_drift=True)
    with bind_approved_unity_execution(plan):
        result = handler.execute(prepared)
    assert result["ok"] is True, result
    assert len(writes) == len(calls)
    assert result["finalObject"]["globalObjectId"] == "gid-outfit"
def test_partial_setup_receipt_previews_exact_existing_instance(tmp_path, monkeypatch):
    from vrchat_blendshape_agent import _unity_mcp_pre_route_error
    from wardrobe_outfit_workflow_service import build_setup_outfit_request

    project = _project(tmp_path)
    state = {"created": False, "target_drift": False, "wardrobe_added": False}
    writes = []
    transport = _read_mock(project, state, writes)

    def fail_before_setup(settings, tool, arguments, **kwargs):
        if tool == "vrc_setup_outfit":
            raise _unity_mcp_pre_route_error("Setup was not sent to Core.",
                cause_code="unity_editor_window_probe_failed", core_tool=tool, failure_phase="editor_window_probe")
        return transport(settings, tool, arguments, **kwargs)

    _patch_outfit_core(monkeypatch, fail_before_setup)
    _patch_outfit_settings(monkeypatch, lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    original = {"projectPath": str(project), "avatarPath": "Avatar", "assetPath": "Assets/Outfits/Hoodie.prefab",
                "outfitName": "Hoodie", "manageWardrobe": False}
    prepared, _ = composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(original, None)
    result = composition.PREPARED_ADD_OUTFIT_APPROVED_WRITE.execute(prepared)
    next_read = result["next"]
    assert next_read["tool"] == "vrcforge_preview_setup_outfit"
    args = next_read["arguments"]
    assert args["outfitPath"] == "Avatar/Hoodie" and args["targetGlobalObjectId"] == "gid-outfit"
    assert result["failedStep"]["toolRoutingStarted"] is False
    assert build_setup_outfit_request(args, False)["targetGlobalObjectId"] == "gid-outfit"
    assert build_workflow_execution_plan("vrcforge_setup_outfit", args)[0][1] == build_setup_outfit_request(args, True)
    state["target_drift"] = True
    with pytest.raises(RuntimeError, match="Avatar/Hoodie"):
        composition.PREPARED_ADD_OUTFIT_PREPARER.prepare(original, None)
    assert [name for name, _ in writes] == ["vrc_instantiate_prefab"]
