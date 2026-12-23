import pytest

from backend.common.values import McpResult
from backend.host import composition as host
from backend.unity import editor, scene
from unity_execution_plans_scene import build_scene_execution_plan
from unity_mcp_tool_contract import PLANNING_TOOL_NAMES


@pytest.mark.parametrize("tool,handler,args", [
    ("create_gameobject", scene.create_gameobject_sync, {"name": "Floor", "primitiveType": "Cube"}),
    ("set_gameobject_layer", scene.set_gameobject_layer_sync, {"globalObjectId": "floor-id", "layer": 0}),
])
def test_approved_scene_call_matches_dispatch(monkeypatch, tool, handler, args):
    calls = []
    monkeypatch.setattr(scene, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(scene, "emit_log", lambda *_: None)

    def invoke(settings, name, request, **kwargs):
        calls.append((name, request))
        return McpResult(0, "", "", {"data": {"ok": True}})

    monkeypatch.setattr(scene, "invoke_unity_mcp", invoke)
    assert handler(args)["ok"]
    assert calls == build_scene_execution_plan("vrcforge_" + tool, args)
    assert calls[0][0] not in PLANNING_TOOL_NAMES
    assert args.items() <= calls[0][1].items()


@pytest.mark.parametrize("handler,tool,args", [
    (editor.list_execution_targets_sync, "vrc_get_execution_targets",
     {"scope": "component", "sceneSearch": True, "scenePath": "Assets/Main.unity",
      "parentGlobalObjectId": "room", "name": "Wall", "componentType": "UnityEngine.BoxCollider",
      "offset": 2, "maxItems": 1}),
    (editor.physics_query_sync, "vrc_physics_query",
     {"queryType": "raycast", "origin": {"x": 0, "y": 2, "z": 0}, "direction": {"x": 0, "y": -1, "z": 0},
      "distance": 4, "layerMask": -1, "triggerPolicy": "Ignore", "scenePath": "Assets/Main.unity"}),
    (editor.physics_query_sync, "vrc_physics_query",
     {"queryType": "overlapBox", "center": {"x": 0, "y": 1, "z": 0}, "halfExtents": {"x": .4, "y": .9, "z": .4},
      "rotation": {"x": 0, "y": 45, "z": 0}, "layerMask": 1, "triggerPolicy": "Collide"}),
])
def test_scene_reads_preserve_scope_and_partial_results(monkeypatch, tmp_path, handler, tool, args):
    monkeypatch.setattr(editor, "load_dashboard_settings", lambda *_: object())

    def invoke(settings, name, request):
        assert name == tool and name in PLANNING_TOOL_NAMES and request == args
        return McpResult(0, "", "", {"data": {"targets": [], "complete": False, "truncated": True}})

    monkeypatch.setattr(editor, "invoke_unity_mcp", invoke)
    result = handler({"projectPath": str(tmp_path), **args})
    assert result["ok"] and not result["complete"] and result["truncated"]


def test_scene_tool_catalog_exposes_reads_before_writes():
    catalog = host.create_runtime_planner_catalog()
    for phase in ("planning", "execution"):
        tools = {tool.runtime_name: tool for tool in catalog.read(phase, project_context_active=True).visible_tools}
        for name, key in (("physics_query", "layerMask"), ("list_execution_targets", "sceneSearch"),
                          ("create_gameobject", "primitiveType"), ("set_gameobject_layer", "layer")):
            write = name in ("create_gameobject", "set_gameobject_layer")
            full = "vrcforge_" + name
            if write and phase == "planning":
                assert full not in tools
                continue
            assert key in tools[full].input_schema["properties"]
            external = host.AGENT_GATEWAY.external_catalog
            descriptor = external.shared_agent_tool_descriptor(
                full, write=write, exposure_layer=phase, block=external.external_mcp_tool_block_for_name(full, write=write),
            )
            assert key in descriptor["inputSchema"]["properties"]
