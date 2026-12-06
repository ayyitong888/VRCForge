"""Execute the wardrobe Skill's sample requests against offline project data."""

import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import jsonschema
import pytest

import dashboard_server as server
from approved_unity_execution import current_approved_unity_execution
from prepared_unity_execution import build_prepared_execution_plan
from test_avatar_tuning_state_service import _prepared_service
from test_mcp_write_transaction_contract import _gateway, _unity_project
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_shared_input_schemas import ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA


@pytest.fixture
def example():
    workflow = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe/workflows/wardrobe-authoring.json"
    return json.loads(workflow.read_text(encoding="utf-8"))["fitExample"]


def test_trial_uses_scanned_targets_and_reads_back_the_approved_change(example, tmp_path, monkeypatch):
    project = _unity_project(tmp_path)
    (project / "Assets/Main.unity").write_text("fixture scene", encoding="utf-8")
    (project / "Assets/Main.unity.meta").write_text("guid: scene", encoding="utf-8")
    calls = example["calls"]
    live = {"Avatar/Face": ("Smile", 12), "Avatar/Body": ("SleeveFit", 80),
            "Avatar/CoatA/Mesh": ("SleeveFit", 17)}

    def export(_settings):
        renderers = [
            {"rendererPath": path, "rendererName": path.split("/")[-1],
             "blendshapes": [{"name": name, "currentWeight": weight, "index": 0}]}
            for path, (name, weight) in live.items()
        ]
        return {"avatars": [{"avatarPath": "Avatar", "avatarName": "Avatar", "sceneName": "Main",
                             "renderers": renderers}]}

    def execute(_settings, tool, arguments):
        claim = current_approved_unity_execution().claim(tool, arguments, project)
        assert tool == "vrc_apply_blendshapes"
        for item in arguments["adjustments"]:
            path = item["rendererPath"]
            assert live[path][0] == item["blendshapeName"]
            live[path] = (item["blendshapeName"], item["targetWeight"])
        claim.complete()
        return {"ok": True}

    def read(call):
        arguments = {**call["arguments"], "projectPath": str(project)}
        if call["tool"] in UNITY_READ_TOOL_INPUT_SCHEMAS:
            jsonschema.validate(arguments, UNITY_READ_TOOL_INPUT_SCHEMAS[call["tool"]])
        return server.AGENT_GATEWAY._tools[call["tool"]].handler(arguments)

    monkeypatch.setattr(server, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(server, "load_dashboard_export_payload", lambda cfg, _: (export(cfg), "fixture", False))
    monkeypatch.setattr(server, "export_blendshapes", export)
    monkeypatch.setattr(server, "remember_loaded_avatar", lambda *_: None)

    default_scan = {"tool": calls["scan"]["tool"], "arguments": {"avatarPath": "Avatar"}}
    assert [row["blendshapeName"] for row in read(default_scan)["blendshapes"]] == ["Smile"]
    scoped = read(calls["scan"])
    assert {(row["rendererPath"], row["currentWeight"]) for row in scoped["blendshapes"]} == {
        ("Avatar/Body", 80), ("Avatar/CoatA/Mesh", 17),
    }
    preview = read(calls["previewTrial"])
    change, = preview["changePreview"]
    assert (change["rendererPath"], change["previousWeight"], change["targetWeight"]) == ("Avatar/Body", 80, 65)

    _, stores, undo, _ = _prepared_service(tmp_path)
    monkeypatch.setattr(server, "AVATAR_TUNING_STORES", stores)
    owner = server.AvatarTuningPreparedService(stores=stores, undo=undo, ports=replace(
        server.AVATAR_TUNING_PREPARED._ports, invoke_unity=execute, serialize_result=lambda value: value,
        remember_avatar=lambda *_: None,
    ))
    approval = _gateway(tmp_path).approval_transactions
    apply = calls["applyTrial"]
    assert preview["targetTool"] == apply["tool"]
    approval.register_write_handler(
        apply["tool"], "Apply a previewed shape", "medium", owner.execute_manual_apply,
        request_preparer=owner.prepare_manual_apply, requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
        checkpoint_prepare_handler=lambda *_: {"ok": True, "archiveAssetPaths": ["Assets/Main.unity"]},
    )
    request = approval.create_apply_request({
        "target_tool": apply["tool"], "arguments": {**apply["arguments"], "projectPath": str(project)},
    })
    assert live["Avatar/Body"][1] == example["initialWeight"] == 80
    approval_id = request["approval"]["id"]
    approval.approve(approval_id)
    applied = approval.apply_approved({"approval_id": approval_id})
    assert applied["approval"]["status"] == "applied", applied
    verified, = applied["result"]["verifiedChanges"]
    assert verified["verified"] and verified["actualWeight"] == example["states"]["A"] == 65
    assert {(row["rendererPath"], row["currentWeight"]) for row in read(calls["readTrial"])["blendshapes"]} == {
        ("Avatar/Body", 65), ("Avatar/CoatA/Mesh", 17),
    }


def test_state_clips_and_identical_shared_rows_reach_core(example, monkeypatch):
    calls = example["calls"]
    states = calls["writeStateCurves"]
    batch = states["arguments"]
    single = {k: v for k, v in batch.items() if k != "clips"}
    single.update(batch["clips"][0])
    transport = Mock(return_value={"ok": True})
    monkeypatch.setattr(server, "invoke_unity_mcp", transport)
    monkeypatch.setattr(server, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(server, "extract_tool_result_payload", lambda value: value)

    def send(tool, arguments):
        assert tool == "vrcforge_write_animation_curve"
        jsonschema.validate(arguments, ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA)
        assert server.write_animation_curve_sync(arguments, preview=True)["ok"]
        _, core_tool, core = transport.call_args.args
        assert core_tool == "vrc_write_animation_curve" and core["animatorRootPath"] == "Avatar"
        return core

    first = send(states["tool"], single)
    expanded = send(states["tool"], batch)["clips"]
    assert {k: first[k] for k in ("clipPath", "curves")} == expanded[0]
    read = calls["readStateCurves"]
    scan = Mock(return_value={"ok": True})
    monkeypatch.setattr(server, "run_unity_artifact_scan_sync", scan)
    assert server.AGENT_GATEWAY._tools[read["tool"]].handler(read["arguments"])["ok"]
    _, core_tool, _, selection, _ = scan.call_args.args
    assert core_tool == "vrc_scan_animation_bindings" and selection["bindingView"] == "details"
    observed = {}
    selector, = selection["bindingSelectors"]
    for clip in expanded:
        curve, = clip["curves"]
        assert curve["bindingPath"] == selector["path"] == "Body"
        assert curve["propertyName"] == selector["propertyName"] == "blendShape.SleeveFit"
        assert curve["componentType"] == selector["componentType"] == "UnityEngine.SkinnedMeshRenderer"
        observed[Path(clip["clipPath"]).stem] = curve["constantFloat"]
    assert observed == example["states"] == {"A": 65, "B": 25, "Original": 10}
    assert [c["clipPath"] for c in expanded] == selection["clipPaths"]

    shared = calls["writeSharedCurves"]
    shared_clips = send(shared["tool"], shared["arguments"])["clips"]
    assert [c["clipPath"] for c in shared_clips] == [c["clipPath"] for c in expanded[:2]]
    shared_curve, = shared_clips[0]["curves"]
    assert shared_clips[0]["curves"] == shared_clips[1]["curves"]
    assert (shared_curve["bindingPath"], shared_curve["propertyName"], shared_curve["constantFloat"]) == (
        "Body", "blendShape.CuffClearance", 40,
    )


def test_ma_example_updates_the_inspected_sync_instance(example, monkeypatch):
    update = example["calls"]["updateSync"]
    identity = "GlobalObjectId_V1-2-00000000000000000000000000000001-302-0"
    components = [{}, {}, {"Bindings": []}]
    transport_calls = []

    def core(_settings, tool, arguments, **_options):
        transport_calls.append(tool)
        assert arguments["gameObjectPath"] == "Avatar/CoatA/Mesh"
        assert arguments["componentType"] == "nadena.dev.modular_avatar.core.ModularAvatarBlendshapeSync"
        if tool == "vrc_add_modular_avatar_component":
            assert arguments["action"] == "update" and arguments["preview"] is False
            assert (arguments["componentIndex"], arguments["expectedComponentGlobalObjectId"]) == (2, identity)
            count = len(components)
            components[arguments["componentIndex"]].update(arguments["fields"])
            payload = {"ok": True, "updatedComponent": True, "addedComponent": False, "componentIndex": 2,
                       "componentGlobalObjectId": identity, "before": {"count": count}, "after": {"count": len(components)}}
        elif tool == "vrc_inspect_modular_avatar_component":
            payload = {"ok": True, "present": True, "count": len(components), "references": [],
                       "sceneDirty": True, "type": arguments["componentType"]}
        else:
            assert tool == "vrc_get_property"
            payload = {"ok": True, "propertyValue": components[arguments["componentIndex"]][arguments["propertyPath"]]}
        return server.McpResult(exit_code=0, stdout="ok", stderr="", payload={"data": payload})

    monkeypatch.setattr(server, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(server, "invoke_unity_mcp", core)
    registered = server.AGENT_GATEWAY._write_handlers[update["tool"]]
    applied = registered.handler(update["arguments"])
    result = registered.verification_finalize_handler(update["arguments"], {}, applied)
    assert result.get("verified") is True, result
    assert result["readback"]["fields"]["Bindings"] == [
        {"ReferenceMesh": {"referencePath": "Body"}, "Blendshape": "SleeveFit", "LocalBlendshape": "SleeveFit"},
    ]
    assert transport_calls == ["vrc_add_modular_avatar_component", "vrc_inspect_modular_avatar_component", "vrc_get_property"]
