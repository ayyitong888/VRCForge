"""Execute public Python callback and exact C# creation statement, without Unity writes."""
from types import SimpleNamespace
import ast
import os
from pathlib import Path
import subprocess

import pytest
from backend.common import values as backend_values
from unity_execution_plans_scene import build_unpack_prefab_request

from test_constraint_conversion_scope_runtime import run

ROOT = Path(__file__).resolve().parents[1]


def read(path):
    revision = os.environ.get("VRCFORGE_GAMEOBJECT_GIT_REF")
    return (subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=ROOT,
        text=True, encoding="utf-8") if revision else (ROOT/path).read_text(encoding="utf-8-sig"))


@pytest.mark.parametrize("preview", [False, True])
def test_unpack_public_callback_preserves_identity_guards(preview):
    path = "backend/unity/import_jobs.py"
    revision = os.environ.get("VRCFORGE_GAMEOBJECT_GIT_REF")
    if revision and subprocess.run(["git", "cat-file", "-e", f"{revision}:{path}"], cwd=ROOT, capture_output=True).returncode:
        path = "dashboard_server.py"
    module = ast.parse(read(path))
    callback = next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == "unpack_prefab_sync")
    calls = []
    response = backend_values.McpResult(1, "", "", {"ok": False, "error": "identity mismatch"})
    logs = SimpleNamespace(emit_log=lambda *args: None)
    env = {"Any": object, "unity_scene": SimpleNamespace(build_gameobject_target=lambda p: p["gameObjectPath"]),
        "build_unpack_prefab_request": build_unpack_prefab_request,
        "build_agent_connection_request": lambda p: p, "load_dashboard_settings": lambda p: {},
        "invoke_unity_mcp": lambda settings, tool, request: calls.append((tool, request)) or response,
        "backend_values": backend_values, "ensure_dict_payload": backend_values.ensure_dict_payload,
        "DASHBOARD_LOGS": logs, "emit_log": logs.emit_log}
    # Git-ref replays can select callbacks that used the original bare names.
    if os.environ.get("VRCFORGE_GAMEOBJECT_GIT_REF"):
        env.update(build_gameobject_target=env["unity_scene"].build_gameobject_target,
                   extract_tool_result_payload=backend_values.extract_tool_result_payload, emit_log=logs.emit_log)
    exec(compile(ast.Module(body=[callback], type_ignores=[]), path, "exec"), env)
    identities = {"expectedGlobalObjectId": "object-before", "expectedPrefabGuid": "prefab-before",
        "expectedScenePath": "Assets/Before.unity"}
    params = {"projectPath": "D:/Example", "gameObjectPath": "Avatar/Clothing", "preview": preview, **identities}
    params["approvedObjectReceiptNonce"] = "a" * 64
    result = env["unpack_prefab_sync"](params)
    assert "approvedObjectReceiptNonce" not in calls[0][1]
    assert result["ok"] is False
    assert calls[0][0] == "vrc_unpack_prefab"
    for key, value in identities.items():
        assert calls[0][1].get(key) == value, f"Public callback discarded {key}"
    assert calls[0][1]["preview"] is preview
    assert calls[0][1]["mode"] == "completely", "Nested prefab instances must be editable too"
    env["unpack_prefab_sync"]({"gameObjectPath": "Avatar/Clothing"})
    assert not any(key in calls[1][1] for key in identities), "optional guards were invented"
    env["unpack_prefab_sync"]({"gameObjectPath": "Avatar/Clothing", "mode": "outermost"})
    assert calls[2][1]["mode"] == "outermost", "Keep explicit mode selection available"


def test_prefab_is_created_in_resolved_parent_scene(tmp_path):
    source = read("Assets/VRCForge/Editor/Generic/UnityAssetPrefabCrud.cs")
    source = source.split("public static class InstantiatePrefabTool", 1)[1].split("public static class UnpackPrefabTool", 1)[0]
    start = source.index("var instance = PrefabUtility.InstantiatePrefab(")
    creation = source[start:source.index(";", start) + 1]
    run(tmp_path, r'''
      using System;
      class Scene { public string name; public int creations; }
      class GameObject { public Scene scene; }
      class PrefabUtility {
        public static Scene active = new Scene { name = "UnrelatedActive" };
        // Unity 2022.3 documented default overload creates in active scene.
        public static object InstantiatePrefab(object asset) { return InstantiatePrefab(asset, active); }
        public static object InstantiatePrefab(object asset, Scene scene) { scene.creations++; return new GameObject { scene = scene }; }
      }
      class Probe {
        static GameObject Create(Scene scene) { object asset = new object();
    ''' + creation + r'''
          return instance;
        }
        static int Main() {
          var parentScene = new Scene { name = "SelectedParentScene" };
          var created = Create(parentScene);
          if(created.scene != parentScene || parentScene.creations != 1 || PrefabUtility.active.creations != 0)
            throw new Exception("Prefab created in unrelated active scene instead of resolved parent scene");
          var root = Create(PrefabUtility.active);
          if(root.scene != PrefabUtility.active) throw new Exception("root creation changed");
          return 0;
        }
      }
    ''')
