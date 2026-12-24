"""Resolve an approved Unity write to its authoritative checkpoint scope."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from atomic_reference_rename import TOOL_NAME as ATOMIC_REFERENCE_RENAME_TOOL
from backend.common.values import ensure_dict
from backend.tools.contracts import AgentGatewayError, AgentWriteHandler
from backend.unity import (
    animation as unity_animation,
    approved_writes,
    checkpoint_io,
    editor as unity_editor,
    import_jobs as unity_import_jobs,
    scene as unity_scene,
)
from backend.unity.write_contract import VRCFORGE_UNITY_TOOL_REGISTRY
from backend.workspace.connection import build_agent_connection_request
from constraint_source_write import TOOL_NAME as CONSTRAINT_SOURCE_TOOL
from dashboard_api_models import ConnectionRequest
from material_shader_assignment import TOOL_NAME as MATERIAL_SHADER_ASSIGNMENT_TOOL
from material_texture_assignment import TOOL_NAME as MATERIAL_TEXTURE_ASSIGNMENT_TOOL
from material_variant_flatten import TOOL_NAME as MATERIAL_VARIANT_FLATTEN_TOOL
from parameter_bit_packing import TOOL_NAME as PARAMETER_BIT_PACKING_TOOL
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    prepared_evidence,
)
from renderer_material_slot_assignment import TOOL_NAME as RENDERER_MATERIAL_SLOT_TOOL
from scene_asset_duplicate import TOOL_NAME as SCENE_ASSET_DUPLICATE_TOOL
from scene_asset_save import TOOL_NAME as SAVE_NEW_SCENE_TOOL
from scene_asset_save_current import TOOL_NAME as SAVE_CURRENT_SCENE_TOOL
from scene_object_copy import (
    DUPLICATE_TOOL_NAME as DUPLICATE_SCENE_OBJECT_TOOL,
    PREFAB_TOOL_NAME as SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
)
from stage1_atomic_writes import (
    SCENE_SAVE_TOOL,
    SCENE_TRANSITION_TOOL,
    TEXTURE_PATCH_TOOL,
    USER_ADJUSTMENT_HANDOFF_TOOL,
)
from unity_asset_move import TOOL_NAME as ASSET_MOVE_CORE_TOOL, prepare_asset_move_checkpoint
from unity_execution_plans_scene import (
    build_ensure_animator_state_request,
    build_ensure_expression_menu_control_request,
    build_ensure_expression_parameter_request,
    build_save_asset_core_arguments,
    build_scene_execution_plan,
    scene_object_selector_matches,
)
from unity_execution_plans_tuning import build_tuning_execution_plan
from unity_execution_plans_workflows import (
    WORKFLOW_EXECUTION_PLAN_TARGETS,
    build_workflow_execution_plan,
)
from user_unity_tool_gateway import execution_plan as user_tool_execution_plan
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


lookup_write_handler: Callable[[str], AgentWriteHandler | None]
load_dashboard_settings: Callable[[ConnectionRequest], Settings]


def _checkpoint_targets_match_identity(left: dict[str, Any], right: dict[str, Any], scene_identity_matches: Any) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    if left.get("scope") != right.get("scope"):
        return False
    for group in ("project", "editor", "avatar", "object", "component"):
        if (left.get(group) or None) != (right.get(group) or None):
            return False
    return scene_identity_matches(left.get("scene"), right.get("scene"))


def _resolve_direct_scene_checkpoint_target(
    project_root: Path, request: dict[str, Any],
) -> dict[str, Any]:
    project_path = str(project_root)
    object_id = request.get("globalObjectId")
    if not object_id:
        path = request.get("gameObjectPath")
        owner = unity_scene.get_gameobject_sync({"projectPath": project_path, "gameObjectPath": path})
        if (owner.get("ok") is not True or owner.get("hierarchyPathCount") != 1
                or owner.get("gameObjectPath") != path
                or not owner.get("globalObjectId")):
            return {}
        object_id = owner["globalObjectId"]
    live = unity_editor.list_execution_targets_sync(
        {"projectPath": project_path, "scope": "object", "objectGlobalObjectId": object_id}
    )
    targets = live.get("targets")
    if (live.get("ok") is not True or not isinstance(targets, list) or len(targets) != 1
            or not isinstance(targets[0], dict)):
        return {}
    target = targets[0]
    if (target.get("schema") != "vrcforge.execution_target.v1"
            or target.get("scope") != "object"
            or target.get("ambiguous") is True
            or target.get("resolutionCandidateCount") != 1
            or ensure_dict(target.get("object")).get("globalObjectId") != object_id):
        return {}
    return target


def prepare_authoritative_unity_checkpoint_sync(
    project_root: Path,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    from execution_target import is_untitled_scene_identity, scene_identity_matches

    arguments = dict(arguments)
    checkpoint_target = arguments.pop("_checkpointTargetTool", "")
    approval_preview = arguments.pop("_checkpointApprovalPreview", None)
    from backend.unity import scene_authoring, udon

    if checkpoint_target in scene_authoring.NEW_ASSET_PATHS:
        return scene_authoring.prepare_new_asset_checkpoint(project_root, checkpoint_target, arguments)
    if checkpoint_target == scene_authoring.BAKE_START:
        # Unity chooses per-scene lightmap names and can replace an existing LightingData asset.
        return checkpoint_io.prepare_unity_checkpoint_sync(project_root)
    if checkpoint_target in udon.WRITES:
        return udon.checkpoint(project_root, arguments)
    if checkpoint_target == "vrcforge_save_asset":
        nested = arguments.get("arguments")
        if not isinstance(nested, dict):
            nested = arguments.get("params")
        nested = nested if isinstance(nested, dict) else {}
        try:
            save_arguments = build_save_asset_core_arguments(nested, preview=False)
        except (TypeError, ValueError) as exc:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": str(exc), "mutationStarted": False, "saved": False}
        return {"ok": True, "projectPath": str(project_root),
                "mode": "read_only_disk_snapshot",
                "archiveAssetPaths": [save_arguments["assetPath"]],
                "archiveScopeReason": "explicit_single_existing_asset_save"}
    if checkpoint_target == "vrcforge_set_model_import_settings":
        nested = arguments.get("arguments")
        nested = nested if isinstance(nested, dict) else arguments.get("params")
        nested = nested if isinstance(nested, dict) else {}
        asset_path = nested.get("modelAssetPath")
        if (not isinstance(asset_path, str) or not asset_path.startswith("Assets/")
                or "\\" in asset_path
                or any(part in {"", ".", ".."} for part in asset_path.split("/"))):
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved model importer preview did not establish one exact Assets model path.",
                    "mutationStarted": False, "saved": False}
        return {"ok": True, "projectPath": str(project_root),
                "mode": "read_only_disk_snapshot", "archiveAssetPaths": [asset_path],
                "archiveScopeReason": "single_model_importer_asset_and_meta_only"}
    if checkpoint_target in {"vrcforge_refresh_asset_database", "vrcforge_execute_unity_editor_menu", "vrcforge_apply_diagnostic_fix"}:
        # Package resolution may reinstall/remove packages and importer repair
        # may update metadata. Their existing conditional policy requires the
        # full project snapshot; no exact asset list can describe that scope.
        # Plain refresh/reimport is excluded by the registered checkpoint policy.
        return checkpoint_io.prepare_unity_checkpoint_sync(project_root)
    if checkpoint_target == "vrcforge_set_property":
        from unity_component_checkpoint import prepare_component_property_checkpoint

        return prepare_component_property_checkpoint(
            project_root, arguments, build_plan=build_scene_execution_plan,
            inspect_owner=unity_editor.read_component_property_sync,
            prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if checkpoint_target == "vrcforge_remap_skinned_mesh_bone":
        from unity_component_checkpoint import prepare_component_property_checkpoint

        calls = build_scene_execution_plan(checkpoint_target, arguments)
        request = calls[0][1] if len(calls) == 1 and calls[0][0] == "vrc_remap_skinned_mesh_bone" else {}
        component = ensure_dict(ensure_dict(arguments.get("executionTarget")).get("component"))
        component_type = component.get("type") or "UnityEngine.SkinnedMeshRenderer"
        owner_arguments = {**arguments, "componentType": component_type, "propertyPath": "bones"}
        owner_request = {**request, "componentType": component_type, "propertyPath": "bones"}
        # Remapping only persists this native Renderer property. Reuse the
        # existing read-only property-owner proof, without invoking its setter.
        return prepare_component_property_checkpoint(
            project_root, owner_arguments,
            build_plan=lambda _tool, _values: [("vrc_set_property", owner_request)],
            inspect_owner=unity_editor.read_component_property_sync,
            prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if checkpoint_target == "vrcforge_manage_expression_parameters":
        from unity_planned_checkpoint import prepare_planned_asset_checkpoint

        preview = ensure_dict(unity_animation.manage_expression_parameters_sync(arguments, preview=True))
        plan = ensure_dict(preview.get("plan"))
        if preview.get("ok") is not True or preview.get("preview") is not True:
            return {**preview, "ok": False, "blocking": True,
                    "error": preview.get("error") or "The parameter-management preview did not prove its asset owner.",
                    "mutationStarted": False, "saved": False}
        # Core resolves descriptor.expressionParameters; caller path hints do
        # not select the archive, and unrelated scene/assets stay out of it.
        return prepare_planned_asset_checkpoint(
            project_root, [plan.get("assetPath")], prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if checkpoint_target in {
        "vrcforge_ensure_expression_parameter",
        "vrcforge_ensure_expression_menu_control",
        "vrcforge_ensure_animator_state",
    }:
        from unity_planned_checkpoint import prepare_planned_asset_checkpoint

        primitive = {
            "vrcforge_ensure_expression_parameter": (
                build_ensure_expression_parameter_request, unity_animation.ensure_expression_parameter_sync,
                "ensure_expression_parameter",
            ),
            "vrcforge_ensure_expression_menu_control": (
                build_ensure_expression_menu_control_request, unity_animation.ensure_expression_menu_control_sync,
                "ensure_expression_menu_control",
            ),
            "vrcforge_ensure_animator_state": (
                build_ensure_animator_state_request, unity_animation.ensure_animator_state_sync,
                "ensure_animator_state",
            ),
        }[checkpoint_target]
        builder, preview_core, expected_action = primitive
        request = builder(arguments, True)
        plan_result = ensure_dict(preview_core({**arguments, **request}, preview=True))
        plan = ensure_dict(plan_result.get("plan"))
        paths = plan.get("checkpointAssetPaths")
        expected_paths = arguments.get("expectedCheckpointAssetPaths")
        if (plan_result.get("ok") is not True or plan_result.get("preview") is not True
                or plan.get("action") != expected_action
                or not isinstance(paths, list) or not paths
                or expected_paths != paths):
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved primitive plan did not reproduce its sealed checkpoint asset footprint.",
                    "mutationStarted": False, "saved": False}
        return prepare_planned_asset_checkpoint(
            project_root, paths, prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if checkpoint_target in {"vrcforge_create_wardrobe", "vrcforge_add_wardrobe_outfit"}:
        from unity_wardrobe_checkpoint import prepare_wardrobe_checkpoint

        return prepare_wardrobe_checkpoint(
            project_root, arguments, prepare=checkpoint_io.prepare_unity_checkpoint_sync,
            operation=checkpoint_target.removeprefix("vrcforge_"),
        )
    if checkpoint_target == "vrcforge_add_outfit":
        from unity_scene_workflow_checkpoint import prepare_add_outfit_checkpoint

        return prepare_add_outfit_checkpoint(
            project_root, arguments, discover=unity_editor.list_execution_targets_sync,
            prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if checkpoint_target in {"vrcforge_setup_outfit", "vrcforge_instantiate_prefab",
                             "vrcforge_unpack_prefab", "vrcforge_create_gameobject",
                             "vrcforge_set_gameobject_active", "vrcforge_set_gameobject_layer", "vrcforge_add_modular_avatar_component",
                             "vrcforge_create_component_feature", "vrcforge_rename_gameobject",
                             "vrcforge_reparent_gameobject", "vrcforge_delete_gameobject",
                             "vrcforge_duplicate_scene_object"}:
        from unity_scene_workflow_checkpoint import prepare_scene_workflow_checkpoint

        return prepare_scene_workflow_checkpoint(
            project_root, arguments, checkpoint_target=checkpoint_target,
            build_plan=((lambda _tool, values: approved_writes.build_unity_mcp_write_execution_plan(values))
                        if checkpoint_target == "vrcforge_create_component_feature"
                        else build_workflow_execution_plan if checkpoint_target in WORKFLOW_EXECUTION_PLAN_TARGETS
                        else build_scene_execution_plan),
            discover=unity_editor.list_execution_targets_sync, prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if checkpoint_target == "vrcforge_import_outfit_package":
        from unity_import_checkpoint import prepare_import_asset_checkpoint

        # The planner seals the code-bearing classification with the approval
        # evidence. A pathname-only footprint is insufficient for package
        # callbacks, so reject an incomplete/mismatched scope contract before
        # invoking the importer checkpoint helper. The helper owns the actual
        # full-project snapshot and must return its explicit scope receipt.
        try:
            import_evidence = prepared_evidence(arguments)
        except (TypeError, ValueError):
            import_evidence = None
        import_plan = import_evidence.get("plan") if isinstance(import_evidence, dict) else None
        risk_facts = import_plan.get("riskFacts") if isinstance(import_plan, dict) else None
        try:
            code_payload_count = int(risk_facts.get("codePayloadCount") or 0) if isinstance(risk_facts, dict) else 0
        except (TypeError, ValueError):
            code_payload_count = -1
        code_bearing = (
            code_payload_count > 0
            or isinstance(risk_facts, dict) and risk_facts.get("codeBearingPackage") is True
        )
        sealed_code_bearing_scope = (
            isinstance(risk_facts, dict)
            and risk_facts.get("codeBearingPackage") is True
            and risk_facts.get("fullProjectCheckpointRequired") is True
            and risk_facts.get("checkpointScope") == "full_project"
            and risk_facts.get("recommendedRiskLevel") == "high"
            and risk_facts.get("mediumEligible") is False
            and isinstance(risk_facts.get("reasonCodes"), list)
            and "code_bearing_package_requires_full_project_checkpoint"
            in (risk_facts.get("reasonCodes") or [])
        )
        sealed_embedded_scope = (isinstance(risk_facts, dict) and risk_facts.get("checkpointScope") == "embedded_package_additions"
                                 and risk_facts.get("recommendedRiskLevel") == "high")
        large_import = isinstance(risk_facts, dict) and int(risk_facts.get("estimatedCheckpointFileCount") or 0) > 4096
        if code_bearing and not (sealed_code_bearing_scope or sealed_embedded_scope or large_import):
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved code-bearing import did not seal a full-project checkpoint scope.",
                    "mutationStarted": False, "saved": False}
        prepared = prepare_import_asset_checkpoint(
            project_root, arguments, verify_project=unity_import_jobs._verify_prepared_import_project_identity,
            prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
        full_project_code_receipt = prepared.get("archiveScopeReason") == "code_bearing_package_full_project"
        if sealed_embedded_scope and prepared.get("ok") is True:
            if (prepared.get("archiveScopeReason") == "large_import_full_project"
                    or prepared.get("archiveScopeReason") == "embedded_package_additions" and prepared.get("assetFootprint")):
                return prepared
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "Embedded package additions require their exact created-file scope."}
        if full_project_code_receipt and not sealed_code_bearing_scope:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The sealed import plan predates code-bearing full-project scope classification; re-plan and approve it again.",
                    "mutationStarted": False, "saved": False}
        if code_bearing and prepared.get("ok") is True and not full_project_code_receipt and prepared.get("archiveScopeReason") != "large_import_full_project":
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The code-bearing import checkpoint did not return a full-project scope receipt.",
                    "mutationStarted": False, "saved": False}
        return prepared
    if checkpoint_target == "vrcforge_duplicate_project_asset":
        from unity_asset_copy_checkpoint import prepare_asset_copy_checkpoint

        return prepare_asset_copy_checkpoint(
            project_root, arguments,
            prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if (checkpoint_target == "vrcforge_move_asset"
            or str(arguments.get("toolName") or arguments.get("tool_name") or "") == ASSET_MOVE_CORE_TOOL):
        return prepare_asset_move_checkpoint(project_root, arguments, prepare=checkpoint_io.prepare_unity_checkpoint_sync)
    if checkpoint_target == "vrcforge_apply_blendshapes":
        from unity_blendshape_checkpoint import prepare_blendshape_checkpoint
        from mcp_tool_descriptor import identity_scope

        return prepare_blendshape_checkpoint(
            project_root, arguments, build_plan=lambda values: build_prepared_execution_plan(values),
            resolve_reference=lambda reference, **_kwargs: dict(reference),
            discover=unity_editor.list_execution_targets_sync,
            inspect_owner=unity_editor.read_component_property_sync,
            prepare=checkpoint_io.prepare_unity_checkpoint_sync,
            required_scope=identity_scope(checkpoint_target, write=True),
        )
    if checkpoint_target in {"vrcforge_add_component", "vrcforge_remove_component"}:
        # Only this native component's scene-only mutation is established here.
        # Arbitrary component callbacks can write assets and retain full archives.
        calls = build_scene_execution_plan(checkpoint_target, arguments)
        request = calls[0][1] if len(calls) == 1 else {}
        direct = arguments.get("executionTarget") is None
        canvas_group_only = request.get("componentType") == "UnityEngine.CanvasGroup"
        target = ensure_dict(arguments.get("executionTarget"))
        if direct:
            if not request.get("componentType") or not (request.get("gameObjectPath") or arguments.get("globalObjectId") or arguments.get("global_object_id")):
                return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                        "error": "The approved component write did not establish a component selector."}
            if checkpoint_target == "vrcforge_add_component" and canvas_group_only:
                target = _resolve_direct_scene_checkpoint_target(project_root, request)
            if not target:
                return checkpoint_io.prepare_unity_checkpoint_sync(project_root)
        obj = ensure_dict(target.get("object"))
        component = ensure_dict(target.get("component"))
        scene_mapping = ensure_dict(target.get("scene"))
        scene_path = scene_mapping.get("assetPath")
        untitled_scene = is_untitled_scene_identity(scene_mapping)
        # Preserve the exact bound-object checkpoint for the known native
        # CanvasGroup path. Other component add/remove callbacks can affect
        # project assets, so their checkpoint must cover the project.
        valid_saved_scene_path = (
            isinstance(scene_path, str) and scene_path.startswith("Assets/")
            and scene_path.lower().endswith(".unity") and "\\" not in scene_path
            and all(part not in {"", ".", ".."} for part in scene_path.split("/"))
        )
        proven = (
            target.get("scope") in {"object", "component"}
            and bool(request.get("componentType"))
            and obj.get("globalObjectId")
            and scene_object_selector_matches(request, obj, scene_path)
            and Path(str(ensure_dict(target.get("project")).get("root") or "")).resolve() == project_root.resolve()
            and (untitled_scene or valid_saved_scene_path)
            and (checkpoint_target != "vrcforge_remove_component" or (
                target.get("scope") == "component" and component.get("globalObjectId")
                and component.get("type")
                and request.get("componentType") == component.get("type")))
        )
        if not proven:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved component write did not establish an exact checkpoint scene scope."}
        if not direct:
            query = {"projectPath": str(project_root), "scope": target["scope"],
                     "objectGlobalObjectId": obj["globalObjectId"]}
            if ensure_dict(target.get("avatar")).get("globalObjectId"):
                query["avatarGlobalObjectId"] = target["avatar"]["globalObjectId"]
            if target["scope"] == "component":
                query["componentGlobalObjectId"] = component.get("globalObjectId")
            live = unity_editor.list_execution_targets_sync(query)
            targets = live.get("targets")
            if (live.get("ok") is not True or not isinstance(targets, list) or len(targets) != 1
                    or not isinstance(targets[0], dict)
                    or targets[0].get("ambiguous") is True
                    or targets[0].get("resolutionCandidateCount") not in (None, 1)
                    or not _checkpoint_targets_match_identity(targets[0], target, scene_identity_matches)):
                return {"ok": False, "error": "The approved component scene identity changed before checkpointing."}
        if not canvas_group_only:
            # Non-native component callbacks are outside the scene file
            # boundary. Use the established full-project checkpoint so any
            # project asset side effects remain recoverable.
            return checkpoint_io.prepare_unity_checkpoint_sync(project_root)
        return {"ok": True, "projectPath": str(project_root),
                "mode": "read_only_authoritative_revalidation", "canonicalRevalidated": True,
                "checkpointStrategy": "scene_precision",
                "scenePath": "" if untitled_scene else scene_path,
                "sceneGuid": str(scene_mapping.get("guid") or ""),
                "objectGlobalObjectId": str(obj.get("globalObjectId") or ""),
                "componentGlobalObjectId": str(component.get("globalObjectId") or ""),
                "componentType": str(request.get("componentType") or ""),
                "archiveScope": "scene",
                "archiveScopeReason": "revalidated_native_component_scene_precision"}
    if checkpoint_target == "vrcforge_toggle_scene_object":
        direct = arguments.get("executionTarget") is None
        batch_items = None
        if arguments.get("items") is not None:
            from backend.unity.visibility_batch import normalize_toggle_batch_items

            try:
                batch_items = normalize_toggle_batch_items(arguments)
            except ValueError as exc:
                return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved", "error": str(exc)}
            object_path = batch_items[0]["objectPath"]
        else:
            object_path = str(arguments.get("object_path") or arguments.get("objectPath") or "")
        target = ensure_dict(arguments.get("executionTarget"))
        if direct:
            if not object_path:
                return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                        "error": "The approved visibility write did not establish one exact scene target."}
            target = _resolve_direct_scene_checkpoint_target(project_root, {"gameObjectPath": object_path})
            if not target:
                return checkpoint_io.prepare_unity_checkpoint_sync(project_root)
        obj = ensure_dict(target.get("object"))
        avatar_section = ensure_dict(target.get("avatar"))
        avatar_path = str(avatar_section.get("exactHierarchyPath") or "")
        scene_mapping = ensure_dict(target.get("scene"))
        scene_path = scene_mapping.get("assetPath")
        untitled_scene = is_untitled_scene_identity(scene_mapping)
        project = ensure_dict(target.get("project"))
        valid_saved_scene_path = (
            isinstance(scene_path, str) and scene_path.startswith("Assets/")
            and scene_path.lower().endswith(".unity") and "\\" not in scene_path
            and all(part not in {"", ".", ".."} for part in scene_path.split("/"))
        )
        batch_valid = (
            batch_items is not None
            and target.get("scope") in {"object", "avatar"}
            and (obj.get("globalObjectId") or avatar_section.get("globalObjectId"))
            and (not avatar_path or all(
                item["objectPath"] == avatar_path or item["objectPath"].startswith(avatar_path + "/")
                for item in batch_items
            ))
        )
        single_valid = (
            batch_items is None
            and target.get("scope") in {"object", "avatar"}
            and bool(obj.get("globalObjectId"))
            and object_path == obj.get("exactHierarchyPath")
        )
        if (target.get("schema") != "vrcforge.execution_target.v1"
                or target.get("ambiguous") is True or target.get("resolutionCandidateCount") != 1
                or not (batch_valid or single_valid)
                or Path(str(project.get("root") or "")).resolve() != project_root.resolve()
                or not (untitled_scene or valid_saved_scene_path)):
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved visibility write did not establish one exact scene target."}
        if not direct:
            query = {"projectPath": str(project_root), "scope": target["scope"]}
            if obj.get("globalObjectId"):
                query["objectGlobalObjectId"] = obj["globalObjectId"]
            if avatar_section.get("globalObjectId"):
                query["avatarGlobalObjectId"] = avatar_section["globalObjectId"]
            live = unity_editor.list_execution_targets_sync(query)
            targets = live.get("targets")
            if (live.get("ok") is not True or not isinstance(targets, list) or len(targets) != 1
                    or not isinstance(targets[0], dict)
                    or targets[0].get("ambiguous") is True
                    or targets[0].get("resolutionCandidateCount") not in (None, 1)
                    or not _checkpoint_targets_match_identity(targets[0], target, scene_identity_matches)):
                return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                        "error": "The approved visibility target changed before checkpointing."}
        toggle_editor = ensure_dict(target.get("editor"))
        return {"ok": True, "projectPath": str(project_root),
                "mode": "read_only_authoritative_revalidation", "canonicalRevalidated": True,
                "checkpointStrategy": "scene_precision",
                "scenePath": "" if untitled_scene else scene_path,
                "sceneGuid": str(scene_mapping.get("guid") or ""),
                "coreInstanceId": str(toggle_editor.get("coreInstanceId") or ""),
                "sessionToken": checkpoint_io._resolve_scene_precision_session_token(project_root, toggle_editor),
                "archiveAssetPaths": [] if untitled_scene else [scene_path],
                "archiveScopeReason": "revalidated_visibility_scene_only"}
    if checkpoint_target == "vrcforge_manage_expression_menu":
        if "expectedPlanAssetPaths" not in arguments:
            preview = unity_animation.manage_expression_menu_sync(arguments, preview=True)
            plan = ensure_dict(preview.get("plan"))
            # Preserve the read-only checkpoint helper contract used by callers
            # that do not own approval preparation. Registered writes always
            # arrive with the sealed plan path list from the request preparer.
            paths = plan.get("checkpointAssetPaths")
            if preview.get("ok") is not True or not isinstance(paths, list) or not paths:
                return {"ok": False, "error": "The menu preview did not provide its exact checkpoint asset footprint."}
            prepared = checkpoint_io.prepare_unity_checkpoint_sync(project_root, paths, checkpoint_files=paths)
            baseline = prepared.get("assetBaseline")
            if (prepared.get("ok") is not True or not isinstance(baseline, list)
                    or any(not isinstance(item, dict) for item in baseline)
                    or [item.get("assetPath") for item in baseline] != paths):
                return {**prepared, "ok": False, "error": "Unity did not capture the exact approved menu asset baseline."}
            prepared["assetBaselineRequired"] = True
            request = unity_animation._avatar_primitive_request(arguments, preview=True)
            if (plan.get("action") in {"update", "delete", "reorder"}
                    and plan.get("targetMenuExists") is True
                    and paths == [plan.get("targetMenuAssetPath")]
                    and plan.get("newMenuAssetPaths") == []
                    and not any(key in request for key in ("createSubMenu", "subMenuAssetPath", "iconAssetPath"))):
                prepared["archiveAssetPaths"] = list(paths)
                prepared["archiveScopeReason"] = "existing_menu_asset_only"
            else:
                prepared["archiveScopeReason"] = "full_project_menu_scope_not_proven"
            return prepared
        paths = arguments["expectedPlanAssetPaths"]
        from unity_planned_checkpoint import prepare_planned_asset_checkpoint

        return prepare_planned_asset_checkpoint(
            project_root, paths, prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    nested_tool = str(arguments.get("toolName") or arguments.get("tool_name") or "").strip()

    if checkpoint_target in {
        "vrcforge_apply_clothing_fx", "vrcforge_apply_parameter_optimization",
        "vrcforge_install_user_unity_tools", "vrcforge_invoke_user_unity_tool",
    }:
        # Core or extension callbacks can author assets beyond a deterministic
        # file list; retain the established project snapshot checkpoint.
        request_project = str(arguments.get("projectPath") or arguments.get("project_path") or "").strip()
        if not request_project or Path(request_project).resolve() != project_root.resolve():
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved write did not revalidate one exact Unity project root.",
                    "mutationStarted": False, "saved": False}
        try:
            if checkpoint_target in {"vrcforge_apply_clothing_fx", "vrcforge_apply_parameter_optimization"}:
                expected = ("vrc_apply_clothing_fx" if checkpoint_target == "vrcforge_apply_clothing_fx"
                            else "vrc_apply_parameter_optimization")
                calls = build_tuning_execution_plan(checkpoint_target, arguments)
                if len(calls) != 1 or calls[0][0] != expected:
                    raise ValueError("The approved tuning plan changed before checkpointing.")
            elif checkpoint_target == "vrcforge_invoke_user_unity_tool":
                calls = user_tool_execution_plan(arguments)
                if len(calls) != 1 or calls[0][0] != "vrc_invoke_user_tool":
                    raise ValueError("The approved user-tool invocation plan is invalid.")
        except (AgentGatewayError, RuntimeError, TypeError, ValueError) as exc:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": str(exc), "mutationStarted": False, "saved": False}
        return checkpoint_io.prepare_unity_checkpoint_sync(project_root, checkpoint_files=None)

    if checkpoint_target == "vrcforge_write_animation_curve" or nested_tool == "vrc_write_animation_curve":
        from animation_curve_input import approved_clip_files
        from unity_planned_checkpoint import prepare_planned_asset_checkpoint

        request = ensure_dict(arguments.get("arguments")) if nested_tool else arguments
        try:
            clips = approved_clip_files(request, request.get("previewClips"))
        except ValueError as exc:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": str(exc), "mutationStarted": False, "saved": False}
        return prepare_planned_asset_checkpoint(
            project_root, [clip["clipPath"] for clip in clips], prepare=checkpoint_io.prepare_unity_checkpoint_sync,
        )
    if not nested_tool and PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
        # Shader tuning wrappers seal the real Core calls instead of exposing a
        # top-level toolName. Validate the sealed material call so the
        # checkpoint does not silently fall back to a whole-project save.
        try:
            prepared_calls = build_prepared_execution_plan(arguments)
        except (RuntimeError, ValueError, TypeError):
            return {"ok": False, "error": "The prepared Unity execution plan is invalid."}
        # Route by the verified Core operation in the approval-bound seal. Face
        # wrappers derive this call at runtime, so their outer arguments do not
        # carry an exact file list for the generic archive helper.
        if any(name == "vrc_apply_blendshapes" for name, _ in prepared_calls):
            from unity_blendshape_checkpoint import prepare_blendshape_checkpoint
            from mcp_tool_descriptor import identity_scope

            return prepare_blendshape_checkpoint(
                project_root, arguments,
                build_plan=lambda _values: prepared_calls,
                resolve_reference=lambda reference, **_kwargs: dict(reference),
                discover=unity_editor.list_execution_targets_sync,
                inspect_owner=unity_editor.read_component_property_sync,
                prepare=checkpoint_io.prepare_unity_checkpoint_sync,
                required_scope=identity_scope(checkpoint_target, write=True),
            )
        material_calls = [
            (name, call_arguments)
            for name, call_arguments in prepared_calls
            if name == "vrc_apply_material_tuning"
        ]
        if material_calls:
            if len(material_calls) != 1 or any(
                name not in {"vrc_scan_avatar_materials", "vrc_apply_material_tuning"}
                for name, _ in prepared_calls
            ) or Path(str(arguments.get("projectPath") or "")).resolve() != project_root.resolve():
                return {"ok": False, "error": "The prepared material execution scope is invalid."}
            # This verifies the seal, not live Unity state. The approved shader
            # handler still checks live scope/evidence before invoking Core.
            return {
                "ok": True, "projectPath": str(project_root),
                "toolName": "vrc_apply_material_tuning",
                "mode": "sealed_plan_checkpoint", "preparedPlanValidated": True,
            }
    if checkpoint_target == "vrcforge_write_avatar_descriptor":
        if "executionTarget" not in arguments or arguments.get("executionTarget") is None:
            return checkpoint_io.prepare_unity_checkpoint_sync(project_root)
        target = ensure_dict(arguments.get("executionTarget"))
        avatar = ensure_dict(target.get("avatar"))
        scene = ensure_dict(target.get("scene"))
        project = ensure_dict(target.get("project"))
        scene_path = scene.get("assetPath")
        untitled_scene = is_untitled_scene_identity(scene)
        avatar_id = avatar.get("globalObjectId")
        valid_saved_scene_path = (
            isinstance(scene_path, str) and scene_path.startswith("Assets/")
            and scene_path.lower().endswith(".unity") and "\\" not in scene_path
            and all(part not in {"", ".", ".."} for part in scene_path.split("/"))
        )
        exact_scene = (
            target.get("schema") == "vrcforge.execution_target.v1"
            and target.get("scope") == "avatar"
            and target.get("ambiguous") is False
            and target.get("resolutionCandidateCount") == 1
            and bool(avatar_id)
            and bool(avatar.get("exactHierarchyPath"))
            and Path(str(project.get("root") or "")).resolve() == project_root.resolve()
            and (untitled_scene or valid_saved_scene_path)
        )
        if not exact_scene:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved descriptor write did not establish an exact saved-scene identity.",
                    "mutationStarted": False, "saved": False}
        live = unity_editor.list_execution_targets_sync({
            "projectPath": str(project_root), "scope": "avatar",
            "avatarGlobalObjectId": avatar_id,
        })
        targets = live.get("targets")
        if (live.get("ok") is not True or not isinstance(targets, list) or len(targets) != 1
                or not isinstance(targets[0], dict)
                or targets[0].get("ambiguous") is True
                or targets[0].get("resolutionCandidateCount") not in (None, 1)
                or not _checkpoint_targets_match_identity(targets[0], target, scene_identity_matches)):
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": "The approved descriptor scene identity changed before checkpointing.",
                    "mutationStarted": False, "saved": False}
        prepared = (
            checkpoint_io.prepare_unity_checkpoint_sync(project_root)
            if untitled_scene
            else checkpoint_io.prepare_unity_checkpoint_sync(project_root, checkpoint_files=[scene_path])
        )
        if prepared.get("ok") is not True:
            return prepared
        descriptor_editor = ensure_dict(target.get("editor"))
        return {**prepared, "projectPath": str(project_root),
                "mode": "read_only_authoritative_revalidation", "canonicalRevalidated": True,
                "checkpointStrategy": "scene_precision",
                "scenePath": "" if untitled_scene else scene_path,
                "sceneGuid": str(scene.get("guid") or ""),
                "coreInstanceId": str(descriptor_editor.get("coreInstanceId") or ""),
                "sessionToken": checkpoint_io._resolve_scene_precision_session_token(project_root, descriptor_editor, prepared),
                "archiveAssetPaths": [] if untitled_scene else [scene_path],
                "archiveScopeReason": (
                    "revalidated_untitled_scene_in_memory"
                    if untitled_scene else "revalidated_avatar_descriptor_scene_only"
                )}

    if nested_tool in {MATERIAL_TEXTURE_ASSIGNMENT_TOOL, MATERIAL_SHADER_ASSIGNMENT_TOOL}:
        request = ensure_dict(arguments.get("arguments"))
        rows = request.get("assignments")
        rows = rows if isinstance(rows, list) else [request]
        paths = sorted({str(ensure_dict(row).get("expectedMaterialAssetPath")
                            or ensure_dict(row).get("materialAssetPath") or "") for row in rows})
        if not paths or len(paths) > 128 or any(
            not path.startswith("Assets/") or not path.lower().endswith(".mat")
            or "\\" in path or any(part in {"", ".", ".."} for part in path.split("/"))
            for path in paths
        ):
            return {"ok": False, "error": "The approved material preview did not resolve exact material asset paths."}
        settings = load_dashboard_settings(build_agent_connection_request({}))
        result = invoke_unity_mcp(
            settings, "vrc_prepare_checkpoint",
            {"projectPath": str(project_root), "checkpointAssetPaths": paths, "materialBaselineOnly": True},
            execution_context={"lane": "app_safety_control"}, preserve_tool_error=True,
        )
        prepared = checkpoint_io.normalize_unity_checkpoint_result(result, project_root)
        if prepared.get("ok") is not True:
            return prepared
        baseline = prepared.get("assetBaseline")
        if (not isinstance(baseline, list)
                or any(not isinstance(item, dict) for item in baseline)
                or [item.get("assetPath") for item in baseline] != paths):
            return {**prepared, "ok": False, "error": "Unity did not capture the exact approved material asset baseline."}
        return {**prepared, "assetBaselineRequired": True, "mode": "read_only_approved_material_baseline", "toolName": nested_tool}
    if nested_tool == RENDERER_MATERIAL_SLOT_TOOL:
        request = ensure_dict(arguments.get("arguments"))
        execution_target = ensure_dict(arguments.get("executionTarget"))
        target_scene = ensure_dict(execution_target.get("scene"))
        target_editor = ensure_dict(execution_target.get("editor"))
        if "assignments" in request:
            scene = ensure_dict(request.get("previewScene"))
            scene_path = scene.get("scenePath")
            scene_guid = str(scene.get("sceneGuid") or target_scene.get("guid") or "")
        else:
            scene_path = request.get("expectedScenePath")
            scene_guid = str(request.get("expectedSceneGuid") or target_scene.get("guid") or "")
        # The original approved preview identified the only saved or untitled scene changed.
        exact_saved_scene = (
            isinstance(scene_path, str) and scene_path.startswith("Assets/")
            and scene_path.lower().endswith(".unity") and "\\" not in scene_path
            and all(part not in {"", ".", ".."} for part in scene_path.split("/"))
        )
        proven_untitled_scene = (
            not exact_saved_scene
            and isinstance(scene_path, str)
            and (scene_path == "" or scene_path.startswith("untitled:"))
            and (bool(scene_guid) or is_untitled_scene_identity(target_scene))
        )
        return {
            "ok": True, "projectPath": str(project_root), "toolName": nested_tool,
            "mode": "read_only_approved_scene_archive",
            **({"checkpointStrategy": "scene_precision",
                "scenePath": scene_path if exact_saved_scene else "",
                "sceneGuid": scene_guid,
                "coreInstanceId": str(target_editor.get("coreInstanceId") or ""),
                "sessionToken": checkpoint_io._resolve_scene_precision_session_token(project_root, target_editor)}
               if (exact_saved_scene or proven_untitled_scene) else {}),
            **({"archiveAssetPaths": [scene_path]} if exact_saved_scene else {"archiveAssetPaths": []} if proven_untitled_scene else {}),
            "archiveScopeReason": (
                "approved_renderer_saved_scene_only" if exact_saved_scene
                else "revalidated_untitled_scene_in_memory" if proven_untitled_scene
                else "full_project_renderer_scene_scope_not_proven"
            ),
        }
    if nested_tool not in {
        PARAMETER_BIT_PACKING_TOOL,
        ATOMIC_REFERENCE_RENAME_TOOL,
        CONSTRAINT_SOURCE_TOOL,
        DUPLICATE_SCENE_OBJECT_TOOL,
        SCENE_ASSET_DUPLICATE_TOOL,
        SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
        SAVE_CURRENT_SCENE_TOOL,
        SAVE_NEW_SCENE_TOOL,
        SCENE_SAVE_TOOL,
        SCENE_TRANSITION_TOOL,
        TEXTURE_PATCH_TOOL,
        USER_ADJUSTMENT_HANDOFF_TOOL,
        MATERIAL_VARIANT_FLATTEN_TOOL,
    }:
        from backend.approval.transactions import _checkpoint_archive_files_for_write

        checkpoint_files = _checkpoint_archive_files_for_write(checkpoint_target, arguments)
        if checkpoint_files:
            return checkpoint_io.prepare_unity_checkpoint_sync(project_root, checkpoint_files=checkpoint_files)
        handler = lookup_write_handler(checkpoint_target)
        builder = handler.approved_execution_plan_builder if handler is not None else None
        try:
            calls = builder(arguments) if builder is not None else []
            if (not calls or not isinstance(calls, (list, tuple))
                    or any(not isinstance(call, (list, tuple)) or len(call) != 2
                           or call[0] not in VRCFORGE_UNITY_TOOL_REGISTRY or not isinstance(call[1], dict)
                           for call in calls)):
                raise ValueError("The registered write has no valid approved Core execution plan for checkpoint preparation.")
        except (AgentGatewayError, RuntimeError, TypeError, ValueError) as exc:
            return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                    "error": str(exc), "mutationStarted": False, "saved": False}
        # A registered approved plan need not expose nested toolName or an
        # exact asset list. Callback/multi-asset writes retain the established
        # project checkpoint instead of being mistaken for an unsupported tool.
        return checkpoint_io.prepare_unity_checkpoint_sync(project_root, checkpoint_files=None)
    if Path(str(arguments.get("projectPath") or "")).resolve() != project_root.resolve():
        return {
            "ok": False,
            "error": "The approved Unity project changed before checkpointing.",
        }
    if nested_tool in {SCENE_SAVE_TOOL, SAVE_CURRENT_SCENE_TOOL, SAVE_NEW_SCENE_TOOL}:
        from backend.unity.scene_save_checkpoint import prepare_scene_save_checkpoint

        return prepare_scene_save_checkpoint(project_root, arguments, approval_preview)
    execution_target = ensure_dict(arguments.get("executionTarget"))
    nested_args = ensure_dict(arguments.get("arguments"))
    scene_mapping = ensure_dict(execution_target.get("scene"))
    editor_mapping = ensure_dict(execution_target.get("editor"))
    scene_path = str(
        scene_mapping.get("assetPath")
        or nested_args.get("expectedTargetScenePath")
        or nested_args.get("targetParentScenePath")
        or nested_args.get("expectedScenePath")
        or nested_args.get("scenePath")
        or ""
    ).strip()
    scene_guid = str(
        scene_mapping.get("guid")
        or nested_args.get("expectedTargetSceneGuid")
        or nested_args.get("expectedSceneGuid")
        or ""
    ).strip()
    return {
        "ok": True,
        "projectPath": str(project_root),
        "toolName": nested_tool,
        "mode": "approved_checkpoint_scope",
        **(
            {
                "checkpointStrategy": "scene_precision",
                "scenePath": "" if scene_path.startswith("untitled:") else scene_path,
                "sceneGuid": scene_guid,
                "coreInstanceId": str(editor_mapping.get("coreInstanceId") or ""),
                "sessionToken": checkpoint_io._resolve_scene_precision_session_token(project_root, editor_mapping),
            }
            if nested_tool in {CONSTRAINT_SOURCE_TOOL, DUPLICATE_SCENE_OBJECT_TOOL}
            else {}
        ),
    }
