from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.unity.audit_paging import audit_page, add_audit_continuation_context
from shader_adapter_registry import SHADER_ADAPTER_IDS, classify_shader_adapter, shader_adapter_definition


OPTIMIZATION_SCHEMA = "vrcforge.optimization.v1"
OPTIMIZATION_VERSION_STAGE = "0.7.2-beta"
MEGABYTE = 1024 * 1024

UPLOAD_GATE_LIMITS: dict[str, Any] = {
    "docsCheckedAt": "2026-06-23",
    "sources": [
        "https://creators.vrchat.com/avatars/avatar-size-limits/",
        "https://creators.vrchat.com/avatars/animator-parameters/",
        "https://creators.vrchat.com/avatars/avatar-performance-ranking-system/",
    ],
    "pc": {
        "downloadSizeBytes": 200 * MEGABYTE,
        "downloadSizeMb": 200,
        "uncompressedSizeBytes": 500 * MEGABYTE,
        "uncompressedSizeMb": 500,
    },
    "android": {
        "downloadSizeBytes": 10 * MEGABYTE,
        "downloadSizeMb": 10,
        "uncompressedSizeBytes": 40 * MEGABYTE,
        "uncompressedSizeMb": 40,
        "mobileComponentLimits": {
            "physBoneComponents": 8,
            "physBoneAffectedTransforms": 64,
            "physBoneColliders": 16,
            "physBoneCollisionCheckCount": 64,
            "contacts": 16,
            "constraints": 150,
            "constraintDepth": 50,
        },
    },
    "parameters": {
        "syncedBits": 256,
        "totalCustomParameters": 8192,
        "typeCosts": {"Bool": 1, "Int": 8, "Float": 8},
    },
}

PERFORMANCE_REVIEW_LIMITS: dict[str, Any] = {
    "pc": {
        "triangles": 70000,
        "textureMemoryBytes": 150 * MEGABYTE,
        "skinnedMeshes": 16,
        "basicMeshes": 24,
        "materialSlots": 32,
        "physBoneComponents": 32,
        "physBoneAffectedTransforms": 256,
        "physBoneColliders": 32,
        "physBoneCollisionCheckCount": 512,
        "contacts": 32,
        "constraints": 350,
        "animators": 32,
        "particles": 16,
    },
    "android": {
        "triangles": 20000,
        "textureMemoryBytes": 40 * MEGABYTE,
        "skinnedMeshes": 2,
        "basicMeshes": 2,
        "materialSlots": 4,
        "physBoneComponents": 8,
        "physBoneAffectedTransforms": 64,
        "physBoneColliders": 16,
        "physBoneCollisionCheckCount": 64,
        "contacts": 16,
        "constraints": 150,
        "animators": 2,
        "particles": 2,
    },
}


OPTIMIZATION_TOOL_DEFINITIONS: list[dict[str, str]] = [
    {
        "externalName": "optimization.baseline.scan",
        "gatewayName": "vrcforge_optimization_baseline_scan",
        "category": "read/debug",
        "description": "Run the read-only model optimization baseline scan and summarize current avatar performance state.",
    },
    {
        "externalName": "optimization.target.profile",
        "gatewayName": "vrcforge_optimization_target_profile",
        "category": "plan/preview",
        "description": "Resolve a model optimization target profile into priority weights without writing project files.",
    },
    {
        "externalName": "optimization.dependency.doctor",
        "gatewayName": "vrcforge_optimization_dependency_doctor",
        "category": "read/debug",
        "description": "Detect supported optimizer and avatar tooling packages without installing or repairing them.",
    },
    {
        "externalName": "optimization.texture-vram-audit",
        "gatewayName": "vrcforge_optimization_texture_vram_audit",
        "category": "read/debug",
        "description": "Audit texture and VRAM signals from scanner output without changing import settings.",
    },
    {
        "externalName": "optimization.lac.profile-plan",
        "gatewayName": "vrcforge_optimization_lac_profile_plan",
        "category": "plan/preview",
        "description": "Plan conservative Avatar Compressor profiles without adding LAC components.",
    },
    {
        "externalName": "optimization.material-slot-audit",
        "gatewayName": "vrcforge_optimization_material_slot_audit",
        "category": "read/debug",
        "description": "Audit material slots and possible atlas groups without baking atlases.",
    },
    {
        "externalName": "optimization.ttt.atlas-plan",
        "gatewayName": "vrcforge_optimization_ttt_atlas_plan",
        "category": "plan/preview",
        "description": "Plan TexTransTool atlas grouping without creating atlas assets.",
    },
    {
        "externalName": "optimization.aao.trace-plan",
        "gatewayName": "vrcforge_optimization_aao_trace_plan",
        "category": "plan/preview",
        "description": "Plan conservative AAO Trace And Optimize usage without adding or configuring AAO components.",
    },
    {
        "externalName": "optimization.physbone.audit",
        "gatewayName": "vrcforge_optimization_physbone_audit",
        "category": "read/debug",
        "description": "Audit PhysBone counts, affected transforms, colliders, and collision checks without changing physics components.",
    },
    {
        "externalName": "optimization.physbone.reduce-plan",
        "gatewayName": "vrcforge_optimization_physbone_reduce_plan",
        "category": "plan/preview",
        "description": "Plan conservative PhysBone overhead reduction gates without merging, removing, or disabling components.",
    },
    {
        "externalName": "optimization.aao.hidden-body-cut-plan",
        "gatewayName": "vrcforge_optimization_aao_hidden_body_cut_plan",
        "category": "plan/preview",
        "description": "Plan high-risk hidden body cut review gates without adding AAO Remove Mesh components.",
    },
    {
        "externalName": "optimization.shader.adapter-registry",
        "gatewayName": "vrcforge_optimization_shader_adapter_registry",
        "category": "read/debug",
        "description": "Detect lilToon, Poiyomi, and generic semantic shader adapter coverage without mutating materials.",
    },
    {
        "externalName": "optimization.mesh.triangle-audit",
        "gatewayName": "vrcforge_optimization_mesh_triangle_audit",
        "category": "read/debug",
        "description": "Audit renderer triangle counts and simplification risk classes without simplifying meshes.",
    },
    {
        "externalName": "optimization.meshia.simplify-plan",
        "gatewayName": "vrcforge_optimization_meshia_simplify_plan",
        "category": "plan/preview",
        "description": "Plan Meshia simplification candidates while excluding high-risk meshes by default.",
    },
    {
        "externalName": "optimization.parameter-budget-audit",
        "gatewayName": "vrcforge_optimization_parameter_budget_audit",
        "category": "read/debug",
        "description": "Audit synced expression parameter bit usage without compressing parameters.",
    },
    {
        "externalName": "optimization.upload-gate.audit",
        "gatewayName": "vrcforge_optimization_upload_gate_audit",
        "category": "read/debug",
        "description": "Separate SDK upload blockers from performance-rank offenders without changing project files.",
    },
    {
        "externalName": "optimization.upload-gate.fix-plan",
        "gatewayName": "vrcforge_optimization_upload_gate_fix_plan",
        "category": "plan/preview",
        "description": "Plan read-only upload-gate fixes grouped by blocker, performance offender, and risky fix.",
    },
    {
        "externalName": "optimization.parameter.inventory",
        "gatewayName": "vrcforge_optimization_parameter_inventory",
        "category": "read/debug",
        "description": "Inventory custom Expression Parameters and synced bit usage without changing parameters.",
    },
    {
        "externalName": "optimization.parameter.menu-map",
        "gatewayName": "vrcforge_optimization_parameter_menu_map",
        "category": "read/debug",
        "description": "Map expression menu controls to parameters without editing menus.",
    },
    {
        "externalName": "optimization.parameter.animator-usage",
        "gatewayName": "vrcforge_optimization_parameter_animator_usage",
        "category": "read/debug",
        "description": "Map FX animator conditions and controller declarations to custom parameters without editing controllers.",
    },
    {
        "externalName": "optimization.parameter.compressibility-plan",
        "gatewayName": "vrcforge_optimization_parameter_compressibility_plan",
        "category": "plan/preview",
        "description": "Classify parameter compression candidates and exclusions without applying compression.",
    },
    {
        "externalName": "optimization.parameter.vrcfury-compressor-plan",
        "gatewayName": "vrcforge_optimization_parameter_vrcfury_compressor_plan",
        "category": "plan/preview",
        "description": "Plan Parameter Compressor usage for the authoritative request path with behavior-regression gates.",
    },
    {
        "externalName": "optimization.parameter.behavior-regression",
        "gatewayName": "vrcforge_optimization_parameter_behavior_regression",
        "category": "plan/preview",
        "description": "Plan menu, FX, puppet, OSC, and face-tracking behavior regression checks before any parameter compression.",
    },
    {
        "externalName": "optimization.parameter.path-to-skill",
        "gatewayName": "vrcforge_optimization_parameter_path_to_skill",
        "category": "plan/preview",
        "description": "Map parameter compression candidates into the authoritative request path and hard gates.",
    },
    {
        "externalName": "optimization.vrcfury.compatibility-report",
        "gatewayName": "vrcforge_optimization_vrcfury_compatibility_report",
        "category": "read/debug",
        "description": "Report VRCFury optimizer compatibility risks without editing VRCFury components.",
    },
    {
        "externalName": "optimization.ma-responsive-layer-audit",
        "gatewayName": "vrcforge_optimization_ma_responsive_layer_audit",
        "category": "read/debug",
        "description": "Detect Modular Avatar responsive layer candidates without converting animator layers.",
    },
    {
        "externalName": "optimization.ma2bt.convertibility-plan",
        "gatewayName": "vrcforge_optimization_ma2bt_convertibility_plan",
        "category": "plan/preview",
        "description": "Plan MA2BT-Pro conversion candidates and skip reasons without applying MA2BT-Pro.",
    },
    {
        "externalName": "optimization.ma2bt.skipped-reasons",
        "gatewayName": "vrcforge_optimization_ma2bt_skipped_reasons",
        "category": "read/debug",
        "description": "Summarize MA2BT-Pro skipped-layer reasons and recommended review actions without applying conversion.",
    },
    {
        "externalName": "optimization.profile.diff",
        "gatewayName": "vrcforge_optimization_profile_diff",
        "category": "read/debug",
        "description": "Compare before/after/rollback optimization rank, metrics, and parameter budget snapshots without writing.",
    },
    {
        "externalName": "optimization.visual-regression.plan",
        "gatewayName": "vrcforge_optimization_visual_regression_plan",
        "category": "plan/preview",
        "description": "Plan before/after screenshot checkpoints for future optimization applies.",
    },
    {
        "externalName": "optimization.rollback.verify",
        "gatewayName": "vrcforge_optimization_rollback_verify",
        "category": "read/debug",
        "description": "Report whether future optimization applies can produce rollback proof.",
    },
    {
        "externalName": "optimization.performance-tools.report",
        "gatewayName": "vrcforge_optimization_performance_tools_report",
        "category": "read/debug",
        "description": "Report how VRCForge can call VRC Avatar Performance Tools and expose the read-only Thry VRAM/mesh calculator surface.",
    },
]


OPTIMIZATION_TOOL_BY_EXTERNAL = {item["externalName"]: item for item in OPTIMIZATION_TOOL_DEFINITIONS}
OPTIMIZATION_TOOL_BY_GATEWAY = {item["gatewayName"]: item for item in OPTIMIZATION_TOOL_DEFINITIONS}
OPTIMIZATION_GATEWAY_TOOL_NAMES = [item["gatewayName"] for item in OPTIMIZATION_TOOL_DEFINITIONS]


TARGET_PROFILES: dict[str, dict[str, Any]] = {
    "pc_conservative": {
        "id": "pc_conservative",
        "label": "PC Conservative",
        "platform": "PC",
        "riskTolerance": "low",
        "weights": {"visualFidelity": 0.45, "vram": 0.22, "materials": 0.16, "animator": 0.1, "triangles": 0.07},
        "rules": ["Prefer reversible NDMF/build-time changes.", "Avoid face/body simplification.", "Recommend one step at a time."],
    },
    "pc_medium": {
        "id": "pc_medium",
        "label": "PC Medium",
        "platform": "PC",
        "riskTolerance": "medium",
        "weights": {"visualFidelity": 0.32, "vram": 0.25, "materials": 0.18, "animator": 0.13, "triangles": 0.12},
        "rules": ["Allow medium-risk planning only after baseline and visual checkpoints.", "Keep direct writes disabled in 0.7.2."],
    },
    "quest_medium": {
        "id": "quest_medium",
        "label": "Quest Medium",
        "platform": "Quest",
        "riskTolerance": "medium",
        "weights": {"visualFidelity": 0.2, "vram": 0.3, "materials": 0.2, "animator": 0.1, "triangles": 0.2},
        "rules": ["Plan conservative reductions first.", "Treat shader/material and mesh changes as high risk until delegated apply ships."],
    },
    "event_light": {
        "id": "event_light",
        "label": "Event Light",
        "platform": "PC/Quest",
        "riskTolerance": "medium",
        "weights": {"visualFidelity": 0.18, "vram": 0.24, "materials": 0.22, "animator": 0.14, "triangles": 0.22},
        "rules": ["Prioritize predictable performance deltas.", "Require rollback proof before every future apply."],
    },
    "custom": {
        "id": "custom",
        "label": "Custom",
        "platform": "Custom",
        "riskTolerance": "custom",
        "weights": {"visualFidelity": 0.25, "vram": 0.25, "materials": 0.2, "animator": 0.15, "triangles": 0.15},
        "rules": ["Custom weights never enable direct optimizer apply in 0.7.2."],
    },
}


OPTIMIZER_DEPENDENCIES: list[dict[str, Any]] = [
    {
        "id": "aao",
        "label": "AAO / Avatar Optimizer",
        "packageIds": ["com.anatawa12.avatar-optimizer"],
        "displayName": "AAO: Avatar Optimizer",
        "recommendedRole": "Conservative Trace And Optimize, unused BlendShape/object cleanup, and future safe merge planning.",
        "riskLevel": "medium",
        "docsLink": "https://vpm.anatawa12.com/avatar-optimizer/",
        "vpmRepository": "https://vpm.anatawa12.com/vpm.json",
        "componentSignals": [
            "TraceAndOptimize",
            "MergeSkinnedMesh",
            "MergePhysBone",
            "RemoveMeshByBlendShape",
            "RemoveMeshByMask",
        ],
    },
    {
        "id": "lac",
        "label": "Avatar Compressor / LAC",
        "packageIds": ["dev.limitex.avatar-compressor"],
        "displayName": "Avatar Compressor",
        "recommendedRole": "NDMF texture compression profile delegated through a supervised component configuration.",
        "riskLevel": "medium",
        "docsLink": "https://github.com/limitex/avatar-compressor",
        "vpmRepository": "https://vpm.limitex.dev/index.json",
        "componentSignals": ["dev.limitex.avatar.compressor.TextureCompressor", "LAC Texture Compressor"],
    },
    {
        "id": "textrans_tool",
        "label": "TexTransTool",
        "packageIds": ["net.rs64.tex-trans-tool", "rs64.tex-trans-tool"],
        "displayName": "TexTransTool",
        "recommendedRole": "Texture atlas and texture transfer planning; material slot reduction usually needs AAO or mesh merge coordination.",
        "riskLevel": "medium",
        "docsLink": "https://github.com/ReinaS-64892/TexTransTool",
        "vpmRepository": "https://vpm.rs64.net/vpm.json",
        "componentSignals": ["AtlasTexture", "TextureConfigurator", "MaterialModifier", "TTT"],
    },
    {
        "id": "meshia",
        "label": "Meshia Mesh Simplification",
        "packageIds": ["com.ramtype0.meshia.mesh-simplification"],
        "displayName": "Meshia Mesh Simplification",
        "recommendedRole": "Mesh simplification planning for low-risk accessories or selected clothing only.",
        "riskLevel": "high",
        "docsLink": "https://github.com/RamType0/Meshia.MeshSimplification",
        "vpmRepository": "https://ramtype0.github.io/VpmRepository/",
        "componentSignals": ["MeshiaMeshSimplifier", "MeshiaCascadingAvatarMeshSimplifier"],
    },
    {
        "id": "ma2bt_pro",
        "label": "MA2BT-Pro",
        "packageIds": ["com.zhuozhi.ma2bt-pro"],
        "displayName": "MA2BT Pro",
        "recommendedRole": "Convert eligible Modular Avatar responsive FX layers to BlendTree form after MA processing.",
        "riskLevel": "medium",
        "docsLink": "https://github.com/zhuozhi233/MA2BT-Pro",
        "vpmRepository": "https://zhuozhi233.github.io/vpm-listing/index.json",
        "componentSignals": ["zhuozhi.MA2BTPro.MAToBlendTreePro", "MA_To_BlendTree_Layer", "MA Responsive:"],
    },
    {
        "id": "vrcfury",
        "label": "VRCFury",
        "packageIds": ["com.vrcfury.vrcfury"],
        "displayName": "VRCFury",
        "recommendedRole": "Compatibility reporting for VRCFury build hooks, parameter compression, Direct Tree, and controller transforms.",
        "riskLevel": "high",
        "docsLink": "https://vrcfury.com/",
        "vpmRepository": "https://vcc.vrcfury.com/",
        "componentSignals": ["VF.Model.VRCFury", "VRCFury", "FuryToggle", "FuryFullController"],
    },
    {
        "id": "vrc_avatar_performance_tools",
        "label": "VRC Avatar Performance Tools",
        "packageIds": ["de.thryrallo.vrc.avatar-performance-tools"],
        "displayName": "Thry's Avatar Performance Tools",
        "recommendedRole": "Optional editor-side performance/VRAM reference; VRCForge only consumes read-only signals in 0.7.2.",
        "riskLevel": "low",
        "docsLink": "https://github.com/Thryrallo/VRC-Avatar-Performance-Tools",
        "vpmRepository": "https://thryrallo.github.io/VRC-Avatar-Performance-Tools",
        "componentSignals": ["AvatarEvaluator", "TextureVRAM"],
    },
    {
        "id": "ndmf",
        "label": "NDMF",
        "packageIds": ["nadena.dev.ndmf"],
        "displayName": "Non-Destructive Modular Framework",
        "recommendedRole": "Build-time framework used by AAO, LAC, TexTransTool, Meshia, MA2BT-Pro, and Modular Avatar.",
        "riskLevel": "low",
        "docsLink": "https://ndmf.nadena.dev/",
        "vpmRepository": "https://vpm.nadena.dev/vpm.json",
        "componentSignals": ["nadena.dev.ndmf"],
    },
    {
        "id": "modular_avatar",
        "label": "Modular Avatar",
        "packageIds": ["nadena.dev.modular-avatar"],
        "displayName": "Modular Avatar",
        "recommendedRole": "Avatar authoring framework whose responsive layers and generated objects are inputs to optimizer planning.",
        "riskLevel": "low",
        "docsLink": "https://modular-avatar.nadena.dev/",
        "vpmRepository": "https://vpm.nadena.dev/vpm.json",
        "componentSignals": ["ModularAvatar", "MA Merge Animator", "MA Parameters", "MA Responsive:"],
    },
    {
        "id": "vrchat_sdk",
        "label": "VRChat SDK",
        "packageIds": ["com.vrchat.avatars", "com.vrchat.base"],
        "displayName": "VRChat SDK",
        "recommendedRole": "Source of avatar performance stats, expression parameter limits, and build validation context.",
        "riskLevel": "low",
        "docsLink": "https://vcc.docs.vrchat.com/vpm/packages",
        "vpmRepository": "https://vrchat.github.io/packages/index.json",
        "componentSignals": ["VRCAvatarDescriptor", "VRC.SDK3A", "VRC.SDKBase"],
    },
]


OPTIMIZATION_APPLY_REQUEST_DEFINITIONS: list[dict[str, Any]] = [
    {
        "externalName": "optimization.lac.apply-request",
        "gatewayName": "vrcforge_optimization_lac_apply_request",
        "optimizerId": "lac",
        "planTool": "optimization.lac.profile-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "lac_profile",
        "componentType": "dev.limitex.avatar.compressor.TextureCompressor",
        "riskLevel": "medium",
        "versionStage": "0.8.0-beta",
        "writeSupported": True,
        "stableCallable": True,
        "supportedProfiles": ["pc_conservative", "conservative_pc", "high_quality", "pc_medium", "balanced_pc", "balanced"],
        "description": "Request supervised LAC / Avatar Compressor component setup. Creates an approval request only; no direct apply is exposed.",
    },
    {
        "externalName": "optimization.aao.trace-apply-request",
        "gatewayName": "vrcforge_optimization_aao_trace_apply_request",
        "optimizerId": "aao",
        "planTool": "optimization.aao.trace-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "aao_trace",
        "componentType": "Anatawa12.AvatarOptimizer.TraceAndOptimize",
        "riskLevel": "medium",
        "versionStage": "0.8.0-beta",
        "writeSupported": True,
        "stableCallable": True,
        "supportedProfiles": ["pc_conservative", "conservative_pc", "pc_medium", "balanced_pc", "custom"],
        "description": "Request supervised AAO Trace And Optimize setup. Creates an approval request only; no direct apply is exposed.",
    },
    {
        "externalName": "optimization.ttt.atlas-apply-request",
        "gatewayName": "vrcforge_optimization_ttt_atlas_apply_request",
        "optimizerId": "textrans_tool",
        "planTool": "optimization.ttt.atlas-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "ttt_atlas",
        "componentType": "net.rs64.TexTransTool.TextureAtlas.AtlasTexture",
        "riskLevel": "medium",
        "versionStage": "0.8.0-beta",
        "writeSupported": True,
        "stableCallable": True,
        "supportedProfiles": ["pc_conservative", "conservative_pc", "pc_medium", "balanced_pc", "custom"],
        "requiresUserConfirmedMaterials": True,
        "description": "Request supervised TexTransTool AtlasTexture setup with user-confirmed material asset paths. Creates an approval request only; no direct apply is exposed.",
    },
    {
        "externalName": "optimization.ma2bt.convert-apply-request",
        "gatewayName": "vrcforge_optimization_ma2bt_convert_apply_request",
        "optimizerId": "ma2bt_pro",
        "planTool": "optimization.ma2bt.convertibility-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "ma2bt_convert",
        "componentType": "zhuozhi.MA2BTPro.MAToBlendTreePro",
        "riskLevel": "medium",
        "versionStage": "0.8.0-beta",
        "writeSupported": True,
        "stableCallable": True,
        "supportedProfiles": ["pc_conservative", "conservative_pc", "pc_medium", "balanced_pc", "custom"],
        "description": "Request supervised MA2BT-Pro component setup for MA-heavy avatars. Creates an approval request only; no direct apply is exposed.",
    },
    {
        "externalName": "optimization.meshia.simplify-apply-request",
        "gatewayName": "vrcforge_optimization_meshia_simplify_apply_request",
        "optimizerId": "meshia",
        "planTool": "optimization.meshia.simplify-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "meshia_simplify",
        "componentType": "Meshia.MeshSimplification.Ndmf.MeshiaMeshSimplifier",
        "riskLevel": "high",
        "versionStage": "0.9.x-rc",
        "writeSupported": True,
        "stableCallable": True,
        "supportedProfiles": ["pc_conservative", "conservative_pc", "pc_medium", "balanced_pc", "custom"],
        "requiresRendererPath": True,
        "description": "Request supervised Meshia simplifier setup on one user-selected low-risk Renderer. Creates an approval request only; no direct apply is exposed.",
    },
    {
        "externalName": "optimization.vrcfury.parameter-compressor-apply-request",
        "gatewayName": "vrcforge_optimization_vrcfury_parameter_compressor_apply_request",
        "optimizerId": "vrcfury",
        "planTool": "optimization.vrcfury.compatibility-report",
        "targetTool": "vrcforge_unity_mcp_write",
        "mode": "vrcfury_parameter_compressor",
        "componentType": "",
        "riskLevel": "high",
        "versionStage": "1.4.0",
        "writeSupported": True,
        "stableCallable": True,
        "supportedProfiles": [],
        "description": "Request one source-preserving parameter-packed clone through the authoritative Unity preview, approval, checkpoint, apply, verification, and restore lane. No direct apply is exposed.",
    },
    {
        "externalName": "optimization.vrcfury.direct-tree-apply-request",
        "gatewayName": "vrcforge_optimization_vrcfury_direct_tree_apply_request",
        "optimizerId": "vrcfury",
        "planTool": "optimization.vrcfury.compatibility-report",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "vrcfury_direct_tree",
        "componentType": "",
        "riskLevel": "high",
        "versionStage": "0.8.1-beta",
        "writeSupported": False,
        "stableCallable": True,
        "supportedProfiles": [],
        "description": "Stable request surface for VRCFury Direct Tree. It returns a blocked preview by default because Direct Tree remains experimental.",
    },
    {
        "externalName": "optimization.aao.hidden-body-cut-apply-request",
        "gatewayName": "vrcforge_optimization_aao_hidden_body_cut_apply_request",
        "optimizerId": "aao",
        "planTool": "optimization.aao.hidden-body-cut-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "aao_hidden_body_cut",
        "componentType": "Anatawa12.AvatarOptimizer.RemoveMeshByMask",
        "riskLevel": "high",
        "versionStage": "0.9.x-rc",
        "writeSupported": False,
        "stableCallable": True,
        "supportedProfiles": [],
        "description": "Experimental request surface for AAO hidden body cut. It returns a blocked preview until manual occlusion, visual, validation, and rollback proof exist.",
    },
    {
        "externalName": "optimization.aao.physbone-cleanup-apply-request",
        "gatewayName": "vrcforge_optimization_aao_physbone_cleanup_apply_request",
        "optimizerId": "aao",
        "planTool": "optimization.physbone.reduce-plan",
        "targetTool": "vrcforge_configure_optimizer_component",
        "mode": "aao_physbone_cleanup",
        "componentType": "Anatawa12.AvatarOptimizer.MergePhysBone",
        "riskLevel": "high",
        "versionStage": "0.9.x-rc",
        "writeSupported": False,
        "stableCallable": True,
        "supportedProfiles": [],
        "description": "Experimental request surface for AAO PhysBone cleanup. It returns a blocked preview until motion behavior, validation, and rollback proof exist.",
    },
]


FUTURE_WRITE_REQUEST_TOOLS = [
    {
        "externalName": item["externalName"],
        "versionStage": item["versionStage"],
        "directApplyExposed": False,
    }
    for item in OPTIMIZATION_APPLY_REQUEST_DEFINITIONS
]
STABLE_OPTIMIZATION_APPLY_REQUEST_DEFINITIONS = [
    item for item in OPTIMIZATION_APPLY_REQUEST_DEFINITIONS if item.get("stableCallable")
]
OPTIMIZATION_APPLY_REQUEST_BY_EXTERNAL = {
    item["externalName"]: item for item in OPTIMIZATION_APPLY_REQUEST_DEFINITIONS
}
OPTIMIZATION_APPLY_REQUEST_BY_GATEWAY = {
    item["gatewayName"]: item for item in OPTIMIZATION_APPLY_REQUEST_DEFINITIONS
}
OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES = [
    item["gatewayName"] for item in OPTIMIZATION_APPLY_REQUEST_DEFINITIONS
]
STABLE_OPTIMIZATION_APPLY_REQUEST_GATEWAY_NAMES = [
    item["gatewayName"] for item in STABLE_OPTIMIZATION_APPLY_REQUEST_DEFINITIONS
]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_tool_name(name: str) -> str:
    value = str(name or "").strip()
    if value in OPTIMIZATION_TOOL_BY_EXTERNAL:
        return value
    definition = OPTIMIZATION_TOOL_BY_GATEWAY.get(value)
    if definition:
        return definition["externalName"]
    if value.startswith("vrcforge_"):
        dotted = value[len("vrcforge_") :].replace("_", ".")
        candidate = f"optimization.{dotted.split('optimization.', 1)[-1]}" if "optimization." in dotted else dotted
        if candidate in OPTIMIZATION_TOOL_BY_EXTERNAL:
            return candidate
    raise ValueError(f"Unknown optimization tool: {name}")


def build_target_profile(params: dict[str, Any]) -> dict[str, Any]:
    requested = str(params.get("target_profile") or params.get("targetProfile") or params.get("target") or "pc_conservative").strip()
    key = re.sub(r"[^a-z0-9]+", "_", requested.lower()).strip("_")
    aliases = {
        "pc_conservative": "pc_conservative",
        "conservative_pc": "pc_conservative",
        "pc_medium": "pc_medium",
        "medium_pc": "pc_medium",
        "quest_medium": "quest_medium",
        "event_light": "event_light",
        "custom": "custom",
    }
    profile_id = aliases.get(key, "custom" if key else "pc_conservative")
    profile = dict(TARGET_PROFILES[profile_id])
    profile["weights"] = dict(profile.get("weights") or {})
    profile["rules"] = list(profile.get("rules") or [])
    if profile_id == "custom":
        custom = params.get("custom_profile") or params.get("customProfile") or {}
        if isinstance(custom, dict):
            weights = custom.get("weights")
            if isinstance(weights, dict):
                for weight_key in profile["weights"]:
                    try:
                        profile["weights"][weight_key] = max(0.0, min(1.0, float(weights.get(weight_key, profile["weights"][weight_key]))))
                    except (TypeError, ValueError):
                        pass
            label = str(custom.get("label") or "").strip()
            if label:
                profile["label"] = label[:80]
    profile["requested"] = requested or profile["label"]
    profile["writePolicy"] = "No optimizer apply is enabled by target profiles in 0.7.2-beta."
    return profile


def build_dependency_doctor(params: dict[str, Any]) -> dict[str, Any]:
    project_path = _coerce_project_path(params)
    facts = _read_project_package_facts(project_path)
    dependencies = [_detect_dependency(definition, facts) for definition in OPTIMIZER_DEPENDENCIES]
    counts = {
        "installed": sum(1 for item in dependencies if item["status"] == "installed"),
        "missing": sum(1 for item in dependencies if item["status"] == "missing"),
        "unknown": sum(1 for item in dependencies if item["status"] == "unknown"),
    }
    return {
        "schema": OPTIMIZATION_SCHEMA,
        "projectConfigured": project_path is not None,
        "projectReadable": bool(facts.get("projectReadable")),
        "sourceSummary": facts.get("sourceSummary"),
        "dependencies": dependencies,
        "summary": counts,
        "installPolicy": {
            "automaticInstall": False,
            "supervisedInstallRequestAvailable": True,
            "preferredManagers": ["vrc-get CLI", "agent-managed CLI setup", "selected graphical manager"],
            "message": "Dependency installs are request-only: VRCForge plans package-manager use first, then any project write still requires approval and checkpoint.",
        },
        "compatibilityPolicy": {
            "forcePackageVersion": False,
            "tryInstalledVersionFirst": True,
            "missingDependency": "report_missing_or_request_supervised_install",
            "runtimeCompatibilityFailure": "preserve_error_then_check_newer_available_version",
            "upgradeRequiresApproval": True,
        },
    }


def build_optimization_report(params: dict[str, Any], validation_report: dict[str, Any] | None = None) -> dict[str, Any]:
    params = params or {}
    validation = validation_report if isinstance(validation_report, dict) else {}
    source_failures = []
    for source_name, source in _validation_sources(validation).items():
        failure = _reported_source_failure(source_name, source)
        if failure:
            source_failures.append(failure)
    if source_failures:
        return {
            "ok": False, "status": "failed", "schema": OPTIMIZATION_SCHEMA,
            "readOnly": True, "planOnly": True, "noProjectWrites": True,
            "directApplyExposed": False, "recommendedOrder": [], "nextSafeAction": None,
            "error": {
                "code": "optimization_source_failed",
                "message": "Optimization evidence scans failed; resolve the reported scanner errors before requesting a plan.",
                "sourceFailures": source_failures,
            },
        }
    profile = build_target_profile(params)
    dependency_doctor = build_dependency_doctor(params)
    baseline = build_baseline_scan(params, validation)
    texture_audit = build_texture_vram_audit(validation)
    material_audit = build_material_slot_audit(validation)
    mesh_audit = build_mesh_triangle_audit(validation)
    physbone_audit = build_physbone_audit(validation)
    parameter_audit = build_parameter_budget_audit(validation)
    upload_gate_audit = build_upload_gate_audit(validation)
    parameter_inventory = build_parameter_inventory(validation)
    parameter_menu_map = build_parameter_menu_map(validation)
    parameter_animator_usage = build_parameter_animator_usage(validation)
    parameter_compressibility = build_parameter_compressibility_plan(validation)
    parameter_behavior_regression = build_parameter_behavior_regression_plan(validation)
    parameter_path_to_skill = build_parameter_path_to_skill_plan(dependency_doctor, validation)
    aao_plan = build_aao_trace_plan(dependency_doctor, validation)
    physbone_reduce_plan = build_physbone_reduce_plan(dependency_doctor, physbone_audit)
    hidden_body_cut_plan = build_aao_hidden_body_cut_plan(dependency_doctor, validation)
    shader_adapter_registry = build_shader_adapter_registry(dependency_doctor, validation)
    lac_plan = build_lac_profile_plan(profile, dependency_doctor, texture_audit)
    ttt_plan = build_ttt_atlas_plan(dependency_doctor, material_audit, texture_audit)
    meshia_plan = build_meshia_simplify_plan(dependency_doctor, mesh_audit)
    vrcfury_report = build_vrcfury_compatibility_report(dependency_doctor, validation)
    ma_audit = build_ma_responsive_layer_audit(validation)
    ma2bt_plan = build_ma2bt_convertibility_plan(dependency_doctor, ma_audit)
    ma2bt_skipped_reasons = build_ma2bt_skipped_reason_diagnostics(ma2bt_plan)
    visual_plan = build_visual_regression_plan(params)
    rollback = build_rollback_verify(params, validation, dependency_doctor)
    performance_tools_report = build_performance_tools_report(dependency_doctor, validation)
    action_cards = build_action_cards(
        profile,
        dependency_doctor,
        baseline,
        texture_audit,
        material_audit,
        mesh_audit,
        parameter_audit,
        aao_plan,
        lac_plan,
        ttt_plan,
        meshia_plan,
        vrcfury_report,
        ma_audit,
        ma2bt_plan,
        visual_plan,
        rollback,
        performance_tools_report,
    )
    recommended = [card for card in action_cards if card.get("enabled")]
    return {
        "ok": True,
        "schema": OPTIMIZATION_SCHEMA,
        "versionStage": OPTIMIZATION_VERSION_STAGE,
        "generatedAt": now_iso(),
        "readOnly": True,
        "planOnly": True,
        "noProjectWrites": True,
        "directApplyExposed": False,
        "targetProfile": profile,
        "baseline": baseline,
        "dependencyDoctor": dependency_doctor,
        "audits": {
            "textureVram": texture_audit,
            "materialSlots": material_audit,
            "meshTriangles": mesh_audit,
            "physBones": physbone_audit,
            "parameterBudget": parameter_audit,
            "uploadGate": upload_gate_audit,
            "parameterInventory": parameter_inventory,
            "parameterMenuMap": parameter_menu_map,
            "parameterAnimatorUsage": parameter_animator_usage,
            "parameterCompressibility": parameter_compressibility,
            "maResponsiveLayers": ma_audit,
            "shaderAdapterRegistry": shader_adapter_registry,
            "ma2btSkippedReasons": ma2bt_skipped_reasons,
        },
        "plans": {
            "lacProfile": lac_plan,
            "tttAtlas": ttt_plan,
            "aaoTrace": aao_plan,
            "physBoneReduce": physbone_reduce_plan,
            "hiddenBodyCut": hidden_body_cut_plan,
            "meshiaSimplify": meshia_plan,
            "vrcfuryCompatibility": vrcfury_report,
            "ma2btConvertibility": ma2bt_plan,
            "parameterBehaviorRegression": parameter_behavior_regression,
            "parameterPathToSkill": parameter_path_to_skill,
            "visualRegression": visual_plan,
            "rollbackVerify": rollback,
            "performanceTools": performance_tools_report,
            "profileDiff": build_optimizer_profile_diff(params, validation),
        },
        "topOffenders": build_top_offenders(baseline, texture_audit, material_audit, mesh_audit, parameter_audit),
        "actionCards": action_cards,
        "recommendedOrder": [card["id"] for card in recommended[:6]],
        "nextSafeAction": recommended[0] if recommended else None,
        "tools": [
            {
                "externalName": item["externalName"],
                "gatewayName": item["gatewayName"],
                "level": "plan-only" if item["category"] == "plan/preview" else "read-only",
                "directApplyExposed": False,
            }
            for item in OPTIMIZATION_TOOL_DEFINITIONS
        ],
        "futureWriteRequestTools": FUTURE_WRITE_REQUEST_TOOLS,
        "rules": optimization_rules(),
    }


_NO_VALIDATION_TOOLS = frozenset({
    "optimization.target.profile",
    "optimization.dependency.doctor",
    "optimization.visual-regression.plan",
})
_TOOL_REQUIRED_SOURCES: dict[str, tuple[str, ...]] = {
    "optimization.parameter.inventory": ("parameters",),
    "optimization.parameter-budget-audit": ("parameters",),
    "optimization.parameter.menu-map": ("menu",),
    "optimization.parameter.animator-usage": ("parameters", "menu", "fx", "animation_bindings"),
    "optimization.parameter.compressibility-plan": ("parameters", "menu", "fx"),
    "optimization.parameter.vrcfury-compressor-plan": ("parameters", "menu", "fx"),
    "optimization.parameter.behavior-regression": ("parameters", "menu", "fx", "animation_bindings"),
    "optimization.parameter.path-to-skill": ("parameters", "menu", "fx"),
    "optimization.texture-vram-audit": ("materials",),
    "optimization.lac.profile-plan": ("materials",),
    "optimization.material-slot-audit": ("materials",),
    "optimization.ttt.atlas-plan": ("materials",),
    "optimization.shader.adapter-registry": ("materials",),
    "optimization.mesh.triangle-audit": ("avatar_items", "performance_pc"),
    "optimization.meshia.simplify-plan": ("avatar_items", "performance_pc"),
    "optimization.physbone.audit": ("avatar_items", "performance_pc", "performance_quest"),
    "optimization.physbone.reduce-plan": ("avatar_items", "performance_pc", "performance_quest"),
    "optimization.aao.trace-plan": ("avatar_items",),
    "optimization.aao.hidden-body-cut-plan": ("avatar_items",),
    "optimization.vrcfury.compatibility-report": ("fx",),
    "optimization.ma-responsive-layer-audit": ("fx",),
    "optimization.ma2bt.convertibility-plan": ("fx",),
    "optimization.ma2bt.skipped-reasons": ("fx",),
    "optimization.performance-tools.report": ("performance_pc", "materials"),
}
_TOOL_COLLECTION_EXTRA_SOURCES = {
    "optimization.parameter.compressibility-plan": ("animation_bindings",),
    "optimization.parameter.vrcfury-compressor-plan": ("animation_bindings",),
    "optimization.parameter.path-to-skill": ("animation_bindings",),
}


def required_validation_sources_for_tool(tool_name: str, *, include_quest: bool = True) -> tuple[str, ...] | None:
    """Return the exact validation sources needed by one optimization tool, or None for full validation."""
    try:
        external_name = normalize_tool_name(tool_name)
    except ValueError:
        return None
    if external_name in _NO_VALIDATION_TOOLS:
        return ()
    sources = _TOOL_REQUIRED_SOURCES.get(external_name)
    if sources is None:
        return None
    combined = sources + _TOOL_COLLECTION_EXTRA_SOURCES.get(external_name, ())
    return combined if include_quest else tuple(name for name in combined if name != "performance_quest")


def build_optimization_tool_result(
    tool_name: str,
    params: dict[str, Any],
    validation_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    external_name = normalize_tool_name(tool_name)
    definition = OPTIMIZATION_TOOL_BY_EXTERNAL[external_name]
    validation = validation_report if isinstance(validation_report, dict) else {}
    required_sources = {
        key: value for key, value in _TOOL_REQUIRED_SOURCES.items()
        if key not in {"optimization.material-slot-audit", "optimization.shader.adapter-registry"}
    }
    for source_name in required_sources.get(external_name, ()):
        source = _validation_sources(validation).get(source_name)
        failure = _reported_source_failure(source_name, source)
        if failure:
            return {
                "ok": False, "status": "failed", "schema": OPTIMIZATION_SCHEMA,
                "tool": external_name, "gatewayTool": definition["gatewayName"],
                "readOnly": True, "planOnly": definition["category"] == "plan/preview",
                "noProjectWrites": True, "directApplyExposed": False,
                "error": failure,
            }
    dependency_doctor = build_dependency_doctor(params)
    profile = build_target_profile(params)
    result: Any
    if external_name == "optimization.baseline.scan":
        result = build_baseline_scan(params, validation)
    elif external_name == "optimization.target.profile":
        result = profile
    elif external_name == "optimization.dependency.doctor":
        result = dependency_doctor
    elif external_name == "optimization.texture-vram-audit":
        result = build_texture_vram_audit(validation, offset=params.get("offset", 0), limit=params.get("limit", 200))
    elif external_name == "optimization.lac.profile-plan":
        result = build_lac_profile_plan(profile, dependency_doctor, build_texture_vram_audit(validation))
    elif external_name == "optimization.material-slot-audit":
        result = build_material_slot_audit(validation, offset=params.get("offset", 0), limit=params.get("limit", 200))
    elif external_name == "optimization.ttt.atlas-plan":
        result = build_ttt_atlas_plan(dependency_doctor, build_material_slot_audit(validation), build_texture_vram_audit(validation))
    elif external_name == "optimization.aao.trace-plan":
        result = build_aao_trace_plan(dependency_doctor, validation)
    elif external_name == "optimization.physbone.audit":
        result = build_physbone_audit(validation)
    elif external_name == "optimization.physbone.reduce-plan":
        result = build_physbone_reduce_plan(dependency_doctor, build_physbone_audit(validation))
    elif external_name == "optimization.aao.hidden-body-cut-plan":
        result = build_aao_hidden_body_cut_plan(dependency_doctor, validation)
    elif external_name == "optimization.shader.adapter-registry":
        result = build_shader_adapter_registry(dependency_doctor, validation)
    elif external_name == "optimization.mesh.triangle-audit":
        result = build_mesh_triangle_audit(validation)
    elif external_name == "optimization.meshia.simplify-plan":
        result = build_meshia_simplify_plan(dependency_doctor, build_mesh_triangle_audit(validation))
    elif external_name == "optimization.parameter-budget-audit":
        result = build_parameter_budget_audit(validation)
    elif external_name == "optimization.upload-gate.audit":
        result = build_upload_gate_audit(validation)
    elif external_name == "optimization.upload-gate.fix-plan":
        result = build_upload_gate_fix_plan(build_upload_gate_audit(validation))
    elif external_name == "optimization.parameter.inventory":
        result = build_parameter_inventory(validation)
    elif external_name == "optimization.parameter.menu-map":
        result = build_parameter_menu_map(validation)
    elif external_name == "optimization.parameter.animator-usage":
        result = build_parameter_animator_usage(validation)
    elif external_name == "optimization.parameter.compressibility-plan":
        result = build_parameter_compressibility_plan(validation)
    elif external_name == "optimization.parameter.vrcfury-compressor-plan":
        result = build_vrcfury_parameter_compressor_plan(dependency_doctor, validation)
    elif external_name == "optimization.parameter.behavior-regression":
        result = build_parameter_behavior_regression_plan(validation)
    elif external_name == "optimization.parameter.path-to-skill":
        result = build_parameter_path_to_skill_plan(dependency_doctor, validation)
    elif external_name == "optimization.vrcfury.compatibility-report":
        result = build_vrcfury_compatibility_report(dependency_doctor, validation)
    elif external_name == "optimization.ma-responsive-layer-audit":
        result = build_ma_responsive_layer_audit(validation)
    elif external_name == "optimization.ma2bt.convertibility-plan":
        result = build_ma2bt_convertibility_plan(dependency_doctor, build_ma_responsive_layer_audit(validation))
    elif external_name == "optimization.ma2bt.skipped-reasons":
        result = build_ma2bt_skipped_reason_diagnostics(
            build_ma2bt_convertibility_plan(dependency_doctor, build_ma_responsive_layer_audit(validation))
        )
    elif external_name == "optimization.profile.diff":
        result = build_optimizer_profile_diff(params, validation)
    elif external_name == "optimization.visual-regression.plan":
        result = build_visual_regression_plan(params)
    elif external_name == "optimization.rollback.verify":
        result = build_rollback_verify(params, validation, dependency_doctor)
    elif external_name == "optimization.performance-tools.report":
        result = build_performance_tools_report(dependency_doctor, validation)
    else:
        raise ValueError(f"Unknown optimization tool: {tool_name}")
    add_audit_continuation_context(result, params)
    if external_name in {"optimization.material-slot-audit", "optimization.shader.adapter-registry"}:
        source_failure = _required_material_source_failure(_validation_sources(validation))
        if source_failure:
            return {
                "ok": False,
                "status": "failed",
                "schema": OPTIMIZATION_SCHEMA,
                "versionStage": OPTIMIZATION_VERSION_STAGE,
                "generatedAt": now_iso(),
                "tool": external_name,
                "gatewayTool": definition["gatewayName"],
                "level": "read-only",
                "readOnly": True,
                "planOnly": False,
                "noProjectWrites": True,
                "directApplyExposed": False,
                "result": result,
                "error": source_failure,
            }
    return {
        "ok": True,
        "schema": OPTIMIZATION_SCHEMA,
        "versionStage": OPTIMIZATION_VERSION_STAGE,
        "generatedAt": now_iso(),
        "tool": external_name,
        "gatewayTool": definition["gatewayName"],
        "level": "plan-only" if definition["category"] == "plan/preview" else "read-only",
        "readOnly": True,
        "planOnly": definition["category"] == "plan/preview",
        "noProjectWrites": True,
        "directApplyExposed": False,
        "result": result,
        "rules": optimization_rules(),
    }


def build_baseline_scan(params: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    sources = _validation_sources(validation)
    pc = _source_payload(sources, "performance_pc")
    quest = _source_payload(sources, "performance_quest")
    parameters = _source_payload(sources, "parameters")
    materials = _source_payload(sources, "materials")
    avatar_items = _source_payload(sources, "avatar_items")
    residue = _source_payload(sources, "generated_residue")
    return {
        "readOnly": True,
        "projectConfigured": bool(params.get("project_path") or params.get("projectPath")),
        "avatarSelected": bool(params.get("avatar_path") or params.get("avatarPath")),
        "performanceHeadline": {
            "pc": _performance_headline(pc),
            "quest": _performance_headline(quest),
        },
        "metrics": {
            "textureMemoryBytes": _first_numeric(materials, ("textureMemoryBytes", "vramBytes", "totalTextureBytes", "totalVRAMBytes")),
            "materialSlots": _first_numeric(materials, ("materialSlotCount", "slotCount", "materialSlots", "materialCount")),
            "skinnedMeshCount": _first_numeric(avatar_items, ("skinnedMeshCount", "skinnedMeshRendererCount", "skinnedMeshes")),
            "triangleCount": _first_numeric(pc, ("triangleCount", "triangles", "polygonCount", "polygons")),
            "physBones": _first_numeric(avatar_items, ("physBoneCount", "physBones")),
            "contacts": _first_numeric(avatar_items, ("contactCount", "contacts")),
            "colliders": _first_numeric(avatar_items, ("colliderCount", "colliders")),
            "constraints": _first_numeric(avatar_items, ("constraintCount", "constraints")),
            "expressionParameterBits": _first_numeric(parameters, ("syncedBits", "bitsUsed", "totalCost", "parameterCost")),
            "generatedResidueCount": _first_numeric(residue, ("residueCount", "changedFileCount", "generatedAssetCount")),
        },
        "validationGate": validation.get("gate") if isinstance(validation.get("gate"), dict) else None,
        "validationSummary": validation.get("summary") if isinstance(validation.get("summary"), dict) else None,
        "scannerStatus": _scanner_statuses(validation),
    }


def build_texture_vram_audit(validation: dict[str, Any], *, offset: int = 0, limit: int = 200) -> dict[str, Any]:
    materials = _source_payload(_validation_sources(validation), "materials")
    textures = []
    seen: set[str] = set()
    for entry in _walk_dicts(materials):
        name = _first_text(entry, ("assetPath", "path")) or _first_text(
            entry,
            ("textureName", "texture", "name"),
        )
        if not name or "texture" not in " ".join(str(key).lower() for key in entry.keys()) and not _looks_like_texture_name(name):
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        width = _first_numeric(entry, ("width", "textureWidth"))
        height = _first_numeric(entry, ("height", "textureHeight"))
        bytes_value = _first_numeric(entry, ("bytes", "sizeBytes", "vramBytes", "memoryBytes"))
        textures.append(
            {
                "name": _safe_asset_label(name),
                "role": classify_texture_role(name),
                "width": width,
                "height": height,
                "bytes": bytes_value,
                "large": _is_large_texture(width, height, bytes_value),
                "duplicateKey": _texture_duplicate_key(name),
            }
        )
    textures.sort(key=lambda item: (
        item.get("bytes") is None,
        -int(item["bytes"]) if item.get("bytes") is not None else 0,
        item["name"].casefold(),
    ))
    duplicate_groups = _duplicate_groups(textures)
    page, paging = audit_page(textures, offset, limit, "vrcforge_optimization_texture_vram_audit")
    return {
        "readOnly": True,
        "summary": {
            "knownTextureCount": len(textures),
            "largeTextureCount": sum(1 for item in textures if item.get("large")),
            "duplicateGroupCount": len(duplicate_groups),
            "scannerCoverage": "metadata" if textures else "unknown",
        },
        "textures": page,
        "paging": paging,
        "duplicateGroups": duplicate_groups[:50],
        "notes": ["No texture import settings are changed by this audit."],
    }


def build_material_slot_audit(validation: dict[str, Any], *, offset: int = 0, limit: int = 200) -> dict[str, Any]:
    sources = _validation_sources(validation)
    source_failure = _required_material_source_failure(sources)
    if source_failure:
        return {
            "ok": False,
            "status": "failed",
            "readOnly": True,
            "available": False,
            "failure": source_failure,
            "summary": {"rendererCount": None, "knownMaterialSlotCount": None},
            "renderers": [],
            "atlasGroupHints": [],
            "notes": ["Material slot audit requires a successful materials inventory; no zero-count conclusion is made."],
        }
    materials = _source_payload(sources, "materials")
    renderers = []
    direct_rows: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    direct_paths: set[str] = set()
    for row in _shader_material_rows(materials):
        renderer = _material_renderer_path(row)
        if renderer and (row.get("materialName") or row.get("materialPath")):
            key = (renderer, str(row.get("sceneGuid") or ""), str(row.get("rendererComponentId") or ""))
            direct_rows.setdefault(key, []).append(row)
            direct_paths.add(renderer)
    for (renderer, scene_guid, component_id), rows in direct_rows.items():
        labels = [_safe_asset_label(str(row.get("materialName") or row.get("materialPath") or "")) for row in rows]
        labels = [label for label in labels if label]
        renderers.append(
            {
                "renderer": _safe_asset_label(renderer),
                "rendererPath": renderer,
                "sceneGuid": scene_guid or None,
                "rendererComponentId": component_id or None,
                "slotCount": len(labels),
                "materials": labels[:32],
                "flags": material_flags(" ".join(labels)),
            }
        )
    for entry in _walk_dicts(materials):
        # A parent inventory may contain every avatar material. Never borrow
        # a child path recursively or treat an avatar GameObject as a renderer.
        renderer = _material_renderer_path(entry)
        material_list = _coerce_list(entry.get("materials") or entry.get("materialNames") or entry.get("slots"))
        if not renderer or renderer in direct_paths or not material_list:
            continue
        labels = [_safe_asset_label(str(item.get("name") if isinstance(item, dict) else item)) for item in material_list]
        renderers.append(
            {
                "renderer": _safe_asset_label(renderer),
                "rendererPath": renderer,
                "sceneGuid": _direct_text(entry, ("sceneGuid",)) or None,
                "rendererComponentId": _direct_text(entry, ("rendererComponentId",)) or None,
                "slotCount": len(labels),
                "materials": labels[:32],
                "flags": material_flags(" ".join(labels)),
            }
        )
    renderers.sort(key=lambda item: (-int(item.get("slotCount") or 0), str(item.get("rendererPath") or "").casefold()))
    page, paging = audit_page(renderers, offset, limit, "vrcforge_optimization_material_slot_audit")
    total_slots = sum(int(item.get("slotCount") or 0) for item in renderers)
    return {
        "readOnly": True,
        "summary": {
            "rendererCount": len(renderers),
            "knownMaterialSlotCount": total_slots or _first_numeric(materials, ("materialSlotCount", "slotCount", "materialCount")),
            "specialMaterialRendererCount": sum(1 for item in renderers if item.get("flags")),
            "atlasGroupCandidateCount": len([item for item in renderers if int(item.get("slotCount") or 0) > 1]),
        },
        "renderers": page,
        "paging": paging,
        "atlasGroupHints": [
            {key: item[key] for key in ("renderer", "rendererPath", "sceneGuid", "rendererComponentId", "slotCount", "flags")}
            for item in page
            if int(item.get("slotCount") or 0) > 1
        ][:80],
        "notes": ["Atlas planning is read-only; material slot reduction usually needs coordination with AAO or mesh merge."],
    }


def build_mesh_triangle_audit(validation: dict[str, Any]) -> dict[str, Any]:
    sources = _validation_sources(validation)
    avatar_items = _source_payload(sources, "avatar_items")
    pc = _source_payload(sources, "performance_pc")
    candidates = []
    for payload in (avatar_items, pc):
        for entry in _walk_dicts(payload):
            triangles = _first_numeric(entry, ("triangleCount", "triangles", "polygonCount", "polygons"))
            if triangles is None:
                continue
            renderer = _first_text(entry, ("rendererPath", "gameObjectPath", "objectPath", "name", "path")) or "renderer"
            label = _safe_asset_label(renderer)
            candidates.append(
                {
                    "renderer": label,
                    "triangleCount": int(triangles),
                    "riskClass": classify_mesh_risk(label, entry),
                    "hasBlendshapes": bool(_first_numeric(entry, ("blendShapeCount", "blendshapes"))),
                }
            )
    unique = _unique_by(candidates, "renderer")
    return {
        "readOnly": True,
        "summary": {
            "knownRendererCount": len(unique),
            "knownTriangleCount": sum(int(item.get("triangleCount") or 0) for item in unique) or _first_numeric(pc, ("triangleCount", "triangles", "polygonCount", "polygons")),
            "lowRiskCandidateCount": sum(1 for item in unique if item.get("riskClass") == "low-risk accessory"),
            "highRiskCandidateCount": sum(1 for item in unique if str(item.get("riskClass") or "").startswith(("body", "face", "high"))),
        },
        "renderers": sorted(unique, key=lambda item: int(item.get("triangleCount") or 0), reverse=True)[:200],
        "defaultExclusions": ["face mesh", "body mesh", "high-expression mesh", "eyes", "mouth", "hands"],
    }


def build_parameter_budget_audit(validation: dict[str, Any]) -> dict[str, Any]:
    inventory = build_parameter_inventory(validation)
    entries = []
    for entry in inventory.get("parameters") or []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        entries.append(
            {
                "name": name[:120],
                "type": entry.get("type") or "unknown",
                "bits": entry.get("syncedBits"),
                "flags": list(entry.get("flags") or []),
                "plugin": entry.get("plugin"),
                "sourcePath": entry.get("sourcePath"),
            }
        )
    inventory_summary = inventory.get("summary") if isinstance(inventory.get("summary"), dict) else {}
    return {
        "readOnly": True,
        "summary": {
            "knownParameterCount": inventory_summary.get("totalCustomParameters", len(entries)),
            "syncedBits": inventory_summary.get("syncedBits"),
            "flaggedParameterCount": sum(1 for item in entries if item.get("flags")),
            "scannerCoverage": inventory_summary.get("scannerCoverage", "unknown"),
        },
        "parameters": entries[:200],
        "inspectionStage": inventory.get("inspectionStage"),
        "mergedUsageAvailable": inventory.get("mergedUsageAvailable", False),
        "sourceDescriptorUsage": inventory.get("sourceDescriptorUsage"),
        "pluginBreakdown": inventory.get("pluginBreakdown") or [],
        "notes": [
            "This audit does not compress, delete, or rewrite expression parameters.",
            "When NDMF introspection is available, synced usage includes Modular Avatar and other NDMF parameter providers instead of reporting the source descriptor alone.",
        ],
    }


def build_upload_gate_audit(validation: dict[str, Any]) -> dict[str, Any]:
    sources = _validation_sources(validation)
    pc = _source_payload(sources, "performance_pc")
    android = _source_payload(sources, "performance_quest")
    materials = _source_payload(sources, "materials")
    avatar_items = _source_payload(sources, "avatar_items")
    parameter_inventory = build_parameter_inventory(validation)
    material_audit = build_material_slot_audit(validation)

    metrics = {
        "pc": {
            "downloadSizeBytes": _first_size_bytes(pc, ("downloadSizeBytes", "downloadSize", "compressedSizeBytes", "compressedSize", "buildSizeBytes", "fileSizeBytes", "pcDownloadSizeBytes", "downloadSizeMb", "downloadSizeMB")),
            "uncompressedSizeBytes": _first_size_bytes(pc, ("uncompressedSizeBytes", "uncompressedSize", "uncompressedBytes", "bundleUncompressedSizeBytes", "pcUncompressedSizeBytes", "uncompressedSizeMb", "uncompressedSizeMB")),
            "rank": _performance_headline(pc).get("rank"),
        },
        "android": {
            "downloadSizeBytes": _first_size_bytes(android, ("downloadSizeBytes", "downloadSize", "compressedSizeBytes", "compressedSize", "buildSizeBytes", "fileSizeBytes", "androidDownloadSizeBytes", "questDownloadSizeBytes", "downloadSizeMb", "downloadSizeMB")),
            "uncompressedSizeBytes": _first_size_bytes(android, ("uncompressedSizeBytes", "uncompressedSize", "uncompressedBytes", "bundleUncompressedSizeBytes", "androidUncompressedSizeBytes", "questUncompressedSizeBytes", "uncompressedSizeMb", "uncompressedSizeMB")),
            "rank": _performance_headline(android).get("rank"),
        },
        "parameters": {
            "syncedBits": parameter_inventory.get("summary", {}).get("syncedBits"),
            "totalCustomParameters": parameter_inventory.get("summary", {}).get("totalCustomParameters"),
        },
        "performance": {
            "textureMemoryBytes": _first_size_bytes(materials, ("textureMemoryBytes", "textureBytes", "vramBytes", "totalTextureBytes", "totalVRAMBytes")) or _first_size_bytes(pc, ("textureMemoryBytes", "textureBytes", "vramBytes", "totalTextureBytes")),
            "triangles": _first_numeric(pc, ("triangleCount", "triangles", "polygonCount", "polygons")),
            "materialSlots": material_audit.get("summary", {}).get("knownMaterialSlotCount") or _first_numeric(pc, ("materialSlotCount", "slotCount", "materialCount")),
            "skinnedMeshes": _first_numeric(pc, ("skinnedMeshCount", "skinnedMeshes", "skinnedMeshRendererCount")) or _sum_direct_numeric(avatar_items, ("skinned_renderer_count", "skinnedRendererCount", "skinnedMeshCount")),
            "basicMeshes": _first_numeric(pc, ("meshCount", "basicMeshCount", "meshRendererCount", "basicMeshes")) or _estimate_basic_mesh_count(avatar_items),
            "physBoneComponents": _first_numeric(pc, ("physBoneCount", "physBones", "physBoneComponents")) or _component_type_count(avatar_items, ("physbone",)),
            "physBoneAffectedTransforms": _first_numeric(pc, ("physBoneAffectedTransforms", "affectedTransforms")),
            "physBoneColliders": _first_numeric(pc, ("physBoneColliderCount", "physBoneColliders")),
            "physBoneCollisionCheckCount": _first_numeric(pc, ("physBoneCollisionCheckCount", "collisionCheckCount")),
            "contacts": _first_numeric(pc, ("contactCount", "contacts")) or _component_type_count(avatar_items, ("contact",)),
            "constraints": _first_numeric(pc, ("constraintCount", "constraints")) or _component_type_count(avatar_items, ("constraint",)),
            "animators": _first_numeric(pc, ("animatorCount", "animators")) or _component_type_count(avatar_items, ("animator",)),
            "particles": _first_numeric(pc, ("particleSystemCount", "particleSystems", "particles")) or _component_type_count(avatar_items, ("particlesystem", "particle system")),
            "meshReadWriteDisabled": _detect_mesh_read_write_disabled(pc, android),
        },
    }

    checks = [
        _limit_check("pc_download_size", "PC download size", metrics["pc"]["downloadSizeBytes"], UPLOAD_GATE_LIMITS["pc"]["downloadSizeBytes"], "bytes", "hard_upload_blocker", "performance_pc"),
        _limit_check("pc_uncompressed_size", "PC uncompressed size", metrics["pc"]["uncompressedSizeBytes"], UPLOAD_GATE_LIMITS["pc"]["uncompressedSizeBytes"], "bytes", "hard_upload_blocker", "performance_pc"),
        _limit_check("android_download_size", "Android download size", metrics["android"]["downloadSizeBytes"], UPLOAD_GATE_LIMITS["android"]["downloadSizeBytes"], "bytes", "hard_upload_blocker", "performance_quest"),
        _limit_check("android_uncompressed_size", "Android uncompressed size", metrics["android"]["uncompressedSizeBytes"], UPLOAD_GATE_LIMITS["android"]["uncompressedSizeBytes"], "bytes", "hard_upload_blocker", "performance_quest"),
        _limit_check("synced_parameter_bits", "Synced Expression Parameter memory", metrics["parameters"]["syncedBits"], UPLOAD_GATE_LIMITS["parameters"]["syncedBits"], "bits", "hard_upload_blocker", "parameters"),
        _limit_check("total_custom_expression_parameters", "Total custom Expression Parameters", metrics["parameters"]["totalCustomParameters"], UPLOAD_GATE_LIMITS["parameters"]["totalCustomParameters"], "count", "hard_upload_blocker", "parameters"),
    ]

    performance_checks = [
        _limit_check("texture_memory", "Texture Memory", metrics["performance"]["textureMemoryBytes"], PERFORMANCE_REVIEW_LIMITS["pc"]["textureMemoryBytes"], "bytes", "performance_rank_offender", "materials"),
        _limit_check("triangles", "Triangles", metrics["performance"]["triangles"], PERFORMANCE_REVIEW_LIMITS["pc"]["triangles"], "count", "performance_rank_offender", "performance_pc"),
        _limit_check("material_slots", "Material slots", metrics["performance"]["materialSlots"], PERFORMANCE_REVIEW_LIMITS["pc"]["materialSlots"], "count", "performance_rank_offender", "materials"),
        _limit_check("skinned_meshes", "Skinned meshes", metrics["performance"]["skinnedMeshes"], PERFORMANCE_REVIEW_LIMITS["pc"]["skinnedMeshes"], "count", "performance_rank_offender", "avatar_items"),
        _limit_check("basic_meshes", "Basic meshes", metrics["performance"]["basicMeshes"], PERFORMANCE_REVIEW_LIMITS["pc"]["basicMeshes"], "count", "performance_rank_offender", "avatar_items"),
        _limit_check("physbone_components", "PhysBone components", metrics["performance"]["physBoneComponents"], PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneComponents"], "count", "performance_rank_offender", "avatar_items"),
        _limit_check("physbone_affected_transforms", "PhysBone affected transforms", metrics["performance"]["physBoneAffectedTransforms"], PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneAffectedTransforms"], "count", "performance_rank_offender", "performance_pc"),
        _limit_check("physbone_colliders", "PhysBone colliders", metrics["performance"]["physBoneColliders"], PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneColliders"], "count", "performance_rank_offender", "performance_pc"),
        _limit_check("physbone_collision_checks", "PhysBone collision check count", metrics["performance"]["physBoneCollisionCheckCount"], PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneCollisionCheckCount"], "count", "performance_rank_offender", "performance_pc"),
        _limit_check("contacts", "Contacts", metrics["performance"]["contacts"], PERFORMANCE_REVIEW_LIMITS["pc"]["contacts"], "count", "performance_rank_offender", "avatar_items"),
        _limit_check("constraints", "Constraints", metrics["performance"]["constraints"], PERFORMANCE_REVIEW_LIMITS["pc"]["constraints"], "count", "performance_rank_offender", "avatar_items"),
        _limit_check("animators", "Animators", metrics["performance"]["animators"], PERFORMANCE_REVIEW_LIMITS["pc"]["animators"], "count", "performance_rank_offender", "avatar_items"),
        _limit_check("particles", "Particles", metrics["performance"]["particles"], PERFORMANCE_REVIEW_LIMITS["pc"]["particles"], "count", "performance_rank_offender", "avatar_items"),
    ]
    checks.extend(performance_checks)

    mesh_read_write = metrics["performance"]["meshReadWriteDisabled"]
    checks.append(
        {
            "id": "mesh_read_write_disabled",
            "label": "Mesh Read/Write Disabled guard",
            "value": mesh_read_write,
            "limit": False,
            "unit": "bool",
            "status": "risk" if mesh_read_write is True else ("unknown" if mesh_read_write is None else "pass"),
            "category": "risky_fix",
            "source": "performance_pc",
            "message": "Disabling Mesh Read/Write is not an optimization; when detected by the SDK it can force Very Poor rank or upload warning.",
        }
    )

    hard_blockers = [item for item in checks if item.get("category") == "hard_upload_blocker" and item.get("status") == "blocker"]
    performance_offenders = [item for item in checks if item.get("category") == "performance_rank_offender" and item.get("status") == "offender"]
    risky_fixes = [item for item in checks if item.get("category") == "risky_fix" and item.get("status") in {"risk", "unknown"}]
    return {
        "readOnly": True,
        "limits": UPLOAD_GATE_LIMITS,
        "metrics": metrics,
        "checks": checks,
        "groups": {
            "hardUploadBlockers": hard_blockers,
            "performanceRankOffenders": performance_offenders,
            "riskyFixes": risky_fixes,
        },
        "summary": {
            "hardBlockerCount": len(hard_blockers),
            "performanceRankOffenderCount": len(performance_offenders),
            "riskyFixCount": len(risky_fixes),
            "unknownMetricCount": sum(1 for item in checks if item.get("status") == "unknown"),
            "sourceStatus": {name: _validation_source_status(source) for name, source in sources.items()},
        },
        "notes": [
            "Upload hard blockers are separated from performance-rank offenders.",
            "PC uncompressed size is bundle size, not VRAM.",
            "Unknown SDK fields stay unknown; VRCForge does not infer upload pass from missing data.",
        ],
    }


def build_upload_gate_fix_plan(upload_gate: dict[str, Any]) -> dict[str, Any]:
    groups = upload_gate.get("groups") if isinstance(upload_gate.get("groups"), dict) else {}
    steps = []
    for item in groups.get("hardUploadBlockers") or []:
        steps.append(
            {
                "id": f"fix_{item.get('id')}",
                "category": "hard_upload_blocker",
                "title": f"Bring {item.get('label')} under the upload limit",
                "risk": "medium",
                "writePath": "request-only",
                "why": item.get("message"),
            }
        )
    for item in groups.get("performanceRankOffenders") or []:
        steps.append(
            {
                "id": f"review_{item.get('id')}",
                "category": "performance_rank_offender",
                "title": f"Review {item.get('label')} before optimizing",
                "risk": "review",
                "writePath": "none",
                "why": item.get("message"),
            }
        )
    for item in groups.get("riskyFixes") or []:
        steps.append(
            {
                "id": f"guard_{item.get('id')}",
                "category": "risky_fix",
                "title": f"Do not blindly apply {item.get('label')}",
                "risk": "high",
                "writePath": "blocked_until_dedicated_proof",
                "why": item.get("message"),
            }
        )
    return {
        "planOnly": True,
        "uploadGateSummary": upload_gate.get("summary") or {},
        "steps": steps,
        "nextStage": "0.8.0-beta read-only foundation; future apply requests require approval, checkpoint, validation, and rollback proof.",
        "notes": ["This plan does not change textures, meshes, parameters, or import settings."],
    }


def build_parameter_inventory(validation: dict[str, Any], *, complete_evidence: bool = False) -> dict[str, Any]:
    parameters = _source_payload(_validation_sources(validation), "parameters")
    merged_usage = _merged_parameter_usage(parameters)
    effective_parameters = merged_usage or parameters
    entries = _parameter_entries(effective_parameters)
    computed_synced_bits = sum(int(item.get("syncedBits") or 0) for item in entries)
    reported_synced_bits = _first_numeric(
        effective_parameters,
        (
            "totalBitUsage",
            "syncedBits",
            "bitsUsed",
            "totalEstimatedCost",
            "totalCost",
            "parameterCost",
        ),
    )
    reported_total = _first_numeric(
        effective_parameters,
        ("totalParameters", "totalCustomParameters", "parameterCount", "customParameterCount"),
    )
    synced_bits = int(reported_synced_bits if reported_synced_bits is not None else computed_synced_bits)
    total_parameters = int(reported_total if reported_total is not None else len(entries))
    source_descriptor_usage = parameters.get("sourceDescriptorUsage")
    if not isinstance(source_descriptor_usage, dict):
        source_descriptor_usage = None
    inspection_stage = (
        str(merged_usage.get("inspectionStage") or parameters.get("inspectionStage") or "").strip()
        if merged_usage
        else str(parameters.get("inspectionStage") or "source_descriptor").strip()
    )
    merged_available = bool(merged_usage)
    merged_synced_count = _first_numeric(merged_usage, ("syncedParameterCount",))
    return {
        "readOnly": True,
        "limits": UPLOAD_GATE_LIMITS["parameters"],
        "summary": {
            "totalCustomParameters": total_parameters,
            "totalCustomParameterLimit": UPLOAD_GATE_LIMITS["parameters"]["totalCustomParameters"],
            "syncedBits": synced_bits,
            "syncedBitLimit": UPLOAD_GATE_LIMITS["parameters"]["syncedBits"],
            "syncedParameterCount": int(
                merged_synced_count
                if merged_available and merged_synced_count is not None
                else sum(1 for item in entries if item.get("networkSynced"))
            ),
            "unsyncedParameterCount": sum(1 for item in entries if item.get("networkSynced") is False),
            "boolCount": sum(1 for item in entries if item.get("type") == "Bool"),
            "intCount": sum(1 for item in entries if item.get("type") == "Int"),
            "floatCount": sum(1 for item in entries if item.get("type") == "Float"),
            "scannerCoverage": (
                "ndmf_parameter_introspection"
                if merged_available
                else "source_descriptor"
                if entries or reported_synced_bits is not None or reported_total is not None
                else "unknown"
            ),
        },
        "parameters": entries if complete_evidence else entries[:500],
        "inspectionStage": inspection_stage,
        "mergedUsageAvailable": merged_available,
        "sourceDescriptorUsage": source_descriptor_usage,
        "pluginBreakdown": list(merged_usage.get("pluginBreakdown") or []) if merged_available else [],
        "notes": [
            "Synced bits and total custom parameter count are different limits.",
            (
                "Counts use NDMF parameter introspection, including Modular Avatar and other loaded NDMF providers."
                if merged_available
                else "Counts cover the source VRChat Expression Parameters asset only; they are not final merged build usage."
            ),
        ],
    }


def build_parameter_menu_map(validation: dict[str, Any], *, complete_evidence: bool = False) -> dict[str, Any]:
    menu = _source_payload(_validation_sources(validation), "menu")
    source_items = _dict_list(menu, ("items", "controls", "menuItems"))
    controls = []
    scene_candidates = []
    parameter_candidates = []
    other_candidates = []

    def normalize_item(item: dict[str, Any], *, default_source: str) -> dict[str, Any]:
        parameter_name = _direct_text(item, ("parameterName", "parameter", "param"))
        display_name = _direct_text(item, ("displayName", "name", "controlName")) or parameter_name
        menu_path = _direct_text(item, ("menuPath", "path", "controlPath")) or ""
        source = _direct_text(item, ("source",)) or default_source
        object_path = _direct_text(item, ("objectPath",)) or ""
        if not display_name and not parameter_name and not object_path:
            return {}
        return {
            "displayName": str(display_name or "")[:120],
            "menuPath": _safe_asset_label(str(menu_path)),
            "objectPath": _safe_asset_label(str(object_path)),
            "parameterName": str(parameter_name or "")[:120],
            "controlType": _direct_text(item, ("controlType", "type")) or "unknown",
            "valueType": _normalize_parameter_type(_direct_text(item, ("valueType", "parameterType", "type"))),
            "networkSynced": _direct_bool(item, ("networkSynced", "synced")),
            "canToggleSceneObject": _direct_bool(item, ("canToggleSceneObject",)),
            "source": source,
        }

    for item in source_items:
        source = _direct_text(item, ("source",))
        if source == "scene_object":
            candidate = normalize_item(item, default_source="scene_object")
            if candidate:
                scene_candidates.append(candidate)
            continue
        if source == "parameter":
            candidate = normalize_item(item, default_source="parameter")
            if candidate:
                parameter_candidates.append(candidate)
            continue
        # Preserve legacy source-less menu payloads. Explicitly classified non-menu
        # and unknown sources are not evidence of expression-menu controls.
        if source and source not in {"menu_control", "menu"}:
            candidate = normalize_item(item, default_source=source)
            if candidate:
                other_candidates.append(candidate)
            continue
        control = normalize_item(item, default_source="menu")
        if control:
            controls.append(control)

    descriptor_configuration = menu.get("descriptorConfiguration")
    if not isinstance(descriptor_configuration, dict):
        descriptor_configuration = {}
    descriptor_present = descriptor_configuration.get("descriptorPresent")
    expressions_menu_assigned = descriptor_configuration.get("expressionsMenuAssigned")
    expression_parameters_assigned = descriptor_configuration.get("expressionParametersAssigned")
    if descriptor_present is False:
        configuration_state = "descriptor_missing"
    elif expressions_menu_assigned is False:
        configuration_state = "menu_unassigned"
    elif expressions_menu_assigned is True:
        configuration_state = "menu_assigned"
    else:
        configuration_state = "unknown"
    mapped = {}
    for control in controls:
        name = str(control.get("parameterName") or "")
        if not name:
            continue
        bucket = mapped.setdefault(name, {"parameterName": name, "controlCount": 0, "controlTypes": set(), "menuPaths": []})
        bucket["controlCount"] += 1
        bucket["controlTypes"].add(control.get("controlType") or "unknown")
        if control.get("menuPath"):
            bucket["menuPaths"].append(control["menuPath"])
    parameter_map = [
        {
            "parameterName": value["parameterName"],
            "controlCount": value["controlCount"],
            "controlTypes": sorted(value["controlTypes"]),
            "menuPaths": _dedupe_labels(value["menuPaths"])[:12],
        }
        for value in mapped.values()
    ]
    return {
        "readOnly": True,
        "summary": {
            "knownControlCount": len(controls),
            "mappedParameterCount": len(parameter_map),
            "sceneCandidateCount": len(scene_candidates),
            "parameterCandidateCount": len(parameter_candidates),
            "otherCandidateCount": len(other_candidates),
            "scannerCoverage": "metadata" if controls else "unknown",
            "descriptorConfiguration": configuration_state,
            "descriptorPresent": descriptor_present if isinstance(descriptor_present, bool) else None,
            "expressionsMenuAssigned": expressions_menu_assigned if isinstance(expressions_menu_assigned, bool) else None,
            "expressionParametersAssigned": expression_parameters_assigned if isinstance(expression_parameters_assigned, bool) else None,
        },
        "controls": controls if complete_evidence else controls[:500],
        "sceneCandidates": scene_candidates if complete_evidence else scene_candidates[:500],
        "parameterCandidates": parameter_candidates if complete_evidence else parameter_candidates[:500],
        "otherCandidates": other_candidates if complete_evidence else other_candidates[:500],
        "parameterMap": sorted(parameter_map, key=lambda item: item["parameterName"].lower())[:None if complete_evidence else 300],
    }


def build_parameter_animator_usage(validation: dict[str, Any], *, complete_evidence: bool = False) -> dict[str, Any]:
    sources = _validation_sources(validation)
    fx = _source_payload(sources, "fx")
    bindings = _source_payload(sources, "animation_bindings")
    inventory = build_parameter_inventory(validation, complete_evidence=True)
    menu_map = build_parameter_menu_map(validation, complete_evidence=True)
    usage: dict[str, dict[str, Any]] = {}

    for parameter in inventory.get("parameters") or []:
        name = str(parameter.get("name") or "").strip()
        if name:
            usage.setdefault(name, _parameter_usage_bucket(name))["expressionDeclared"] = True
    for control in menu_map.get("controls") or []:
        name = str(control.get("parameterName") or "").strip()
        if name:
            bucket = usage.setdefault(name, _parameter_usage_bucket(name))
            bucket["menuControlCount"] += 1
            bucket["menuControlTypes"].add(str(control.get("controlType") or "unknown"))
    for parameter in _dict_list(fx, ("parameters", "controllerParameters")):
        name = _direct_text(parameter, ("name", "parameterName", "param"))
        if not name:
            continue
        bucket = usage.setdefault(name, _parameter_usage_bucket(name))
        bucket["animatorDeclared"] = True
        bucket["animatorType"] = _normalize_parameter_type(_direct_text(parameter, ("type", "valueType", "parameterType")))
        if _direct_bool(parameter, ("used_by_condition", "usedByCondition", "used")):
            bucket["usedByCondition"] = True
    for entry in _walk_dicts(fx):
        for condition in _coerce_list(entry.get("conditions")):
            if not isinstance(condition, dict):
                continue
            name = _direct_text(condition, ("parameter", "parameterName", "param"))
            if not name:
                continue
            bucket = usage.setdefault(name, _parameter_usage_bucket(name))
            bucket["conditionCount"] += 1
            bucket["usedByCondition"] = True
            mode = _direct_text(condition, ("mode", "conditionMode"))
            if mode:
                bucket["conditionModes"].add(mode)
    rows = []
    for bucket in usage.values():
        row = dict(bucket)
        row["menuControlTypes"] = sorted(row["menuControlTypes"])
        row["conditionModes"] = sorted(row["conditionModes"])
        row["usageClass"] = _parameter_usage_class(row)
        rows.append(row)
    binding_summary = bindings.get("summary") if isinstance(bindings.get("summary"), dict) else {}
    return {
        "readOnly": True,
        "summary": {
            "knownParameterUsageCount": len(rows),
            "conditionParameterCount": sum(1 for item in rows if item.get("conditionCount")),
            "menuControlledParameterCount": sum(1 for item in rows if item.get("menuControlCount")),
            "clipCount": binding_summary.get("clipCount"),
            "bindingCount": binding_summary.get("bindingCount"),
            "scannerCoverage": "metadata" if rows else "unknown",
        },
        "parameters": sorted(rows, key=lambda item: item["parameterName"].lower())[:None if complete_evidence else 500],
        "notes": ["Animator usage is read-only evidence; it is not a behavior-regression proof by itself."],
    }


def build_parameter_compressibility_plan(validation: dict[str, Any]) -> dict[str, Any]:
    # Display limits must not discard evidence used to classify safety.
    inventory = build_parameter_inventory(validation, complete_evidence=True)
    menu_map = build_parameter_menu_map(validation, complete_evidence=True)
    animator_usage = build_parameter_animator_usage(validation, complete_evidence=True)
    menu_counts = {item["parameterName"]: int(item.get("controlCount") or 0) for item in menu_map.get("parameterMap") or []}
    usage_map = {item["parameterName"]: item for item in animator_usage.get("parameters") or []}
    duplicate_names = _duplicate_parameter_keys(inventory.get("parameters") or [])
    categories: dict[str, list[dict[str, Any]]] = {
        "safe_to_unsync": [],
        "safe_to_pack": [],
        "safe_to_int_exclusive": [],
        "already_optimal_bool": [],
        "danger_continuous_float": [],
        "danger_puppet": [],
        "danger_osc_or_face_tracking": [],
        "unused_candidate": [],
        "duplicate_candidate": [],
        "unknown_do_not_touch": [],
    }
    for parameter in inventory.get("parameters") or []:
        category, reason = _classify_parameter_compressibility(parameter, menu_counts, usage_map, duplicate_names)
        categories.setdefault(category, []).append(
            {
                "name": parameter.get("name"),
                "type": parameter.get("type"),
                "syncedBits": parameter.get("syncedBits"),
                "networkSynced": parameter.get("networkSynced"),
                "menuControlCount": menu_counts.get(str(parameter.get("name") or ""), 0),
                "usageClass": usage_map.get(str(parameter.get("name") or ""), {}).get("usageClass"),
                "reason": reason,
            }
        )
    return {
        "planOnly": True,
        "limits": UPLOAD_GATE_LIMITS["parameters"],
        "summary": {
            "syncedBits": inventory.get("summary", {}).get("syncedBits"),
            "syncedBitLimit": UPLOAD_GATE_LIMITS["parameters"]["syncedBits"],
            "totalCustomParameters": inventory.get("summary", {}).get("totalCustomParameters"),
            "totalCustomParameterLimit": UPLOAD_GATE_LIMITS["parameters"]["totalCustomParameters"],
            "safeToPackCount": len(categories["safe_to_pack"]),
            "safeToIntExclusiveCount": len(categories["safe_to_int_exclusive"]),
            "dangerPuppetCount": len(categories["danger_puppet"]),
            "dangerOscOrFaceTrackingCount": len(categories["danger_osc_or_face_tracking"]),
            "continuousFloatDangerCount": len(categories["danger_continuous_float"]),
            "unknownDoNotTouchCount": len(categories["unknown_do_not_touch"]),
        },
        "categories": {key: value[:120] for key, value in categories.items()},
        "rules": [
            "Do not compress OSC, face tracking, puppet, or continuous real-time parameters automatically.",
            "Any compression apply path needs menu behavior regression and rollback proof.",
        ],
    }


def build_vrcfury_parameter_compressor_plan(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "vrcfury")
    compressibility = build_parameter_compressibility_plan(validation)
    categories = compressibility.get("categories") if isinstance(compressibility.get("categories"), dict) else {}
    candidates = []
    for category in ("safe_to_unsync", "safe_to_pack", "safe_to_int_exclusive", "unused_candidate", "duplicate_candidate"):
        for item in categories.get(category) or []:
            candidate = dict(item)
            candidate["category"] = category
            candidates.append(candidate)
    return {
        "planOnly": True,
        "dependency": dep,
        "experimentalOnly": False,
        "applyRequestTool": "optimization.vrcfury.parameter-compressor-apply-request",
        "applyBlocked": dep.get("status") != "installed" or not bool(candidates),
        "blockedReason": None if dep.get("status") == "installed" and candidates else "Install the pinned dependency and identify safe boolean toggle candidates before requesting the authoritative build.",
        "hardGate": _optimization_hard_gate(
            [
                _optimization_gate_row("vrcfury.installed", "VRCFury package detected", dep.get("status") == "installed", "Install or repair VRCFury before any compressor request."),
                _optimization_gate_row("parameter.safe_candidates", "Safe compression candidates identified", bool(candidates), "Run inventory, menu-map, animator-usage, and compressibility planning first."),
                _optimization_gate_row("authoritative.preview", "Authoritative zero-write preview required", True, "The request must produce a fresh source/capability/root-bound preview."),
                _optimization_gate_row("rollback.proof", "Checkpoint and restore proof required", True, "The write lane must create a checkpoint and retain verified restore capability."),
            ]
        ),
        "candidateCount": len(candidates),
        "candidates": candidates[:120],
        "dangerCounts": {
            "puppet": compressibility.get("summary", {}).get("dangerPuppetCount"),
            "oscOrFaceTracking": compressibility.get("summary", {}).get("dangerOscOrFaceTrackingCount"),
            "continuousFloat": compressibility.get("summary", {}).get("continuousFloatDangerCount"),
        },
        "requiredProof": [
            "menu toggle behavior regression",
            "outfit/int-exclusive state regression",
            "puppet exclusion proof",
            "OSC/face-tracking exclusion proof",
            "PC/Android parameter-order compatibility check",
            "approval -> checkpoint -> apply -> validation -> rollback proof",
        ],
        "rollbackRequirements": _optimization_rollback_requirements("VRCFury Parameter Compressor"),
    }


def build_parameter_behavior_regression_plan(validation: dict[str, Any]) -> dict[str, Any]:
    menu_map = build_parameter_menu_map(validation)
    animator_usage = build_parameter_animator_usage(validation)
    compressibility = build_parameter_compressibility_plan(validation)
    usage_by_name = {str(item.get("parameterName") or ""): item for item in animator_usage.get("parameters") or []}
    cases = []
    for control in menu_map.get("controls") or []:
        parameter_name = str(control.get("parameterName") or "").strip()
        if not parameter_name:
            continue
        control_type = str(control.get("controlType") or "unknown")
        usage = usage_by_name.get(parameter_name) or {}
        risk_flags = _parameter_regression_risk_flags(parameter_name, control_type, usage)
        cases.append(
            {
                "id": f"menu_{_normalize_key(parameter_name)[:60]}_{len(cases) + 1}",
                "parameterName": parameter_name,
                "source": "expression_menu",
                "controlType": control_type,
                "menuPath": control.get("menuPath"),
                "expectedProbe": _parameter_expected_probe(control_type),
                "riskFlags": risk_flags,
                "status": "required",
            }
        )
    menu_case_parameters = {case["parameterName"] for case in cases}
    for usage in animator_usage.get("parameters") or []:
        parameter_name = str(usage.get("parameterName") or "").strip()
        if not parameter_name or parameter_name in menu_case_parameters or not usage.get("conditionCount"):
            continue
        cases.append(
            {
                "id": f"fx_{_normalize_key(parameter_name)[:60]}_{len(cases) + 1}",
                "parameterName": parameter_name,
                "source": "fx_animator",
                "controlType": "condition",
                "menuPath": None,
                "expectedProbe": "Toggle or set the parameter in a controlled scene and verify the same FX state transition before/after.",
                "riskFlags": _parameter_regression_risk_flags(parameter_name, "condition", usage),
                "status": "required",
            }
        )
    danger_categories = []
    categories = compressibility.get("categories") if isinstance(compressibility.get("categories"), dict) else {}
    for category in ("danger_osc_or_face_tracking", "danger_puppet", "danger_continuous_float", "unknown_do_not_touch"):
        for item in categories.get(category) or []:
            danger_categories.append({"category": category, "name": item.get("name"), "reason": item.get("reason")})
    return {
        "planOnly": True,
        "proofReady": False,
        "summary": {
            "testCaseCount": len(cases),
            "menuControlCount": menu_map.get("summary", {}).get("knownControlCount"),
            "conditionParameterCount": animator_usage.get("summary", {}).get("conditionParameterCount"),
            "dangerParameterCount": len(danger_categories),
            "scannerCoverage": "metadata" if cases or danger_categories else "unknown",
        },
        "testCases": cases[:240],
        "blockedParameters": danger_categories[:160],
        "requiredArtifacts": [
            "before menu/FX behavior evidence",
            "after behavior evidence for every touched parameter",
            "validation delta",
            "rollback behavior spot-check",
        ],
        "notes": ["This regression plan is a gate; it does not prove behavior by itself."],
    }


def build_parameter_path_to_skill_plan(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "vrcfury")
    compressibility = build_parameter_compressibility_plan(validation)
    regression = build_parameter_behavior_regression_plan(validation)
    categories = compressibility.get("categories") if isinstance(compressibility.get("categories"), dict) else {}
    candidate_categories = ("safe_to_pack", "safe_to_int_exclusive", "safe_to_unsync", "unused_candidate", "duplicate_candidate")
    candidates = []
    for category in candidate_categories:
        for item in categories.get(category) or []:
            candidates.append({**item, "category": category})
    hard_gate_failures = []
    for key in ("danger_puppet", "danger_osc_or_face_tracking", "danger_continuous_float", "unknown_do_not_touch"):
        count = len(categories.get(key) or [])
        if count:
            hard_gate_failures.append({"id": key, "count": count, "status": "manual_review_required"})
    return {
        "planOnly": True,
        "dependency": dep,
        "candidateCount": len(candidates),
        "candidates": candidates[:120],
        "skillPath": [
            {"step": "inventory", "tool": "optimization.parameter.inventory", "status": "available"},
            {"step": "menu-map", "tool": "optimization.parameter.menu-map", "status": "available"},
            {"step": "animator-usage", "tool": "optimization.parameter.animator-usage", "status": "available"},
            {"step": "compressibility", "tool": "optimization.parameter.compressibility-plan", "status": "available"},
            {"step": "behavior-regression", "tool": "optimization.parameter.behavior-regression", "status": "required_before_write"},
            {"step": "authoritative-request", "tool": "optimization.vrcfury.parameter-compressor-apply-request", "status": "available"},
        ],
        "hardGates": {
            "behaviorRegressionCaseCount": regression.get("summary", {}).get("testCaseCount"),
            "blockedParameterCount": regression.get("summary", {}).get("dangerParameterCount"),
            "failures": hard_gate_failures,
        },
        "applyBlocked": dep.get("status") != "installed" or not bool(candidates),
        "blockedReason": None if dep.get("status") == "installed" and candidates else "The dependency and safe-candidate gates must pass before the authoritative request can be prepared.",
        "notes": ["This planner stays read-only. The dedicated request tool obtains a fresh authoritative Unity preview and never exposes direct apply."],
    }


def build_lac_profile_plan(profile: dict[str, Any], dependency_doctor: dict[str, Any], texture_audit: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "lac")
    profiles = [
        ("conservative_pc", "Conservative PC", "low", "Small VRAM reduction with lowest visual risk."),
        ("balanced_pc", "Balanced PC", "medium", "Moderate texture memory reduction with review required."),
        ("aggressive_pc", "Aggressive PC", "high", "Higher compression risk; keep experimental until sample matrix passes."),
        ("quest_medium", "Quest Medium", "medium", "Quest-oriented memory reduction, still plan-only in 0.7.2."),
        ("quest_fallback", "Quest Fallback", "high", "Fallback-avatar oriented profile; future delegated apply only."),
    ]
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": dep.get("status") != "installed",
        "blockedReason": None if dep.get("status") == "installed" else "Avatar Compressor / LAC is not detected.",
        "profiles": [
            {
                "id": profile_id,
                "label": label,
                "visualRisk": risk,
                "estimatedBenefit": _estimated_texture_benefit(texture_audit, risk),
                "recommendedForTarget": profile_id.startswith(str(profile.get("id") or "").split("_")[0]),
                "notes": note,
            }
            for profile_id, label, risk, note in profiles
        ],
        "nextStage": "0.8.0-beta delegated apply through approval/checkpoint/validation/rollback.",
    }


def build_ttt_atlas_plan(dependency_doctor: dict[str, Any], material_audit: dict[str, Any], texture_audit: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "textrans_tool")
    groups = []
    for hint in material_audit.get("atlasGroupHints") or []:
        groups.append(
            {
                "renderer": hint.get("renderer"),
                "rendererPath": hint.get("rendererPath"),
                "sceneGuid": hint.get("sceneGuid") or None,
                "rendererComponentId": hint.get("rendererComponentId") or None,
                "identityNote": (
                    None if hint.get("sceneGuid") and hint.get("rendererComponentId")
                    else "Scanner identity fields are unavailable; use bind/list_component_targets with rendererPath before editing."
                ),
                "slotCount": hint.get("slotCount"),
                "risk": "high" if hint.get("flags") else "medium",
                "reason": "Special shader/material flags need manual confirmation." if hint.get("flags") else "Multiple material slots may benefit from atlas planning.",
            }
        )
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": dep.get("status") != "installed",
        "blockedReason": None if dep.get("status") == "installed" else "TexTransTool is not detected.",
        "candidateGroups": groups[:80],
        "estimatedBenefit": "medium" if groups or texture_audit.get("summary", {}).get("largeTextureCount") else "unknown",
        "coordinationNote": "TTT atlas alone may reduce VRAM and texture organization; material slot reduction often requires AAO or mesh merge coordination.",
    }


def build_aao_trace_plan(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "aao")
    items = _source_payload(_validation_sources(validation), "avatar_items")
    blendshape_candidates = []
    physbone_candidates = []
    merge_candidates = []
    hidden_body_candidates = []
    for entry in _walk_dicts(items):
        name = _first_text(entry, ("gameObjectPath", "objectPath", "rendererPath", "name", "path"))
        if not name:
            continue
        label = _safe_asset_label(name)
        text = f"{label} {' '.join(str(v) for v in entry.values() if isinstance(v, (str, int, float)))}".lower()
        if "blend" in text:
            blendshape_candidates.append(label)
        if "physbone" in text or "phys bone" in text:
            physbone_candidates.append(label)
        if "skinned" in text or "renderer" in text:
            merge_candidates.append(label)
        if "body" in text or "skin" in text:
            hidden_body_candidates.append(label)
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": dep.get("status") != "installed",
        "blockedReason": None if dep.get("status") == "installed" else "AAO / Avatar Optimizer is not detected.",
        "unusedBlendShapes": _dedupe_labels(blendshape_candidates)[:80],
        "unusedObjects": [],
        "physBoneCleanupCandidates": _dedupe_labels(physbone_candidates)[:80],
        "skinnedMeshMergeCandidates": _dedupe_labels(merge_candidates)[:80],
        "hiddenBodyCutCandidates": [{"name": item, "risk": "high", "status": "plan-only"} for item in _dedupe_labels(hidden_body_candidates)[:40]],
        "riskNotes": ["Hidden body cut is high-risk and remains plan-only in 0.7.2."],
    }


def build_physbone_audit(validation: dict[str, Any]) -> dict[str, Any]:
    sources = _validation_sources(validation)
    pc = _source_payload(sources, "performance_pc")
    android = _source_payload(sources, "performance_quest")
    avatar_items = _source_payload(sources, "avatar_items")
    components = []
    physbone_components = []
    collider_components = []
    for entry in _walk_dicts(avatar_items):
        raw_components = _coerce_list(entry.get("component_types") or entry.get("componentTypes") or entry.get("components"))
        normalized_components = [str(item).replace(" ", "").lower() for item in raw_components]
        has_physbone = any(item.endswith("vrcphysbone") for item in normalized_components)
        has_collider = any(item.endswith("vrcphysbonecollider") for item in normalized_components)
        if not has_physbone and not has_collider:
            continue
        object_path = _direct_text(entry, ("gameObjectPath", "objectPath", "path", "name")) or "unknown"
        affected = _direct_numeric(entry, ("physBoneAffectedTransforms", "affectedTransforms", "affectedTransformCount"))
        colliders = _direct_numeric(entry, ("physBoneColliders", "physBoneColliderCount", "colliderCount", "colliders"))
        collision_checks = _direct_numeric(entry, ("physBoneCollisionCheckCount", "collisionCheckCount", "collisionChecks"))
        flags = []
        if affected is not None and affected > PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneAffectedTransforms"]:
            flags.append("pc_affected_transform_over_limit")
        if colliders is not None and colliders > PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneColliders"]:
            flags.append("pc_collider_over_limit")
        if collision_checks is not None and collision_checks > PERFORMANCE_REVIEW_LIMITS["pc"]["physBoneCollisionCheckCount"]:
            flags.append("pc_collision_check_over_limit")
        if any(token in str(object_path).lower() for token in ("hair", "skirt", "tail", "sleeve", "cloth")):
            flags.append("visual_motion_review")
        component_row = {
            "objectPath": _safe_asset_label(object_path),
            "componentTypes": [str(item)[:120] for item in raw_components],
            "affectedTransforms": affected,
            "colliders": colliders,
            "collisionCheckCount": collision_checks,
            "flags": flags,
        }
        components.append(component_row)
        if has_physbone:
            physbone_components.append(component_row)
        if has_collider:
            collider_components.append(component_row)
    unique_components = _unique_by(components, "objectPath")
    unique_physbones = _unique_by(physbone_components, "objectPath")
    unique_colliders = _unique_by(collider_components, "objectPath")
    reported_physbones = _first_numeric(pc, ("physBoneCount", "physBones", "physBoneComponents"))
    reported_colliders = _first_numeric(pc, ("physBoneColliderCount", "physBoneColliders"))
    metric_rows = [
        _physbone_metric_row("physbone_components", "PhysBone components", reported_physbones if reported_physbones is not None else len(unique_physbones) or None, "physBoneComponents"),
        _physbone_metric_row("physbone_affected_transforms", "PhysBone affected transforms", _first_numeric(pc, ("physBoneAffectedTransforms", "affectedTransforms")), "physBoneAffectedTransforms"),
        _physbone_metric_row("physbone_colliders", "PhysBone colliders", reported_colliders if reported_colliders is not None else len(unique_colliders) or None, "physBoneColliders"),
        _physbone_metric_row("physbone_collision_checks", "PhysBone collision checks", _first_numeric(pc, ("physBoneCollisionCheckCount", "collisionCheckCount")), "physBoneCollisionCheckCount"),
    ]
    android_metric_rows = [
        _physbone_metric_row("android_physbone_components", "Android PhysBone components", _first_numeric(android, ("physBoneCount", "physBones", "physBoneComponents")), "physBoneComponents", platform="android"),
        _physbone_metric_row("android_physbone_affected_transforms", "Android PhysBone affected transforms", _first_numeric(android, ("physBoneAffectedTransforms", "affectedTransforms")), "physBoneAffectedTransforms", platform="android"),
        _physbone_metric_row("android_physbone_colliders", "Android PhysBone colliders", _first_numeric(android, ("physBoneColliderCount", "physBoneColliders")), "physBoneColliders", platform="android"),
        _physbone_metric_row("android_physbone_collision_checks", "Android PhysBone collision checks", _first_numeric(android, ("physBoneCollisionCheckCount", "collisionCheckCount")), "physBoneCollisionCheckCount", platform="android"),
    ]
    review_rows = [row for row in metric_rows + android_metric_rows if row["status"] in {"review", "offender", "unknown"}]
    return {
        "readOnly": True,
        "limits": {
            "pc": {
                key: PERFORMANCE_REVIEW_LIMITS["pc"][key]
                for key in ("physBoneComponents", "physBoneAffectedTransforms", "physBoneColliders", "physBoneCollisionCheckCount")
            },
            "android": UPLOAD_GATE_LIMITS["android"]["mobileComponentLimits"],
        },
        "summary": {
            "knownComponentCount": len(unique_physbones),
            "knownColliderCount": len(unique_colliders),
            "reportedComponentCount": metric_rows[0]["value"],
            "reviewMetricCount": len([row for row in review_rows if row["status"] != "unknown"]),
            "unknownMetricCount": len([row for row in review_rows if row["status"] == "unknown"]),
            "scannerCoverage": "metadata" if unique_components or any(row["value"] is not None for row in metric_rows + android_metric_rows) else "unknown",
        },
        "metrics": metric_rows + android_metric_rows,
        "components": unique_components[:160],
        "notes": ["This audit does not merge, delete, disable, or retarget PhysBone components."],
    }


def build_physbone_reduce_plan(dependency_doctor: dict[str, Any], physbone_audit: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "aao")
    review_metrics = [row for row in physbone_audit.get("metrics") or [] if row.get("status") in {"review", "offender"}]
    candidates = []
    for component in physbone_audit.get("components") or []:
        flags = list(component.get("flags") or [])
        risk = "medium" if flags else "review"
        if "visual_motion_review" in flags:
            risk = "high"
        candidates.append(
            {
                "objectPath": component.get("objectPath"),
                "risk": risk,
                "flags": flags,
                "suggestedAction": "review merge/simplify settings only after visual motion proof",
            }
        )
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": dep.get("status") != "installed",
        "blockedReason": None if dep.get("status") == "installed" else "AAO / Avatar Optimizer is not detected.",
        "summary": {
            "candidateCount": len(candidates),
            "reviewMetricCount": len(review_metrics),
            "scannerCoverage": physbone_audit.get("summary", {}).get("scannerCoverage"),
        },
        "reviewMetrics": review_metrics,
        "candidates": candidates[:120],
        "applyBlocked": True,
        "applyRequestTool": "optimization.aao.physbone-cleanup-apply-request",
        "writePolicy": "Experimental request-only surface is exposed, but preview stays blocked until motion proof, validation delta, and rollback proof exist.",
        "hardGate": _optimization_hard_gate(
            [
                _optimization_gate_row("aao.installed", "AAO package detected", dep.get("status") == "installed", "Install or repair AAO before any PhysBone cleanup request."),
                _optimization_gate_row("physbone.candidates", "PhysBone cleanup candidates found", bool(candidates or review_metrics), "Run PhysBone audit and reduce plan before requesting cleanup."),
                _optimization_gate_row("motion_behavior.proof", "Motion behavior proof", False, "Capture Play Mode motion review for every touched PhysBone group."),
                _optimization_gate_row("validation_delta.proof", "Validation delta proof", False, "Attach before/after validation delta before enabling the request."),
                _optimization_gate_row("rollback.proof", "Rollback proof", False, "Attach checkpoint restore and post-restore validation proof before enabling the request."),
            ]
        ),
        "requiredProof": [
            "baseline PhysBone metrics",
            "Play Mode motion screenshot/video review",
            "before/after validation delta",
            "checkpoint restore proof",
            "Quest/mobile component limit review when targeting Android",
        ],
        "rollbackRequirements": _optimization_rollback_requirements("AAO PhysBone cleanup"),
    }


def build_aao_hidden_body_cut_plan(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "aao")
    avatar_items = _source_payload(_validation_sources(validation), "avatar_items")
    aao_plan = build_aao_trace_plan(dependency_doctor, validation)
    candidates = []
    for item in aao_plan.get("hiddenBodyCutCandidates") or []:
        name = str(item.get("name") or "")
        if name:
            candidates.append(_hidden_body_candidate(name, "aao_trace_hint"))
    for entry in _walk_dicts(avatar_items):
        name = _direct_text(entry, ("gameObjectPath", "objectPath", "rendererPath", "path", "name"))
        if not name:
            continue
        lower = name.lower()
        raw_components = _coerce_list(entry.get("component_types") or entry.get("componentTypes") or entry.get("components"))
        component_text = " ".join(str(item).lower() for item in raw_components)
        if not any(token in lower for token in ("body", "skin", "torso", "chest", "leg", "arm")):
            continue
        if raw_components and "renderer" not in component_text and "mesh" not in component_text:
            continue
        candidates.append(_hidden_body_candidate(name, "avatar_item"))
    unique = _unique_by(candidates, "objectPath")
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": True,
        "blockedReason": "Hidden body cut remains blocked until occlusion evidence, visual proof, and rollback proof are captured.",
        "applyBlocked": True,
        "applyRequestTool": "optimization.aao.hidden-body-cut-apply-request",
        "manualConfirmationRequired": True,
        "hardGate": _optimization_hard_gate(
            [
                _optimization_gate_row("aao.installed", "AAO package detected", dep.get("status") == "installed", "Install or repair AAO before any hidden body cut request."),
                _optimization_gate_row("hidden_body.candidates", "Hidden body cut candidates found", bool(unique), "Run avatar item and AAO trace scans to identify covered body meshes."),
                _optimization_gate_row("occlusion.evidence", "Clothing coverage or mask evidence", False, "User must provide or confirm occlusion/mask evidence for each body area."),
                _optimization_gate_row("visual_review.proof", "Manual visual confirmation", False, "Capture front/side/back and motion/gesture review before writes."),
                _optimization_gate_row("validation_delta.proof", "Validation delta proof", False, "Attach before/after validation delta before enabling the request."),
                _optimization_gate_row("rollback.proof", "Rollback proof", False, "Attach checkpoint restore and post-restore validation proof before enabling the request."),
            ]
        ),
        "candidateCount": len(unique),
        "candidates": unique[:120],
        "requiredEvidence": [
            "clothing coverage or mask evidence",
            "front/side/back before screenshots",
            "front/side/back after screenshots",
            "gesture and crouch/sit clipping review",
            "validation delta with no new errors",
            "checkpoint rollback proof",
        ],
        "rollbackRequirements": _optimization_rollback_requirements("AAO hidden body cut"),
        "notes": ["This plan does not add AAO Remove Mesh By Mask or Remove Mesh By BlendShape components."],
    }


def build_meshia_simplify_plan(dependency_doctor: dict[str, Any], mesh_audit: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "meshia")
    candidates = []
    skipped = []
    for renderer in mesh_audit.get("renderers") or []:
        risk = str(renderer.get("riskClass") or "unknown")
        item = {"renderer": renderer.get("renderer"), "triangleCount": renderer.get("triangleCount"), "riskClass": risk}
        if risk in {"low-risk accessory", "clothing"}:
            candidates.append({**item, "status": "candidate"})
        else:
            skipped.append({**item, "skipReason": "Default exclusion for 0.7.2 planner."})
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": dep.get("status") != "installed",
        "blockedReason": None if dep.get("status") == "installed" else "Meshia Mesh Simplification is not detected.",
        "candidates": candidates[:80],
        "skipped": skipped[:120],
        "defaultExclusions": mesh_audit.get("defaultExclusions") or [],
        "nextStage": "0.8.1-beta preview/apply for low-risk accessories or clothing only.",
    }


def build_vrcfury_compatibility_report(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "vrcfury")
    warnings = [
        "VRCFury may run its own parameter compression and Direct Tree/controller transformations during build.",
        "Coordinate VRCFury with Modular Avatar, AAO, MA2BT-Pro, Write Defaults checks, and parameter-budget planning.",
    ]
    sources = _validation_sources(validation)
    fx = _source_payload(sources, "fx")
    direct_tree_hints = []
    for entry in _walk_dicts(fx):
        name = _first_text(entry, ("name", "layerName", "stateName"))
        if name and "tree" in name.lower():
            direct_tree_hints.append(name[:120])
    return {
        "readOnly": True,
        "dependency": dep,
        "present": dep.get("status") == "installed",
        "componentsDetected": [],
        "possibleConflicts": warnings,
        "directTreeHints": _dedupe_labels(direct_tree_hints)[:40],
        "applyPolicy": "Parameter Compressor requests use the authoritative preview, approval, checkpoint, verification, and restore lane. Direct Tree writes remain blocked until their fixed writer is validated.",
    }


def build_performance_tools_report(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "vrc_avatar_performance_tools")
    sources = _validation_sources(validation)
    pc = _source_payload(sources, "performance_pc")
    materials = _source_payload(sources, "materials")
    return {
        "readOnly": True,
        "dependency": dep,
        "present": dep.get("status") == "installed",
        "stableGatewayTool": "vrcforge_scan_thry_avatar_performance",
        "unityMcpTool": "vrc_scan_thry_avatar_performance",
        "callPolicy": "Call read-only Thry VRAM/mesh calculator helpers when the package is installed; never alter texture import settings from this report.",
        "availableFallbacks": ["vrcforge_scan_avatar_performance", "optimization.texture-vram-audit", "optimization.mesh.triangle-audit"],
        "baselineSignals": {
            "pcRank": _performance_headline(pc).get("rank"),
            "textureMemoryBytes": _first_numeric(materials, ("textureMemoryBytes", "vramBytes", "totalTextureBytes", "totalVRAMBytes")),
        },
    }


def _shader_registry_inventory_rows(materials: dict[str, Any]) -> list[dict[str, Any]]:
    """Read only material-list records, never recursively classify texture/property dictionaries."""
    containers = []
    if isinstance(materials.get("materials"), list):
        containers.append((materials, materials["materials"]))
    elif isinstance(materials.get("inventory"), dict) and isinstance(materials["inventory"].get("materials"), list):
        containers.append((materials["inventory"], materials["inventory"]["materials"]))
    else:
        # Keep the existing renderer/materials inventory shape supported.
        for renderer in materials.get("renderers", []):
            if isinstance(renderer, dict) and isinstance(renderer.get("materials"), list):
                containers.append((renderer, renderer["materials"]))
    rows = []
    seen = set()
    for parent, entries in containers:
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            material = _direct_text(entry, ("materialName",)) or _direct_text(entry, ("name",)) or ""
            shader = _direct_text(entry, ("shaderName", "shader")) or ""
            path = _direct_text(entry, ("materialAssetPath", "materialPath")) or _direct_text(entry, ("assetPath",)) or ""
            guid = _direct_text(entry, ("materialAssetGuid",)) or ""
            identifier = _direct_text(entry, ("materialId",)) or guid
            if (path and not path.lower().endswith(".mat") and not (identifier and shader)) or not (identifier or path or (material and shader)):
                continue
            renderer_path = _direct_text(entry, ("rendererPath",)) or _direct_text(parent, ("rendererPath", "gameObjectPath")) or ""
            slot = _direct_numeric(entry, ("slotIndex",))
            component_index = _direct_numeric(entry, ("rendererComponentIndex",))
            row = {
                "renderer": _safe_asset_label(renderer_path), "rendererPath": _safe_asset_label(renderer_path),
                "materialName": _safe_asset_label(material), "materialPath": _safe_asset_label(path),
                "materialId": identifier, "materialAssetGuid": guid,
                "slotIndex": slot, "rendererComponentIndex": component_index,
                "rendererComponentId": _direct_text(entry, ("rendererComponentId",)) or "",
                "rendererComponentType": _direct_text(entry, ("rendererComponentType",)) or "",
                "sceneGuid": _direct_text(entry, ("rendererSceneGuid",)) or _direct_text(entry, ("sceneGuid",)) or "",
                "shaderName": shader[:220],
                "renderMode": _direct_text(entry, ("renderMode",)),
                "dissolveRenderingMode": _direct_text(entry, ("dissolveRenderingMode",)) or "unknown",
                "dissolveFeatureStatus": _direct_text(entry, ("dissolveFeatureStatus",)) or "unknown",
                "dissolveReadiness": _direct_text(entry, ("dissolveReadiness",)) or "unknown",
                "dissolvePreparation": _direct_text(entry, ("dissolvePreparation",)) or "",
                "pathsAreDisplayOnly": True,
                "identitySource": "materials_inventory",
            }
            # Include the exact source path in the internal key, never conflate
            # same-named materials merely because display labels are shortened.
            key = (row["sceneGuid"], renderer_path, row["rendererComponentId"], slot, identifier, path, material, shader)
            if key not in seen:
                seen.add(key)
                rows.append(row)
    return rows


def build_shader_adapter_registry(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    del dependency_doctor
    source_failure = _required_material_source_failure(_validation_sources(validation))
    if source_failure:
        blocked = _optimization_gate_row(
            "source.materials",
            "Materials inventory available",
            False,
            source_failure["message"],
            evidence={"failure": source_failure},
        )
        return {
            "ok": False,
            "status": "failed",
            "readOnly": True,
            "available": False,
            "schema": "vrcforge.shader_adapter_registry.v1",
            "registryVersion": "0.9.x-rc",
            "rawPropertyMutationBlocked": True,
            "summary": {
                "materialCount": None,
                "detectedAdapters": [],
                "unsupportedMaterialCount": None,
                "scannerCoverage": "unavailable",
            },
            "adapters": [],
            "materialCoverage": [],
            "hardGate": _optimization_hard_gate([blocked]),
            "failure": source_failure,
            "notes": ["Shader adapter registry cannot infer coverage from a missing or failed materials inventory."],
        }
    materials = _source_payload(_validation_sources(validation), "materials")
    rows = _shader_registry_inventory_rows(materials)
    material_coverage = []
    detected_adapters: set[str] = set()
    for row in rows:
        adapter = _classify_shader_adapter("", row.get("shaderName") or "")
        detected_adapters.add(adapter["adapter"])
        family_properties = list(adapter["safeSemanticProperties"])
        dissolve_verified = (
            row["dissolveReadiness"] == "ready"
            and row["dissolveFeatureStatus"] == "verified"
            and row["dissolveRenderingMode"] in {"Cutout", "Transparent"}
        )
        material_coverage.append({**row, **adapter,
            "familySafeSemanticProperties": family_properties,
            "familyAdapterProofStatus": adapter["proofStatus"],
            "safeSemanticProperties": [name for name in family_properties if not name.startswith("dissolve_") or dissolve_verified],
            "proofStatus": "inventory_metadata_only",
            "dissolveVerified": dissolve_verified,
        })
    adapters = [shader_adapter_definition(adapter_id, detected_adapters) for adapter_id in SHADER_ADAPTER_IDS]
    unsupported_count = sum(1 for item in material_coverage if item.get("adapter") == "unsupported")
    return {
        "readOnly": True,
        "schema": "vrcforge.shader_adapter_registry.v1",
        "registryVersion": "0.9.x-rc",
        "rawPropertyMutationBlocked": True,
        "summary": {
            "materialCount": len(rows),
            "detectedAdapters": sorted(detected_adapters - {"unsupported"}),
            "unsupportedMaterialCount": unsupported_count,
            "scannerCoverage": "metadata" if rows else "unknown",
        },
        "adapters": adapters,
        "materialCoverage": material_coverage[:160],
        "hardGate": _optimization_hard_gate(
            [
                _optimization_gate_row("adapter.registry", "Known shader adapters registered", True, "lilToon, Poiyomi, and generic semantic adapters must be present."),
                _optimization_gate_row("raw_property.blocked", "Raw property-name mutation blocked", True, "Shader writes must go through semantic adapter allowlists."),
                _optimization_gate_row("rollback.required", "Shader apply rollback required", True, "Shader/material writes must use approval, checkpoint, validation, and restore."),
            ]
        ),
        "rollbackRequirements": _optimization_rollback_requirements("Shader adapter apply"),
        "notes": ["Family adapter definitions describe preview capability, not verified per-material features. Material dissolve availability requires the inventory readiness and feature evidence; unknown remains unknown.", "renderer/rendererPath/materialPath are display-only labels and may be redacted; use the material inventory read tool for exact write-target paths. This registry does not authorize writes."],
    }


def build_ma2bt_skipped_reason_diagnostics(ma2bt_plan: dict[str, Any]) -> dict[str, Any]:
    skipped_layers = ma2bt_plan.get("skippedLayers") if isinstance(ma2bt_plan.get("skippedLayers"), list) else []
    diagnostics = ma2bt_plan.get("diagnostics") if isinstance(ma2bt_plan.get("diagnostics"), list) else []
    return {
        "readOnly": True,
        "schema": "vrcforge.ma2bt.skipped_reasons.v1",
        "summary": {
            "skippedLayerCount": ma2bt_plan.get("summary", {}).get("skippedLayerCount"),
            "convertibleLayerCount": ma2bt_plan.get("summary", {}).get("convertibleLayerCount"),
            "scannerCoverage": ma2bt_plan.get("summary", {}).get("scannerCoverage"),
            "diagnosticCount": len(diagnostics),
        },
        "skipReasonCounts": ma2bt_plan.get("summary", {}).get("skipReasonCounts") or {},
        "diagnostics": diagnostics,
        "skippedLayers": skipped_layers[:160],
        "hardGate": _optimization_hard_gate(
            [
                _optimization_gate_row("ma2bt.scan", "MA responsive layer scan available", ma2bt_plan.get("summary", {}).get("scannerCoverage") != "unknown", "Refresh FX animator and MA scans before requesting conversion."),
                _optimization_gate_row("ma2bt.skipped_reasons", "Skipped layers include reasons", all(item.get("skipReason") for item in skipped_layers), "Every skipped layer must carry a reason and review action.", required=bool(skipped_layers)),
                _optimization_gate_row("rollback.required", "MA2BT rollback proof required", True, "MA2BT writes must prove MA-authored FX behavior, generated BlendTrees, and controller deltas restore cleanly."),
            ]
        ),
        "rollbackRequirements": _optimization_rollback_requirements("MA2BT-Pro conversion"),
    }


def build_optimizer_profile_diff(params: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    before_report, before_provided = _profile_report_from_params(
        params,
        ("beforeValidation", "before_validation", "before"),
        validation,
    )
    after_report, after_provided = _profile_report_from_params(params, ("afterValidation", "after_validation", "after"), {})
    rollback_report, rollback_provided = _profile_report_from_params(params, ("rollbackValidation", "rollback_validation", "rollback"), {})
    before = _optimizer_profile_snapshot(before_report)
    after = _optimizer_profile_snapshot(after_report)
    rollback = _optimizer_profile_snapshot(rollback_report) if rollback_provided else {}
    return {
        "readOnly": True,
        "schema": "vrcforge.optimization.profile_diff.v1",
        "summary": {
            "beforeProvided": before_provided,
            "afterProvided": after_provided,
            "rollbackProvided": rollback_provided,
            "pcRankBefore": before.get("pc", {}).get("rank"),
            "pcRankAfter": after.get("pc", {}).get("rank"),
            "pcRankRollback": rollback.get("pc", {}).get("rank") if rollback else None,
            "questRankBefore": before.get("quest", {}).get("rank"),
            "questRankAfter": after.get("quest", {}).get("rank"),
            "questRankRollback": rollback.get("quest", {}).get("rank") if rollback else None,
        },
        "hardGate": _optimization_hard_gate(
            [
                _optimization_gate_row("profile.before", "Before validation snapshot", before_provided and _validation_proof_ready(before_report), "Provide beforeValidation or a live validation context."),
                _optimization_gate_row("profile.after", "After validation snapshot", after_provided and _validation_proof_ready(after_report), "Provide afterValidation from the applied optimizer state."),
                _optimization_gate_row("profile.rollback", "Rollback validation snapshot", rollback_provided and _validation_proof_ready(rollback_report), "Provide rollbackValidation after restore."),
            ]
        ),
        "before": before,
        "after": after,
        "rollback": rollback,
        "pc": _optimizer_platform_diff(before.get("pc") or {}, after.get("pc") or {}, rollback.get("pc") if rollback else {}),
        "quest": _optimizer_platform_diff(before.get("quest") or {}, after.get("quest") or {}, rollback.get("quest") if rollback else {}),
        "parameters": _optimizer_parameter_diff(before.get("parameters") or {}, after.get("parameters") or {}, rollback.get("parameters") if rollback else {}),
        "requiredProof": [
            "before vrcforge.validation.v1",
            "after vrcforge.validation.v1",
            "rollback vrcforge.validation.v1",
            "checkpoint id and optimizer request id",
        ],
    }


def _optimization_gate_row(
    row_id: str,
    label: str,
    passed: bool,
    blocked_reason: str,
    *,
    required: bool = True,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": row_id,
        "label": label,
        "required": required,
        "status": "pass" if passed else ("blocked" if required else "warning"),
        "ok": bool(passed),
        "blockedReason": None if passed else blocked_reason,
        "evidence": evidence or {},
    }


def _optimization_hard_gate(rows: list[dict[str, Any]]) -> dict[str, Any]:
    blocking = [row for row in rows if row.get("required") and row.get("status") == "blocked"]
    warnings = [row for row in rows if row.get("status") == "warning"]
    return {
        "status": "blocked" if blocking else ("warning" if warnings else "pass"),
        "blockingCount": len(blocking),
        "warningCount": len(warnings),
        "blockingIds": [str(row.get("id")) for row in blocking],
        "rows": rows,
    }


def _optimization_rollback_requirements(subject: str) -> dict[str, Any]:
    return {
        "subject": subject,
        "required": True,
        "checkpointScope": ["Assets", "Packages", "ProjectSettings"],
        "requiredArtifacts": [
            "approval id",
            "checkpoint id",
            "before validation",
            "after validation",
            "rollback validation",
            "generated residue check",
        ],
        "restoreTool": "vrcforge_restore_checkpoint",
        "postRestoreValidationRequired": True,
    }


def _material_renderer_path(entry: dict[str, Any]) -> str:
    # Renderer identities are hierarchy paths, never machine filesystem paths.
    path = (_direct_text(entry, ("rendererPath", "renderer")) or "").strip()
    if path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path):
        return ""
    return path


def _shader_material_rows(materials: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for entry in _walk_dicts(materials):
        renderer = _direct_text(entry, ("rendererPath", "renderer")) or ""
        shader = _direct_text(entry, ("shaderName", "shader", "shaderPath")) or ""
        material = _direct_text(entry, ("materialName", "material", "name", "assetPath", "materialAssetPath")) or ""
        material_path = _direct_text(entry, ("materialPath", "materialAssetPath", "assetPath")) or ""
        material_id = _direct_text(entry, ("materialId", "materialAssetGuid", "guid", "globalObjectId")) or ""
        slot_index = _direct_numeric(entry, ("slotIndex", "rendererComponentIndex", "index"))
        renderer_component_id = _direct_text(entry, ("rendererComponentId",)) or ""
        renderer_component_type = _direct_text(entry, ("rendererComponentType",)) or ""
        scene_guid = _direct_text(entry, ("sceneGuid",)) or ""
        if material or shader:
            rows.append({
                "renderer": renderer,
                "rendererPath": renderer,
                "materialName": _safe_asset_label(material),
                "materialPath": _safe_asset_label(material_path),
                "materialId": material_id,
                "slotIndex": slot_index,
                "rendererComponentId": renderer_component_id,
                "rendererComponentType": renderer_component_type,
                "sceneGuid": scene_guid,
                "shaderName": shader[:220],
            })
        raw_materials = entry.get("materials")
        if isinstance(raw_materials, list) and not (material or shader or material_path or material_id):
            for item in raw_materials:
                if isinstance(item, dict):
                    # Dict rows are visited directly by _walk_dicts; handling
                    # them here too would duplicate every scanner record.
                    continue
                text, path, identifier, index = str(item or "").strip(), "", "", None
                if text or path:
                    rows.append({
                        "renderer": renderer,
                        "rendererPath": renderer,
                        "materialName": _safe_asset_label(text),
                        "materialPath": _safe_asset_label(path),
                        "materialId": identifier,
                        "slotIndex": index,
                        "rendererComponentId": renderer_component_id,
                        "rendererComponentType": renderer_component_type,
                        "sceneGuid": scene_guid,
                        "shaderName": shader[:220],
                    })
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        identity = "|".join(str(row.get(key) or "") for key in (
            "sceneGuid", "rendererPath", "rendererComponentId", "slotIndex",
            "materialId", "materialPath", "materialName", "shaderName",
        ))
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(row)
    return unique


def _classify_shader_adapter(material_name: str, shader_name: str) -> dict[str, Any]:
    classification = classify_shader_adapter(material_name, shader_name, generic_fallback=True)
    if classification.get("adapter") == "standard":
        classification = {**classification, "adapter": "generic-semantic"}
    return classification


def _shader_adapter_definition(adapter_id: str, detected_adapters: set[str]) -> dict[str, Any]:
    return shader_adapter_definition(adapter_id, detected_adapters)


def _profile_report_from_params(
    params: dict[str, Any],
    keys: tuple[str, ...],
    fallback: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    for key in keys:
        value = params.get(key)
        if isinstance(value, dict):
            return value, True
    return (fallback if isinstance(fallback, dict) else {}), bool(fallback)


def _optimizer_profile_snapshot(report: dict[str, Any]) -> dict[str, Any]:
    sources = _validation_sources(report)
    pc = _source_payload(sources, "performance_pc")
    quest = _source_payload(sources, "performance_quest")
    parameters = _source_payload(sources, "parameters")
    return {
        "scannerStatus": _scanner_statuses(report),
        "pc": _optimizer_platform_snapshot(pc),
        "quest": _optimizer_platform_snapshot(quest),
        "parameters": {
            "syncedBits": _first_numeric(parameters, ("syncedBits", "syncedParameterBits", "totalEstimatedCost")),
            "totalCustomParameters": _first_numeric(parameters, ("totalCustomParameters", "totalParameters")),
        },
    }


def _optimizer_platform_snapshot(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank": _first_text(payload, ("rank", "performanceRank", "overallRank", "rating")) or "unknown",
        "triangles": _first_numeric(payload, ("triangleCount", "triangles", "polygonCount", "polygons")),
        "downloadSizeBytes": _first_size_bytes(payload, ("downloadSizeBytes", "downloadBytes", "compressedSizeBytes", "downloadSizeMb")),
        "uncompressedSizeBytes": _first_size_bytes(payload, ("uncompressedSizeBytes", "uncompressedBytes", "uncompressedSizeMb")),
        "textureMemoryBytes": _first_size_bytes(payload, ("textureMemoryBytes", "vramBytes", "totalTextureBytes", "totalVRAMBytes")),
        "materialSlots": _first_numeric(payload, ("materialSlotCount", "slotCount", "materialCount")),
        "skinnedMeshes": _first_numeric(payload, ("skinnedMeshCount", "skinnedMeshes")),
        "physBoneAffectedTransforms": _first_numeric(payload, ("physBoneAffectedTransforms", "affectedTransforms")),
    }


def _optimizer_platform_diff(before: dict[str, Any], after: dict[str, Any], rollback: dict[str, Any] | None) -> dict[str, Any]:
    rollback = rollback or {}
    metric_keys = [
        "triangles",
        "downloadSizeBytes",
        "uncompressedSizeBytes",
        "textureMemoryBytes",
        "materialSlots",
        "skinnedMeshes",
        "physBoneAffectedTransforms",
    ]
    return {
        "rankBefore": before.get("rank") or "unknown",
        "rankAfter": after.get("rank") or "unknown",
        "rankRollback": rollback.get("rank") if rollback else None,
        "rankChanged": (before.get("rank") or "unknown") != (after.get("rank") or "unknown"),
        "rollbackRankMatchesBefore": bool(rollback) and (rollback.get("rank") or "unknown") == (before.get("rank") or "unknown"),
        "metricsDelta": {key: _numeric_delta(before.get(key), after.get(key)) for key in metric_keys},
        "rollbackMetricsMatchBefore": bool(rollback)
        and all(rollback.get(key) == before.get(key) for key in metric_keys if before.get(key) is not None or rollback.get(key) is not None),
    }


def _optimizer_parameter_diff(before: dict[str, Any], after: dict[str, Any], rollback: dict[str, Any] | None) -> dict[str, Any]:
    rollback = rollback or {}
    return {
        "syncedBitsDelta": _numeric_delta(before.get("syncedBits"), after.get("syncedBits")),
        "totalCustomParametersDelta": _numeric_delta(before.get("totalCustomParameters"), after.get("totalCustomParameters")),
        "rollbackMatchesBefore": bool(rollback)
        and rollback.get("syncedBits") == before.get("syncedBits")
        and rollback.get("totalCustomParameters") == before.get("totalCustomParameters"),
    }


def _numeric_delta(before: Any, after: Any) -> int | float | None:
    if isinstance(before, (int, float)) and not isinstance(before, bool) and isinstance(after, (int, float)) and not isinstance(after, bool):
        delta = after - before
        return int(delta) if isinstance(delta, float) and delta.is_integer() else delta
    return None


def build_ma_responsive_layer_audit(validation: dict[str, Any]) -> dict[str, Any]:
    fx = _source_payload(_validation_sources(validation), "fx")
    candidates = []
    skipped = []
    for entry in _walk_dicts(fx):
        name = _first_text(entry, ("layerName", "name", "path"))
        if not name:
            continue
        lower = name.lower()
        item = {"layer": name[:160], "type": _first_text(entry, ("type", "kind")) or "unknown"}
        if lower.startswith("ma responsive:") or lower.startswith("rc ma responsive:") or "ma responsive" in lower:
            candidates.append({**item, "candidateType": _classify_ma_layer(name)})
        elif "ma_to_blendtree" in lower:
            skipped.append({**item, "skipReason": "Already appears converted by MA2BT-Pro."})
    return {
        "readOnly": True,
        "summary": {"candidateCount": len(candidates), "skippedCount": len(skipped), "scannerCoverage": "metadata" if candidates or skipped else "unknown"},
        "candidates": candidates[:120],
        "skipped": skipped[:120],
    }


def build_ma2bt_convertibility_plan(dependency_doctor: dict[str, Any], ma_audit: dict[str, Any]) -> dict[str, Any]:
    dep = _dependency_by_id(dependency_doctor, "ma2bt_pro")
    candidates = []
    skipped = []
    for item in ma_audit.get("candidates") or []:
        layer = str(item.get("layer") or "")
        if "direct blend tree" in layer.lower() or "unsafe" in layer.lower():
            skipped.append({**item, "skipReason": "Layer requires manual review before conversion."})
        else:
            candidates.append({**item, "status": "convertible-plan"})
    skipped_layers = (ma_audit.get("skipped") or []) + skipped[:120]
    skip_reason_counts: dict[str, int] = {}
    for item in skipped_layers:
        reason = str(item.get("skipReason") or "unknown").strip() or "unknown"
        skip_reason_counts[reason] = skip_reason_counts.get(reason, 0) + 1
    return {
        "planOnly": True,
        "dependency": dep,
        "blocked": dep.get("status") != "installed",
        "blockedReason": None if dep.get("status") == "installed" else "MA2BT-Pro is not detected.",
        "summary": {
            "convertibleLayerCount": len(candidates),
            "skippedLayerCount": len(skipped_layers),
            "skipReasonCounts": skip_reason_counts,
            "scannerCoverage": ma_audit.get("summary", {}).get("scannerCoverage"),
        },
        "convertibleLayers": candidates[:120],
        "skippedLayers": skipped_layers[:160],
        "diagnostics": [
            {
                "reason": reason,
                "count": count,
                "recommendedAction": _ma2bt_skip_recommendation(reason),
            }
            for reason, count in sorted(skip_reason_counts.items())
        ],
        "notes": ["scanAllLayers is higher risk; VRCForge defaults to MA Responsive layers only."],
    }


def build_visual_regression_plan(params: dict[str, Any]) -> dict[str, Any]:
    return {
        "planOnly": True,
        "requiresVisionProvider": False,
        "avatarSelected": bool(params.get("avatar_path") or params.get("avatarPath")),
        "shots": [
            {"id": "front", "label": "Front", "requiresPlayMode": False},
            {"id": "left", "label": "Left side", "requiresPlayMode": False},
            {"id": "right", "label": "Right side", "requiresPlayMode": False},
            {"id": "back", "label": "Back", "requiresPlayMode": False},
            {"id": "gesture_set", "label": "Gesture set", "requiresPlayMode": True},
        ],
        "futureUse": "0.8.0+ can compare before/after screenshots after each delegated optimization step.",
    }


def build_rollback_verify(
    params: dict[str, Any],
    validation: dict[str, Any],
    dependency_doctor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project_path = _coerce_project_path(params)
    residue = _source_payload(_validation_sources(validation), "generated_residue")
    dependency_doctor = dependency_doctor if isinstance(dependency_doctor, dict) else build_dependency_doctor(params)
    ecosystem = build_rollback_ecosystem_coverage(dependency_doctor, validation)
    coverage = build_rollback_coverage_matrix(project_path, validation, ecosystem, residue)
    blocking = [item for item in coverage if item.get("required") and item.get("status") == "blocked"]
    warnings = [item for item in coverage if item.get("required") and item.get("status") == "warning"]
    return {
        "readOnly": True,
        "checkpointInfrastructureRequired": True,
        "projectConfigured": project_path is not None,
        "projectReadable": bool(project_path and project_path.exists()),
        "canGenerateFutureProof": bool(project_path and project_path.exists()),
        "generatedResidueCount": _first_numeric(residue, ("residueCount", "generatedAssetCount")),
        "gitLikeRollbackRequired": True,
        "hardGate": {
            "status": "blocked" if blocking else ("warning" if warnings else "pass"),
            "blockingCount": len(blocking),
            "warningCount": len(warnings),
            "blockingIds": [str(item.get("id")) for item in blocking],
        },
        "coverage": coverage,
        "ecosystemCoverage": ecosystem,
        "futureApplyRule": "Every Unity project write must run preview -> approval -> checkpoint -> apply -> validation -> rollback -> post-restore validation, with Assets/Packages/ProjectSettings and MA/VRCF/NDMF generated state covered.",
        "notes": [
            "Rollback is treated like a git-style restore boundary for Unity projects: Assets, Packages, and ProjectSettings are restored together.",
            "MA, VRCFury, and NDMF build-time tools require generated-residue and post-restore validation evidence before any write path can be called stable.",
        ],
    }


def build_rollback_coverage_matrix(
    project_path: Path | None,
    validation: dict[str, Any],
    ecosystem: dict[str, Any],
    residue: dict[str, Any],
) -> list[dict[str, Any]]:
    project_readable = bool(project_path and project_path.exists())
    generated_residue = _first_numeric(residue, ("residueCount", "generatedAssetCount"))
    scanner_statuses = _scanner_statuses(validation)
    validation_has_sources = _validation_proof_ready(validation)
    coverage = [
        _rollback_coverage_item(
            "checkpoint.project_root",
            "Unity project root resolved",
            project_readable,
            "approval-time checkpoint cannot run without a readable Unity project root",
            evidence={"projectPath": str(project_path) if project_path else ""},
        ),
        _rollback_coverage_item(
            "checkpoint.assets",
            "Assets tree included in checkpoint",
            project_readable,
            "Assets must be restored for scene, prefab, material, controller, clip, MA, and VRCF component changes",
            evidence={"pathspec": "Assets"},
        ),
        _rollback_coverage_item(
            "checkpoint.packages",
            "Packages manifest and package files included in checkpoint",
            project_readable,
            "Packages/manifest.json and local package edits must restore with optimizer dependency changes",
            evidence={
                "pathspec": "Packages",
                "unityCacheCleanup": ["Library/Bee", "Library/ScriptAssemblies"],
                "unityCachePreserved": ["Library/PackageCache"],
            },
        ),
        _rollback_coverage_item(
            "checkpoint.project_settings",
            "ProjectSettings included in checkpoint",
            project_readable,
            "ProjectSettings can be touched by Unity/plugin import and must share the same restore boundary",
            evidence={"pathspec": "ProjectSettings"},
        ),
        _rollback_coverage_item(
            "rollback.unity_reload",
            "Unity reload after restore",
            project_readable,
            "Restored scenes/assets must be reloaded and AssetDatabase refreshed after rollback",
            evidence={"tool": "vrc_reload_after_checkpoint_restore"},
        ),
        _rollback_coverage_item(
            "rollback.post_restore_validation",
            "Post-restore validation report",
            validation_has_sources,
            "Rollback proof must compare the restored project against the pre-apply validation baseline",
            evidence={"scannerStatuses": scanner_statuses[:20]},
        ),
        _rollback_coverage_item(
            "rollback.generated_residue",
            "Generated asset residue check",
            generated_residue in (0, None),
            "NDMF/MA/VRCF/optimizer generated assets must be absent or explicitly accounted for after rollback",
            status_override="warning" if generated_residue is None else None,
            evidence={"generatedResidueCount": generated_residue},
        ),
    ]
    components = ecosystem.get("components")
    for item in components if isinstance(components, list) else []:
        if not isinstance(item, dict):
            continue
        coverage.append(
            _rollback_coverage_item(
                f"ecosystem.{item.get('id')}",
                f"{item.get('label')} rollback coverage",
                bool(item.get("rollbackCovered")),
                str(item.get("rollbackRequirement") or "Component ecosystem must be covered by checkpoint, residue, and validation proof."),
                required=bool(item.get("detected")),
                status_override=str(item.get("coverageStatus") or ""),
                evidence=item,
            )
        )
    return coverage


def _rollback_coverage_item(
    item_id: str,
    label: str,
    ok: bool,
    requirement: str,
    *,
    required: bool = True,
    status_override: str | None = None,
    evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    status = status_override if status_override in {"pass", "warning", "blocked", "not_detected"} else ("pass" if ok else "blocked")
    return {
        "id": item_id,
        "label": label,
        "required": required,
        "status": status,
        "ok": status in {"pass", "not_detected"} or (status == "warning" and not required),
        "requirement": requirement,
        "evidence": evidence or {},
    }


def build_rollback_ecosystem_coverage(dependency_doctor: dict[str, Any], validation: dict[str, Any]) -> dict[str, Any]:
    sources = _validation_sources(validation)
    avatar_items = _source_payload(sources, "avatar_items")
    fx = _source_payload(sources, "fx")
    generated_residue = _source_payload(sources, "generated_residue")
    residue_count = _first_numeric(generated_residue, ("residueCount", "generatedAssetCount"))
    scanner_statuses = _scanner_statuses(validation)
    validation_ready = _validation_proof_ready(validation)
    components = [
        _rollback_ecosystem_component(
            dependency_doctor,
            "modular_avatar",
            "Modular Avatar",
            avatar_items,
            fx,
            residue_count,
            validation_ready,
            "MA components, generated animator/menu assets, and MA-driven scene/prefab changes must restore through the same checkpoint.",
            ("modularavatar", "ma responsive", "ma merge animator", "ma parameters", "ma menu item"),
        ),
        _rollback_ecosystem_component(
            dependency_doctor,
            "vrcfury",
            "VRCFury",
            avatar_items,
            fx,
            residue_count,
            validation_ready,
            "VRCFury build-time controller, Direct Tree, and parameter-compressor changes must leave no residue after rollback.",
            ("vrcfury", "fury", "vf.model"),
        ),
        _rollback_ecosystem_component(
            dependency_doctor,
            "ndmf",
            "NDMF",
            avatar_items,
            fx,
            residue_count,
            validation_ready,
            "NDMF generated assets and build hooks must be accounted for because AAO, LAC, TTT, Meshia, MA2BT, MA, and VRCFury can all run through NDMF.",
            ("ndmf", "non-destructive modular framework"),
        ),
        _rollback_ecosystem_component(
            dependency_doctor,
            "ma2bt_pro",
            "MA2BT-Pro",
            avatar_items,
            fx,
            residue_count,
            validation_ready,
            "MA2BT-Pro conversion proof must restore MA-authored FX layer behavior, generated BlendTrees, and controller deltas.",
            ("ma2bt", "ma_to_blendtree", "ma responsive"),
        ),
    ]
    detected = [item for item in components if item["detected"]]
    return {
        "schema": "vrcforge.rollback_ecosystem_coverage.v1",
        "requiresMaVrcfNdmfProof": bool(detected),
        "detectedCount": len(detected),
        "components": components,
        "summary": {
            "coveredCount": sum(1 for item in detected if item["rollbackCovered"]),
            "blockedCount": sum(1 for item in detected if item["coverageStatus"] == "blocked"),
            "warningCount": sum(1 for item in detected if item["coverageStatus"] == "warning"),
        },
    }


def _rollback_ecosystem_component(
    dependency_doctor: dict[str, Any],
    dependency_id: str,
    label: str,
    avatar_items: dict[str, Any],
    fx: dict[str, Any],
    residue_count: int | float | None,
    validation_ready: bool,
    rollback_requirement: str,
    tokens: tuple[str, ...],
) -> dict[str, Any]:
    dependency = _dependency_by_id(dependency_doctor, dependency_id)
    package_detected = dependency.get("status") == "installed"
    component_signals = _detect_component_signals(avatar_items, fx, tokens)
    detected = bool(package_detected or component_signals)
    residue_clear = residue_count in (0, None)
    rollback_covered = bool(detected and validation_ready and residue_clear)
    if not detected:
        coverage_status = "not_detected"
    elif rollback_covered:
        coverage_status = "pass"
    elif not validation_ready:
        coverage_status = "blocked"
    else:
        coverage_status = "warning"
    return {
        "id": dependency_id,
        "label": label,
        "detected": detected,
        "packageStatus": dependency.get("status") or "unknown",
        "matchedPackageId": dependency.get("matchedPackageId") or "",
        "componentSignalCount": len(component_signals),
        "componentSignals": component_signals[:20],
        "validationReady": validation_ready,
        "generatedResidueClear": residue_clear,
        "generatedResidueCount": residue_count,
        "rollbackCovered": rollback_covered,
        "coverageStatus": coverage_status,
        "rollbackRequirement": rollback_requirement,
    }


def _detect_component_signals(avatar_items: dict[str, Any], fx: dict[str, Any], tokens: tuple[str, ...]) -> list[str]:
    found: list[str] = []
    wanted = tuple(token.lower() for token in tokens)
    for entry in _walk_dicts({"avatar_items": avatar_items, "fx": fx}):
        text_parts: list[str] = []
        for key in ("componentTypes", "type", "componentType", "name", "layerName", "stateName", "menuPath", "gameObjectPath"):
            raw = entry.get(key)
            if isinstance(raw, list):
                text_parts.extend(str(item) for item in raw)
            elif raw is not None:
                text_parts.append(str(raw))
        text = " ".join(text_parts)
        lowered = text.lower()
        if any(token in lowered for token in wanted):
            label = text.strip()
            if label and label not in found:
                found.append(label[:240])
    return found


def build_action_cards(
    profile: dict[str, Any],
    dependency_doctor: dict[str, Any],
    baseline: dict[str, Any],
    texture_audit: dict[str, Any],
    material_audit: dict[str, Any],
    mesh_audit: dict[str, Any],
    parameter_audit: dict[str, Any],
    aao_plan: dict[str, Any],
    lac_plan: dict[str, Any],
    ttt_plan: dict[str, Any],
    meshia_plan: dict[str, Any],
    vrcfury_report: dict[str, Any],
    ma_audit: dict[str, Any],
    ma2bt_plan: dict[str, Any],
    visual_plan: dict[str, Any],
    rollback: dict[str, Any],
    performance_tools_report: dict[str, Any],
) -> list[dict[str, Any]]:
    del baseline, visual_plan, rollback
    cards = [
        _action_card(
            "optimize_texture_memory",
            "Optimize texture memory",
            "Review large or duplicated textures and plan LAC or TTT steps.",
            "medium",
            "Avatar Compressor / LAC",
            "0.7.2-beta",
            "plan-only",
            lac_plan.get("blockedReason"),
            _estimated_texture_benefit(texture_audit, "medium"),
            "Texture memory is often the first conservative optimization target.",
            "Run optimization.texture-vram-audit, then optimization.lac.profile-plan.",
            texture_audit.get("textures") or [],
            "optimization.lac.apply-request",
        ),
        _action_card(
            "reduce_material_slots",
            "Reduce material slots",
            "Group material slots for atlas planning without baking atlas assets.",
            "medium",
            "TexTransTool + AAO",
            "0.7.2-beta",
            "plan-only",
            ttt_plan.get("blockedReason"),
            "medium" if material_audit.get("summary", {}).get("atlasGroupCandidateCount") else "unknown",
            "Material slot reduction needs atlas planning and later mesh/material coordination.",
            "Run optimization.material-slot-audit, then optimization.ttt.atlas-plan.",
            material_audit.get("atlasGroupHints") or [],
            "optimization.ttt.atlas-apply-request",
        ),
        _action_card(
            "clean_unused_blendshapes",
            "Clean unused BlendShapes",
            "Plan AAO Trace And Optimize cleanup candidates.",
            "medium",
            "AAO / Avatar Optimizer",
            "0.7.2-beta",
            "plan-only",
            aao_plan.get("blockedReason"),
            "medium" if aao_plan.get("unusedBlendShapes") else "unknown",
            "Unused BlendShapes can affect memory and build complexity.",
            "Run optimization.aao.trace-plan and review BlendShape candidates.",
            aao_plan.get("unusedBlendShapes") or [],
            "optimization.aao.trace-apply-request",
        ),
        _action_card(
            "reduce_physbone_overhead",
            "Reduce PhysBone overhead",
            "Plan PhysBone cleanup candidates without removing components.",
            "medium",
            "AAO / Avatar Optimizer",
            "0.7.2-beta",
            "plan-only",
            aao_plan.get("blockedReason"),
            "unknown",
            "Physics overhead should be reviewed separately from visual mesh changes.",
            "Review PhysBone candidates in optimization.aao.trace-plan.",
            aao_plan.get("physBoneCleanupCandidates") or [],
            "optimization.aao.trace-apply-request",
        ),
        _action_card(
            "merge_safe_skinned_meshes",
            "Merge safe Skinned Meshes",
            "Plan merge candidates while avoiding face, body, and expression-heavy meshes.",
            "high",
            "AAO / Avatar Optimizer",
            "0.8.0-beta",
            "plan-only",
            aao_plan.get("blockedReason"),
            "medium" if aao_plan.get("skinnedMeshMergeCandidates") else "unknown",
            "Skinned mesh merging can help draw calls but needs visual and rig validation.",
            "Use the trace plan only; apply is deferred to 0.8.0.",
            aao_plan.get("skinnedMeshMergeCandidates") or [],
            "optimization.aao.trace-apply-request",
        ),
        _action_card(
            "optimize_ma_animation_layers",
            "Optimize MA animation layers",
            "Plan MA2BT-Pro conversion for eligible MA Responsive layers.",
            "medium",
            "MA2BT-Pro",
            "0.7.2-beta",
            "plan-only",
            ma2bt_plan.get("blockedReason"),
            "medium" if ma_audit.get("summary", {}).get("candidateCount") else "unknown",
            "MA-heavy avatars often accumulate FX layers that can be converted safely only when eligible.",
            "Run optimization.ma-responsive-layer-audit, then optimization.ma2bt.convertibility-plan.",
            ma2bt_plan.get("convertibleLayers") or [],
            "optimization.ma2bt.convert-apply-request",
        ),
        _action_card(
            "check_parameter_budget",
            "Check parameter budget",
            "Audit synced parameter bits and high-cost parameter types.",
            "low",
            "VRChat SDK",
            "0.7.2-beta",
            "read-only",
            None,
            "medium" if parameter_audit.get("summary", {}).get("flaggedParameterCount") else "unknown",
            "Parameter budget changes can affect OSC, face tracking, and menu behavior.",
            "Run optimization.parameter-budget-audit before any compression plan.",
            parameter_audit.get("parameters") or [],
        ),
        _action_card(
            "plan_mesh_simplification",
            "Plan mesh simplification",
            "List Meshia candidates while excluding body, face, eyes, mouth, hands, and high-expression meshes.",
            "high",
            "Meshia Mesh Simplification",
            "0.8.1-beta",
            "plan-only",
            meshia_plan.get("blockedReason"),
            "medium" if mesh_audit.get("summary", {}).get("lowRiskCandidateCount") else "unknown",
            "Triangle reduction has high visual and weighting risk, so default planning is conservative.",
            "Run optimization.mesh.triangle-audit, then optimization.meshia.simplify-plan.",
            meshia_plan.get("candidates") or [],
            "optimization.meshia.simplify-apply-request",
        ),
        _action_card(
            "check_vrcfury_compatibility",
            "Check VRCFury compatibility",
            "Report VRCFury interactions with MA, AAO, MA2BT-Pro, WD behavior, and parameter compression.",
            "high",
            "VRCFury",
            "0.7.2-beta",
            "read-only",
            None,
            "risk-reduction",
            "VRCFury can perform its own build-time controller and parameter transformations.",
            "Run optimization.vrcfury.compatibility-report before optimizer apply planning.",
            vrcfury_report.get("possibleConflicts") or [],
            "optimization.vrcfury.parameter-compressor-apply-request",
        ),
        _action_card(
            "run_performance_tools_report",
            "Run performance tools report",
            "Call the read-only VRC Avatar Performance Tools VRAM/mesh calculator when installed.",
            "low",
            "VRC Avatar Performance Tools",
            "0.8.1-beta",
            "read-only",
            None if performance_tools_report.get("present") else "VRC Avatar Performance Tools is not detected.",
            "risk-reduction",
            "Thry's tool provides an independent editor-side VRAM/mesh reference for optimization planning.",
            "Run vrcforge_scan_thry_avatar_performance or optimization.performance-tools.report.",
            [performance_tools_report],
        ),
        _action_card(
            "prepare_quest_event_light",
            "Prepare Quest/Event-light version",
            "Use target profile weights to plan one conservative step at a time.",
            "medium",
            "VRCForge planner",
            "0.9.0-beta",
            "plan-only",
            None,
            "profile-driven",
            f"Current target is {profile.get('label')}; VRCForge should recommend one step at a time.",
            "Resolve target profile, then run baseline and dependency doctor.",
            [profile],
        ),
    ]
    return cards


def build_top_offenders(
    baseline: dict[str, Any],
    texture_audit: dict[str, Any],
    material_audit: dict[str, Any],
    mesh_audit: dict[str, Any],
    parameter_audit: dict[str, Any],
) -> list[dict[str, Any]]:
    offenders = []
    texture_summary = texture_audit.get("summary") or {}
    if texture_summary.get("largeTextureCount"):
        offenders.append({"id": "texture_vram", "label": "Large textures", "severity": "warning", "count": texture_summary.get("largeTextureCount")})
    material_summary = material_audit.get("summary") or {}
    if material_summary.get("atlasGroupCandidateCount"):
        offenders.append({"id": "material_slots", "label": "Material slot candidates", "severity": "suggestion", "count": material_summary.get("atlasGroupCandidateCount")})
    mesh_summary = mesh_audit.get("summary") or {}
    if mesh_summary.get("knownTriangleCount"):
        offenders.append({"id": "triangles", "label": "Triangle budget", "severity": "info", "count": mesh_summary.get("knownTriangleCount")})
    parameter_summary = parameter_audit.get("summary") or {}
    if parameter_summary.get("flaggedParameterCount"):
        offenders.append({"id": "parameter_budget", "label": "Parameter budget flags", "severity": "warning", "count": parameter_summary.get("flaggedParameterCount")})
    metrics = baseline.get("metrics") or {}
    if not offenders and any(value is not None for value in metrics.values()):
        offenders.append({"id": "baseline", "label": "Baseline captured", "severity": "info", "count": 1})
    if not offenders:
        offenders.append({"id": "scanner_coverage", "label": "Scanner coverage incomplete", "severity": "info", "count": 0})
    return offenders[:8]


def optimization_rules() -> dict[str, Any]:
    return {
        "releaseScope": "0.8.1-beta stable optimization skill surfaces",
        "readOnly": True,
        "planOnly": True,
        "noProjectWrites": True,
        "noDirectOptimizerApply": True,
        "noOneClickAllOptimizers": True,
        "noAutomaticPackageInstall": True,
        "futureApplyRequires": ["preview", "approval", "checkpoint", "apply", "validation", "rollback"],
        "externalAgentsMay": ["scan", "audit", "plan", "request future supervised writes"],
        "externalAgentsMustNot": ["direct apply", "raw Unity writes", "raw Roslyn full-auto", "read private asset binaries into model context"],
    }


def _coerce_project_path(params: dict[str, Any]) -> Path | None:
    raw = str(params.get("project_path") or params.get("projectPath") or "").strip()
    if not raw:
        return None
    try:
        return Path(raw).expanduser()
    except (OSError, ValueError):
        return None


def _read_project_package_facts(project_path: Path | None) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "projectReadable": False,
        "manifest": {},
        "manifestDependencies": {},
        "lockDependencies": {},
        "vpmDependencies": {},
        "packageJson": {},
        "legacySignals": set(),
        "sourceSummary": {"manifest": False, "packagesLock": False, "vpmManifest": False, "packageFolders": 0},
    }
    if not project_path:
        return facts
    packages_dir = project_path / "Packages"
    assets_dir = project_path / "Assets"
    facts["projectReadable"] = packages_dir.is_dir()
    manifest = _read_json(packages_dir / "manifest.json")
    if isinstance(manifest, dict):
        facts["manifest"] = manifest
        facts["manifestDependencies"] = manifest.get("dependencies") if isinstance(manifest.get("dependencies"), dict) else {}
        facts["sourceSummary"]["manifest"] = True
    lock = _read_json(packages_dir / "packages-lock.json")
    if isinstance(lock, dict):
        facts["lockDependencies"] = lock.get("dependencies") if isinstance(lock.get("dependencies"), dict) else {}
        facts["sourceSummary"]["packagesLock"] = True
    vpm = _read_json(packages_dir / "vpm-manifest.json")
    if isinstance(vpm, dict):
        facts["vpmDependencies"] = vpm.get("dependencies") if isinstance(vpm.get("dependencies"), dict) else {}
        facts["sourceSummary"]["vpmManifest"] = True
    package_json: dict[str, dict[str, Any]] = {}
    if packages_dir.is_dir():
        for definition in OPTIMIZER_DEPENDENCIES:
            for package_id in definition.get("packageIds") or []:
                data = _read_json(packages_dir / package_id / "package.json")
                if isinstance(data, dict):
                    package_json[package_id] = data
    facts["packageJson"] = package_json
    facts["sourceSummary"]["packageFolders"] = len(package_json)
    legacy_signals: set[str] = set()
    for signal, relative in {
        "vrcfury": Path("VRCFury"),
        "textrans_tool": Path("TexTransTool"),
        "vrc_avatar_performance_tools": Path("Thry") / "Avatar",
    }.items():
        if assets_dir.joinpath(relative).exists():
            legacy_signals.add(signal)
    facts["legacySignals"] = legacy_signals
    return facts


def _detect_dependency(definition: dict[str, Any], facts: dict[str, Any]) -> dict[str, Any]:
    package_ids = list(definition.get("packageIds") or [])
    manifest_deps = facts.get("manifestDependencies") if isinstance(facts.get("manifestDependencies"), dict) else {}
    lock_deps = facts.get("lockDependencies") if isinstance(facts.get("lockDependencies"), dict) else {}
    vpm_deps = facts.get("vpmDependencies") if isinstance(facts.get("vpmDependencies"), dict) else {}
    package_json = facts.get("packageJson") if isinstance(facts.get("packageJson"), dict) else {}
    matched_id = ""
    source = ""
    version = ""
    wanted_version = ""
    for package_id in package_ids:
        folder_data = package_json.get(package_id)
        if isinstance(folder_data, dict):
            matched_id = package_id
            source = "package-folder"
            version = str(folder_data.get("version") or "")
            break
        lock_data = lock_deps.get(package_id)
        if isinstance(lock_data, dict):
            matched_id = package_id
            source = "packages-lock"
            version = str(lock_data.get("version") or "")
            break
        if package_id in manifest_deps:
            matched_id = package_id
            source = "manifest"
            raw = manifest_deps.get(package_id)
            version = str(raw if isinstance(raw, str) else "")
            break
    if not matched_id:
        for package_id in package_ids:
            raw = vpm_deps.get(package_id)
            if raw is not None:
                matched_id = package_id
                source = "vpm-manifest"
                wanted_version = _extract_version(raw)
                break
    legacy = definition.get("id") in facts.get("legacySignals", set())
    if source in {"package-folder", "packages-lock", "manifest"}:
        status = "installed"
    elif source == "vpm-manifest" or legacy:
        status = "unknown"
    else:
        status = "missing"
    return {
        "id": definition.get("id"),
        "label": definition.get("label"),
        "status": status,
        "installed": status == "installed",
        "packageIds": package_ids,
        "matchedPackageId": matched_id,
        "version": version or wanted_version or None,
        "wantedVersion": wanted_version or None,
        "source": source or ("legacy-assets" if legacy else "not-detected"),
        "recommendedRole": definition.get("recommendedRole"),
        "riskLevel": definition.get("riskLevel"),
        "docsLink": definition.get("docsLink"),
        "installMethod": {
            "kind": "vpm",
            "repository": definition.get("vpmRepository"),
            "automatic": False,
            "supervisedRequestSupported": True,
        },
        "componentSignals": definition.get("componentSignals") or [],
    }


def _read_json(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None


def _extract_version(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in ("version", "lockedVersion", "requestedVersion"):
            value = raw.get(key)
            if value:
                return str(value)
    return ""


def _reported_source_failure(source_name: str, source: Any) -> dict[str, Any] | None:
    if not isinstance(source, dict):
        return None
    for value in (source, source.get("payload")):
        if not isinstance(value, dict):
            continue
        if value.get("ok") is False or value.get("success") is False or str(value.get("status") or "").lower() in {"failed", "error"}:
            return {
                "code": "optimization_source_failed", "source": source_name,
                "message": str(value.get("error") or value.get("message") or "Required scanner failed."),
            }
    return None


def _validation_sources(validation: dict[str, Any]) -> dict[str, Any]:
    sources = validation.get("sources")
    return sources if isinstance(sources, dict) else {}


def _source_payload(sources: dict[str, Any], name: str) -> dict[str, Any]:
    source = sources.get(name)
    if isinstance(source, dict):
        payload = source.get("payload")
        if isinstance(payload, dict):
            return payload
        summary = source.get("summary")
        if isinstance(summary, dict):
            return summary
    return {}


def _required_material_source_failure(sources: dict[str, Any]) -> dict[str, Any] | None:
    source = sources.get("materials")
    if not isinstance(source, dict):
        return {"code": "materials_source_missing", "message": "Materials inventory source is missing."}

    def failure_from(value: Any, location: str) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            return None
        failed = value.get("ok") is False or value.get("success") is False or str(value.get("status") or "").lower() in {"failed", "error"}
        if not failed:
            return None
        code = value.get("code") or value.get("errorCode") or value.get("error_type") or "materials_source_failed"
        message = value.get("error") or value.get("message") or value.get("summary") or f"Materials inventory source failed at {location}."
        return {"code": str(code), "message": str(message), "location": location}

    direct = failure_from(source, "materials")
    if direct:
        return direct
    payload = source.get("payload")
    nested = failure_from(payload, "materials.payload")
    if nested:
        return nested
    if isinstance(payload, dict):
        for key in ("inventory", "materialInventory", "data"):
            nested = failure_from(payload.get(key), f"materials.payload.{key}")
            if nested:
                return nested
    return None


def _merged_parameter_usage(parameters: dict[str, Any]) -> dict[str, Any]:
    merged = parameters.get("mergedParameterUsage")
    if not isinstance(merged, dict) or merged.get("available") is not True:
        return {}
    return merged


def _validation_proof_ready(validation: dict[str, Any]) -> bool:
    sources = _validation_sources(validation)
    return bool(sources) and all(
        isinstance(source, dict) and source.get("ok") is True
        and _reported_source_failure(name, source) is None
        for name, source in sources.items()
    )


def _scanner_statuses(validation: dict[str, Any]) -> list[dict[str, Any]]:
    statuses = []
    for name, source in _validation_sources(validation).items():
        if isinstance(source, dict):
            statuses.append({"id": name, "ok": bool(source.get("ok")), "status": _validation_source_status(source), "error": source.get("error")})
    return statuses


def _validation_source_status(source: Any) -> str:
    if not isinstance(source, dict):
        return "unavailable"
    if source.get("ok"):
        return "ok"
    error = str(source.get("error") or "").lower()
    if "timeout" in error or "timed out" in error:
        return "timeout"
    if "avatarperformancestats" in error or "performance stats" in error or "sdk type" in error:
        return "missing_sdk_type"
    if "compile" in error or "compilation" in error:
        return "package_compile_blocked"
    if "unsupported" in error or "version" in error:
        return "unsupported_sdk_version"
    return "unavailable"


def _performance_headline(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "rank": _first_text(payload, ("rank", "performanceRank", "overallRank", "rating")) or "unknown",
        "triangleCount": _first_numeric(payload, ("triangleCount", "triangles", "polygonCount", "polygons")),
        "materialSlots": _first_numeric(payload, ("materialSlotCount", "slotCount", "materialCount")),
        "textureMemoryBytes": _first_numeric(payload, ("textureMemoryBytes", "vramBytes", "totalTextureBytes")),
    }


def _walk_dicts(value: Any):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_dicts(child)


def _first_numeric(value: Any, names: tuple[str, ...]) -> int | float | None:
    wanted = {_normalize_key(name) for name in names}
    for entry in _walk_dicts(value):
        for key, raw in entry.items():
            if _normalize_key(str(key)) not in wanted:
                continue
            if isinstance(raw, bool):
                continue
            if isinstance(raw, (int, float)):
                return raw
            if isinstance(raw, list):
                return len(raw)
            if isinstance(raw, str):
                match = re.search(r"-?\d+(?:\.\d+)?", raw.replace(",", ""))
                if match:
                    number = float(match.group(0))
                    return int(number) if number.is_integer() else number
    return None


def _first_size_bytes(value: Any, names: tuple[str, ...]) -> int | None:
    wanted = {_normalize_key(name) for name in names}
    for entry in _walk_dicts(value):
        for key, raw in entry.items():
            if _normalize_key(str(key)) not in wanted:
                continue
            parsed = _coerce_size_bytes(raw, str(key))
            if parsed is not None:
                return parsed
    return None


def _coerce_size_bytes(raw: Any, key: str = "") -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    key_lower = key.lower()
    if isinstance(raw, (int, float)):
        value = float(raw)
        if "gb" in key_lower:
            value *= 1024 * MEGABYTE
        elif "mb" in key_lower or "mib" in key_lower:
            value *= MEGABYTE
        elif "kb" in key_lower or "kib" in key_lower:
            value *= 1024
        return int(value)
    if isinstance(raw, str):
        text = raw.strip().lower().replace(",", "")
        match = re.search(r"(-?\d+(?:\.\d+)?)\s*(gib|gb|mib|mb|kib|kb|bytes|byte|b)?", text)
        if not match:
            return None
        value = float(match.group(1))
        unit = match.group(2) or ("mb" if "mb" in key_lower else "b")
        if unit in {"gib", "gb"}:
            value *= 1024 * MEGABYTE
        elif unit in {"mib", "mb"}:
            value *= MEGABYTE
        elif unit in {"kib", "kb"}:
            value *= 1024
        return int(value)
    return None


def _first_text(value: Any, names: tuple[str, ...]) -> str | None:
    wanted = {_normalize_key(name) for name in names}
    for entry in _walk_dicts(value):
        for key, raw in entry.items():
            if _normalize_key(str(key)) in wanted and raw is not None:
                if isinstance(raw, (str, int, float)):
                    text = str(raw).strip()
                    if text:
                        return text
    return None


def _direct_text(entry: dict[str, Any], names: tuple[str, ...]) -> str | None:
    wanted = {_normalize_key(name) for name in names}
    for key, raw in entry.items():
        if _normalize_key(str(key)) in wanted and raw is not None:
            text = str(raw).strip()
            if text:
                return text
    return None


def _direct_numeric(entry: dict[str, Any], names: tuple[str, ...]) -> int | float | None:
    wanted = {_normalize_key(name) for name in names}
    for key, raw in entry.items():
        if _normalize_key(str(key)) not in wanted or isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return raw
        if isinstance(raw, str):
            match = re.search(r"-?\d+(?:\.\d+)?", raw.replace(",", ""))
            if match:
                number = float(match.group(0))
                return int(number) if number.is_integer() else number
    return None


def _direct_bool(entry: dict[str, Any], names: tuple[str, ...]) -> bool | None:
    wanted = {_normalize_key(name) for name in names}
    for key, raw in entry.items():
        if _normalize_key(str(key)) not in wanted:
            continue
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, (int, float)):
            return bool(raw)
        if isinstance(raw, str):
            text = raw.strip().lower()
            if text in {"true", "yes", "1", "on"}:
                return True
            if text in {"false", "no", "0", "off"}:
                return False
    return None


def _dict_list(payload: dict[str, Any], keys: tuple[str, ...]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    wanted = {_normalize_key(key) for key in keys}
    for entry in _walk_dicts(payload):
        for key, raw in entry.items():
            if _normalize_key(str(key)) not in wanted:
                continue
            for item in _coerce_list(raw):
                if isinstance(item, dict):
                    result.append(item)
    return result


def _sum_direct_numeric(payload: dict[str, Any], names: tuple[str, ...]) -> int | float | None:
    total: int | float = 0
    found = False
    for entry in _walk_dicts(payload):
        value = _direct_numeric(entry, names)
        if value is None:
            continue
        total += value
        found = True
    return total if found else None


def _component_type_count(payload: dict[str, Any], tokens: tuple[str, ...]) -> int | None:
    count = 0
    found = False
    normalized_tokens = tuple(token.replace(" ", "").lower() for token in tokens)
    for entry in _walk_dicts(payload):
        raw = entry.get("component_types")
        if raw is None:
            raw = entry.get("componentTypes")
        components = _coerce_list(raw)
        if not components:
            continue
        found = True
        joined = " ".join(str(item).replace(" ", "").lower() for item in components)
        if any(token in joined for token in normalized_tokens):
            count += 1
    return count if found else None


def _estimate_basic_mesh_count(payload: dict[str, Any]) -> int | None:
    renderer_total = _sum_direct_numeric(payload, ("renderer_count", "rendererCount"))
    skinned = _sum_direct_numeric(payload, ("skinned_renderer_count", "skinnedRendererCount"))
    if renderer_total is None:
        return _component_type_count(payload, ("meshrenderer", "mesh renderer"))
    return max(0, int(renderer_total) - int(skinned or 0))


def _detect_mesh_read_write_disabled(*payloads: dict[str, Any]) -> bool | None:
    saw_payload = False
    for payload in payloads:
        if not payload:
            continue
        saw_payload = True
        text = json.dumps(payload, ensure_ascii=False, default=str).lower()
        if "mesh read/write disabled" in text or "mesh readwrite disabled" in text or "read/write disabled" in text:
            return True
    return None if saw_payload else None


def _physbone_metric_row(
    metric_id: str,
    label: str,
    value: int | float | None,
    limit_key: str,
    *,
    platform: str = "pc",
) -> dict[str, Any]:
    limits = UPLOAD_GATE_LIMITS["android"]["mobileComponentLimits"] if platform == "android" else PERFORMANCE_REVIEW_LIMITS["pc"]
    limit = limits.get(limit_key)
    if value is None or limit is None:
        status = "unknown"
    elif value > limit:
        status = "offender" if platform == "pc" else "review"
    else:
        status = "pass"
    return {
        "id": metric_id,
        "label": label,
        "platform": platform,
        "value": value,
        "limit": limit,
        "status": status,
        "message": _limit_message(label, value, limit or 0, "count", status, "performance_rank_offender"),
    }


def _hidden_body_candidate(name: str, source: str) -> dict[str, Any]:
    label = _safe_asset_label(name)
    lower = label.lower()
    risk = "high"
    if any(token in lower for token in ("inner", "under", "basebody", "base_body", "covered")):
        risk = "medium"
    return {
        "objectPath": label,
        "source": source,
        "risk": risk,
        "status": "blocked_until_visual_evidence",
        "reason": "Body/skin geometry removal can cause clipping, expression, or outfit-state regressions.",
    }


def _parameter_regression_risk_flags(parameter_name: str, control_type: str, usage: dict[str, Any]) -> list[str]:
    text = f"{parameter_name} {control_type}".lower()
    flags = []
    if any(token in text for token in ("puppet", "axis", "joystick", "radial")):
        flags.append("puppet_or_continuous_control")
    if any(token in text for token in ("osc", "face", "tracking", "vrcft", "eye")):
        flags.append("osc_or_face_tracking")
    if usage.get("conditionCount"):
        flags.append("fx_condition")
    if usage.get("menuControlCount"):
        flags.append("menu_control")
    if not flags:
        flags.append("manual_review")
    return flags


def _parameter_expected_probe(control_type: str) -> str:
    lowered = str(control_type or "").lower()
    if "puppet" in lowered or "axis" in lowered or "radial" in lowered:
        return "Exercise the full continuous control range and verify matching animator/material response before and after."
    if "toggle" in lowered or "button" in lowered:
        return "Toggle the control on/off and verify the same object/material/animator state before and after."
    if "sub" in lowered:
        return "Open the submenu and verify child controls still resolve to the same parameters before and after."
    return "Drive the control value and compare visible behavior plus FX state before and after."


def _limit_check(
    check_id: str,
    label: str,
    value: int | float | None,
    limit: int | float,
    unit: str,
    category: str,
    source: str,
) -> dict[str, Any]:
    if value is None:
        status = "unknown"
    elif category == "hard_upload_blocker":
        status = "blocker" if value > limit else "pass"
    else:
        status = "offender" if value > limit else "pass"
    return {
        "id": check_id,
        "label": label,
        "value": value,
        "limit": limit,
        "unit": unit,
        "status": status,
        "category": category,
        "source": source,
        "message": _limit_message(label, value, limit, unit, status, category),
    }


def _limit_message(label: str, value: int | float | None, limit: int | float, unit: str, status: str, category: str) -> str:
    if status == "unknown":
        return f"{label} was not reported by the available scanner source."
    if status == "pass":
        return f"{label} is within the current VRCForge reference limit."
    if category == "hard_upload_blocker":
        return f"{label} exceeds the upload hard gate limit."
    return f"{label} exceeds the current performance-rank review threshold."


def _parameter_entries(parameters: dict[str, Any]) -> list[dict[str, Any]]:
    raw_items = _dict_list(parameters, ("parameterNames", "parameters", "items"))
    if not raw_items:
        raw_items = [
            entry
            for entry in _walk_dicts(parameters)
            if isinstance(entry, dict) and _direct_text(entry, ("parameterName", "name", "param"))
        ]
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_items:
        name = _direct_text(item, ("parameterName", "name", "param"))
        if not name or name in seen:
            continue
        seen.add(name)
        value_type = _normalize_parameter_type(_direct_text(item, ("valueType", "type", "parameterType")))
        explicit_bits = _direct_numeric(item, ("bits", "cost", "syncedBits", "bitCost", "bitUsage"))
        network_synced = _direct_bool(item, ("networkSynced", "synced", "wantSynced"))
        if network_synced is None:
            network_synced = explicit_bits is not None
        bits = _parameter_bit_cost(value_type, network_synced, explicit_bits)
        entries.append(
            {
                "name": name[:120],
                "type": value_type,
                "networkSynced": network_synced,
                "saved": _direct_bool(item, ("saved",)),
                "defaultValue": _direct_numeric(item, ("defaultValue", "default", "value")),
                "syncedBits": bits,
                "flags": _parameter_flags(name, value_type),
                "animatorOnly": _direct_bool(item, ("animatorOnly", "isAnimatorOnly")),
                "hidden": _direct_bool(item, ("hidden", "isHidden")),
                "plugin": _direct_text(item, ("plugin", "provider")),
                "sourcePath": _direct_text(item, ("sourcePath", "componentPath")),
                "sourceComponentType": _direct_text(item, ("sourceComponentType", "componentType")),
            }
        )
    return entries


def _normalize_parameter_type(value: str | None) -> str:
    text = str(value or "").strip().lower()
    if "bool" in text:
        return "Bool"
    if "float" in text:
        return "Float"
    if "int" in text or "integer" in text:
        return "Int"
    return "unknown"


def _parameter_bit_cost(value_type: str, network_synced: bool | None, explicit_bits: int | float | None) -> int:
    if network_synced is False:
        return 0
    if explicit_bits is not None:
        return int(explicit_bits)
    if value_type == "Bool":
        return 1
    if value_type in {"Int", "Float"}:
        return 8
    return 0


def _parameter_flags(name: str, value_type: str) -> list[str]:
    flags = []
    if _is_osc_or_face_tracking_parameter(name):
        flags.append("OSC/face tracking risk")
    lower = name.lower()
    if any(token in lower for token in ("puppet", "axis", "joystick", "radial")):
        flags.append("puppet risk")
    if value_type == "Float":
        flags.append("continuous float review")
    return flags


def _parameter_usage_bucket(name: str) -> dict[str, Any]:
    return {
        "parameterName": name,
        "expressionDeclared": False,
        "animatorDeclared": False,
        "animatorType": "unknown",
        "usedByCondition": False,
        "conditionCount": 0,
        "conditionModes": set(),
        "menuControlCount": 0,
        "menuControlTypes": set(),
    }


def _parameter_usage_class(row: dict[str, Any]) -> str:
    if row.get("usedByCondition") and row.get("menuControlCount"):
        return "menu_and_animator"
    if row.get("usedByCondition"):
        return "animator_only"
    if row.get("menuControlCount"):
        return "menu_only"
    if row.get("expressionDeclared"):
        return "declared_only"
    return "unknown"


def _duplicate_parameter_keys(parameters: list[dict[str, Any]]) -> set[str]:
    seen: dict[str, int] = {}
    for parameter in parameters:
        key = re.sub(r"[^a-z0-9]+", "", str(parameter.get("name") or "").lower())
        if not key:
            continue
        seen[key] = seen.get(key, 0) + 1
    return {key for key, count in seen.items() if count > 1}


def _classify_parameter_compressibility(
    parameter: dict[str, Any],
    menu_counts: dict[str, int],
    usage_map: dict[str, dict[str, Any]],
    duplicate_names: set[str],
) -> tuple[str, str]:
    name = str(parameter.get("name") or "")
    lower = name.lower()
    value_type = str(parameter.get("type") or "unknown")
    usage = usage_map.get(name) or {}
    key = re.sub(r"[^a-z0-9]+", "", lower)
    if _is_osc_or_face_tracking_parameter(name):
        return "danger_osc_or_face_tracking", "OSC, face tracking, and eye tracking parameters are excluded from automatic compression."
    if any(token in lower for token in ("puppet", "axis", "joystick", "radial")) or "puppet" in " ".join(usage.get("menuControlTypes") or []).lower():
        return "danger_puppet", "Puppet and axis-style controls can be continuous behavior and are excluded."
    if value_type == "Float":
        return "danger_continuous_float", "Float parameters may drive continuous real-time behavior."
    if key in duplicate_names:
        return "duplicate_candidate", "Name-normalized duplicate candidate; needs manual behavior review."
    if not usage.get("usedByCondition") and not usage.get("menuControlCount"):
        return "unused_candidate", "No menu control or FX condition evidence was found."
    if value_type == "Bool" and any(token in lower for token in ("toggle", "show", "hide", "enable", "cloth", "outfit", "wardrobe")):
        return "safe_to_pack", "Bool toggle group candidate; only safe after behavior regression."
    if value_type == "Bool":
        return "already_optimal_bool", "Bool already uses one synced bit."
    if value_type == "Int" and menu_counts.get(name, 0) > 1:
        return "safe_to_int_exclusive", "Int parameter with multiple menu controls may already represent an exclusive group."
    return "unknown_do_not_touch", "Insufficient evidence for safe compression."


def _is_osc_or_face_tracking_parameter(name: str) -> bool:
    lower = str(name or "").strip().lower()
    if lower.startswith(("ft/", "osc/", "vrcft/")):
        return True
    if lower in {
        "eyetrackingactive",
        "liptrackingactive",
        "eyedilationenable",
        "visemesenable",
        "facialexpressionsdisabled",
    }:
        return True
    return any(token in lower for token in ("osc", "face", "tracking", "vrcft", "eye"))


def _normalize_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _safe_asset_label(value: str) -> str:
    text = str(value or "").replace("\\", "/").strip()
    if not text:
        return ""
    if "/Assets/" in text:
        text = "Assets/" + text.split("/Assets/", 1)[1]
    parts = [part for part in text.split("/") if part]
    return "/".join(parts[-4:])[:180] if parts else text[:180]


def _looks_like_texture_name(value: str) -> bool:
    return bool(re.search(r"\.(png|jpg|jpeg|tga|psd|exr|hdr|asset)$", value.lower())) or any(
        token in value.lower() for token in ("texture", "tex_", "_tex", "normal", "mask", "matcap")
    )


def classify_texture_role(name: str) -> str:
    text = name.lower()
    for role, tokens in {
        "normal": ("normal", "_nrm", "_n."),
        "mask": ("mask", "rough", "metal", "smooth", "ao"),
        "emission": ("emission", "emit", "_emi"),
        "matcap": ("matcap", "cap"),
        "hair": ("hair", "bang", "twin"),
        "skin": ("skin", "body", "face"),
        "clothing": ("cloth", "dress", "shirt", "pants", "skirt", "outfit", "swimsuit"),
        "accessory": ("acc", "accessory", "hat", "glasses", "ribbon", "shoe"),
        "base color": ("base", "albedo", "diffuse", "color", "maintex"),
    }.items():
        if any(token in text for token in tokens):
            return role
    return "unknown"


def _is_large_texture(width: int | float | None, height: int | float | None, bytes_value: int | float | None) -> bool:
    if bytes_value is not None and bytes_value >= 16 * 1024 * 1024:
        return True
    if width is not None and height is not None and max(width, height) >= 2048:
        return True
    return False


def _texture_duplicate_key(name: str) -> str:
    return re.sub(r"([_-]?\d{3,4}x\d{3,4}|copy|duplicate|\s+)", "", Path(name.replace("\\", "/")).stem.lower())


def _duplicate_groups(textures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for texture in textures:
        key = str(texture.get("duplicateKey") or "")
        if key:
            groups.setdefault(key, []).append(texture)
    return [{"key": key, "count": len(items), "textures": [item.get("name") for item in items[:8]]} for key, items in groups.items() if len(items) > 1]


def _coerce_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, tuple):
        return list(value)
    return []


def material_flags(text: str) -> list[str]:
    lower = text.lower()
    flags = []
    for label, tokens in {
        "transparent/glass": ("transparent", "alpha", "glass", "cutout"),
        "emission": ("emission", "emit", "glow"),
        "skin": ("skin", "body", "face"),
        "hair": ("hair", "bang"),
        "special shader": ("poiyomi", "liltoon", "arktoon", "toon"),
    }.items():
        if any(token in lower for token in tokens):
            flags.append(label)
    return flags


def classify_mesh_risk(label: str, entry: dict[str, Any]) -> str:
    text = f"{label} {' '.join(str(v) for v in entry.values() if isinstance(v, (str, int, float)))}".lower()
    if any(token in text for token in ("face", "head", "eye", "mouth", "hand")):
        return "face"
    if any(token in text for token in ("body", "skin")):
        return "body"
    if any(token in text for token in ("blendshape", "blend shape", "expression")):
        return "high-blendshape mesh"
    if "hair" in text:
        return "hair"
    if any(token in text for token in ("cloth", "dress", "shirt", "pants", "skirt", "outfit")):
        return "clothing"
    if any(token in text for token in ("accessory", "hat", "ribbon", "glasses", "shoe", "acc")):
        return "low-risk accessory"
    return "unknown"


def _unique_by(items: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    seen = set()
    out = []
    for item in items:
        value = str(item.get(key) or "")
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(item)
    return out


def _dependency_by_id(dependency_doctor: dict[str, Any], dependency_id: str) -> dict[str, Any]:
    for item in dependency_doctor.get("dependencies") or []:
        if item.get("id") == dependency_id:
            return item
    return {"id": dependency_id, "status": "missing", "installed": False}


def _estimated_texture_benefit(texture_audit: dict[str, Any], risk: str) -> str:
    large_count = int(texture_audit.get("summary", {}).get("largeTextureCount") or 0)
    if risk == "low":
        return "low" if large_count else "unknown"
    if large_count >= 3:
        return "high"
    if large_count:
        return "medium"
    return "unknown"


def _dedupe_labels(labels: list[str]) -> list[str]:
    out = []
    seen = set()
    for label in labels:
        text = str(label or "").strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


def _classify_ma_layer(name: str) -> str:
    lower = name.lower()
    if "toggle" in lower:
        return "Object Toggle"
    if "material" in lower:
        return "Material Setter"
    if "shape" in lower or "blend" in lower:
        return "Shape Changer"
    return "MA Responsive layer"


def _ma2bt_skip_recommendation(reason: str) -> str:
    lower = reason.lower()
    if "already" in lower:
        return "Keep the layer as-is; it already appears converted or generated."
    if "manual review" in lower or "unsafe" in lower:
        return "Inspect the FX layer and only request MA2BT after behavior regression evidence exists."
    if "unknown" in lower:
        return "Refresh the FX animator scan and verify Modular Avatar metadata before planning conversion."
    return "Review this skipped layer before enabling any MA2BT request."


def _action_card(
    card_id: str,
    title: str,
    description: str,
    risk: str,
    dependency: str,
    version_stage: str,
    level: str,
    blocked_reason: str | None,
    expected_benefit: str,
    why: str,
    next_action: str,
    affected: list[Any],
    request_tool: str = "",
) -> dict[str, Any]:
    return {
        "id": card_id,
        "title": title,
        "description": description,
        "riskLevel": risk,
        "dependency": dependency,
        "recommendedVersionStage": version_stage,
        "level": level,
        "enabled": not blocked_reason,
        "blockedReason": blocked_reason,
        "expectedBenefit": expected_benefit,
        "whyRecommended": why,
        "nextSafeAction": next_action,
        "requestTool": request_tool,
        "requestOnly": bool(request_tool),
        "affectedAssetsOrRenderers": affected[:12],
        "directApplyExposed": False,
    }
