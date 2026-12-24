from backend.unity.mesh_triangle_audit import build_scene_mesh_audit
from optimization_service import build_optimization_tool_result


def test_triangle_risk_uses_object_name_mesh_name_and_model_path_only():
    cases = [
        ("Hair", "Part", "Model", "hair"),
        ("Part1", "Skirt", "Model", "clothing"),
        ("Part2", "Part", "Ribbon", "low-risk accessory"),
        ("Glasses", "Part", "Model", "low-risk accessory"),
        ("Shoes", "Part", "Model", "low-risk accessory"),
        ("Part3", "Skin", "Model", "body"),
        ("Body", "Part", "Model", "body"),
        ("Part4", "Part", "Model", "unknown"),
    ]
    rows = [
        {
            "gameObjectPath": f"Avatar/{name}" if name == "Hair" else f"Avatar/Body/{name}",
            "meshName": mesh,
            "assetPath": f"Assets/Models/{model}.fbx",
            "rendererType": "UnityEngine.SkinnedMeshRenderer",
            "scenePath": "Assets/Room.unity",
            "rendererComponentId": "Face-1" if name == "Part4" else name,
            "triangleCount": 12,
        }
        for name, mesh, model, _ in cases
    ]
    result = build_scene_mesh_audit({"meshTriangleScan": {"rows": rows}}, {})
    assert {row["rendererPath"].split("/")[-1]: row["riskClass"] for row in result["renderers"]} == {
        name: risk for name, _, _, risk in cases
    }
    assert result["summary"]["highRiskCandidateCount"] == 2


def test_texture_audit_distinguishes_object_and_scene_sources_before_paging():
    inventory = {
        "sceneTextures": [
            {"assetPath": "Assets/Room.exr", "sourceKind": "lightmap", "bytes": 200},
            {"assetPath": "Assets/Sky.hdr", "sourceKind": "skybox", "bytes": 100},
            {"assetPath": "Assets/Shared.png", "sourceKind": "skybox", "bytes": 50},
        ],
        "materials": [{"name": "Panel", "textures": [
            {"assetPath": "Assets/Shared.png", "sourceKind": "material", "bytes": 50},
            {"assetPath": "Assets/Wall.png", "textureName": "Wall", "bytes": 25},
        ]}],
    }
    validation = {"sources": {"materials": {"payload": {"inventory": inventory}}}}
    tool = "optimization.texture-vram-audit"
    scoped = build_optimization_tool_result(tool, {"avatarPath": "Room/Wall", "limit": 1}, validation)["result"]
    assert scoped["summary"]["knownTextureCount"] == 2
    assert scoped["paging"]["remaining"] == 1
    assert scoped["textures"][0]["name"] == "Assets/Shared.png"
    assert scoped["textures"][0]["sourceKind"] == "material"

    whole = build_optimization_tool_result(tool, {}, validation)["result"]
    assert whole["summary"]["knownTextureCount"] == 4
    lightmap, skybox, shared, wall = whole["textures"]
    assert lightmap["sourceKind"] == "lightmap"
    assert skybox["sourceKind"] == "skybox"
    assert set(shared["sourceKinds"]) == {"material", "skybox"}
    assert wall["sourceKind"] == "material"
