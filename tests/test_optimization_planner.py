from __future__ import annotations
from backend.unity import write_previews
from backend.unity import checkpoint_io

import copy
from dataclasses import replace
from pathlib import Path
from unittest.mock import create_autospec

import pytest
from fastapi.testclient import TestClient

from backend.unity import editor as unity_editor, inspection, optimization, scene as unity_scene
from backend.common import values as backend_values
from backend.tools import contracts as tool_contracts
from backend.host import composition
from backend.host.gateway import AgentGateway
from dashboard_api_models import OptimizationApplyRequest, OptimizationPlanRequest, OptimizationToolRequest, OptimizationValidationDeltaRequest
from backend.external.config import AgentGatewayConfig
from optimization_apply_preview import OptimizationApplyPreviewService
from optimization_service import (
    OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES,
    OPTIMIZATION_TOOL_DEFINITIONS,
    STABLE_OPTIMIZATION_APPLY_REQUEST_DEFINITIONS,
    STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES,
    build_dependency_doctor,
    build_material_slot_audit,
    build_physbone_audit,
    build_optimization_report,
    build_optimization_tool_result,
    build_parameter_animator_usage,
    build_parameter_behavior_regression_plan,
    build_parameter_compressibility_plan,
    build_parameter_inventory,
    build_parameter_menu_map,
    build_texture_vram_audit,
    _classify_parameter_compressibility,
    _duplicate_parameter_keys,
)
from optimization_workflow_service import (
    OptimizationWorkflowService,
    OptimizerProofStore,
)
from package_install_workflow_service import (
    PackageInstallWorkflowPorts,
    PackageInstallWorkflowService,
    VpmPackageInstallExecutionPorts,
    VpmPackageInstallExecutor,
)


def make_unity_project(root: Path) -> None:
    (root / "Assets").mkdir(parents=True)
    (root / "Packages").mkdir()
    (root / "ProjectSettings").mkdir()
    (root / "Packages" / "manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")


def test_texture_vram_audit_reads_material_texture_dependency_metadata() -> None:
    validation = {
        "sources": {
            "materials": {
                "payload": {
                    "materials": [
                        {
                            "material_name": "Face",
                            "textures": [
                                {
                                    "propertyName": "_MainTex",
                                    "textureName": "Face_Main",
                                    "assetPath": "Assets/Avatar/Textures/Face_Main.png",
                                    "width": 4096,
                                    "height": 4096,
                                    "bytes": 22369624,
                                }
                            ],
                        }
                    ]
                }
            }
        }
    }

    result = build_texture_vram_audit(validation)

    assert result["summary"]["knownTextureCount"] == 1
    assert result["summary"]["largeTextureCount"] == 1
    assert result["summary"]["scannerCoverage"] == "metadata"
    assert result["textures"][0]["name"] == "Assets/Avatar/Textures/Face_Main.png"


def test_texture_vram_audit_includes_lightmaps_and_skybox_textures_without_duplicates() -> None:
    validation = {"sources": {"materials": {"payload": {
        "materials": [{"textures": [{"textureName": "RoomSky", "assetPath": "Assets/RoomSky.exr", "bytes": 50}]}],
        "sceneTextures": [
            {"sourceKind": "lightmap", "propertyName": "lightmapColor", "textureName": "RoomLightmap", "assetPath": "Assets/RoomLightmap.exr", "bytes": 200},
            {"sourceKind": "skybox", "propertyName": "_Tex", "textureName": "RoomSky", "assetPath": "Assets/RoomSky.exr", "bytes": 50},
            {"sourceKind": "lightmap", "propertyName": "shadowMask", "textureName": "RoomShadow", "assetPath": "Assets/RoomShadow.exr", "bytes": 100},
        ],
    }}}}

    result = build_texture_vram_audit(validation)

    assert result["summary"]["knownTextureCount"] == 3
    assert [item["name"] for item in result["textures"]] == [
        "Assets/RoomLightmap.exr", "Assets/RoomShadow.exr", "Assets/RoomSky.exr",
    ]


def test_mesh_triangle_audit_uses_core_scan_rows_and_continuation() -> None:
    scan = {
        "ok": True,
        "summary": {"rendererCount": 3, "triangleCount": 94},
        "rows": [
            {"gameObjectPath": "World/SmallProp", "rendererComponentId": "small", "triangleCount": 7, "meshName": "Prop"},
            {"gameObjectPath": "World/LargeWall", "rendererComponentId": "large", "triangleCount": 80, "meshName": "Wall"},
        ],
        "paging": {"total": 3, "offset": 0, "returned": 2, "remaining": 1, "nextOffset": 2, "hasMore": True},
    }

    result = build_optimization_tool_result(
        "optimization.mesh.triangle-audit",
        {"projectPath": "D:/World", "scenePath": "Assets/World.unity", "offset": 0, "limit": 2},
        {"meshTriangleScan": scan},
    )["result"]

    assert result["summary"]["knownRendererCount"] == 3
    assert result["summary"]["knownTriangleCount"] == 94
    assert [item["rendererPath"] for item in result["renderers"]] == ["World/LargeWall", "World/SmallProp"]
    assert result["paging"]["nextRequest"] == {
        "tool": "vrcforge_optimization_mesh_triangle_audit",
        "arguments": {"projectPath": "D:/World", "scenePath": "Assets/World.unity", "offset": 2, "limit": 2},
    }


def test_texture_vram_audit_sorts_all_textures_before_paging_and_preserves_continuation() -> None:
    textures = [
        {
            "propertyName": "_MainTex",
            "textureName": f"Texture_{index:03}",
            "assetPath": f"Assets/World/Texture_{index:03}.png",
            "width": 256,
            "height": 256,
            "bytes": index + 1,
        }
        for index in range(400)
    ]
    validation = {"sources": {"materials": {"ok": True, "payload": {"materials": [{"textures": textures}]}}}}

    first = build_optimization_tool_result(
        "optimization.texture-vram-audit",
        {"projectPath": "D:/World", "offset": 0, "limit": 200},
        validation,
    )["result"]
    second = build_texture_vram_audit(validation, offset=first["paging"]["nextOffset"], limit=200)

    assert first["summary"]["knownTextureCount"] == 400
    assert len(first["textures"]) == 200
    assert first["textures"][0]["name"] == "Assets/World/Texture_399.png"
    assert first["paging"] == {
        "total": 400, "offset": 0, "returned": 200, "remaining": 200,
        "nextOffset": 200, "hasMore": True,
        "nextRequest": {
            "tool": "vrcforge_optimization_texture_vram_audit",
            "arguments": {"offset": 200, "limit": 200, "projectPath": "D:/World"},
        },
    }
    assert "200 sorted result(s) remain" in first["notes"][1]
    assert second["textures"][0]["name"] == "Assets/World/Texture_199.png"
    assert second["paging"]["remaining"] == 0
    assert second["paging"]["hasMore"] is False
    assert build_texture_vram_audit(validation, offset=401)["paging"]["remaining"] == 0


def test_material_slot_audit_sorts_all_renderers_before_paging() -> None:
    renderers = [
        {
            "rendererPath": f"Room/Renderer_{index:03}",
            "rendererComponentId": f"renderer-{index}",
            "materials": [f"Material_{index}_{slot}" for slot in range(index + 1)],
        }
        for index in range(400)
    ]
    validation = {"sources": {"materials": {"ok": True, "payload": {"materials": renderers}}}}

    first = build_material_slot_audit(validation, limit=200)
    second = build_material_slot_audit(validation, offset=first["paging"]["nextOffset"], limit=200)

    assert first["summary"]["rendererCount"] == 400
    assert first["summary"]["knownMaterialSlotCount"] == sum(range(1, 401))
    assert first["renderers"][0]["rendererPath"] == "Room/Renderer_399"
    assert first["renderers"][0]["slotCount"] == 400
    assert first["paging"]["remaining"] == 200
    assert first["paging"]["nextRequest"]["arguments"] == {"offset": 200, "limit": 200}
    assert second["renderers"][0]["rendererPath"] == "Room/Renderer_199"
    assert second["paging"]["remaining"] == 0
    assert second["paging"]["hasMore"] is False


def test_physbone_audit_counts_physbones_and_colliders_separately() -> None:
    validation = {
        "sources": {
            "performance_pc": {"ok": True, "payload": {}},
            "avatar_items": {
                "ok": True,
                "payload": {
                    "items": [
                        {
                            "object_path": "Avatar/Tail",
                            "component_types": ["Transform", "VRCPhysBone"],
                        },
                        {
                            "object_path": "Avatar/HeadCollider",
                            "component_types": ["Transform", "VRCPhysBoneCollider"],
                        },
                        {
                            "object_path": "Avatar/Breast",
                            "component_types": ["Transform", "VRCPhysBone", "VRCPhysBoneCollider"],
                        },
                    ]
                },
            },
        }
    }

    result = build_physbone_audit(validation)
    metrics = {row["id"]: row for row in result["metrics"]}

    assert result["summary"]["knownComponentCount"] == 2
    assert result["summary"]["knownColliderCount"] == 2
    assert result["summary"]["reportedComponentCount"] == 2
    assert metrics["physbone_components"]["value"] == 2
    assert metrics["physbone_colliders"]["value"] == 2
    assert all(row["objectPath"] != "unknown" for row in result["components"])


def set_gateway_approval_config(
    monkeypatch: pytest.MonkeyPatch,
    gateway: AgentGateway,
    config: AgentGatewayConfig,
) -> None:
    monkeypatch.setattr(gateway.external_config, "ensure_config", lambda: config)
    owner = gateway.approval_transactions
    monkeypatch.setattr(
        owner,
        "_ports",
        replace(owner._ports, ensure_config=lambda: config),
    )


def test_dashboard_composes_one_typed_optimization_owner() -> None:
    owner = composition.OPTIMIZATION

    assert isinstance(owner, OptimizationWorkflowService)
    assert isinstance(
        owner._ports.build_apply_preview.__self__,
        OptimizationApplyPreviewService,
    )
    assert isinstance(owner._ports.proofs, OptimizerProofStore)
    for retired in (
        "OPTIMIZATION_APPLY_PREVIEWS",
        "OPTIMIZER_PROOFS",
        "OPTIMIZATION_WORKFLOWS",
        "_preview_optimizer_parameter_bit_packing",
    ):
        assert not hasattr(composition, retired)


def test_optimization_routes_dispatch_to_composed_workflow(monkeypatch, tmp_path: Path) -> None:
    workflow = create_autospec(OptimizationWorkflowService, instance=True)
    monkeypatch.setattr(composition, "OPTIMIZATION", workflow)
    for method in (workflow.build_plan, workflow.build_tool, workflow.build_validation_delta,
                   workflow.list_proofs, workflow.read_proof):
        method.return_value = {"ok": True}
    workflow.request_apply.return_value = {"ok": False}
    screenshot = tmp_path / "before.png"
    screenshot.write_bytes(b"proof image")
    workflow.proof_screenshot_path.return_value = screenshot

    client = TestClient(composition.app)
    base = "/api/app/optimization"
    assert client.post(f"{base}/plan", json={"avatarPath": "Avatar"}).json() == {"ok": True}
    tool_params = OptimizationToolRequest(tool="probe", avatarPath="Room/Set", offset=200, limit=50).model_dump(by_alias=True)
    assert client.post(f"{base}/tool", json=tool_params).json() == {"ok": True}
    assert client.post(f"{base}/apply-request", json={"tool": "probe"}).status_code == 400
    assert client.post(f"{base}/validation-delta", json={"approvalId": "proof-1"}).json() == {"ok": True}
    assert client.get(f"{base}/proofs", params={"limit": 3}).json() == {"ok": True}
    assert client.get(f"{base}/proofs/run-1").json() == {"ok": True}
    assert client.get(f"{base}/proofs/run-1/screenshots/before").content == b"proof image"

    params = OptimizationPlanRequest(avatar_path="Avatar").model_dump(by_alias=True)
    workflow.build_plan.assert_called_once_with(params)
    workflow.build_tool.assert_called_once_with("probe", {key: value for key, value in tool_params.items() if key != "tool"})
    workflow.request_apply.assert_called_once_with(
        OptimizationApplyRequest(tool="probe").model_dump(by_alias=True), agent_name="desktop-agent"
    )
    workflow.build_validation_delta.assert_called_once_with(
        OptimizationValidationDeltaRequest(approval_id="proof-1").model_dump(by_alias=True)
    )
    workflow.list_proofs.assert_called_once_with(limit=3)
    workflow.read_proof.assert_called_once_with("run-1")
    workflow.proof_screenshot_path.assert_called_once_with("run-1", "before")


def test_optimization_gateway_handlers_bind_exact_owner_methods(monkeypatch) -> None:
    owner = composition.OPTIMIZATION
    for tool_name, method_name, category in (
        ("vrcforge_optimization_plan", "build_plan", "plan/preview"),
        (
            "vrcforge_optimization_validation_delta",
            "build_validation_delta",
            "read/debug",
        ),
    ):
        tool = composition.AGENT_GATEWAY._tools[tool_name]
        assert tool.handler.__self__ is owner
        assert tool.handler.__func__ is getattr(OptimizationWorkflowService, method_name)
        assert tool.category == category
        assert tool.write is False

    calls: list[tuple] = []

    class FakeOptimization:
        def build_tool(self, tool_name: str, params: dict) -> dict:
            calls.append(("read", tool_name, params))
            return {"ok": True}

        def request_apply(self, params: dict, agent_name: str) -> dict:
            calls.append(("apply", params["tool"], params, agent_name))
            return {"ok": True}

    fake = FakeOptimization()
    monkeypatch.setattr(owner, "build_tool", fake.build_tool)
    monkeypatch.setattr(owner, "request_apply", fake.request_apply)
    for definition in OPTIMIZATION_TOOL_DEFINITIONS:
        tool = composition.AGENT_GATEWAY._tools[definition["gatewayName"]]
        assert tool.category == definition["category"]
        assert tool.write is False
        assert tool.handler({"probe": True}) == {"ok": True}
        assert calls.pop(0) == (
            "read",
            definition["externalName"],
            {"probe": True},
        )
    for definition in STABLE_OPTIMIZATION_APPLY_REQUEST_DEFINITIONS:
        tool = composition.AGENT_GATEWAY._tools[definition["gatewayName"]]
        assert tool.category == "supervised-write"
        assert tool.write is True
        assert tool.handler({"probe": True, "agentName": "probe-agent"}) == {
            "ok": True
        }
        call = calls.pop(0)
        assert call[0:2] == ("apply", definition["externalName"])
        assert call[2]["probe"] is True
        assert call[2]["tool"] == definition["externalName"]
        assert call[3] == "probe-agent"
    assert calls == []


def install_package(root: Path, package_id: str, version: str = "1.0.0") -> None:
    package_dir = root / "Packages" / package_id
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / "package.json").write_text(
        f'{{"name":"{package_id}","version":"{version}"}}',
        encoding="utf-8",
    )


def package_workflow_for_test(
    project: Path,
    managers: list[dict],
    create_apply_request=lambda params, **_kwargs: params,
) -> PackageInstallWorkflowService:
    return PackageInstallWorkflowService(
        PackageInstallWorkflowPorts(
            selected_project_path=lambda: str(project),
            locate_managers=lambda: managers,
            detect_package=composition.PACKAGE_DETECTION.detect,
            addon_frameworks=inspection.ADDON_FRAMEWORKS,
            optimizer_dependencies=composition.OPTIMIZER_DEPENDENCIES,
            summarize_debug=lambda value: value,
            read_compile_errors=lambda _params: {"ok": True, "errors": []},
            redact_support=lambda value: value,
            create_apply_request=create_apply_request,
        )
    )


def package_executor_without_process(
    calls: list[list[str]],
) -> VpmPackageInstallExecutor:
    def forbidden_process(argv: list[str], **_kwargs) -> object:
        calls.append(list(argv))
        raise AssertionError("unprepared execution must not start a process")

    return VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=composition.PACKAGE_DETECTION.detect,
            process_environment=dict,
            run_install_process=forbidden_process,
        )
    )


def fake_validation() -> dict:
    return {
        "ok": True,
        "schema": "vrcforge.validation.v1",
        "summary": {"severityCounts": {"Error": 0, "Warning": 0, "Suggestion": 1, "Info": 1, "Ignored": 0}},
        "gate": {"status": "pass"},
        "sources": {
            "performance_pc": {
                "ok": True,
                "payload": {
                    "rank": "Good",
                    "triangleCount": 42000,
                    "downloadSizeBytes": 260 * 1024 * 1024,
                    "uncompressedSizeBytes": 420 * 1024 * 1024,
                    "textureMemoryBytes": 96 * 1024 * 1024,
                    "materialSlotCount": 12,
                    "skinnedMeshCount": 3,
                    "physBoneCount": 36,
                    "physBoneAffectedTransforms": 290,
                    "physBoneColliderCount": 12,
                    "physBoneCollisionCheckCount": 540,
                    "meshReadWriteWarning": "Mesh Read/Write Disabled",
                },
            },
            "performance_quest": {
                "ok": True,
                "payload": {
                    "rank": "Medium",
                    "triangleCount": 42000,
                    "downloadSizeBytes": 8 * 1024 * 1024,
                    "uncompressedSizeBytes": 55 * 1024 * 1024,
                    "textureMemoryBytes": 38 * 1024 * 1024,
                },
            },
            "materials": {
                "ok": True,
                "payload": {
                    "renderers": [
                        {
                            "rendererPath": "Avatar/Body",
                            "materials": [
                                {"name": "SkinLil", "shaderName": "lilToon"},
                                {"name": "HairPoiyomi", "shaderName": "Poiyomi Toon"},
                                {"name": "AccessoryStd", "shaderName": "Standard"},
                            ],
                            "textures": [{"textureName": "Assets/Avatar/body_albedo_4096.png", "width": 4096, "height": 4096}],
                        }
                    ]
                },
            },
            "parameters": {
                "ok": True,
                "payload": {
                    "totalParameters": 6,
                    "totalEstimatedCost": 280,
                    "parameterNames": [
                        {"name": "FaceTrackingFloat", "valueType": "Float", "networkSynced": True, "defaultValue": 0.0},
                        {"name": "OutfitToggleHat", "valueType": "Bool", "networkSynced": True, "defaultValue": 0.0},
                        {"name": "Wardrobe", "valueType": "Int", "networkSynced": True, "defaultValue": 0.0},
                        {"name": "LocalOnlyPreview", "valueType": "Bool", "networkSynced": False, "defaultValue": 0.0},
                        {"name": "UnusedInt", "valueType": "Int", "networkSynced": True, "defaultValue": 0.0},
                        {"name": "PuppetAxis", "valueType": "Float", "networkSynced": True, "defaultValue": 0.0},
                    ],
                },
            },
            "menu": {
                "ok": True,
                "payload": {
                    "items": [
                        {"displayName": "Hat", "menuPath": "Wardrobe/Hat", "parameterName": "OutfitToggleHat", "controlType": "Toggle", "valueType": "Bool", "networkSynced": True},
                        {"displayName": "Casual", "menuPath": "Wardrobe/Casual", "parameterName": "Wardrobe", "controlType": "Toggle", "valueType": "Int", "networkSynced": True},
                        {"displayName": "Dress", "menuPath": "Wardrobe/Dress", "parameterName": "Wardrobe", "controlType": "Toggle", "valueType": "Int", "networkSynced": True},
                        {"displayName": "Puppet", "menuPath": "Face/Puppet", "parameterName": "PuppetAxis", "controlType": "TwoAxisPuppet", "valueType": "Float", "networkSynced": True},
                    ]
                },
            },
            "avatar_items": {
                "ok": True,
                "payload": {
                    "items": [
                        {
                            "gameObjectPath": "Avatar/HatAccessory",
                            "triangleCount": 3200,
                            "componentTypes": ["SkinnedMeshRenderer", "VRCPhysBone", "VRCContactReceiver"],
                            "physBoneAffectedTransforms": 18,
                            "physBoneColliderCount": 1,
                            "physBoneCollisionCheckCount": 12,
                            "renderer_count": 1,
                            "skinned_renderer_count": 1,
                            "material_summary": {"material_slot_count": 1},
                        },
                        {"gameObjectPath": "Avatar/Body Skin", "triangleCount": 22000, "componentTypes": ["SkinnedMeshRenderer"]},
                        {"gameObjectPath": "Avatar/Face", "triangleCount": 18000, "blendShapeCount": 80},
                        {"gameObjectPath": "Avatar/Sparkle", "componentTypes": ["ParticleSystem"], "renderer_count": 1, "skinned_renderer_count": 0},
                    ]
                },
            },
            "fx": {
                "ok": True,
                "payload": {
                    "layers": [
                        {
                            "layerName": "MA Responsive: Object Toggle Hat",
                            "transitions": [{"conditions": [{"parameter": "OutfitToggleHat", "mode": "If"}]}],
                        },
                        {
                            "layerName": "Wardrobe",
                            "transitions": [{"conditions": [{"parameter": "Wardrobe", "mode": "Equals", "threshold": 1}]}],
                        },
                        {
                            "layerName": "ma_to_blendtree: Already Converted",
                            "transitions": [],
                        },
                    ],
                    "parameters": [
                        {"name": "OutfitToggleHat", "type": "Bool", "used_by_condition": True},
                        {"name": "Wardrobe", "type": "Int", "used_by_condition": True},
                        {"name": "UnusedInt", "type": "Int", "used_by_condition": False},
                    ],
                },
            },
            "animation_bindings": {
                "ok": True,
                "payload": {"summary": {"clipCount": 4, "bindingCount": 21}},
            },
            "generated_residue": {"ok": True, "payload": {"residueCount": 0}},
        },
    }


def test_dependency_doctor_missing_plugins_is_graceful(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)

    payload = build_dependency_doctor({"projectPath": str(project)})

    assert payload["schema"] == "vrcforge.optimization.v1"
    assert payload["projectReadable"] is True
    assert payload["summary"]["missing"] >= 8
    assert all(item["status"] in {"installed", "missing", "unknown"} for item in payload["dependencies"])
    assert all(item["installMethod"]["automatic"] is False for item in payload["dependencies"])
    assert payload["compatibilityPolicy"] == {
        "forcePackageVersion": False,
        "tryInstalledVersionFirst": True,
        "missingDependency": "report_missing_or_request_supervised_install",
        "runtimeCompatibilityFailure": "preserve_error_then_check_newer_available_version",
        "upgradeRequiresApproval": True,
    }


def test_optimization_report_schema_is_stable_and_plan_only(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)

    payload = build_optimization_report({"projectPath": str(project), "targetProfile": "pc_medium"}, fake_validation())

    assert payload["schema"] == "vrcforge.optimization.v1"
    assert payload["readOnly"] is True
    assert payload["planOnly"] is True
    assert payload["noProjectWrites"] is True
    assert payload["directApplyExposed"] is False
    assert payload["targetProfile"]["id"] == "pc_medium"
    assert payload["baseline"]["performanceHeadline"]["pc"]["rank"] == "Good"
    assert payload["recommendedOrder"]
    assert {card["id"] for card in payload["actionCards"]} >= {
        "optimize_texture_memory",
        "reduce_material_slots",
        "check_parameter_budget",
        "plan_mesh_simplification",
    }
    assert all(tool["directApplyExposed"] is False for tool in payload["tools"])
    assert all(item["externalName"].endswith("apply-request") for item in payload["futureWriteRequestTools"])
    by_name = {item["externalName"]: item for item in payload["futureWriteRequestTools"]}
    assert by_name["optimization.vrcfury.parameter-compressor-apply-request"] == {
        "externalName": "optimization.vrcfury.parameter-compressor-apply-request",
        "versionStage": "1.4.0",
        "directApplyExposed": False,
    }


def test_plan_tools_do_not_write(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    params = {"projectPath": str(project), "targetProfile": "pc_conservative"}

    for definition in OPTIMIZATION_TOOL_DEFINITIONS:
        payload = build_optimization_tool_result(definition["externalName"], params, fake_validation())
        assert payload["schema"] == "vrcforge.optimization.v1"
        assert payload["readOnly"] is True
        assert payload["noProjectWrites"] is True
        assert payload["directApplyExposed"] is False
        assert "apply" not in payload["gatewayTool"].replace("profile_plan", "").replace("atlas_plan", "").replace("trace_plan", "").replace("simplify_plan", "")


def test_upload_gate_audit_separates_hard_blockers_from_rank_offenders(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)

    payload = build_optimization_tool_result(
        "optimization.upload-gate.audit",
        {"projectPath": str(project), "targetProfile": "pc_conservative"},
        fake_validation(),
    )

    result = payload["result"]
    assert payload["readOnly"] is True
    assert payload["planOnly"] is False
    assert result["summary"]["hardBlockerCount"] == 3
    assert {item["id"] for item in result["groups"]["hardUploadBlockers"]} == {
        "pc_download_size",
        "android_uncompressed_size",
        "synced_parameter_bits",
    }
    assert "mesh_read_write_disabled" in {item["id"] for item in result["groups"]["riskyFixes"]}
    assert result["metrics"]["pc"]["uncompressedSizeBytes"] == 420 * 1024 * 1024
    assert result["metrics"]["parameters"]["totalCustomParameters"] == 6


def test_parameter_hard_gate_surfaces_are_read_only_and_conservative(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    validation = fake_validation()

    inventory = build_optimization_tool_result("optimization.parameter.inventory", {"projectPath": str(project)}, validation)["result"]
    menu_map = build_optimization_tool_result("optimization.parameter.menu-map", {"projectPath": str(project)}, validation)["result"]
    usage = build_optimization_tool_result("optimization.parameter.animator-usage", {"projectPath": str(project)}, validation)["result"]
    compressibility = build_optimization_tool_result("optimization.parameter.compressibility-plan", {"projectPath": str(project)}, validation)
    vrcfury_plan = build_optimization_tool_result("optimization.parameter.vrcfury-compressor-plan", {"projectPath": str(project)}, validation)
    compatibility = build_optimization_tool_result(
        "optimization.vrcfury.compatibility-report",
        {"projectPath": str(project)},
        validation,
    )["result"]

    assert inventory["summary"]["syncedBits"] == 280
    assert inventory["summary"]["totalCustomParameters"] == 6
    assert menu_map["summary"]["mappedParameterCount"] == 3
    assert usage["summary"]["conditionParameterCount"] == 2
    assert compressibility["planOnly"] is True
    categories = compressibility["result"]["categories"]
    assert "FaceTrackingFloat" in {item["name"] for item in categories["danger_continuous_float"]}
    assert "PuppetAxis" in {item["name"] for item in categories["danger_puppet"]}
    assert "OutfitToggleHat" in {item["name"] for item in categories["safe_to_pack"]}
    assert "Wardrobe" in {item["name"] for item in categories["safe_to_int_exclusive"]}
    assert vrcfury_plan["result"]["experimentalOnly"] is False
    assert vrcfury_plan["result"]["applyBlocked"] is True
    assert "Parameter Compressor requests use the authoritative" in compatibility["applyPolicy"]
    assert "Direct Tree writes remain blocked" in compatibility["applyPolicy"]


def test_parameter_compressibility_does_not_infer_tracking_from_names() -> None:
    validation = fake_validation()
    parameters = validation["sources"]["parameters"]["payload"]["parameterNames"]
    parameters.extend(
        [
            {"name": "FT/v2/MouthLowerDown1", "valueType": "Bool", "networkSynced": True},
            {"name": "VisemesEnable", "valueType": "Bool", "networkSynced": True},
            {"name": "FacialExpressionsDisabled", "valueType": "Bool", "networkSynced": True},
            {"name": "Oscillator", "valueType": "Bool", "networkSynced": True},
            {"name": "Telescope", "valueType": "Bool", "networkSynced": True},
        ]
    )

    result = build_optimization_tool_result(
        "optimization.parameter.compressibility-plan",
        {},
        validation,
    )["result"]

    unused = {item["name"] for item in result["categories"]["unused_candidate"]}
    assert {"FT/v2/MouthLowerDown1", "VisemesEnable", "FacialExpressionsDisabled", "Oscillator", "Telescope"} <= unused

    unknown_sync, _ = _classify_parameter_compressibility(
        {"name": "CustomToggle", "type": "Bool"},
        {"CustomToggle": 1},
        {"CustomToggle": {"usedByCondition": True, "menuControlTypes": ["Toggle"]}},
        set(),
    )
    assert unknown_sync == "unknown_do_not_touch"

    puppet_control, _ = _classify_parameter_compressibility(
        {"name": "AnyName", "type": "Float", "networkSynced": True},
        {"AnyName": 1},
        {"AnyName": {"usedByCondition": True, "menuControlTypes": ["TwoAxisPuppet"]}},
        set(),
    )
    assert puppet_control == "danger_puppet"


def test_parameter_name_identity_preserves_whitespace_across_inventory_menu_and_driver() -> None:
    validation = fake_validation()
    parameter_source = validation["sources"]["parameters"]["payload"]["parameterNames"]
    parameter_source.extend([
        {"name": " Toggle ", "valueType": "Bool", "networkSynced": True},
        {"name": "Toggle", "valueType": "Bool", "networkSynced": True},
    ])
    menu_items = validation["sources"]["menu"]["payload"]["items"]
    menu_items.extend([
        {"parameterName": " Toggle ", "controlType": "Toggle"},
        {"parameterName": "Toggle", "controlType": "Toggle"},
    ])
    fx = validation["sources"]["fx"]["payload"]
    fx["parameters"].extend([
        {"name": " Toggle ", "type": "Bool", "used_by_condition": True},
        {"name": "Toggle", "type": "Bool", "used_by_condition": True},
    ])
    fx["layers"].append({"transitions": [{"conditions": [
        {"parameter": " Toggle ", "mode": "If"}, {"parameter": "Toggle", "mode": "If"}
    ]}]})

    inventory_names = {row["name"] for row in build_parameter_inventory(validation, complete_evidence=True)["parameters"]}
    menu_names = {row["parameterName"] for row in build_parameter_menu_map(validation, complete_evidence=True)["controls"]}
    usage = {row["parameterName"]: row for row in build_parameter_animator_usage(validation, complete_evidence=True)["parameters"]}
    compressibility = build_parameter_compressibility_plan(validation)["categories"]["safe_to_pack"]
    compressible_names = {row["name"] for row in compressibility}

    assert {" Toggle ", "Toggle"} <= inventory_names
    assert {" Toggle ", "Toggle"} <= menu_names
    assert usage[" Toggle "]["conditionCount"] == usage["Toggle"]["conditionCount"] == 1
    assert {" Toggle ", "Toggle"} <= compressible_names


def test_parameter_regression_risk_comes_from_menu_control_type_not_parameter_name() -> None:
    validation = fake_validation()
    menu_items = validation["sources"]["menu"]["payload"]["items"]
    menu_items.append({"parameterName": "PuppetAxisNameOnly", "controlType": "Toggle", "valueType": "Bool"})
    plan = build_parameter_behavior_regression_plan(validation)
    case = next(item for item in plan["testCases"] if item["parameterName"] == "PuppetAxisNameOnly")
    assert "puppet_or_continuous_control" not in case["riskFlags"]


def test_parameter_compressibility_uses_exact_names_and_usage_evidence() -> None:
    duplicates = _duplicate_parameter_keys([
        {"name": "Toggle/白"}, {"name": "Toggle/黑"}, {"name": "Toggle/白"}
    ])
    assert duplicates == {"Toggle/白"}

    category, _ = _classify_parameter_compressibility(
        {"name": "CapeSurface", "type": "Bool", "networkSynced": True}, {}, {}, set()
    )
    assert category == "unused_candidate"

    category, _ = _classify_parameter_compressibility(
        {"name": "FaceTrackingNameOnly", "type": "Bool", "networkSynced": True}, {}, {}, set()
    )
    assert category == "unused_candidate"

    category, _ = _classify_parameter_compressibility(
        {"name": "UnnamedParameter", "type": "Bool", "networkSynced": True},
        {"UnnamedParameter": 1},
        {"UnnamedParameter": {"usedByCondition": True, "menuControlTypes": ["Toggle"]}},
        set(),
    )
    assert category == "safe_to_pack"

    category, _ = _classify_parameter_compressibility(
        {"name": "UnknownSyncState", "type": "Bool"},
        {"UnknownSyncState": 1},
        {"UnknownSyncState": {"usedByCondition": True, "menuControlTypes": ["Toggle"]}},
        set(),
    )
    assert category == "unknown_do_not_touch"


def test_compressibility_plan_finds_exact_duplicates_from_inventory_entries() -> None:
    validation = fake_validation()
    parameter_names = validation["sources"]["parameters"]["payload"]["parameterNames"]
    parameter_names.extend([
        {"name": "Toggle/白", "valueType": "Bool", "networkSynced": True},
        {"name": "Toggle/黑", "valueType": "Bool", "networkSynced": True},
        {"name": "Toggle/白", "valueType": "Bool", "networkSynced": True},
    ])

    categories = build_parameter_compressibility_plan(validation)["categories"]
    duplicates = {item["name"] for item in categories["duplicate_candidate"]}

    assert "Toggle/白" in duplicates
    assert "Toggle/黑" not in duplicates


def test_parameter_budget_prefers_ndmf_merged_usage_over_source_descriptor() -> None:
    validation = fake_validation()
    source = validation["sources"]["parameters"]["payload"]
    source["inspectionStage"] = "ndmf_parameter_introspection"
    source["sourceDescriptorUsage"] = {
        "totalParameters": 6,
        "totalEstimatedCost": 280,
    }
    source["mergedParameterUsage"] = {
        "available": True,
        "inspectionStage": "ndmf_parameter_introspection",
        "totalParameters": 3,
        "totalBitUsage": 9,
        "syncedParameterCount": 2,
        "animatorOnlyParameterCount": 1,
        "hiddenParameterCount": 0,
        "parameterNames": [
            {
                "name": "FaceTrackingFloat",
                "parameterType": "Float",
                "bitUsage": 8,
                "wantSynced": True,
                "plugin": "Modular Avatar",
                "sourcePath": "Avatar/FaceTracking",
            },
            {
                "name": "OutfitToggleHat",
                "parameterType": "Bool",
                "bitUsage": 1,
                "wantSynced": True,
                "plugin": "VRChat Avatar Descriptor",
                "sourcePath": "Avatar",
            },
            {
                "name": "FaceTrackingLocal",
                "parameterType": "Float",
                "bitUsage": 0,
                "wantSynced": False,
                "animatorOnly": True,
                "plugin": "Modular Avatar",
                "sourcePath": "Avatar/FaceTracking",
            },
        ],
        "pluginBreakdown": [
            {
                "plugin": "Modular Avatar",
                "parameterCount": 2,
                "syncedParameterCount": 1,
                "bitUsage": 8,
            },
            {
                "plugin": "VRChat Avatar Descriptor",
                "parameterCount": 1,
                "syncedParameterCount": 1,
                "bitUsage": 1,
            },
        ],
    }

    inventory = build_optimization_tool_result(
        "optimization.parameter.inventory",
        {},
        validation,
    )["result"]
    budget = build_optimization_tool_result(
        "optimization.parameter-budget-audit",
        {},
        validation,
    )["result"]

    assert inventory["summary"]["totalCustomParameters"] == 3
    assert inventory["summary"]["syncedBits"] == 9
    assert inventory["summary"]["scannerCoverage"] == "ndmf_parameter_introspection"
    assert inventory["mergedUsageAvailable"] is True
    assert inventory["sourceDescriptorUsage"]["totalEstimatedCost"] == 280
    assert inventory["pluginBreakdown"][0]["plugin"] == "Modular Avatar"
    assert {item["name"] for item in inventory["parameters"]} == {
        "FaceTrackingFloat",
        "OutfitToggleHat",
        "FaceTrackingLocal",
    }
    assert budget["summary"]["knownParameterCount"] == 3
    assert budget["summary"]["syncedBits"] == 9
    assert budget["summary"]["scannerCoverage"] == "ndmf_parameter_introspection"
    assert budget["mergedUsageAvailable"] is True


def test_advanced_optimization_0_9_surfaces_are_plan_only(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    validation = fake_validation()
    params = {"projectPath": str(project), "targetProfile": "event_light"}

    report = build_optimization_report(params, validation)
    physbone = build_optimization_tool_result("optimization.physbone.audit", params, validation)
    physbone_plan = build_optimization_tool_result("optimization.physbone.reduce-plan", params, validation)
    hidden_body = build_optimization_tool_result("optimization.aao.hidden-body-cut-plan", params, validation)
    shader_registry = build_optimization_tool_result("optimization.shader.adapter-registry", params, validation)
    regression = build_optimization_tool_result("optimization.parameter.behavior-regression", params, validation)
    path_to_skill = build_optimization_tool_result("optimization.parameter.path-to-skill", params, validation)
    ma2bt_skipped = build_optimization_tool_result("optimization.ma2bt.skipped-reasons", params, validation)

    assert report["audits"]["physBones"]["summary"]["reportedComponentCount"] == 36
    assert report["audits"]["shaderAdapterRegistry"]["summary"]["detectedAdapters"] == [
        "generic-semantic",
        "liltoon",
        "poiyomi",
    ]
    assert report["audits"]["ma2btSkippedReasons"]["summary"]["skippedLayerCount"] == 1
    assert report["plans"]["physBoneReduce"]["planOnly"] is True
    assert report["plans"]["physBoneReduce"]["applyRequestTool"] == "optimization.aao.physbone-cleanup-apply-request"
    assert report["plans"]["physBoneReduce"]["hardGate"]["status"] == "blocked"
    assert "rollback.proof" in report["plans"]["physBoneReduce"]["hardGate"]["blockingIds"]
    assert report["plans"]["hiddenBodyCut"]["applyBlocked"] is True
    assert report["plans"]["hiddenBodyCut"]["manualConfirmationRequired"] is True
    assert report["plans"]["hiddenBodyCut"]["hardGate"]["status"] == "blocked"
    assert report["plans"]["ma2btConvertibility"]["summary"]["skippedLayerCount"] == 1
    assert report["plans"]["ma2btConvertibility"]["diagnostics"][0]["recommendedAction"]
    assert report["plans"]["parameterBehaviorRegression"]["proofReady"] is False
    assert report["plans"]["parameterPathToSkill"]["applyBlocked"] is True
    assert physbone["readOnly"] is True
    assert physbone["planOnly"] is False
    assert {row["id"] for row in physbone["result"]["metrics"] if row["status"] == "offender"} >= {
        "physbone_components",
        "physbone_affected_transforms",
        "physbone_collision_checks",
    }
    assert physbone_plan["result"]["requiredProof"]
    assert hidden_body["planOnly"] is True
    assert hidden_body["result"]["candidateCount"] >= 1
    assert hidden_body["result"]["applyRequestTool"] == "optimization.aao.hidden-body-cut-apply-request"
    assert "visual_review.proof" in hidden_body["result"]["hardGate"]["blockingIds"]
    assert shader_registry["result"]["rawPropertyMutationBlocked"] is True
    assert {item["adapter"] for item in shader_registry["result"]["materialCoverage"]} >= {
        "generic-semantic",
        "liltoon",
        "poiyomi",
    }
    assert ma2bt_skipped["result"]["diagnostics"][0]["recommendedAction"]
    assert regression["result"]["summary"]["testCaseCount"] >= 3
    assert regression["result"]["summary"]["dangerParameterCount"] >= 2
    assert "optimization.parameter.behavior-regression" in {
        step["tool"] for step in path_to_skill["result"]["skillPath"]
    }
    assert path_to_skill["result"]["hardGates"]["blockedParameterCount"] >= 2


def test_rollback_verify_requires_git_like_ma_vrcf_ndmf_coverage(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "nadena.dev.modular-avatar", "1.17.1")
    install_package(project, "com.vrcfury.vrcfury", "1.1334.0")
    install_package(project, "nadena.dev.ndmf", "1.13.1")
    validation = copy.deepcopy(fake_validation())
    validation["sources"]["avatar_items"]["payload"]["items"].append(
        {
            "gameObjectPath": "Avatar/VRCFury Toggle",
            "componentTypes": ["VF.Model.VRCFury", "VRCFuryToggle"],
        }
    )
    validation["sources"]["generated_residue"] = {"ok": True, "payload": {"residueCount": 0}}

    rollback = build_optimization_tool_result("optimization.rollback.verify", {"projectPath": str(project)}, validation)["result"]

    assert rollback["gitLikeRollbackRequired"] is True
    assert rollback["hardGate"]["status"] == "pass"
    coverage = {item["id"]: item for item in rollback["coverage"]}
    assert coverage["checkpoint.assets"]["status"] == "pass"
    assert coverage["checkpoint.packages"]["evidence"]["unityCacheCleanup"] == [
        "Library/Bee",
        "Library/ScriptAssemblies",
    ]
    assert coverage["checkpoint.packages"]["evidence"]["unityCachePreserved"] == ["Library/PackageCache"]
    assert coverage["checkpoint.project_settings"]["status"] == "pass"
    assert coverage["rollback.post_restore_validation"]["status"] == "pass"
    assert coverage["ecosystem.modular_avatar"]["status"] == "pass"
    assert coverage["ecosystem.vrcfury"]["status"] == "pass"
    assert coverage["ecosystem.ndmf"]["status"] == "pass"
    ecosystem = {item["id"]: item for item in rollback["ecosystemCoverage"]["components"]}
    assert ecosystem["modular_avatar"]["detected"] is True
    assert ecosystem["vrcfury"]["detected"] is True
    assert ecosystem["ndmf"]["detected"] is True
    assert rollback["ecosystemCoverage"]["requiresMaVrcfNdmfProof"] is True


def test_rollback_verify_blocks_when_ma_vrcf_validation_proof_is_missing(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.vrcfury.vrcfury", "1.1334.0")

    rollback = build_optimization_tool_result("optimization.rollback.verify", {"projectPath": str(project)}, {"sources": {}})["result"]

    assert rollback["hardGate"]["status"] == "blocked"
    assert "rollback.post_restore_validation" in rollback["hardGate"]["blockingIds"]
    assert "ecosystem.vrcfury" in rollback["hardGate"]["blockingIds"]
    vrcfury = next(item for item in rollback["ecosystemCoverage"]["components"] if item["id"] == "vrcfury")
    assert vrcfury["detected"] is True
    assert vrcfury["coverageStatus"] == "blocked"


def test_mcp_projection_exposes_read_plan_without_direct_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = replace(
        composition.AGENT_GATEWAY.external_config.ensure_config(),
    )
    set_gateway_approval_config(monkeypatch, composition.AGENT_GATEWAY, config)
    manifest = composition.AGENT_GATEWAY.build_manifest()
    tool_names = {tool["name"] for tool in manifest["tools"]}
    write_targets = {target["name"] for target in manifest["writeTargets"]}

    assert "vrcforge_optimization_plan" in tool_names
    for definition in OPTIMIZATION_TOOL_DEFINITIONS:
        assert definition["gatewayName"] in tool_names
        assert definition["gatewayName"] not in write_targets
    assert not any(name.startswith("vrcforge_optimization_") for name in write_targets)
    assert "vrcforge_optimization_lac_apply" not in tool_names
    assert "vrcforge_optimization_aao_apply" not in tool_names
    assert set(STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES) <= tool_names
    assert all(name.endswith("_apply_request") for name in STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES)
    assert "vrcforge_optimization_ttt_atlas_apply_request" in tool_names
    assert "vrcforge_optimization_meshia_simplify_apply_request" in tool_names
    assert "vrcforge_optimization_vrcfury_parameter_compressor_apply_request" in tool_names
    assert "vrcforge_optimization_vrcfury_direct_tree_apply_request" in tool_names
    assert "vrcforge_optimization_validation_delta" in tool_names
    assert "vrcforge_optimization_validation_delta" not in write_targets
    assert "vrcforge_scan_thry_avatar_performance" in tool_names
    assert "vrcforge_configure_optimizer_component" not in tool_names
    assert "vrcforge_configure_optimizer_component" not in write_targets
    assert "vrcforge_install_vpm_package" not in write_targets

    registry = composition.AGENT_GATEWAY.registry_projection.build_tool_registry()
    optimization_entries = [entry for entry in registry["tools"] if entry["name"].startswith("vrcforge_optimization")]
    assert optimization_entries
    assert all(entry["category"] == "optimization" for entry in optimization_entries)
    apply_request_entries = [entry for entry in optimization_entries if entry["name"] in STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES]
    assert apply_request_entries
    assert {entry["risk"] for entry in apply_request_entries} == {"write_request"}
    read_plan_entries = [entry for entry in optimization_entries if entry["name"] not in STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES]
    assert {entry["risk"] for entry in read_plan_entries} <= {"read_only", "plan"}
    direct_apply_names = {
        name
        for name in tool_names
        if name.startswith("vrcforge_optimization_") and name.endswith("_apply") and not name.endswith("_apply_request")
    }
    assert direct_apply_names == set()


def test_optimizer_apply_requests_are_stable_request_tools_without_direct_apply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = replace(
        composition.AGENT_GATEWAY.external_config.ensure_config(),
    )
    set_gateway_approval_config(monkeypatch, composition.AGENT_GATEWAY, config)
    manifest = composition.AGENT_GATEWAY.build_manifest()
    tool_names = {tool["name"] for tool in manifest["tools"]}
    unstable = set(OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES) - set(STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES)

    assert unstable == set()
    assert set(OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES) <= tool_names
    assert not any(
        name.startswith("vrcforge_optimization_") and name.endswith("_apply") and not name.endswith("_apply_request")
        for name in tool_names
    )


def test_avatar_optimization_skill_group_recommends_stable_request_tools() -> None:
    skills = composition.AGENT_GATEWAY.skills.build_skill_registry()["skills"]
    group = next(skill for skill in skills if skill["name"] == "avatar-optimization-skills")
    recommended = set(group["recommendedTools"])

    assert set(STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES) <= recommended
    assert "vrcforge_optimization_validation_delta" in recommended
    assert "vrcforge_optimization_ttt_atlas_apply_request" in recommended
    assert "vrcforge_optimization_meshia_simplify_apply_request" in recommended
    assert "vrcforge_scan_thry_avatar_performance" in recommended
    assert "vrcforge_package_install_plan" in recommended
    assert "vrcforge_package_install_request" in recommended
    assert "vrcforge_diagnose_package_install_errors" in recommended
    assert "vrcforge_configure_optimizer_component" not in recommended
    assert "vrcforge_install_vpm_package" not in recommended


def test_optimization_validation_delta_reports_improvement_and_rollback_match() -> None:
    before = {
        "schema": "vrcforge.validation.v1",
        "ok": True,
        "summary": {"severityCounts": {"Error": 0, "Warning": 1, "Suggestion": 1, "Info": 0, "Ignored": 0}, "findingCount": 2, "gateStatus": "pass"},
        "gate": {"status": "pass"},
        "sections": [
            {"id": "materials", "name": "Materials", "status": "warning", "counts": {"Error": 0, "Warning": 1, "Suggestion": 1, "Info": 0, "Ignored": 0}},
        ],
        "sources": {
            "performance_pc": {"ok": True, "payload": {"rank": "Poor", "triangleCount": 72000, "textureMemoryBytes": 180000000}},
            "performance_quest": {"ok": True, "payload": {"rank": "VeryPoor", "triangleCount": 42000}},
            "parameters": {"ok": True, "payload": {"totalEstimatedCost": 240, "totalParameters": 22}},
        },
        "findings": [
            {"section": "Materials", "severity": "Warning", "title": "Large texture", "source": "materials"},
            {"section": "Materials", "severity": "Suggestion", "title": "Atlas candidate", "source": "materials"},
        ],
    }
    after = {
        "schema": "vrcforge.validation.v1",
        "ok": True,
        "summary": {"severityCounts": {"Error": 0, "Warning": 0, "Suggestion": 1, "Info": 0, "Ignored": 0}, "findingCount": 1, "gateStatus": "pass"},
        "gate": {"status": "pass"},
        "sections": [
            {"id": "materials", "name": "Materials", "status": "review", "counts": {"Error": 0, "Warning": 0, "Suggestion": 1, "Info": 0, "Ignored": 0}},
        ],
        "sources": {
            "performance_pc": {"ok": True, "payload": {"rank": "Medium", "triangleCount": 68000, "textureMemoryBytes": 128000000}},
            "performance_quest": {"ok": True, "payload": {"rank": "Poor", "triangleCount": 39000}},
            "parameters": {"ok": True, "payload": {"totalEstimatedCost": 212, "totalParameters": 20}},
        },
        "findings": [
            {"section": "Materials", "severity": "Suggestion", "title": "Atlas candidate", "source": "materials"},
        ],
    }

    delta = composition.OPTIMIZATION.build_validation_delta(
        {
            "optimizerTool": "optimization.lac.apply-request",
            "checkpointId": "ckpt_test",
            "beforeValidation": before,
            "afterValidation": after,
            "rollbackValidation": before,
        }
    )

    assert delta["schema"] == "vrcforge.optimization.validation_delta.v1"
    assert delta["readOnly"] is True
    assert delta["noProjectWrites"] is True
    assert delta["ok"] is True
    assert delta["status"] == "improved"
    assert delta["severityDelta"]["Warning"] == -1
    assert delta["findingDelta"]["removedCount"] == 1
    assert delta["profileDiff"]["pc"]["rankBefore"] == "Poor"
    assert delta["profileDiff"]["pc"]["rankAfter"] == "Medium"
    assert delta["profileDiff"]["pc"]["metricsDelta"]["triangles"] == -4000
    assert delta["profileDiff"]["quest"]["rankChanged"] is True
    assert delta["parameterBudgetDelta"]["syncedBitsDelta"] == -28
    assert delta["parameterBudgetDelta"]["totalCustomParametersDelta"] == -2
    assert delta["parameterBudgetDelta"]["rollbackMatchesBefore"] is True
    assert delta["rollbackProof"]["matchesBeforeSeverityAndGate"] is True


def test_optimization_validation_delta_flags_regression_and_rollback_drift() -> None:
    before = {
        "schema": "vrcforge.validation.v1",
        "ok": True,
        "summary": {"severityCounts": {"Error": 0, "Warning": 0, "Suggestion": 0, "Info": 0, "Ignored": 0}, "findingCount": 0, "gateStatus": "pass"},
        "gate": {"status": "pass"},
        "findings": [],
    }
    after = {
        "schema": "vrcforge.validation.v1",
        "ok": False,
        "summary": {"severityCounts": {"Error": 1, "Warning": 0, "Suggestion": 0, "Info": 0, "Ignored": 0}, "findingCount": 1, "gateStatus": "blocked"},
        "gate": {"status": "blocked"},
        "findings": [{"section": "Unity compile", "severity": "Error", "title": "Compile error", "source": "compile"}],
    }
    rollback = {
        "schema": "vrcforge.validation.v1",
        "ok": True,
        "summary": {"severityCounts": {"Error": 0, "Warning": 1, "Suggestion": 0, "Info": 0, "Ignored": 0}, "findingCount": 1, "gateStatus": "pass"},
        "gate": {"status": "pass"},
        "findings": [{"section": "Materials", "severity": "Warning", "title": "New rollback warning", "source": "materials"}],
    }

    delta = composition.OPTIMIZATION.build_validation_delta(
        {
            "optimizerTool": "optimization.meshia.simplify-apply-request",
            "beforeValidation": before,
            "afterValidation": after,
            "rollbackValidation": rollback,
        }
    )

    assert delta["ok"] is False
    assert delta["status"] == "regressed"
    assert delta["severityDelta"]["Error"] == 1
    assert delta["rollbackProof"]["matchesBeforeSeverityAndGate"] is False


def test_wrapper_only_optimizer_targets_reject_generic_apply_request(monkeypatch) -> None:
    set_gateway_approval_config(
        monkeypatch,
        composition.AGENT_GATEWAY,
        AgentGatewayConfig(enabled=True),
    )
    with pytest.raises(tool_contracts.AgentGatewayError, match="dedicated VRCForge request tool"):
        composition.AGENT_GATEWAY.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_configure_optimizer_component",
                "arguments": {},
                "reason": "direct optimizer write should not be requestable",
                "preview": {},
            }
        )


def test_optimizer_apply_request_requires_explicit_approval_even_in_auto_mode(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "dev.limitex.avatar-compressor", "0.8.0")
    original_approvals = dict(composition.AGENT_GATEWAY._approvals)
    composition.AGENT_GATEWAY._approvals.clear()
    set_gateway_approval_config(
        monkeypatch,
        composition.AGENT_GATEWAY,
        AgentGatewayConfig(enabled=True, execution_mode="auto"),
    )
    monkeypatch.setattr(
        unity_scene,
        "get_gameobject_sync",
        lambda _params: {"ok": True, "components": [{"type": "AvatarOptimizer"}]},
    )
    try:
        payload = composition.OPTIMIZATION.request_apply(
            {
                "tool": "optimization.lac.apply-request",
                "projectPath": str(project),
                "avatarPath": "Avatar",
                "targetProfile": "pc_conservative",
            },
            agent_name="test-agent",
        )

        assert payload["ok"] is True
        assert payload["status"] == "pending"
        assert payload.get("autoApproved") is not True
        approval = payload["approval"]
        assert approval["status"] == "pending"
        assert approval["targetTool"] == "vrcforge_configure_optimizer_component"
        assert approval["requiresExplicitApproval"] is True
        assert approval["autoApprovalBlocked"] is True
        assert "Optimizer apply requests" in approval["explicitApprovalReason"]
    finally:
        composition.AGENT_GATEWAY._approvals.clear()
        composition.AGENT_GATEWAY._approvals.update(original_approvals)


def test_non_optimizer_apply_request_can_still_auto_approve(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    original_approvals = dict(composition.AGENT_GATEWAY._approvals)
    original_handlers = dict(composition.AGENT_GATEWAY._write_handlers)
    original_prepare = composition.AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler
    original_reviewer = composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer
    composition.AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}
    composition.AGENT_GATEWAY._approvals.clear()
    composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer = lambda _approval: "allow_auto"
    calls: list[dict] = []

    def write_handler(args: dict) -> dict:
        calls.append(args)
        return {"ok": True, "value": args.get("value")}

    set_gateway_approval_config(
        monkeypatch,
        composition.AGENT_GATEWAY,
        AgentGatewayConfig(enabled=True, execution_mode="auto"),
    )
    try:
        composition.AGENT_GATEWAY.approval_transactions.register_write_handler(
            "vrcforge_test_auto_write",
            "Test auto write.",
            "high",
            write_handler,
        )
        payload = composition.AGENT_GATEWAY.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_test_auto_write",
                "arguments": {"projectRoot": str(project), "value": "kept"},
                "preview": {"ok": True},
            }
        )

        assert payload["status"] == "pending"
        assert payload["outcome"]["status"] == "pending"
        assert payload["autoApproved"] is True
        assert payload["approval"]["status"] == "applied"
        assert len(calls) == 1
        assert calls[0]["value"] == "kept"
        assert calls[0]["projectRoot"] == str(project)
    finally:
        composition.AGENT_GATEWAY._approvals.clear()
        composition.AGENT_GATEWAY._approvals.update(original_approvals)
        composition.AGENT_GATEWAY._write_handlers = original_handlers
        composition.AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler = original_prepare
        composition.AGENT_GATEWAY.approval_transactions.auto_approval_reviewer = original_reviewer


def test_full_permission_overrides_explicit_approval_with_checkpoint(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    original_approvals = dict(composition.AGENT_GATEWAY._approvals)
    original_handlers = dict(composition.AGENT_GATEWAY._write_handlers)
    original_prepare = composition.AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler
    prepared_roots: list[Path] = []
    composition.AGENT_GATEWAY._approvals.clear()
    calls: list[dict] = []

    def prepare_checkpoint(root: Path) -> dict:
        prepared_roots.append(root)
        return {"ok": True, "projectRoot": str(root)}

    def write_handler(args: dict) -> dict:
        calls.append(args)
        return {"ok": True, "value": args.get("value")}

    composition.AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler = prepare_checkpoint
    set_gateway_approval_config(
        monkeypatch,
        composition.AGENT_GATEWAY,
        AgentGatewayConfig(
            enabled=True,
            execution_mode="roslyn_full_auto",
        ),
    )
    try:
        composition.AGENT_GATEWAY.approval_transactions.register_write_handler(
            "vrcforge_test_full_permission_write",
            "Test full permission write.",
            "critical",
            write_handler,
        )
        payload = composition.AGENT_GATEWAY.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_test_full_permission_write",
                "arguments": {"projectRoot": str(project), "value": "kept"},
                "preview": {"ok": True},
                "disableAutoApproval": True,
                "explicitApprovalReason": "Would require review outside full permission.",
            }
        )

        assert payload["status"] == "pending"
        assert payload["outcome"]["status"] == "pending"
        assert payload["autoApproved"] is True
        assert payload["approval"]["status"] == "applied"
        assert payload["approval"].get("requiresExplicitApproval") is not True
        assert payload["approval"].get("autoApprovalBlocked") is not True
        assert len(calls) == 1
        assert calls[0]["value"] == "kept"
        assert prepared_roots == [project.resolve()]
    finally:
        composition.AGENT_GATEWAY._approvals.clear()
        composition.AGENT_GATEWAY._approvals.update(original_approvals)
        composition.AGENT_GATEWAY._write_handlers = original_handlers
        composition.AGENT_GATEWAY.approval_transactions.checkpoint_prepare_handler = original_prepare


def test_stable_apply_request_preview_is_lightweight_and_ready_for_installed_dependency(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "dev.limitex.avatar-compressor", "0.8.0")

    payload = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.lac.apply-request",
            "projectPath": str(project),
            "sourceAvatarPath": "Avatar",
            "targetProfile": "pc_conservative",
        }
    )

    assert payload["readyToRequest"] is True
    assert payload["stableCallable"] is True
    assert payload["writeSupported"] is True
    assert payload["dependencyInstallPlan"] is None
    assert payload["applyArguments"]["componentType"] == "dev.limitex.avatar.compressor.TextureCompressor"


def test_ttt_apply_request_is_stable_but_requires_confirmed_material_paths(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "net.rs64.tex-trans-tool", "1.1.0-beta.8")

    blocked = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.ttt.atlas-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
        }
    )

    assert blocked["stableCallable"] is True
    assert blocked["writeSupported"] is True
    assert blocked["readyToRequest"] is False
    assert any("material asset paths" in reason for reason in blocked["blockedReasons"])

    ready = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.ttt.atlas-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
            "options": {"atlasTargetMaterials": ["Assets/Avatar/Materials/Body.mat"]},
        }
    )

    assert ready["readyToRequest"] is True
    assert ready["applyArguments"]["componentType"] == "net.rs64.TexTransTool.TextureAtlas.AtlasTexture"
    assert ready["applyArguments"]["options"]["atlasTargetMaterials"] == ["Assets/Avatar/Materials/Body.mat"]


def test_meshia_apply_request_targets_renderer_and_blocks_aggressive_ratios(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.ramtype0.meshia.mesh-simplification", "3.2.0")

    missing_renderer = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.meshia.simplify-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
        }
    )
    assert missing_renderer["stableCallable"] is True
    assert missing_renderer["readyToRequest"] is False
    assert any("rendererPath" in reason for reason in missing_renderer["blockedReasons"])

    aggressive = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.meshia.simplify-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
            "options": {"rendererPath": "Avatar/HatAccessory", "relativeVertexCount": 0.4},
        }
    )
    assert aggressive["readyToRequest"] is False
    assert any("experimental" in reason for reason in aggressive["blockedReasons"])

    ready = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.meshia.simplify-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
            "options": {"rendererPath": "Avatar/HatAccessory", "relativeVertexCount": 0.9},
        }
    )
    assert ready["readyToRequest"] is True
    assert ready["applyArguments"]["targetPath"] == "Avatar/HatAccessory"
    assert ready["applyArguments"]["componentType"] == "Meshia.MeshSimplification.Ndmf.MeshiaMeshSimplifier"


def test_configure_optimizer_component_uses_prepared_core_calls(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    components: list[dict] = []
    core_calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(unity_scene, "get_gameobject_sync", lambda _params: {"ok": True, "components": components})
    def invoke(_settings, tool_name, arguments):
        core_calls.append((tool_name, arguments))
        if tool_name == "vrc_add_component":
            components.append({"type": arguments["componentType"]})
            return backend_values.McpResult(0, "", "", {"ok": True})
        return backend_values.McpResult(0, "", "", {"ok": True, "newValue": arguments["value"]})

    monkeypatch.setattr(optimization, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(unity_editor, "read_component_property_sync", lambda _params: {"ok": True, "propertyValue": {"Kind": "RelativeVertexCount", "Value": 0.9}})

    registration = composition.AGENT_GATEWAY._write_handlers["vrcforge_configure_optimizer_component"]
    assert registration.request_preparer is optimization.prepare_configure_optimizer_component_request
    assert registration.handler is optimization.configure_optimizer_component_sync
    prepared, _ = registration.request_preparer(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetPath": "Avatar/HatAccessory",
            "optimizerId": "meshia",
            "mode": "meshia_simplify",
            "componentType": "Meshia.MeshSimplification.Ndmf.MeshiaMeshSimplifier",
            "profile": "pc_conservative",
            "options": {"rendererPath": "Avatar/HatAccessory", "relativeVertexCount": 0.9},
        }, {}
    )
    result = registration.handler(prepared)

    assert result["ok"] is True
    assert core_calls[0][0] == "vrc_add_component"
    assert core_calls[0][1]["gameObjectPath"] == "Avatar/HatAccessory"
    assert core_calls[1][0] == "vrc_set_property"
    assert core_calls[1][1]["propertyPath"] == "target"


def test_configure_optimizer_component_reuses_the_actual_component_index(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    property_requests: list[dict] = []
    components = [{"type": "A"}, {"type": "B"}, {"type": "C"}, {"type": "Meshia.MeshSimplification.Ndmf.MeshiaMeshSimplifier"}]
    monkeypatch.setattr(unity_scene, "get_gameobject_sync", lambda _params: {"ok": True, "components": components})
    monkeypatch.setattr(
        optimization,
        "invoke_unity_mcp",
        lambda _settings, tool_name, arguments: property_requests.append(arguments) or backend_values.McpResult(0, "", "", {"ok": True, "newValue": arguments["value"]}),
    )
    monkeypatch.setattr(unity_editor, "read_component_property_sync", lambda _params: {"ok": True, "propertyValue": {"Kind": "RelativeVertexCount", "Value": 0.9}})
    prepared, _ = optimization.prepare_configure_optimizer_component_request(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetPath": "Avatar/HatAccessory",
            "optimizerId": "meshia",
            "mode": "meshia_simplify",
            "componentType": "Meshia.MeshSimplification.Ndmf.MeshiaMeshSimplifier",
            "profile": "pc_conservative",
            "options": {"rendererPath": "Avatar/HatAccessory", "relativeVertexCount": 0.9},
        }, {}
    )
    result = optimization.configure_optimizer_component_sync(prepared)

    assert result["ok"] is True
    assert property_requests
    assert {request["componentIndex"] for request in property_requests} == {3}


def test_configure_optimizer_component_does_not_take_a_post_write_checkpoint(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)

    components: list[dict] = []
    monkeypatch.setattr(unity_scene, "get_gameobject_sync", lambda _params: {"ok": True, "components": components})
    def invoke(_settings, tool_name, arguments):
        if tool_name == "vrc_add_component":
            components.append({"type": arguments["componentType"]})
            return backend_values.McpResult(0, "", "", {"ok": True})
        return backend_values.McpResult(0, "", "", {"ok": True, "newValue": arguments["value"]})

    monkeypatch.setattr(optimization, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(unity_editor, "read_component_property_sync", lambda _params: {"ok": True, "propertyValue": {"Kind": "RelativeVertexCount", "Value": 0.9}})
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda _path: pytest.fail("post-write checkpoint must not run"))
    prepared, _ = optimization.prepare_configure_optimizer_component_request(
        {
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetPath": "Avatar/HatAccessory",
            "optimizerId": "meshia",
            "mode": "meshia_simplify",
            "componentType": "Meshia.MeshSimplification.Ndmf.MeshiaMeshSimplifier",
            "profile": "pc_conservative",
            "options": {"rendererPath": "Avatar/HatAccessory", "relativeVertexCount": 0.9},
        }, {}
    )
    result = optimization.configure_optimizer_component_sync(prepared)

    assert result["ok"] is True


def test_vrcfury_parameter_request_uses_authoritative_clone_writer(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.vrcfury.vrcfury", "1.1334.0")

    observed: list[dict] = []
    monkeypatch.setattr(
        write_previews,
        "preview_parameter_bit_packing_sync",
        lambda params: observed.append(params) or {"ok": True, "preview": {"schema": "vrcforge.parameter_bit_packing_approval.v1"}},
    )

    payload = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.vrcfury.parameter-compressor-apply-request",
            "projectPath": str(project),
            "sourceAvatarPath": "Avatar",
            "sourceScenePath": "Assets/Avatar.unity",
            "outputCloneName": "Packed Clone",
            "targetProfile": "pc_conservative",
        }
    )

    assert payload["stableCallable"] is True
    assert payload["writeSupported"] is True
    assert payload["readyToRequest"] is True
    assert payload["targetTool"] == "vrcforge_unity_mcp_write"
    assert payload["hardGate"]["status"] == "pass"
    assert "experimental.writer_proof" not in payload["hardGate"]["blockingIds"]
    assert payload["applyArguments"] == {
        "projectPath": str(project.resolve()),
        "toolName": "vrc_build_parameter_bit_packed_clone",
        "arguments": {
            "sourceScenePath": "Assets/Avatar.unity",
            "sourceAvatarPath": "Avatar",
            "outputCloneName": "Packed Clone",
        },
    }
    assert observed == [
        {
            "projectPath": str(project.resolve()),
            "sourceScenePath": "Assets/Avatar.unity",
            "sourceAvatarPath": "Avatar",
            "outputCloneName": "Packed Clone",
        }
    ]
    assert payload["authoritativePreview"]["schema"] == "vrcforge.parameter_bit_packing_approval.v1"
    assert payload["rollbackRequirements"]["postRestoreValidationRequired"] is True


@pytest.mark.parametrize(
    "missing_field",
    ["sourceScenePath", "sourceAvatarPath", "outputCloneName"],
)
def test_parameter_request_with_missing_selector_returns_a_blocked_preview(
    tmp_path: Path,
    monkeypatch,
    missing_field: str,
) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.vrcfury.vrcfury", "1.1334.0")
    preview_calls: list[dict] = []
    monkeypatch.setattr(
        write_previews,
        "preview_parameter_bit_packing_sync",
        lambda params: preview_calls.append(params) or {"ok": True, "preview": {}},
    )
    params = {
        "tool": "optimization.vrcfury.parameter-compressor-apply-request",
        "projectPath": str(project),
        "sourceScenePath": "Assets/Avatar.unity",
        "sourceAvatarPath": "Avatar",
        "outputCloneName": "Packed Clone",
        "targetProfile": "pc_conservative",
    }
    params.pop(missing_field)

    payload = composition.OPTIMIZATION.build_apply_preview(params)

    assert payload["readyToRequest"] is False
    assert payload["hardGate"]["status"] == "blocked"
    assert payload["blockedReasons"]
    assert preview_calls == []


def test_parameter_authoritative_preview_error_is_returned_as_a_blocker(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.vrcfury.vrcfury", "1.1334.0")

    def fail_preview(_params: dict) -> dict:
        raise tool_contracts.AgentGatewayError("Authoritative preview is unavailable.")

    monkeypatch.setattr(write_previews, "preview_parameter_bit_packing_sync", fail_preview)

    payload = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.vrcfury.parameter-compressor-apply-request",
            "projectPath": str(project),
            "sourceScenePath": "Assets/Avatar.unity",
            "sourceAvatarPath": "Avatar",
            "outputCloneName": "Packed Clone",
            "targetProfile": "pc_conservative",
        }
    )

    assert payload["readyToRequest"] is False
    assert payload["hardGate"]["status"] == "blocked"
    assert payload["blockedReasons"] == ["Authoritative preview is unavailable."]


def test_parameter_optimizer_entry_reprepares_then_runs_the_approved_canonical_write(
    tmp_path: Path,
    monkeypatch,
) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.vrcfury.vrcfury", "1.1334.0")
    project_path = str(project.resolve())
    gateway = AgentGateway(tmp_path / "gateway" / "config.json", tmp_path / "gateway" / "audit")
    prepared: list[tuple[dict, dict]] = []
    executed: list[dict] = []
    checkpoint_roots: list[Path] = []

    def prepare(arguments: dict, caller_preview: object) -> tuple[dict, dict]:
        assert isinstance(caller_preview, dict)
        prepared.append((copy.deepcopy(arguments), copy.deepcopy(caller_preview)))
        canonical = copy.deepcopy(arguments)
        canonical["arguments"].update(
            {
                "preview": False,
                "runBuildCallbacks": True,
                "saveScene": False,
                "expectedPreviewDigest": "a" * 64,
            }
        )
        return canonical, {
            "schema": "vrcforge.parameter_bit_packing_approval.v1",
            "previewDigest": "a" * 64,
        }

    gateway.approval_transactions.register_write_handler(
        "vrcforge_unity_mcp_write",
        "Test authoritative Unity write lane.",
        "high",
        lambda arguments: executed.append(copy.deepcopy(arguments)) or {"ok": True},
        request_preparer=prepare,
    )
    gateway.approval_transactions.checkpoint_prepare_handler = (
        lambda root: checkpoint_roots.append(root) or {"ok": True}
    )
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    initial_previews: list[dict] = []
    monkeypatch.setattr(
        write_previews,
        "preview_parameter_bit_packing_sync",
        lambda params: initial_previews.append(copy.deepcopy(params))
        or {
            "ok": True,
            "preview": {
                "schema": "vrcforge.parameter_bit_packing_approval.v1",
                "previewDigest": "0" * 64,
            },
        },
    )

    owner = OptimizationWorkflowService(
        replace(
            composition.OPTIMIZATION._ports,
            create_apply_request=gateway.approval_transactions.create_apply_request,
        )
    )
    requested = owner.request_apply(
        {
            "tool": "optimization.vrcfury.parameter-compressor-apply-request",
            "projectPath": project_path,
            "sourceScenePath": "Assets/Avatar.unity",
            "sourceAvatarPath": "Avatar",
            "outputCloneName": "Packed Clone",
            "targetProfile": "pc_conservative",
        },
        agent_name="optimizer-entry-contract",
    )

    assert requested["ok"] is True
    assert requested["status"] == "pending"
    assert requested.get("autoApproved") is not True
    approval = requested["approval"]
    assert approval["requiresExplicitApproval"] is True
    assert approval["autoApprovalBlocked"] is True
    assert approval["preview"]["previewDigest"] == "a" * 64
    stored_approval = gateway._approvals[approval["id"]]
    assert stored_approval["arguments"]["arguments"]["expectedPreviewDigest"] == "a" * 64
    assert len(initial_previews) == 1
    assert len(prepared) == 1
    raw_arguments, caller_preview = prepared[0]
    assert "expectedPreviewDigest" not in raw_arguments["arguments"]
    assert caller_preview["authoritativePreview"]["previewDigest"] == "0" * 64

    approval_id = approval["id"]
    assert gateway.approval_transactions.approve(approval_id)["ok"] is True
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    assert applied["status"] == "pending"
    assert "read back" in applied["why"].lower()
    assert checkpoint_roots == [project.resolve()]
    assert len(executed) == 1
    assert executed[0]["arguments"]["expectedPreviewDigest"] == "a" * 64


def test_hidden_body_and_physbone_apply_surfaces_are_blocked_with_hard_gates(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    install_package(project, "com.anatawa12.avatar-optimizer", "1.8.0")

    hidden_body = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.aao.hidden-body-cut-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
        }
    )
    physbone = composition.OPTIMIZATION.build_apply_preview(
        {
            "tool": "optimization.aao.physbone-cleanup-apply-request",
            "projectPath": str(project),
            "avatarPath": "Avatar",
            "targetProfile": "pc_conservative",
        }
    )

    assert hidden_body["stableCallable"] is True
    assert hidden_body["writeSupported"] is False
    assert hidden_body["readyToRequest"] is False
    assert hidden_body["versionStage"] == "0.9.x-rc"
    assert any("manual occlusion evidence" in reason for reason in hidden_body["blockedReasons"])
    assert hidden_body["hardGate"]["status"] == "blocked"
    assert hidden_body["rollbackRequirements"]["checkpointScope"] == ["Assets", "Packages", "ProjectSettings"]

    assert physbone["stableCallable"] is True
    assert physbone["writeSupported"] is False
    assert physbone["readyToRequest"] is False
    assert physbone["versionStage"] == "0.9.x-rc"
    assert any("motion behavior proof" in reason for reason in physbone["blockedReasons"])
    assert physbone["hardGate"]["status"] == "blocked"
    assert physbone["rollbackRequirements"]["generatedResidueCheckRequired"] is True


def test_optimizer_profile_diff_requires_before_after_and_rollback_snapshots(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    before = fake_validation()
    after = copy.deepcopy(before)
    after["sources"]["performance_pc"]["payload"]["rank"] = "Medium"
    after["sources"]["performance_pc"]["payload"]["triangleCount"] = 36000
    after["sources"]["performance_quest"]["payload"]["rank"] = "Good"
    after["sources"]["parameters"]["payload"]["totalEstimatedCost"] = 240
    after["sources"]["parameters"]["payload"]["totalParameters"] = 5

    payload = build_optimization_tool_result(
        "optimization.profile.diff",
        {
            "projectPath": str(project),
            "beforeValidation": before,
            "afterValidation": after,
            "rollbackValidation": before,
        },
        {},
    )
    missing = build_optimization_tool_result(
        "optimization.profile.diff",
        {"projectPath": str(project), "beforeValidation": before},
        {},
    )

    diff = payload["result"]
    assert payload["readOnly"] is True
    assert diff["hardGate"]["status"] == "pass"
    assert diff["pc"]["rankBefore"] == "Good"
    assert diff["pc"]["rankAfter"] == "Medium"
    assert diff["pc"]["rankRollback"] == "Good"
    assert diff["pc"]["metricsDelta"]["triangles"] == -6000
    assert diff["pc"]["rollbackRankMatchesBefore"] is True
    assert diff["quest"]["rankChanged"] is True
    assert diff["parameters"]["syncedBitsDelta"] == -40
    assert diff["parameters"]["totalCustomParametersDelta"] == -1
    assert diff["parameters"]["rollbackMatchesBefore"] is True
    assert missing["result"]["hardGate"]["status"] == "blocked"
    assert "profile.after" in missing["result"]["hardGate"]["blockingIds"]
    assert "profile.rollback" in missing["result"]["hardGate"]["blockingIds"]


def test_package_install_plan_checks_authorized_host_setup_before_graphical_handoff(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    workflow = package_workflow_for_test(
        project,
        [
            {
                "name": "vcc",
                "path": "C:/Program Files/VRChat Creator Companion/CreatorCompanion.exe",
                "kind": "app",
                "label": "VRChat Creator Companion",
                "supportsCommandInstall": False,
                "supportsUiHandoff": True,
            }
        ],
    )

    plan = workflow.plan_install(
        {
            "projectPath": str(project),
            "packageId": "com.anatawa12.avatar-optimizer",
            "allowAgentManagedDownload": True,
        }
    )

    assert plan["ok"] is True
    assert plan["strategy"] == "agent_download"
    assert plan["preferredManager"] is None
    assert plan["uiHandoff"]["name"] == "vcc"
    assert plan["agentManagedDownload"]["requiresCallerHostTool"] is True
    assert plan["agentManagedDownload"]["available"] is None
    assert plan["canExecuteCommandInstall"] is False
    assert plan["canCreateInstallRequest"] is False


def test_package_install_request_creates_checkpointed_approval_with_cli(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    managers = [
            {
                "name": "vrc-get",
                "path": "C:/tools/vrc-get.exe",
                "kind": "managed-cli",
                "label": "VRCForge managed vrc-get CLI",
                "supportsCommandInstall": True,
                "supportsUiHandoff": False,
                "source": "vrcforge-managed",
            }
        ]
    captured: dict[str, object] = {}

    def fake_create_apply_request(params, *, internal_wrapper=False):
        captured["params"] = params
        captured["internalWrapper"] = internal_wrapper
        return {
            "ok": True,
            "approval": {
                "status": "pending",
                "targetTool": params["target_tool"],
                "arguments": params["arguments"],
                "preview": params["preview"],
            },
        }

    workflow = package_workflow_for_test(
        project,
        managers,
        fake_create_apply_request,
    )
    payload = workflow.request_install(
        {
            "projectPath": str(project),
            "packageId": "com.anatawa12.avatar-optimizer",
        },
        agent_name="test-agent",
    )

    assert payload["ok"] is True
    approval = payload["approval"]
    assert approval["status"] in {"pending", "auto_approved"}
    assert approval["targetTool"] == "vrcforge_install_vpm_package"
    assert approval["arguments"]["packageId"] == "com.anatawa12.avatar-optimizer"
    assert approval["preview"]["requiresCheckpoint"] is True
    assert captured["internalWrapper"] is True
    assert captured["params"]["requires_explicit_approval"] is True
    assert "Optimizer package install requests" in captured["params"]["explicit_approval_reason"]

    captured.clear()
    with_repository = {
        "projectPath": str(project),
        "packageId": "com.anatawa12.avatar-optimizer",
        "repository": "https://example.invalid/vpm/index.json",
    }
    blocked = workflow.request_install(with_repository, agent_name="test-agent")
    assert blocked["ok"] is False
    assert blocked["errorCode"] == "vpm_repository_input_unsupported"
    assert blocked["installPlan"]["canExecuteCommandInstall"] is False
    assert blocked["installPlan"]["canCreateInstallRequest"] is False
    assert "Omit repository" in blocked["installPlan"]["message"]
    assert "configured sources" in blocked["installPlan"]["message"]
    assert not captured


def test_catalog_repository_is_plan_metadata_only_when_building_install_approval(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    captured: dict[str, object] = {}

    def fake_create_apply_request(params, *, internal_wrapper=False):
        captured["params"] = params
        captured["internalWrapper"] = internal_wrapper
        return {"ok": True, "approval": {"status": "pending", "arguments": params["arguments"]}}

    workflow = package_workflow_for_test(
        project,
        [{
            "name": "vrc-get",
            "path": "C:/tools/vrc-get.exe",
            "kind": "managed-cli",
            "label": "VRCForge managed vrc-get CLI",
            "supportsCommandInstall": True,
            "supportsUiHandoff": False,
            "source": "vrcforge-managed",
        }],
        fake_create_apply_request,
    )

    payload = workflow.request_install(
        {"projectPath": str(project), "packageId": "com.anatawa12.avatar-optimizer"},
        agent_name="test-agent",
    )

    assert payload["ok"] is True
    assert payload["approval"]["arguments"]["repository"] == ""
    assert workflow.plan_install({"projectPath": str(project), "packageId": "com.anatawa12.avatar-optimizer"})["repository"]


def test_vrc_get_install_rejects_unprepared_direct_execution(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    calls: list[list[str]] = []

    result = package_executor_without_process(calls).execute(
        {
            "projectPath": str(project),
            "packageId": "com.anatawa12.avatar-optimizer",
            "includePrerelease": True,
        }
    )

    assert result["ok"] is False
    assert result["error"] == "Prepared Unity execution payload is invalid."
    assert calls == []


def test_vrc_get_install_never_mutates_repository_from_direct_execution(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    calls: list[list[str]] = []

    result = package_executor_without_process(calls).execute(
        {
            "projectPath": str(project),
            "packageId": "com.poiyomi.toon",
            "repository": "https://poiyomi.github.io/vpm/index.json",
        }
    )

    assert result["ok"] is False
    assert calls == []


def test_legacy_repository_install_branch_is_absent(monkeypatch, tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    make_unity_project(project)
    calls: list[list[str]] = []

    result = package_executor_without_process(calls).execute(
        {
            "projectPath": str(project),
            "packageId": "com.poiyomi.toon",
            "repository": "https://poiyomi.github.io/vpm/index.json",
        }
    )

    assert result["ok"] is False
    assert calls == []
    assert not hasattr(composition, "install_vpm_package_legacy_sync")


def test_public_optimization_docs_include_roadmap_sequence() -> None:
    text = Path("docs/OPTIMIZATION_STRATEGY.md").read_text(encoding="utf-8")
    for marker in ["0.7.2-beta", "0.8.0-beta", "0.9.0-beta", "0.9.x", "0.9.5-rc", "1.0 Public Stable"]:
        assert marker in text
    assert "Calling third-party tools vs first-class VRCForge capabilities" in text
    assert "No direct apply" in text
    for state in [
        "missing_dependency",
        "detected",
        "plan_available",
        "request_blocked_missing_options",
        "request_ready",
        "approval_pending",
        "checkpoint_created",
        "applied",
        "validation_done",
        "rollback_requested",
        "rollback_done",
        "proof_passed",
        "proof_failed",
        "stable_candidate",
        "experimental_only",
    ]:
        assert state in text


def test_optimizer_apply_rollback_smoke_script_uses_validation_delta_endpoint() -> None:
    text = Path("scripts/smoke_optimizer_apply_rollback.py").read_text(encoding="utf-8")
    assert "vrcforge.optimizer_apply_rollback_smoke.v1" in text
    assert "/api/app/optimization/apply-request" in text
    assert "/api/app/optimization/validation-delta" in text
    assert "/api/app/checkpoints/{self.checkpoint_id}/restore" in text
