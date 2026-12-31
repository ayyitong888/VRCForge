"""World-domain composition through the native call_batch and approval paths."""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from backend.host import composition
from backend.unity import scene
from tests.test_prepared_add_outfit_workflow import _mcp

from backend.unity.transaction_contract import NAME
from tests.test_batch_writes import group
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch, batch_result
from tests.test_native_runtime_gateway import finish, run
from tests.test_unity_edit_transaction import transaction_service  # noqa: F401


@pytest.mark.parametrize("observe_failure", [False, True])
def test_world_renderer_material_slot_and_scene_save_use_generic_batch(group, monkeypatch, observe_failure):
    renderer_id = "GlobalObjectId_V1-2-123-456-0"
    material_id = "GlobalObjectId_V1-2-789-101-0"
    group["source"] = []
    inspect = "vrcforge_get_gameobject"
    group["gateway"]._tools[inspect] = replace(composition.AGENT_GATEWAY._tools[inspect])
    gateway, model = setup_group(group, monkeypatch, "roslyn_full_auto")
    observations = []

    def readback(settings, name, args, **kwargs):
        assert name == "vrc_get_gameobject"
        observations.append(dict(args))
        if not group["apply"]:
            assert args["gameObjectPath"] == "World/Renderer"
            return _mcp({"ok": True, "globalObjectId": renderer_id, "components": ["MeshRenderer"]})
        assert args["globalObjectId"] == renderer_id
        if observe_failure:
            return _mcp({"ok": False, "error": "readback unavailable"})
        return _mcp({"ok": True, "globalObjectId": renderer_id, "materialGlobalObjectId": material_id,
                     "slot": 0, "persisted": True})

    monkeypatch.setattr(scene, "load_dashboard_settings", lambda _: SimpleNamespace())
    monkeypatch.setattr(scene, "invoke_unity_mcp", readback)
    scene_path = group["project"] / "Assets" / "World.unity"
    scene_path.parent.mkdir(parents=True, exist_ok=True)
    scene_path.write_text("scene", encoding="utf-8")
    scene_path.with_suffix(".unity.meta").write_text("scene-meta", encoding="utf-8")
    (scene_path.parent / "World/Materials").mkdir(parents=True)
    # Keep the production transaction/approval chain; only its Unity boundary is simulated.
    def preview(_params, name, plan):
        assert name == "vrc_execute_transaction"
        assert [row["op"] for row in plan["steps"]] == ["material", "slot"]
        assert plan["steps"][1]["args"]["target"] == renderer_id
        assert plan["steps"][1]["args"]["material"] == {"$ref": "material.material"}
        group["preview"].append(plan)
        return {"ok": True, "preview": True, "scope": {
            "project": str(group["project"]), "existing": ["Assets/World.unity", "Assets/World.unity.meta"],
            "directories": [],
            "objects": {renderer_id: {"materialSlots": [None]}},
            "diff": [{"id": row["id"], "op": row["op"], "after": row["args"]} for row in plan["steps"]],
            "memory": {"assets": {}, "scene": {"path": "Assets/World.unity", "handle": 7,
                                                       "dirty": False, "digest": "scene-memory"}},
            "scene": "Assets/World.unity", "sceneHandle": 7,
            "files": {"Assets/World.unity": ["scene-guid", "scene-file", "scene-meta"]},
            "absent": ["Assets/World/Materials/Wall.mat", "Assets/World/Materials/Wall.mat.meta"]}}

    from backend.unity import transaction, scene_authoring
    from approved_unity_execution import current_approved_unity_execution
    from backend.unity.transaction_contract import CORE

    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", preview)

    def apply(name, _params, plan):
        from backend.unity.footprint import created_asset_hashes

        assert name == NAME and not plan["preview"]
        current_approved_unity_execution().claim(CORE, plan, group["project"]).complete()
        group["apply"].append(plan)
        scene_path.write_text("slot 0: " + material_id, encoding="utf-8")
        for path in plan["scope"]["absent"]:
            (group["project"] / path).write_text("simulated", encoding="utf-8")
        return {"ok": True, "verified": True, "changed": True, "mutationStarted": True,
                "verifiedSteps": ["material", "slot"], "stepsCompleted": 2, "sceneSaved": True,
                "outputs": {"material": {"globalObjectId": material_id}},
                "persistedFiles": created_asset_hashes(group["project"],
                    plan["scope"]["existing"] + plan["scope"]["absent"]),
                "readback": {"rendererGlobalObjectId": renderer_id, "materialGlobalObjectId": material_id}}

    monkeypatch.setattr(scene_authoring, "_invoke", apply)
    steps = [
        {"id": "renderer", "tool": inspect, "arguments": {
            "projectPath": str(group["project"]), "gameObjectPath": "World/Renderer"}},
        {"id": "world", "tool": "unity_execute_transaction", "arguments": {
            "mode": "apply", "projectPath": str(group["project"]), "steps": [
                {"id": "material", "op": "material", "args": {"path": "Assets/World/Materials/Wall.mat", "shader": "Standard"}},
                {"id": "slot", "op": "slot", "args": {
                    "target": {"$from": "renderer", "pointer": "/globalObjectId"},
                    "material": {"$ref": "material.material"}, "index": 0}},
            ]}},
        {"id": "readback", "tool": inspect, "arguments": {"projectPath": str(group["project"]),
            "globalObjectId": {"$from": "renderer", "pointer": "/globalObjectId"}}},
    ]
    # The ordinary read is ordered after the committed write group without business-name routing.
    change = "Create and bind the material, save the scene, then inspect the slot."
    model.replies = iter([batch(*steps, requested_change=change), finish])
    result = run(gateway, group["project"], message=change,
                 history=[{"role": "user", "content": "Use the active World scene."}], maxAgenticTurns=2)
    assert "error" not in result, result
    assert not group["review"]
    assert len(group["preview"]) == len(group["checkpoint"]) == len(group["apply"]) == 1, result
    approved, = group["owner"]._ports.state.approvals.values()
    assert approved["status"] == "applied"
    assert group["apply"][0]["steps"][1]["args"]["target"] == renderer_id
    receipt = batch_result(model)
    assert not receipt["batch"]["notExecuted"], receipt
    assert receipt["observations"][0]["stepId"] == "renderer"
    assert receipt["observations"][1]["stepIds"] == ["world"]
    assert len(observations) == 2
    assert group["apply"][0]["scope"]["memory"]["scene"]["path"] == "Assets/World.unity"
    if observe_failure:
        assert receipt["batch"]["observationComplete"] is False
        assert receipt["batch"]["summary"] == "写已提交、观察未完成"
    else:
        assert receipt["observations"][-1]["stepId"] == "readback"
        assert "persisted=true" in receipt["observations"][-1]["observation"].lower()
