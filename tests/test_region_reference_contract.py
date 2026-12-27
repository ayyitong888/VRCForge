import json
from types import SimpleNamespace

import pytest

from backend.common.values import McpResult
from backend.host import composition
from backend.tasks.todo_regional_geometry import covered_limb_fit_readback, deformation_allows_completion
from backend.tools.argument_validation import tool_argument_validator
from backend.unity import skinning
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


def test_regional_reference_inputs_and_findings_reach_the_agent(monkeypatch):
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    project = "D:/Unity/Avatar"
    arguments = {
        "gameObjectPath": "TestAvatar/Body",
        "componentIndex": 0,
        "boneRegion": "TestAvatar/Rig/Bone.036",
        "referenceGameObjectPath": "ReferenceAvatar/Body",
        "footwearRendererPaths": ["TestAvatar/Left Shoe"],
        "referencePlane": {"point": {"x": 0, "y": 1, "z": 0}, "normal": {"x": 0, "y": 1, "z": 0}},
    }
    expected = {
        "boneRegion": "TestAvatar/Rig/Bone.036",
        "regionMeasuredVertexCount": 16,
        "referenceGeometry": {"removedTriangleCount": 3},
        "footGeometry": {"soleHeightMeters": -0.012},
        "geometryFindings": [{"severity": "abnormal", "code": "regional_topology_loss"}],
    }
    params = {"projectPath": project, **arguments}
    validator = tool_argument_validator(canonical_unity_read_tool_input_schema(tool))
    assert validator.is_valid(params)
    assert validator.is_valid({key: params[key] for key in ("projectPath", "gameObjectPath", "componentIndex")})
    assert not validator.is_valid({key: value for key, value in params.items() if key != "referencePlane"})
    assert not validator.is_valid({**params, "boneRegion": ""})

    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda _: SimpleNamespace())

    def core(_settings, command, request, *, preserve_tool_error):
        assert command == "vrc_inspect_skinned_mesh_deformation"
        assert request == arguments and preserve_tool_error
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": expected})

    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    response = composition.AGENT_GATEWAY._tools[tool].handler(params)
    assert response == {"ok": True, **expected, "regionMeasurementSummary": "TestAvatar/Rig/Bone.036 实测 16 个点"}
    observation = composition.RUNTIME_PLANNER.projection.observe_result({
        "kind": "read", "status": "executed", "tool": tool, "result": response,
    })
    evidence, _ = json.JSONDecoder().raw_decode(observation["observation"].split("structuredEvidence=", 1)[1])
    assert {key: evidence["data"][key] for key in expected} == expected


def test_chest_fit_options_keep_declared_alternatives_separate_from_landmarks(monkeypatch):
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    request = {
        "gameObjectPath": "Avatar/Body", "componentIndex": 0, "boneRegion": "Avatar/Rig/A",
        "referenceGameObjectPath": "Reference/Body",
        "chestBlendshapeNames": ["Flat", "Small", "Large", "Independent"],
        "exclusiveChestBlendshapeNames": ["Small", "Large"],
        "measureChestShape": False,
        "orderedLayerRendererPaths": ["Avatar/Underlayer", "Avatar/Dress", "Avatar/Apron"],
    }
    params = {"projectPath": "D:/Unity/Avatar", **request}
    validator = tool_argument_validator(canonical_unity_read_tool_input_schema(tool))
    assert validator.is_valid(params)
    assert not validator.is_valid({**params, "boneRegion": ""})
    assert not validator.is_valid({**params, "orderedLayerRendererPaths": ["Avatar/Dress", "Avatar/Dress"]})
    for required in ("referenceGameObjectPath", "chestBlendshapeNames", "boneRegion"):
        assert not validator.is_valid({key: value for key, value in params.items() if key != required})

    def core(_settings, command, arguments, *, preserve_tool_error):
        assert command == "vrc_inspect_skinned_mesh_deformation"
        assert arguments == request and preserve_tool_error
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": {
            "chestGeometry": {"shapeStatus": "not_applicable", "coActive": True},
            "layerFit": {"status": "protrusion", "activeLayerPairs": [
                {"innerPath": "Avatar/Dress", "outerPath": "Avatar/Apron", "confirmedProtrudingCount": 2},
            ]},
        }})

    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda _: SimpleNamespace())
    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    response = composition.AGENT_GATEWAY._tools[tool].handler(params)
    assert response["chestGeometry"] == {"shapeStatus": "not_applicable", "coActive": True}
    assert response["layerFit"]["activeLayerPairs"][0]["confirmedProtrudingCount"] == 2


def test_generic_region_geometry_inputs_are_explicit_and_forwarded(monkeypatch):
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    request = {
        "gameObjectPath": "Avatar/Body", "componentIndex": 0,
        "boneRegion": "Avatar/Rig/UnknownRegion",
        "referencePlane": {"point": {"x": 0, "y": 1, "z": 0}, "normal": {"x": 0, "y": 1, "z": 0}},
        "blendshapeNames": ["FitA", "FitB", "Other"],
        "exclusiveBlendshapeNames": ["FitA", "FitB"],
        "orderedLayerRendererPaths": ["Avatar/Layer1", "Avatar/Layer2"],
        "compareEachLayerToInner": True,
    }
    params = {"projectPath": "D:/Unity/Avatar", **request}
    validator = tool_argument_validator(canonical_unity_read_tool_input_schema(tool))
    assert validator.is_valid(params)
    assert not validator.is_valid({**params, "boneRegion": ""})

    def core(_settings, command, arguments, *, preserve_tool_error):
        assert command == "vrc_inspect_skinned_mesh_deformation"
        assert arguments == request and preserve_tool_error
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": {
            "boneRegion": request["boneRegion"],
            "blendshapeGroup": {"mutuallyExclusiveGroupCoActive": False},
            "regionPlaneGeometry": {"geometryKind": "signed_region_plane"},
        }})

    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda _: SimpleNamespace())
    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    response = composition.AGENT_GATEWAY._tools[tool].handler(params)
    assert response["blendshapeGroup"]["mutuallyExclusiveGroupCoActive"] is False
    assert response["regionPlaneGeometry"]["geometryKind"] == "signed_region_plane"


@pytest.mark.parametrize("paths", [["Avatar/Sleeve"], []])
def test_limb_coverage_inputs_and_results_cross_the_registered_reader(monkeypatch, paths):
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    request = {"gameObjectPath": "Avatar/Body", "componentIndex": 0, "boneRegion": "Avatar/Rig/B",
               "clothingRendererPaths": paths}
    params = {"projectPath": "D:/Unity/Avatar", **request}
    validator = tool_argument_validator(canonical_unity_read_tool_input_schema(tool))
    assert validator.is_valid(params)
    assert not validator.is_valid({**params, "boneRegion": ""})
    assert not validator.is_valid({key: value for key, value in params.items() if key != "boneRegion"})

    def core(_settings, command, arguments, *, preserve_tool_error):
        assert command == "vrc_inspect_skinned_mesh_deformation"
        assert arguments == request and preserve_tool_error
        facts = {"boneRegion": "Avatar/Rig/B", "avatarPath": "Avatar", "gameObjectPath": "Avatar/Body",
                 "limbCoveringRendererPaths": paths}
        if paths:
            facts["limbRestDiameterMm"] = 60
            facts["layerFit"] = {
                "declaredLayers": [{"path": path, "active": True} for path in ("Avatar/Body", *paths)],
                "activeLayerPairs": [{"innerPath": "Avatar/Body", "outerPath": paths[0], "candidateVertexCount": 100,
                                      "confirmedClearCount": 29, "confirmedProtrudingCount": 9, "indeterminateCount": 62,
                                      "maximumConfirmedDepthMm": 8}],
            }
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": facts})

    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda _: SimpleNamespace())
    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    response = composition.AGENT_GATEWAY._tools[tool].handler(params)
    assert response["limbCoveringRendererPaths"] == paths
    if not paths:
        assert "coveredLimbFit" not in response
        return
    fit, = response["coveredLimbFit"]
    assert fit == {
        "innerPath": "Avatar/Body", "outerPath": paths[0], "candidateVertexCount": 100,
        "confirmedClearCount": 29, "confirmedProtrudingCount": 9, "indeterminateCount": 62,
        "maximumConfirmedDepthMm": 8, "indeterminateRatio": 0.62,
    }


def test_partial_layer_samples_preserve_missing_and_reported_values():
    body, sleeve, lining = "Avatar/Body", "Avatar/Sleeve", "Avatar/Lining"
    result = {
        "boneRegion": "Avatar/Rig/B", "avatarPath": "Avatar", "gameObjectPath": body,
        "limbCoveringRendererPaths": [sleeve, lining],
        "layerFit": {
            "declaredLayers": [{"path": path, "active": True} for path in (body, sleeve, lining)],
            "activeLayerPairs": [{"innerPath": body, "outerPath": sleeve, "confirmedProtrudingCount": 9,
                                  "maximumConfirmedDepthMm": None}],
        },
    }
    assert covered_limb_fit_readback(result) == [
        {"innerPath": body, "outerPath": sleeve, "confirmedProtrudingCount": 9, "maximumConfirmedDepthMm": None},
        {"innerPath": body, "outerPath": lining},
    ]


def test_deformation_read_validity_depends_on_measured_points_and_requested_region():
    result = {"boneRegion": "Avatar/Rig/B", "regionVertexCount": 65, "regionFiniteVertexCount": 64,
              "regionMeasuredVertexCount": 54, "collapsedVertexRatio": 54 / 65, "bakedToRestScaleRatio": 0.4332}
    receipt = {"arguments": {"boneRegion": "Avatar/Rig/B"}, "result": result}
    assert deformation_allows_completion(receipt)
    assert not deformation_allows_completion({**receipt, "arguments": {"boneRegion": "forearm_right"}})
    for count in (0, None, True, 66, 65):
        assert not deformation_allows_completion({**receipt, "result": {**result, "regionMeasuredVertexCount": count}})


@pytest.mark.parametrize("include", [None, False])
def test_regional_suspect_blendshapes_reach_the_agent_or_respect_opt_out(monkeypatch, include):
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    request = {"gameObjectPath": "Example/Body", "componentIndex": 0, "boneRegion": "Avatar/Rig/C"}
    if include is not None:
        request["includeSuspectBlendshapes"] = include
    params = {"projectPath": "D:/Unity/Avatar", **request}
    suspects = [
        {"name": "SleeveFit", "currentWeight": 67.0, "affectedVertexCount": 31,
         "rmsDisplacementMeters": 0.02, "maximumDisplacementMeters": 0.03},
    ]
    geometry = {"boneRegion": "Avatar/Rig/C", "regionMeasuredVertexCount": 31,
                "geometryFindings": [{"code": "regional_vertices_collapsed", "collapsedVertexCount": 31}]}
    if include is not False:
        geometry["suspectBlendshapes"] = suspects
    schema = canonical_unity_read_tool_input_schema(tool)
    validator = tool_argument_validator(schema)
    assert schema["properties"]["includeSuspectBlendshapes"]["default"] is True
    assert validator.is_valid(params)
    assert not validator.is_valid({**params, "includeSuspectBlendshapes": "false"})

    def core(_settings, command, arguments, *, preserve_tool_error):
        assert command == "vrc_inspect_skinned_mesh_deformation"
        assert arguments == request and preserve_tool_error
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": geometry})

    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda _: SimpleNamespace())
    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    response = composition.AGENT_GATEWAY._tools[tool].handler(params)
    assert response == {**geometry, "ok": True, "regionMeasurementSummary": "Avatar/Rig/C 实测 31 个点"}
    observation = composition.RUNTIME_PLANNER.projection.observe_result({
        "kind": "read", "status": "executed", "tool": tool, "result": response,
    })
    evidence, _ = json.JSONDecoder().raw_decode(observation["observation"].split("structuredEvidence=", 1)[1])
    assert {key: evidence["data"][key] for key in geometry} == geometry
    assert ("suspectBlendshapes" in evidence["data"]) == (include is not False)
