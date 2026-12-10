from backend.unity import write_previews
from backend.unity import asset_previews
from copy import deepcopy
from pathlib import Path

import pytest

from backend.host import composition
from execution_target import EXECUTION_TARGET_SCHEMA
from renderer_material_slot_assignment import TOOL_NAME


def _request(project_root):
    return {
        "projectPath": str(project_root),
        "assignments": [
            {
                "rendererPath": "Avatar/Body",
                "rendererComponentId": "a" * 64,
                "slotIndex": 0,
                "newMaterialAssetPath": "Assets/New.mat",
            }
        ],
    }


def _resolved_avatar(project_root):
    scene_path = project_root / "Assets" / "Main.unity"
    return {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": "avatar",
        "project": {"root": str(project_root)},
        "editor": {"unityPid": 1234, "processStartTime": "1", "coreInstanceId": "synthetic"},
        "scene": {"absolutePath": str(scene_path), "guid": "1" * 32, "digest": "2" * 64},
        "avatar": {"globalObjectId": "avatar-id", "exactHierarchyPath": "Avatar"},
    }


def _preview():
    row = _request(Path("D:/SyntheticUnity"))["assignments"][0]
    before_material = {
        "name": "Old", "shader": "lilToon", "renderQueue": 2000,
        "assetPath": "Assets/Old.mat", "assetGuid": "b" * 32, "assetLocalId": 2100000,
    }
    new_material = {
        "name": "New", "shader": "lilToon", "renderQueue": 2000,
        "assetPath": "Assets/New.mat", "assetGuid": "d" * 32, "assetLocalId": 2100000,
    }
    before = {
        "rendererPath": row["rendererPath"],
        "rendererComponentId": row["rendererComponentId"],
        "rendererComponentType": "UnityEngine.SkinnedMeshRenderer",
        "rendererComponentIndex": 0,
        "slots": ["Assets/Old.mat|" + "b" * 32 + "|2100000"],
    }
    after = deepcopy(before)
    after["slots"][0] = "Assets/New.mat|" + "d" * 32 + "|2100000"
    plan = {
        "scene": {
            "scenePath": "Assets/Main.unity", "sceneGuid": "1" * 32,
            "sceneHandle": 1, "sceneFileVersion": "123:456:789:1024",
            "sceneFileDigest": "7" * 64, "sceneMetaDigest": "8" * 64, "sceneMetaIdentity": "meta",
        },
        "beforeRenderers": [before],
        "afterRenderers": [after],
        "assignments": [{**row, "beforeMaterial": before_material, "newMaterial": new_material}],
    }
    return {
        "schema": "vrcforge.renderer_material_slot.v1", "batch": True, "preview": True,
        "verified": True, "mutationStarted": False, "applied": False, "committed": False,
        "sceneSaved": False, "persistedReadback": False, "plan": plan,
        "assetDependencyHashes": {"Assets/Old.mat": "1" * 32, "Assets/New.mat": "2" * 32},
    }


def test_expanded_target_keeps_existing_preparer_path(monkeypatch, tmp_path):
    (tmp_path / "Assets").mkdir()
    request = _request(tmp_path)
    resolved = _resolved_avatar(tmp_path)
    request["executionTarget"] = resolved
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", lambda *_args: _preview())

    canonical, approval = write_previews.prepare_renderer_material_slot_request(request, None)
    canonical_direct, approval_direct = write_previews.prepare_renderer_material_slot_request(_request(tmp_path), None)

    assert canonical["executionTarget"] == resolved
    assert approval["batch"] is True
    assert "executionTarget" not in canonical_direct
    assert approval_direct["batch"] is True
