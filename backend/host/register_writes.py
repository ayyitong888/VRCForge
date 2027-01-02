from __future__ import annotations

from functools import partial
from typing import Any, Callable

from backend.application import approvals as approvals_application
from backend.application import supervised_writes
from backend.common import values as backend_values
from backend.common.values import normalize_bool
from backend.host.register_controls import register_checkpoint_writes
from backend.host.register_scene_authoring import register_authoring_writes
from backend.host.register_skill_evolution import register_skill_evolution_writes
from backend.host.register_world import register_world_writes
from backend.sessions import repair as session_repair
from backend.unity import (
    animation as unity_animation,
    approved_writes as unity_approved_writes,
    asset_previews as unity_asset_previews,
    backup as unity_backup,
    batch_members, staged_writes,
    build as unity_build,
    capture as unity_capture,
    checkpoint_footprint as unity_checkpoint_footprint,
    checkpoint_io as unity_checkpoint_io,
    core_install,
    editor as unity_editor,
    import_jobs as unity_import_jobs,
    job_status as unity_job_status,
    observation as unity_observation,
    observation_schema, observation_wait,
    optimization as unity_optimization,
    parameters as unity_parameters,
    protection as unity_protection,
    scene as unity_scene,
    shaders as unity_shaders,
    skinning as unity_skinning,
)
from backend.workspace import (
    processes as workspace_processes,
    projects as workspace_projects,
    selection as workspace_selection,
)
from backend.workspace.connection import build_agent_connection_request
from dashboard_api_models import ClothingApplyFxRequest, ParameterApplyOptimizationRequest
from generated_asset_relocation import (
    TOOL_NAME as GENERATED_ASSET_RELOCATION_TOOL,
    build_execution_plan as build_generated_asset_relocation_execution_plan,
    build_wrapper_arguments as build_generated_asset_relocation_wrapper_arguments,
)
from prepared_outfit_import_workflow_service import (
    classify_prepared_outfit_import_risk,
    prepared_outfit_import_manual_confirmation_reason,
)
from prepared_unity_execution import build_prepared_execution_plan
from project_asset_copy import (
    build_wrapper_arguments as build_project_asset_copy_wrapper_arguments,
)
from scene_asset_duplicate import (
    build_wrapper_arguments as build_scene_asset_duplicate_wrapper_arguments,
)
from scene_object_copy import (
    DUPLICATE_TOOL_NAME as DUPLICATE_SCENE_OBJECT_TOOL,
    build_wrapper_arguments as build_scene_object_copy_wrapper_arguments,
)
from stage1_atomic_writes import (
    SCENE_TRANSITION_TOOL,
    TEXTURE_PATCH_TOOL,
    USER_ADJUSTMENT_HANDOFF_TOOL,
)
from unity_editor_dialog_tools import (
    handle_unity_editor_dialog,
    inspect_unity_editor_dialogs,
    prepare_unity_editor_dialog_action,
)
from unity_execution_plans_scene import (
    SCENE_EXECUTION_PLAN_TARGETS,
    build_ensure_animator_state_request,
    build_ensure_expression_menu_control_request,
    build_ensure_expression_parameter_request,
    build_save_asset_wrapper_arguments,
    build_scene_execution_plan,
)
from unity_execution_plans_tuning import (
    TUNING_EXECUTION_PLAN_TARGETS,
    build_tuning_execution_plan,
)
from unity_execution_plans_workflows import (
    WORKFLOW_EXECUTION_PLAN_TARGETS,
    build_workflow_execution_plan,
)
from user_unity_tool_gateway import (
    apply_install,
    execution_plan as user_tool_execution_plan,
    install_refresh_request,
    invoke_user_tool,
    list_user_tools,
    prepare_install,
)
from user_unity_tool_service import UserUnityToolService
from vrchat_blendshape_agent import invoke_unity_mcp


COMPONENT_CONFIGURATION_GUIDANCE = (
    "For Modular Avatar configuration, use vrcforge_inspect_modular_avatar_component, "
    "vrcforge_preview_add_modular_avatar_component, then vrcforge_add_modular_avatar_component "
    "(action=update for an existing inspected instance). MA references map exact field names to "
    "scene hierarchy-path strings or Assets paths; nested AvatarObjectReference values use "
    "{referencePath: ...}. For VRCFury, use vrcforge_scan_vrcfury, "
    "then vrcforge_preview_component_feature and vrcforge_create_component_feature for a NEW "
    "Toggle or Armature Link. VRCFury gameObjectPath/target paths are exact slash-delimited "
    "scene-root hierarchy paths without a leading/trailing slash, backslash, or . / .. segments. "
    "Editing existing VRCFury features is unsupported by that writer: "
    "report the capability gap; do not replace or duplicate an existing feature as a workaround. "
)


def bind_write_handler(
    *,
    approvals,
    core_write_targets,
):
    def register_write_handler(
        name: str,
        description: str,
        risk_level: str,
        handler: Callable[[dict[str, Any]], Any],
        **metadata: Any,
    ) -> None:
        if name in core_write_targets:
            metadata["requires_approved_execution_context"] = True
            metadata.setdefault("checkpoint_prepare_handler", unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync)
            # Screenshot capture only overwrites the dashboard's managed PNG
            # artifact. It never mutates Assets/Packages/ProjectSettings, so
            # binding the Unity-project checkpoint helper would be misleading
            # even though the handler remains approval-bound.
            if name in {"vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot"}:
                metadata["checkpoint_prepare_handler"] = None
        if name in SCENE_EXECUTION_PLAN_TARGETS:
            metadata["approved_execution_plan_builder"] = partial(build_scene_execution_plan, name)
        if name in TUNING_EXECUTION_PLAN_TARGETS:
            metadata["approved_execution_plan_builder"] = partial(build_tuning_execution_plan, name)
        if name in WORKFLOW_EXECUTION_PLAN_TARGETS:
            metadata["approved_execution_plan_builder"] = partial(build_workflow_execution_plan, name)
        approvals.register_write_handler(
            name,
            description,
            risk_level,
            handler,
            **metadata,
        )

    return register_write_handler


def register_user_unity_tools(
    *,
    register_write_handler,
    registry,
    load_dashboard_settings,
    official_app_tool_names,
    skill_packages,
) -> None:
    def user_tool_service() -> UserUnityToolService:
        return UserUnityToolService(
            skill_packages.skill_package_service(),
            core_tree_identity=core_install._unity_core_tree_identity,
            official_tool_names=official_app_tool_names,
        )

    def invoke_user_core(args: dict[str, Any], name: str, payload: dict[str, Any]) -> Any:
        return invoke_unity_mcp(load_dashboard_settings(build_agent_connection_request(args)), name, payload)

    register_write_handler(
        "vrcforge_install_user_unity_tools",
        "when-to-use: install a declared user tool from an enabled installed package into the selected Unity project. To revise an installed tool, install and enable the new verified package version, then use operation=update for the same package, tool and source path. After the write, read the user-tool catalog for compile diagnostics and the fresh package digest. when-NOT-to-use: ordinary Skill import, arbitrary C# paths, or overwriting unrelated assets.",
        "high",
        lambda args: apply_install(args, user_tool_service(), lambda request: unity_import_jobs.refresh_asset_database_sync(request, wait_for_reload=True)),
        request_preparer=lambda args, preview: prepare_install(args, preview, user_tool_service()),
        manual_approval_resolver=lambda _args, _preview: "Installing user Editor code requires explicit approval before Unity can compile or run it.",
        external_mcp_capability="verified_user_unity_tool_install_v1",
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: unity_import_jobs.build_refresh_asset_database_execution_plan(install_refresh_request(args)),
        pre_write_checkpoint_required=True,
        checkpoint_prepare_handler=unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
    )
    registry.register_tool(
        "vrcforge_list_user_unity_tools",
        "when-to-use: list installed user Unity tools in the current project. Check package and tool availability, then use packageId, packageDigest, toolId and the inputSchema for a separately approved invocation. disabledBy=vrcforge_package_store identifies the App's package enablement switch; coreEnabled/coreReason retain the original Unity Core state. when-NOT-to-use: listing ordinary Skills or treating compilation as permission to invoke a disabled package.",
        "read/debug",
        lambda args: list_user_tools(args, user_tool_service(), lambda name, payload: backend_values.extract_tool_result_payload(invoke_user_core(args, name, payload))),
        write=False,
    )
    register_write_handler(
        "vrcforge_invoke_user_unity_tool",
        "when-to-use: execute one discovered user Unity tool after approval. when-NOT-to-use: arbitrary type invocation or a disabled, stale, or uncompiled tool; discovery is not execution approval.",
        "high",
        lambda args: invoke_user_tool(args, user_tool_service(), lambda name, payload: invoke_user_core(args, name, payload)).payload,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=user_tool_execution_plan,
        checkpoint_prepare_handler=unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
    )


def register_tuning_writes(register_write_handler, apply_clothing_fx, preview_clothing_fx):
    register_write_handler(
        "vrcforge_apply_clothing_fx",
        "When to use: create simple clothing toggle FX after approval. For a new layer, omit the item's writeDefaults to inherit a uniform controller convention, or supply an explicit boolean if mixed. When NOT to use: do not normalize existing states or replace their controllers. Negative example: do not use this to turn Write Defaults off across an avatar.",
        "high",
        apply_clothing_fx,
        request_preparer=partial(supervised_writes.prepare_avatar_scoped_tuning_write_request,
                                 request_type=ClothingApplyFxRequest, preview_callback=preview_clothing_fx),
    )
    register_write_handler(
        "vrcforge_apply_parameter_optimization",
        "When to use: preview selected parameter optimizations, or request an approved write with dry_run=false. "
        "Show the affected switches and get user confirmation before changing their types. "
        "When NOT to use: never compress automatically to fit the budget or apply to an unverified avatar.",
        "high",
        lambda params: unity_parameters.apply_parameter_optimization_sync(ParameterApplyOptimizationRequest(**params)),
        manual_approval_resolver=lambda _args, _preview: "Changing parameter types requires explicit user approval.",
        request_preparer=partial(supervised_writes.prepare_avatar_scoped_tuning_write_request,
                                 request_type=ParameterApplyOptimizationRequest,
                                 preview_callback=unity_parameters.preview_parameter_optimization),
    )


def register_writes(
    *,
    approvals,
    register_write_handler,
    registry,
    apply_avatar_encryption_sync,
    apply_shader_material_plan_approved_sync,
    apply_shader_tuning_preset_approved_sync,
    avatar_tuning_approved_writes,
    capture_avatar_multi_screenshot_approved_sync,
    capture_avatar_screenshot_approved_sync,
    checkpoint_recovery,
    core_write_targets,
    doctor_safe_fix_for_agent_sync,
    duplicate_project_asset_sync,
    duplicate_scene_asset_sync,
    execute_shell_payload,
    external_installed_skill_registry,
    gesture_manager_enter_play_mode_finalize,
    package_install_approved_write,
    prepare_atomic_reference_rename_request,
    prepare_component_feature_request,
    prepare_constraint_sources_request,
    prepare_material_shader_assignment_request,
    prepare_material_texture_assignment_request,
    prepare_material_variant_flatten_request,
    prepare_model_import_settings_request,
    prepare_move_asset_request,
    prepare_parameter_bit_packed_clone_request,
    prepare_renderer_material_slot_request,
    prepare_scene_object_prefab_request,
    prepare_texture_import_settings_request,
    reapply_shader_tuning_history_approved_sync,
    remove_avatar_encryption_sync,
    restore_shader_material_plan_approved_sync,
    skill_packages,
    unity_console_completion_verifier,
    preview_clothing_fx,
    wardrobe_outfit_approved_writes,
    wardrobe_outfit_workflows,
) -> None:
    register_write_handler(
        "vrcforge_install_unity_core",
        "When to use: atomically install or upgrade the package-verified VRCForge Unity Core in one exact existing Unity project when Core is missing or diagnosis confirms an outdated tool contract, incompatible protocol, or incomplete or mixed-version official Core files that the bundled Core can repair. A refused connection to an existing installation calls for checking whether the exact project is open, starting its matching Editor when closed, and rechecking Core after startup. A previously loaded Core may still answer while its on-disk replacement fails compilation. Request approval for the exact project before writing; preserve the installation receipt and backup, then use vrcforge_core_upgrade_status and fresh compile diagnostics to verify the repair. When NOT to use: do not use it for avatar assets, arbitrary UnityPackages, more than one project, ordinary model edits, unrelated SDK/third-party compile errors, or automatic user-level rollback. Negative example: do not reinstall an existing Core in response to connection refused, slow Unity startup, or an unidentified compile failure.",
        "high",
        core_install.install_verified_unity_core_sync,
        request_preparer=core_install.prepare_verified_unity_core_install_request,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_restore_unity_core",
        "When to use: under the current permission mode, restore one explicitly requested and retained VRCForge Core backup whose backup and currently installed tree still match the install receipt. When NOT to use: do not use automatically after an unrelated failure, for avatar assets, for a different project, or when either tree changed after the receipt. Negative example: do not restore an older Core merely because Unity is still compiling. A failed copy compensates only this tool's own partial file transaction and never invokes a user checkpoint restore.",
        "high",
        core_install.restore_unity_core_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_register_project",
        "when-to-use: register one existing validated Unity project in the VRCForge catalogue so external tools can discover it. when-NOT-to-use: do not use it to create, move, rename, delete, or open a project, and do not claim it registers private VCC/ALCOM/Unity Hub catalogues. Negative example: do not call it for a missing directory.",
        "medium",
        workspace_projects.register_project_lifecycle_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_register_project_catalog",
        "when-to-use: register one existing validated Unity project in exactly one explicitly selected installed catalogue: VCC, ALCOM/vrc-get, or Unity Hub. when-NOT-to-use: do not use it to create, open, move, rename, or delete a project; do not target multiple catalogues in one call; and do not use it for an unknown settings schema. Negative example: do not call it just because Unity Editor opened the project. The selected manager must reload after a successful write.",
        "medium",
        workspace_projects.register_project_catalog_sync,
        request_preparer=workspace_projects.PROJECT_CATALOG_REGISTRATIONS.prepare_register,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_open_unity_project",
        "When-to-use: open the exact existing Unity project in its matching installed Editor for a requested connection, dependency resolution or project launch. Reuses a running instance for that project. A launched or already_open receipt identifies the Editor process; use Core status for compilation and connection. A subsequent authenticated Core status for that exact process synchronizes the selected App project. When-NOT-to-use: do not switch scenes, restart an editor or install an SDK with this tool. Negative example: do not launch Unity for a read-only inventory.",
        "low",
        workspace_processes.open_agent_unity_project_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_select_project",
        "when-to-use: select one existing validated Unity project as the active VRCForge project before reading or writing through its MCP Core. when-NOT-to-use: do not use it to create, register, open, move, rename, or delete a project. Negative example: do not call it when the user only asks which projects are available.",
        "low",
        workspace_selection.select_project_lifecycle_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_rollback_project_lifecycle",
        "when-to-use: on an explicit user request, roll back one receipt-bound VRCForge project creation or registration whose exact identity is unchanged. when-NOT-to-use: do not use it as automatic failure recovery, for an unrelated project, or when the user has not approved rollback. Negative example: do not call it merely because a later package import failed. Created projects are moved to a visible sibling recovery directory and are never silently deleted.",
        "high",
        workspace_projects.rollback_project_lifecycle_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_rollback_project_catalog_registration",
        "when-to-use: on an explicit user request, restore one exact manager catalogue snapshot from a receipt when that catalogue has not changed since registration. when-NOT-to-use: do not use it automatically after another failure, for a different project or catalogue, or after later catalogue edits. Negative example: do not remove a project from VCC merely because Unity compilation failed.",
        "high",
        workspace_projects.rollback_project_catalog_registration_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_create_installed_skill",
        "When to use: create and immediately install one new user-authored Skill with explicit instructions in VRCForge's existing shared Skill registry. When NOT to use: do not overwrite an existing Skill, bypass approval, import a .vsk package, or create arbitrary host files.",
        "medium",
        external_installed_skill_registry.create_installed_skill,
    )
    register_write_handler("vrcforge_import_skill_package", "When to use: atomically import one verified local .vsk package into the user Skill store. When NOT to use: do not use it only to inspect package identity or contents. Negative example: call preflight, not import, for a read-only package check.", "medium", skill_packages.controller.import_package)
    register_skill_evolution_writes(
        register_write_handler=register_write_handler,
        skill_packages=skill_packages,
    )
    register_write_handler(
        "vrcforge_export_skill_package",
        "When to use: export one installed user Skill to a new local .vsk path, optionally signing a release with a local key file. When NOT to use: do not overwrite an existing destination or send private-key material inline. Negative example: choose a new outputPath instead of replacing an existing package.",
        "medium",
        skill_packages.export_skill_package_sync,
        request_preparer=skill_packages.prepare_skill_package_export_write_request,
    )
    register_write_handler(
        "vrcforge_write_path_to_skill",
        "When to use: after reviewing a Path-to-Skill preview, write its sanitized source to a new destination and optionally export a new development .vsk through the existing controller. When NOT to use: do not overwrite existing output, install a package, sign a release, or bypass VRCForge approval. Negative example: use preview_path_to_skill when the user has not requested files to be created.",
        "medium",
        skill_packages.path_write.write,
    )
    register_write_handler("vrcforge_set_skill_package_enabled", "Enable or disable an installed .vsk package in VRCForge's package store and its projected user skill. This changes App enablement, not Unity manifests or compiled Core.", "medium", skill_packages.controller.set_enabled)
    register_write_handler("vrcforge_uninstall_skill_package", "Uninstall an installed .vsk skill package and optionally remove its projected user skill.", "medium", skill_packages.controller.uninstall)
    register_write_handler(
        "vrcforge_repair_project_chat_store",
        "When to use: repair a digest-bound project chat transcript store under the current permission mode. When NOT to use: do not repair a healthy store or infer consent from an inspection.",
        "medium",
        session_repair.repair_project_chat_store_sync,
        external_mcp_capability="digest_bound_chat_store_repair_v1",
    )
    register_write_handler(
        "vrcforge_doctor_safe_fix",
        "When to use: run one bounded Doctor mode='safe' repair for a specific fixable checkId observed in vrcforge_doctor_report (such as app.config, checkpoint.backend, skills.registry, session.storage, unity.mcp.bridge, or unity.mcp.instance) so the agent can repair local runtime/bridge issues without making the user click Doctor buttons. When NOT to use: never use mode='force', never guess a checkId, and never use it to modify Unity user assets or reinstall third-party packages. Negative example: do not call this on a healthy check or a read-only security check.",
        "medium",
        doctor_safe_fix_for_agent_sync,
        pre_write_checkpoint_required=False,
    )
    registry.register_tool("vrcforge_request_apply", "When to use: submit a requested write under the current permission mode. When NOT to use: do not submit an old proposal just because it appears in history.", "supervised-write", approvals.create_apply_request, write=True)
    registry.register_tool("vrcforge_apply_approved", "Apply a previously approved write operation.", "supervised-write", approvals.apply_approved, write=True)
    registry.register_tool("vrcforge_restore_last_backup", "When to use: restore the requested face or shader backup under the current permission mode. When NOT to use: do not choose a backup unrelated to the current request.", "supervised-write", partial(approvals_application.request_agent_restore_last_backup, create_apply_request=approvals.create_apply_request), write=True)
    register_write_handler(
        "vrcforge_create_safe_backup",
        "When to use: create a new project-owned backup directory and manifest from exact source assets and saved scene files. Sources are read without saving unsaved editor state. When NOT to use: do not treat this disk snapshot as a backup of unsaved memory or overwrite an existing backup. Negative example: do not invoke backup as a Save All operation.",
        "medium",
        unity_backup.create_safe_backup_sync,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_backup.build_safe_backup_execution_plan,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_capture_screenshot",
        "Capture one fixed dashboard scene-view artifact through VRCForge approval. "
        "The only writable target is the managed dashboard latest PNG; no Unity project checkpoint or rollback is used. "
        "When to use: capture one current view or named angle. Pass focusRegion or focusRendererPath for an automatic close-up, or hideRendererPaths to temporarily set Renderer.enabled=false during capture while keeping GameObjects/MA Shape Changer active. An external Agent may call this "
        "atomic tool once per angle while it owns the multi-angle audit loop. "
        "When NOT to use: do not treat one capture as complete multi-angle coverage, and do not request multiple "
        "images in one call.",
        "medium",
        capture_avatar_screenshot_approved_sync,
        request_preparer=unity_capture.prepare_capture_screenshot_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
        pre_write_checkpoint_required=False,
        approval_category="visual-capture",
        allow_future_category=True,
    )
    registry.register_tool(
        "vrcforge_get_runtime_observation",
        "When to use: read the existing observation job on its bound Avatar and Editor. Check status, timing and omissions. "
        "After completion, read other taskReceipts jobIds together or follow nextTaskRequest. Each task returns baseline and all samples on up to four native-resolution sheets labelled by sampleIndex and viewIndex. "
        "In the agent chat after reload, find the job via read_tool_result(historyQuery=jobId), then use the original read actionId as receiptId with source=observation. Add captureId to inspect one stored image. "
        "Record your findings and gaps in the work item's investigation.observed and remaining, linking the read actionId in targetRefs. "
        + observation_schema.REVIEW_GUIDANCE + "When NOT to use: do not start or repeat a parameter change. Negative example: do not query a job against another Avatar.",
        "runtime/observation", unity_observation.runtime_observation_status_sync,
        polling=True,
        write=False,
    )
    register_write_handler(
        "vrcforge_start_runtime_observation",
        "When to use: capture multiple GM states and views in one Play. Requires one active Gesture Manager binding to avatarPath. Generic Play alone does not confirm a binding. "
        "Supply projectPath, avatarPath and stateBatch:{states:[{parameterName,value},...]} for independent settings, two samples per state with a delayed follow-up, automatic full/upper/lower at 512x768 by default, capacity splitting and parameter restoration. settleDelaySeconds sets the minimum delay from each actual write to its paired follow-up sample (default 1.1 seconds), and task duration scales with the planned state count plus frame-scheduling margin. Keep Play open until the result is collected. Use waitForResult where available, or query the returned job and its pages. "
        "For cumulative switches use stateBatch with top-level parameterSteps and camera fields. Omit frameCount. Each trigger samples once, so repeat the value after at least 1.1 s for a fit check. Timed mode without stateBatch requires frameCount and leaves parameters changed. Compare frame avatarRoot poses for displacement. Velocity inputs alone do not prove movement, inertia or device tracking. "
        + observation_schema.REVIEW_GUIDANCE + "When NOT to use: do not change assets, enter Play Mode, assume exact frame rate or retry a pending job. Negative example: do not use this as a general script executor.",
        "medium", unity_observation.runtime_observation_start_sync,
        request_preparer=unity_observation.prepare_runtime_observation_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_start_runtime_observation", unity_observation.observation_core_arguments(args))],
        verification_finalize_handler=unity_observation.runtime_observation_finalize,
        await_observation=observation_wait.await_results, batch_independent=True,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_gesture_manager_enter_play_mode",
        "When to use: bind one active Gesture Manager to the exact avatarPath in Play Mode, entering Play Mode if needed. Inspect GM status first. Reuse the connected Play avatar while its build is current. A binding alone does not prove plugin build success. Recheck after edits or reload. Project Play callbacks may save or generate assets; this transition does not claim asset rollback. When NOT to use: do not use generic Play Mode as a substitute, do not create another manager, and do not use this to change runtime parameters. Negative example: do not call it when two active Gesture Managers are present and guess which one should control the avatar.",
        "low",
        unity_observation.gesture_manager_enter_play_mode_sync,
        request_preparer=lambda args, preview: unity_observation.prepare_play_mode_transition_request(
            args, preview, required_scope="avatar",
        ),
        verification_finalize_handler=gesture_manager_enter_play_mode_finalize,
        batch_independent=True,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_gesture_manager_set_parameter",
        "When to use: on the bound Play avatar, set one parameterName/value and retain it, or pass menuPath alone with exact expression control names from menuTree to operate GM's radial Toggle or press and release a Button. "
        "Read actual values and menu edges separately. This tests GM callbacks, not pointer visibility or a VR device. Use as an independent batch step. When NOT to use: do not create parameters, edit Animator assets, change scene files, or call it before Gesture Manager is connected. Negative example: do not use it to add a missing VelocityZ parameter to an AnimatorController.",
        "low",
        unity_observation.gesture_manager_set_parameter_sync,
        batch_independent=True, pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_select_scene_object",
        "When to use: select and ping one exact loaded-scene GameObject so the Unity Inspector shows that object. When NOT to use: do not use selection as proof that an object exists or to mutate scene data. Negative example: do not select an Avatar merely to claim its descriptor is valid.",
        "low",
        unity_observation.select_scene_object_sync,
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_restore_scene_view_shaded",
        "When to use: return the active Unity Scene View to standard Shaded display and scene lighting. When NOT to use: do not use to edit scene assets, materials, or Game View. Negative example: do not use it to fix a shader asset that fails to compile.",
        "low",
        lambda params: unity_observation._scene_view_display_sync(params, "vrc_restore_scene_view_shaded"),
        pre_write_checkpoint_required=False,
    )
    register_write_handler(
        "vrcforge_set_play_mode",
        "When to use: request one explicit Unity Play Mode state. Set isPlaying=false to exit Play Mode and "
        "return to Edit Mode. For cleanup pass the exact playModeTransitionId string returned by the Gesture Manager entry to preserve pre-existing Play or Pause. "
        "退出 Play Mode（包括 Gesture Manager 启动的会话）时，设置 isPlaying=false。 "
        "The result includes Editor state readback. Generic Play does not bind Gesture Manager to an avatar. The dedicated Gesture Manager Play Mode entry binds the exact avatarPath. Project Play callbacks may save or generate assets; "
        "the inverse transition does not undo those writes. When NOT to use: do not treat transition_scheduled as final "
        "verification and do not use it while Unity is compiling or updating. Negative example: do not repeatedly "
        "toggle Play Mode when one pending transition has not completed.",
        "low",
        unity_observation.set_play_mode_sync,
        batch_independent=True,
        request_preparer=lambda args, preview: unity_observation.prepare_play_mode_transition_request(
            args, preview, required_scope="project",
        ),
        verification_finalize_handler=unity_observation.set_play_mode_finalize,
        pre_write_checkpoint_required=False,
    )
    registry.register_tool(
        "vrcforge_inspect_unity_editor_dialogs",
        "When to use: inspect the selected Unity project's native modal dialog, popup window, message and enabled buttons "
        "when Unity looks frozen, is not responding to a Core read, or is waiting for confirmation. "
        "This read-only probe can report Done, OK, Cancel, save, import, overwrite, retry and continue prompts. "
        "Unity 卡住 或 没反应 时，查看原生 弹窗 或 窗口 的文字和可用 按钮。 "
        "When NOT to use: a window title alone does not establish readable content or support for custom-drawn controls. "
        "Negative example: never guess a button from an old screenshot.",
        "read/debug", inspect_unity_editor_dialogs,
        write=False,
    )
    register_write_handler(
        "vrcforge_handle_unity_editor_dialog",
        "When to use: dismiss an exact observed native Unity dialog with action=dismiss (close/cancel only, no source approval or button needed), or press one exact observed native Unity dialog button with action=press. Optionally provide sourceApprovalId to continue an active approved operation using its existing checkpoint; without it, the UI click follows the existing approval flow and claims no checkpoint or rollback. Actual asset writes remain subject to their existing approval and checkpoint rules. Inspect the dialog first. A Reload button can discard unsaved in-memory scene or Editor changes, which cannot be restored. In full-permission mode, handle ordinary confirmations yourself within the approved task. When NOT to use: do not use an old approval, enlarge asset write scope, guess a button, or claim dialog closure proves asset success. Negative example: never press an unrelated overwrite button without the needed approval.",
        "high",
        lambda params: handle_unity_editor_dialog(params, source_approval_lookup=approvals.get_native_dialog_source_approval),
        request_preparer=lambda params, preview: prepare_unity_editor_dialog_action(params, preview, source_approval_lookup=approvals.get_native_dialog_source_approval),
        pre_write_checkpoint_required=False,
    )
    register_authoring_writes(registry, register_write_handler)
    register_world_writes(registry, register_write_handler)
    register_write_handler(
        "vrcforge_build_test_avatar",
        "When to use: start one local-only VRChat SDK Build & Test for an exact loaded avatar after readiness passes, including rechecking a repair within the authorized task. Poll vrcforge_get_build_test_status with the returned jobId. The SDK may assign a local blueprint ID and dirty the scene. Review observed writes and any recovery receipt before continuing. When NOT to use: do not upload, publish, start a second concurrent build, use an ambiguous avatar, or infer success from readiness alone. Negative example: do not call it to publish an avatar to VRChat.",
        "medium",
        unity_job_status.AsyncJobWriter(unity_build.build_test_avatar_sync,
                       registry.external_catalog.tool_by_name(unity_build.BUILD_TEST_STATUS_TOOL),
                       read_once=unity_build.get_build_test_status_sync),
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_build.build_test_avatar_execution_plan,
    )
    register_write_handler(
        "vrcforge_build_and_upload_avatar",
        "When to use: after exact readiness and an explicit user request with visibility specified, build and upload one exact avatar through the public VRChat SDK, then poll vrcforge_get_avatar_upload_status. When NOT to use: do not auto-retry, silently fall back between public/private, run private SDK-panel Auto Fix, upload an ambiguous avatar, or claim local checkpoints can undo remote changes. Negative example: do not call it for local Build & Test.",
        "critical",
        unity_job_status.AsyncJobWriter(
            unity_build.build_and_upload_avatar_sync,
            registry.external_catalog.tool_by_name(unity_build.AVATAR_UPLOAD_STATUS_TOOL),
        ),
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_build.build_and_upload_avatar_execution_plan,
    )
    register_write_handler(
        "vrcforge_set_texture_import_settings",
        "When to use: apply one preview-bound persistent TextureImporter change to one exact texture asset after "
        "the external Agent has selected its size and compression. When NOT to use: do not batch textures, infer "
        "visual priorities, or run a general optimizer; call once per reviewed texture. Negative example: do not "
        "lower every avatar texture merely because one clothing texture is oversized.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_texture_import_settings_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_set_model_import_settings",
        "When to use: apply the approved isReadable change to one exact model asset after reviewing its importer preview. When NOT to use: do not batch models or change texture streaming; call once per reviewed model. Negative example: do not enable Read/Write on every model as a general fix.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_model_import_settings_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_set_material_shader",
        "When to use: assign an exact installed shader to one preview-bound persistent material slot or up to 128 pure material asset assignments with one checkpoint after inspecting shared renderer and asset impact; or edit declared keywordChanges or scalar propertyChanges with optional renderQueue on one saved independent material while retaining its shader and untouched values. For a lilToon second or third main texture layer, use a declared scalar propertyChanges entry for its enable switch (e.g. _UseMain2ndTex), after vrcforge_preview_material_shader_assignment. When NOT to use: do not mix modes, infer rendering settings, edit undeclared/non-scalar properties, batch renderer selectors, replace a material asset, or guess a shader name. Negative example: do not call it to make every material use lilToon.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_material_shader_assignment_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_flatten_material_variant",
        "When to use: flatten one preview-bound exact persistent Material Variant after reviewing inherited-value evidence. When NOT to use: do not use for shader assignment, reparenting, creation, or batches. Negative example: do not flatten an unreviewed material family.",
        "medium", unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_material_variant_flatten_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_set_material_texture",
        "When to use: apply one preview-bound persistent Material texture assignment or 1..128 assignments under one checkpoint, then save and read back every affected material. Each assignment binds an existing Assets Texture2D and a Texture property exposed by the installed shader. A transparent overlay can be assigned to a declared secondary texture slot without replacing the base; this does not toggle the layer. When NOT to use: do not mix assignments with single-target fields, edit pixels, create assets, change shaders, or bypass the checkpoint. Negative example: do not rewrite every material merely because one face texture needs a localized repair.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_material_texture_assignment_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_set_renderer_material_slot",
        "When to use: set one preview-bound Renderer.sharedMaterials slot or up to 256 assignments in one scene, then read back every affected renderer array. Single mode uses rendererPath and slotIndex; batch rows also require rendererComponentId from a read or preview. The batch executionTarget scope is scene or avatar. Slots already using their requested material succeed unchanged; the scene changes in memory only for rows that need editing. When NOT to use: do not mix scenes, target a batch by hierarchy alone, or edit material properties. Negative example: do not swap every face slot merely because one expression overlay renders opaque.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_renderer_material_slot_request,
        batch_member=batch_members.material_slot, batch_verify=batch_members.verify_slot,
        unity_undo_tool="vrc_set_renderer_material_slot",
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_set_constraint_sources",
        "When to use: replace the complete ordered source list of one exact VRChat constraint component after previewing its current identity and scene state. When NOT to use: do not create a constraint, edit UnityEngine constraints, append an inferred source, or target an unsaved scene. Negative example: do not call it merely because an accessory should follow the head.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_constraint_sources_request,
        unity_undo_tool="vrc_set_constraint_sources",
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_convert_unity_constraint",
        "When to use: convert one preview-bound Unity IConstraint to its VRChat SDK equivalent and rebind referenced animation curves, then save and read back the scene. When NOT to use: do not bulk-convert, infer selectors, convert an existing VRChat constraint, or treat SDK issues as success. Negative example: do not call it merely because the avatar has a low performance rating.",
        "medium",
        unity_build.convert_unity_constraint_sync,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_build.convert_unity_constraint_execution_plan,
    )
    register_write_handler(
        "vrcforge_save_scene_object_as_prefab",
        "When to use: save one exact scene object as one new prefab in an existing classified folder below Assets/VRCForgeGenerated/Prefabs after a create-new preview proves the destination is absent. When NOT to use: do not overwrite an existing prefab, unpack or replace the source object, save outside the generated root, or batch objects. Negative example: do not put an Avatar prefab in the Assets/VRCForge plugin folder or update an existing outfit prefab in place.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_scene_object_prefab_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_build_parameter_bit_packed_clone",
        "When to use: create one new source-preserving Avatar clone whose eligible synced parameters are packed by the verified VRCFury build callback, after inspecting exclusions and behavior evidence. When NOT to use: do not modify the source Avatar, use it when the exact callback identity is unavailable, or treat fewer bits as proof of behavioral parity. Negative example: do not pack face-tracking floats merely to reach a smaller parameter count.",
        "high",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_parameter_bit_packed_clone_request,
        manual_approval_resolver=unity_approved_writes.unity_mcp_manual_approval_reason,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_atomic_reference_rename",
        "When to use: perform one preview-bound complete GameObject or parameter rename when every supported inbound reference must migrate atomically. When NOT to use: do not use it for cosmetic display labels, partial reference changes, unknown serialized formats, or multiple unrelated renames. Negative example: do not rename an Animator parameter without also migrating its menu, conditions, clips, contacts, and PhysBone references.",
        "high",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_atomic_reference_rename_request,
        manual_approval_resolver=unity_approved_writes.unity_mcp_manual_approval_reason,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_capture_multi_screenshot",
        "Capture up to four fixed-angle dashboard scene-view artifacts through VRCForge approval. "
        "The only writable targets are the managed dashboard latest PNGs; no Unity project checkpoint or rollback is used. "
        "When to use: the task asks for two or more named angles, full view coverage, comparison, or a multi-angle visual audit (supports hideRendererPaths to temporarily hide clothing Renderers without deactivating GameObjects). "
        "When NOT to use: the task asks for only one current view or one screenshot.",
        "medium",
        capture_avatar_multi_screenshot_approved_sync,
        request_preparer=unity_capture.prepare_capture_multi_screenshot_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
        pre_write_checkpoint_required=False,
        approval_category="visual-capture",
        allow_future_category=True,
    )
    register_write_handler(
        "vrcforge_apply_blendshapes",
        "When to use: apply one or more previewed Blendshape weights in one approved adjustments array. This operation accepts target_weight from 0 to 100, independently of authored frameWeights. Each renderer_path and blendshape_name pair is read back after the batch. Inspect verifiedChanges, skippedAdjustments and, on Core failure, adjustmentResults (actualWeight before recovery, currentWeight after recovery). Use vrcforge_preview_blendshape_apply to read the current and proposed weight first. When NOT to use: do not change animation curves, guess the mesh, or treat a preview as a write. Negative example: a request to inspect weights does not authorize applying them.",
        "medium",
        avatar_tuning_approved_writes.execute_manual_apply,
        unity_undo_tool="vrc_apply_blendshapes",
        request_preparer=avatar_tuning_approved_writes.prepare_manual_apply,
        batch_member=batch_members.blendshapes, batch_verify=batch_members.verify_blendshapes,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_run_face_tuning",
        "When to use: apply an approved face tuning plan with 0 to 100 targets and check weight readback. When NOT to use: do not infer mesh limits from the plan. Negative example: authored frameWeights may exceed this tool range.",
        "high",
        avatar_tuning_approved_writes.execute_face_tuning,
        unity_undo_tool="vrc_apply_blendshapes",
        request_preparer=avatar_tuning_approved_writes.prepare_face_tuning,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_apply_shader_tuning",
        "Apply validated shader/material tuning changes through VRCForge.",
        "high",
        apply_shader_material_plan_approved_sync,
        request_preparer=unity_shaders.prepare_shader_material_apply_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_restore_shader_tuning",
        "Restore the last shader/material tuning undo point.",
        "medium",
        restore_shader_material_plan_approved_sync,
        request_preparer=unity_shaders.prepare_shader_material_restore_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_reapply_tuning_history",
        "Reapply one saved face-tuning history record through VRCForge.",
        "high",
        avatar_tuning_approved_writes.execute_reapply_history,
        unity_undo_tool="vrc_apply_blendshapes",
        request_preparer=avatar_tuning_approved_writes.prepare_reapply_history,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_apply_tuning_preset",
        "Apply one saved face-tuning preset through VRCForge.",
        "high",
        avatar_tuning_approved_writes.execute_apply_preset,
        unity_undo_tool="vrc_apply_blendshapes",
        request_preparer=avatar_tuning_approved_writes.prepare_apply_preset,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_reapply_shader_tuning_history",
        "Reapply one saved shader-tuning history record through VRCForge.",
        "high",
        reapply_shader_tuning_history_approved_sync,
        request_preparer=unity_shaders.prepare_reapply_shader_tuning_history_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_apply_shader_tuning_preset",
        "Apply one saved shader-tuning preset through VRCForge.",
        "high",
        apply_shader_tuning_preset_approved_sync,
        request_preparer=unity_shaders.prepare_apply_shader_tuning_preset_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        unity_protection.AVATAR_ENCRYPTION_ADDON_APPLY_TOOL,
        "Hand off approved Avatar Encryption apply requests to a configured private addon connector.",
        "high",
        apply_avatar_encryption_sync,
    )
    register_write_handler(
        unity_protection.AVATAR_ENCRYPTION_ADDON_REMOVE_TOOL,
        "Hand off approved Avatar Encryption remove requests to a configured private addon connector.",
        "high",
        remove_avatar_encryption_sync,
    )
    register_write_handler(
        "vrcforge_undo_blendshapes",
        "Undo the last Blendshape apply snapshot for an avatar.",
        "medium",
        avatar_tuning_approved_writes.execute_manual_undo,
        unity_undo_tool="vrc_apply_blendshapes",
        request_preparer=avatar_tuning_approved_writes.prepare_manual_undo,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_tuning_writes(register_write_handler, wardrobe_outfit_approved_writes.apply_clothing_fx, preview_clothing_fx)
    register_write_handler(
        "vrcforge_rollback_parameters",
        "Rollback avatar parameter optimization through VRCForge.",
        "medium",
        unity_parameters.rollback_parameter_optimization_sync,
        request_preparer=unity_parameters.prepare_rollback_parameter_optimization_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_setup_outfit",
        "Run Modular Avatar Setup Outfit on an outfit object through VRCForge.",
        "high",
        unity_job_status.AsyncJobWriter(
            partial(wardrobe_outfit_approved_writes.setup_outfit, defer_wait=True),
            registry.external_catalog.tool_by_name("vrcforge_get_setup_outfit_status"), wait_by_default=True),
        await_observation=unity_job_status.await_setup_observation,
        batch_independent=True,
        batch_boundary="Setup requires its own live object snapshot and terminal job readback.",
    )
    from unity_wardrobe_checkpoint import binding_effects, prepare_wardrobe_request

    register_write_handler(
        "vrcforge_add_wardrobe_outfit",
        "when-to-use: after approval, add an installed outfit to an existing Int parameter and FX Equals layer, including the first outfit on a new skeleton. Supply verified object paths and an explicit approved value; omission allocates max+1. Generated clips and menus default to Assets/VRCForgeGenerated. Adds a clip/state/menu. Review and approve existingClipChanges to fill missing switch-back bindings in existing clips without overwriting authored curves. when-NOT-to-use: do not use to instantiate/fit a prefab or claim full runtime switching from this receipt. Negative example: do not recreate a skeleton merely because its strict scan is empty.",
        "high",
        wardrobe_outfit_approved_writes.add_wardrobe_outfit,
        batch_member=staged_writes.wardrobe, batch_verify=staged_writes.verify_wardrobe,
        batch_effects=binding_effects,
        batch_rebind=staged_writes.rebind_assets,
        request_preparer=lambda values, caller_preview: prepare_wardrobe_request(
            values, caller_preview, operation="add_wardrobe_outfit",
            preview=lambda tool, query: wardrobe_outfit_workflows.preview_add_wardrobe_outfit(query),
        ),
    )
    register_write_handler(
        "vrcforge_manage_wardrobe",
        "Manage an existing int-exclusive wardrobe: remove/rename/reorder outfits, set default value, or delete wardrobe bindings through VRCForge.",
        "high",
        wardrobe_outfit_approved_writes.manage_wardrobe,
    )
    register_write_handler(
        "vrcforge_add_outfit_part",
        "Add an int-gated part toggle (e.g. a hat) to one outfit value of an existing int-exclusive wardrobe: create a Bool parameter, author a dedicated FX layer gated on (int Equals N AND bool), set the part scene-default off, and add a menu toggle through VRCForge.",
        "high",
        wardrobe_outfit_approved_writes.add_outfit_part,
    )
    register_write_handler(
        "vrcforge_add_modular_avatar_component",
        "When to use: add or update one installed Modular Avatar component by supported alias or fully-qualified nadena.dev.modular_avatar.core type on an exact scene object. For action=update, use the inspected componentIndex and expectedComponentGlobalObjectId. Scene references use exact hierarchy paths (optionally relative to avatarPath); asset references use exact Assets paths. references maps exact member names to path strings. In fields, scalar/enum members take their declared values; nested AvatarObjectReference values use {referencePath: <path>}, while nested Unity object references use an asset path string. Each supplied list replaces the entire field. Read the current list first, include all entries to keep, and use [] to clear it. Default action=add retains add behavior. When NOT to use: do not use it for VRCFury features, types outside the Modular Avatar namespace, or bulk avatar conversion. Negative example: do not use generic add_component for MA, generic set_property for existing MA structured fields, or duplicates to work around an update.",
        "medium",
        wardrobe_outfit_approved_writes.add_modular_avatar_component,
        verification_finalize_handler=unity_checkpoint_io.finalize_add_modular_avatar_component_verification_sync,
    )
    register_write_handler(
        "vrcforge_create_component_feature",
        "When to use: create one preview-bound NEW VRCFury Toggle or Armature Link on an exact saved-scene object through the installed VRCFury public API, then verify serialized readback and the saved scene. Provide scenePath as an exact Assets/.../*.unity path and gameObjectPath as a slash-delimited scene-root hierarchy path without leading/trailing slash, backslash, or . / .. segments. Supply feature fields flat, under arguments, or under params; if both nested forms are supplied, arguments takes precedence, so send only one. Existing-feature editing and deletion are unsupported. When NOT to use: do not use it when VRCFury is absent or to create Modular Avatar components. Negative example: do not call it to add a Modular Avatar Menu Installer or replace an existing VRCFury feature.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_component_feature_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_create_wardrobe",
        "when-to-use: create an explicitly approved new one-value wardrobe skeleton (Int parameter, default FX state and menu). The receipt verifies that skeleton only. Install the first outfit separately, use preview_add_wardrobe_outfit/add_wardrobe_outfit, complete approved mutual-exclusion curves, then fresh-scan. when-NOT-to-use: do not treat this as a complete wardrobe or repeat creation to satisfy add_outfit's strict gate. Negative example: an empty scan does not prove absence of existing structure.",
        "high",
        wardrobe_outfit_approved_writes.create_wardrobe,
        batch_independent=True,
        batch_boundary="The parameter, FX and menu edits already share a dedicated approval and checkpoint.",
        request_preparer=lambda values, caller_preview: prepare_wardrobe_request(
            values, caller_preview, preview=lambda tool, query: {
                "vrc_ensure_expression_parameter": unity_animation.ensure_expression_parameter_sync,
                "vrc_ensure_animator_state": unity_animation.ensure_animator_state_sync,
                "vrc_ensure_expression_menu_control": unity_animation.ensure_expression_menu_control_sync,
            }[tool](query, preview=True),
        ),
    )
    register_write_handler(
        "vrcforge_ensure_expression_parameter",
        "When to use: create or update an approved expression parameter after checking type, default, sync and menu or FX references. When NOT to use: do not infer runtime effects. Negative example: a declared parameter alone does not activate a toggle.",
        "medium",
        lambda params: unity_animation.ensure_expression_parameter_sync(params, preview=False),
        request_preparer=lambda values, caller_preview: unity_animation.prepare_ensure_primitive_request(
            values, caller_preview, build_request=build_ensure_expression_parameter_request,
            preview_core=unity_animation.ensure_expression_parameter_sync, expected_action="ensure_expression_parameter",
        ),
    )
    register_write_handler(
        "vrcforge_ensure_expression_menu_control",
        "When to use: create or update an approved menu control and verify its binding and destination page. When NOT to use: do not infer live switching. Negative example: a saved control does not verify animation playback.",
        "medium",
        lambda params: unity_animation.ensure_expression_menu_control_sync(params, preview=False),
        request_preparer=lambda values, caller_preview: unity_animation.prepare_ensure_primitive_request(
            values, caller_preview, build_request=build_ensure_expression_menu_control_request,
            preview_core=unity_animation.ensure_expression_menu_control_sync, expected_action="ensure_expression_menu_control",
        ),
    )
    register_write_handler(
        "vrcforge_ensure_animator_state",
        "When to use: apply an approved preview for one state and optional transition on an exact controllerPath, or omit controllerPath to use the Avatar FX controller when available. Omit writeDefaults to preserve an existing state or resolve the Avatar convention for a new one. A generated Off-state motion includes a placeholder timing curve. When NOT to use: do not normalize multiple states. Negative example: adding a transition does not authorize flipping Write Defaults on its destination state.",
        "high",
        lambda params: unity_animation.ensure_animator_state_sync(params, preview=False),
        request_preparer=lambda values, caller_preview: unity_animation.prepare_ensure_primitive_request(
            values, caller_preview, build_request=build_ensure_animator_state_request,
            preview_core=unity_animation.ensure_animator_state_sync, expected_action="ensure_animator_state",
        ),
    )
    register_write_handler(
        "vrcforge_write_avatar_descriptor",
        "Update selected VRCAvatarDescriptor fields through VRCForge.",
        "medium",
        lambda params: unity_animation.write_avatar_descriptor_sync(params, preview=False),
        unity_undo_tool="vrc_write_avatar_descriptor",
        batch_independent=True,
        batch_boundary="Descriptor references use their own in-memory scene undo.",
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
        fresh_readback_required=True,
    )
    register_write_handler(
        "vrcforge_write_animation_curve",
        "Create, replace, delete, or retarget one AnimationClip binding, or atomically set curves on one or more existing clips. For shader Color/Vector animation, supply explicit curves for every component to preserve; alpha-only animation can leave RGB zero rather than inherit the material. See the input schema example; substitute inspected original values. Verified asset readback confirms stored curves, not runtime MaterialPropertyBlock values or transitions. Static material values are not runtime override values. When to use: exact single or batch curve authoring. When NOT to use: unbounded/new multi-clip creation, general workflow planning, or silent overwrite.",
        "medium",
        lambda params: unity_animation.write_animation_curve_sync(params, preview=False),
        request_preparer=unity_animation.prepare_animation_curve_request,
        batch_member=batch_members.curves, batch_verify=batch_members.verify_curves,
        batch_rebind=batch_members.rebind_curves,
    )
    register_write_handler(
        "vrcforge_manage_expression_parameters",
        "Delete, rename, reorder, or update existing expression parameters through VRCForge.",
        "high",
        lambda params: unity_animation.manage_expression_parameters_sync(params, preview=False),
    )
    register_write_handler(
        "vrcforge_manage_expression_menu",
        "Create, update, delete, or reorder expression menu controls through VRCForge.",
        "high",
        lambda params: unity_animation.manage_expression_menu_sync(params, preview=False),
        request_preparer=unity_animation.prepare_expression_menu_request,
    )
    register_write_handler(
        "vrcforge_manage_fx_animator",
        "When to use: create, update, or delete layers, states, parameters and transitions on an exact controllerPath, or omit controllerPath to use the Avatar FX controller when available. avatarPath identifies the Avatar when needed. Single ensure_layer creates only that layer; single ensure_state creates a missing layer and state. If Write Defaults are mixed, pass an explicit writeDefaults boolean for a new state. update_state requires an existing state. Batch mode requires controllerPath and existing unambiguous layers; it never creates controllers or layers. For batch motionClipPath, supply animatorRootPath for scene binding validation or assetOnly=true for reusable asset-only authoring. Preview and approve the complete batch. When NOT to use: do not assume a batch creates missing layers or controllers, delete referenced parameters, or use multiple controllers in one request. Negative example: a changed controller requires a new preview.",
        "high",
        lambda params: unity_animation.manage_fx_animator_sync(params, preview=False),
    )
    register_write_handler(
        "vrcforge_add_outfit",
        "when-to-use: install an exact prefab after approval, optionally unpack and run Setup Outfit. manageWardrobe=true binds to an existing strict verified wardrobe; false installs without scanning, creating or binding a wardrobe, including first-outfit preparation. For a new skeleton then use preview_add_wardrobe_outfit/add_wardrobe_outfit with exact objects and an explicit approved value. when-NOT-to-use: do not bootstrap a one-value skeleton with manageWardrobe=true or reinstall an existing outfit. Negative example: repeating create_wardrobe does not satisfy the strict gate.",
        "high",
        wardrobe_outfit_approved_writes.add_outfit,
        request_preparer=wardrobe_outfit_approved_writes.prepare_add_outfit,
        batch_member=batch_members.outfit, batch_verify=batch_members.verify_outfit,
        batch_independent=True,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_import_outfit_package",
        "When to use: import an approved UnityPackage or copy every file in a loose outfit folder or one authorized PNG/JPG/JPEG into Assets/. Import .unitypackage files, asset folders or images for clothing, furniture and scene assets. A single image leaves source .meta behind. Use its filename in avatarTexturePaths for avatar material use. Use the exact packagePath and plan the import before approval. For new loose PNG/JPG/JPEG files without source .meta that will be assigned to avatar materials, pass the same exact source-folder-relative avatarTexturePaths used in the plan. The approved import enables streaming on those textures when mipmaps are enabled and returns avatarTextureReadback before a separate material assignment. targetFolder is created for loose folders and single images; UnityPackages retain their recorded paths. Code-bearing imports require the full-project checkpoint. The loose-folder receipt names C# scripts that Unity compiles and compatible DLLs it loads. When NOT to use: do not modify existing texture importers, assign material slots, pick a primary model among multiple FBX files, or use this as a general archive extractor. Negative example: leave a UI icon out of avatarTexturePaths.",
        "medium",
        wardrobe_outfit_approved_writes.import_package,
        batch_boundary="Package imports may reload code. Each package requires its own job, checkpoint and recovery.",
        await_observation=unity_import_jobs.await_import_observation, batch_independent=True,
        risk_level_resolver=classify_prepared_outfit_import_risk,
        manual_approval_resolver=prepared_outfit_import_manual_confirmation_reason,
        request_preparer=wardrobe_outfit_approved_writes.prepare_import_package,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
        verification_profile="unity_asset_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_add_component",
        f"When to use: {COMPONENT_CONFIGURATION_GUIDANCE} after reading the exact component type and binding one scene GameObject, add a legal built-in or custom MonoBehaviour component through approval. Verified scene-only changes use Unity Undo. Component callbacks can affect assets and follow the project backup setting. Inspect the returned component and project after dispatch. When NOT to use: do not add an unknown component type without checking its exact assembly-qualified identity or bypass the checkpoint/approval path. Negative example: do not treat a custom plugin MonoBehaviour addition as scene-only; use vrcforge_preview_add_modular_avatar_component then vrcforge_add_modular_avatar_component for Modular Avatar types.",
        "medium",
        unity_scene.add_component_sync,
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_remove_component",
        "When to use: remove one exact bound Unity Component from its scene GameObject through approval. Verified scene-only changes use Unity Undo. Removal callbacks can affect assets and follow the project backup setting. When NOT to use: do not remove by an ambiguous type or stale component identity. Negative example: do not remove a different component than the exact type and GlobalObjectId approved for this request.",
        "medium",
        unity_scene.remove_component_sync,
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_set_property",
        f"When to use: {COMPONENT_CONFIGURATION_GUIDANCE} use changes for one atomic batch of distinct direct serialized fields on a single MonoBehaviour, or assign one component value through approval, using propertyPath for a direct field/property or serializedPropertyPath for a serialized nested scalar, Array.data[n] element or object-reference leaf. Read the exact component first. When NOT to use: do not mix both paths, invoke methods or edit unknown fields. Negative example: use the discovered menu execution tool for a plugin setup callback.",
        "medium",
        unity_scene.set_component_property_sync,
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    from unity_editor_extension_tools import diagnostic_fix_request
    register_write_handler(
        "vrcforge_apply_diagnostic_fix",
        "When to use: invoke one native autoFix.action selected from the current NDMF or SDK report within the authorized repair task, through the active permission mode and full-project checkpoint policy. Use the diagnostic's original message and associated targets. Recheck the SDK validation refresh or run a fresh NDMF build as required by the repair. Inspect any partial effects and follow the matching checkpoint recovery. When NOT to use: do not fix all warnings in bulk, guess callback scope, upload, or substitute a custom algorithm for a native fix. Negative example: a returned callback with no fresh validation does not establish that the warning is resolved.",
        "high", unity_editor.diagnostic_fix_sync,
        approved_execution_plan_builder=lambda args: [("vrc_apply_diagnostic_fix", diagnostic_fix_request(args))],
    )
    from unity_editor_extension_tools import editor_menu_request
    register_write_handler(
        "vrcforge_execute_unity_editor_menu",
        "When to use: after inspecting editor capabilities, trigger one exact discovered menu through the active permission mode and checkpoint policy. If the target menu depends on Unity's current selection, pass known target object identities in selectionGlobalObjectIds. Inspect the resulting objects, assets or window after dispatch. Inspect partial effects and follow the matching checkpoint recovery if the callback fails. When NOT to use: do not assume dispatch completed setup, rely on an unknown current selection, or bypass a supported property writer. Negative example: opening a setup window does not complete an avatar configuration.",
        "high", unity_editor.execute_unity_editor_menu_sync, batch_independent=True,
        approved_execution_plan_builder=lambda args: [("vrc_execute_unity_editor_menu", editor_menu_request(args))],
    )
    register_write_handler(
        "vrcforge_create_gameobject",
        "when-to-use: Create an empty GameObject or Unity primitive with explicit approval. An in-memory readback confirms the edit only. Use a verified save of that scene for persistence. when-NOT-to-use: Do not instantiate assets. Negative example: clone a prefab.",
        "medium",
        unity_scene.create_gameobject_sync,
        unity_undo_tool="vrc_create_gameobject",
        approval_category="scene-object-create",
        allow_future_category=True,
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_rename_gameobject",
        "When to use: rename one exact scene GameObject by globalObjectId or hierarchy path and scenePath. When NOT to use: do not rename asset files or guess among ambiguous objects. Negative example: do not rename every Body object in loaded scenes.",
        "low",
        unity_scene.rename_gameobject_sync,
        unity_undo_tool="vrc_rename_gameobject",
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_reparent_gameobject",
        "When to use: move one exact scene GameObject under an exact parent in the same scene or set zero-based siblingIndex. For duplicate paths use globalObjectId and newParentGlobalObjectId; omit the parent for scene root. For sorting without changing animation paths, select the current parent. When NOT to use: do not move objects between scenes or create hierarchy cycles. Negative example: do not move an Avatar under its own child.",
        "medium",
        unity_scene.reparent_gameobject_sync,
        unity_undo_tool="vrc_reparent_gameobject",
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_set_gameobject_layer",
        "When to use: set one scene object's layer through approval. Keep the checkpoint unless explicitly waived. When NOT to use: Do not edit project settings. Negative example: change the collision matrix.",
        "low",
        unity_scene.set_gameobject_layer_sync,
        unity_undo_tool="vrc_set_gameobject_layer",
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_set_gameobject_active",
        "When to use: change one or a batch (items) of exact GameObjects' active-self state in the open scene in a single Unity Undo group (supports editModePreview). The scene remains unsaved. "
        "When NOT to use: do not use SetActive(false) to inspect occluded body parts under MA Shape Changer (use capture hideRendererPaths instead); use "
        "vrcforge_toggle_scene_object with saveAssets=false for explicitly authorized ephemeral preview toggles.",
        "low",
        unity_scene.set_gameobject_active_sync,
        unity_undo_tool="vrc_set_gameobject_active",
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=unity_checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_duplicate_scene_object",
        "When to use: duplicate one exact saved-scene hierarchy under one exact parent as a create-new sibling or child after previewing both identities. When NOT to use: do not overwrite, replace, move, or rename an existing object, copy across an unsaved scene, or use it when a prefab instance is required. Negative example: do not call it to replace FinalAvatar with a duplicate.",
        "medium",
        unity_asset_previews.duplicate_scene_object_sync,
        unity_undo_tool=DUPLICATE_SCENE_OBJECT_TOOL,
        request_preparer=lambda params, caller_preview: unity_approved_writes.prepare_unity_mcp_write_request(
            build_scene_object_copy_wrapper_arguments(params or {}, DUPLICATE_SCENE_OBJECT_TOOL),
            caller_preview,
        ),
        risk_level_resolver=unity_asset_previews.classify_duplicate_scene_object_risk,
    )
    register_write_handler(
        "vrcforge_duplicate_project_asset",
        "When to use: create one independent, create-new Unity authoring asset below Assets/VRCForgeGenerated after an exact verified preview. Single-copy mode may preview and create missing destination parent folders atomically with the copy; the preview lists those folders. Batch copies (1..128) require existing destination parent folders and run under one checkpoint. This lets a final Avatar be edited without mutating imported shared source assets. Choose a folder classified by Avatar and asset type; never place project output in Assets/VRCForge. "
        "When NOT to use: do not overwrite, move, merge, delete, import, or copy scripts, DLLs, prefabs, textures, or arbitrary files. "
        "Negative example: do not call this tool with an existing destination or use it to clone a whole package.",
        "medium",
        duplicate_project_asset_sync,
        batch_member=staged_writes.asset_copies, batch_verify=staged_writes.verify_asset_copies,
        batch_rebind=staged_writes.rebind_copies,
        request_preparer=lambda params, caller_preview: unity_approved_writes.prepare_unity_mcp_write_request(
            build_project_asset_copy_wrapper_arguments(params or {}),
            caller_preview,
        ),
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_duplicate_scene_asset",
        "When to use: create one independent saved Assets scene copy after an exact preview, optionally making the copy the only open active scene. "
        "When NOT to use: do not overwrite, move, rename, merge, silently save dirty scenes, or bypass Unity AssetDatabase. "
        "Negative example: do not call it to replace Assets/2.unity in place.",
        "medium",
        duplicate_scene_asset_sync,
        request_preparer=lambda params, caller_preview: unity_approved_writes.prepare_unity_mcp_write_request(
            build_scene_asset_duplicate_wrapper_arguments(params or {}),
            caller_preview,
        ),
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_move_asset",
        "When to use: move or rename one exact Unity asset or folder below Assets while preserving its GUID and .meta through approval. Preview both paths, then inspect the verified destination and Console. When NOT to use: replacing an existing asset, moving an asset under Packages, or moving a scene GameObject. Negative example: use reparent_gameobject to move a GameObject under another scene parent.",
        "medium", unity_approved_writes.unity_mcp_write_sync,
        request_preparer=prepare_move_asset_request,
        checkpoint_prepare_handler=unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_unpack_prefab",
        "When to use: unpack one exact prefab instance after vrcforge_preview_unpack_prefab and explicit approval; the request rechecks and freezes current object, prefab, dependency and scene identities. When NOT to use: do not pass preview=true, unpack an already plain object, or reuse stale target references after unpack. Negative example: use vrcforge_preview_unpack_prefab for inspection, then rebind after the approved persisted unpack.",
        "high",
        unity_import_jobs.unpack_prefab_sync,
        unity_undo_tool="vrc_unpack_prefab",
        request_preparer=unity_import_jobs.prepare_unpack_prefab_request,
        batch_member=batch_members.unpack, batch_verify=batch_members.verify_unpack,
    )
    register_write_handler(
        "vrcforge_install_vpm_package",
        "When to use: install a requested VPM package through the sealed vrc-get adapter. ALCOM/VCC are optional UI handoffs. "
        "targetSatisfied reports the package file readback and unityRefreshRequired reports a pending Editor refresh. "
        "When NOT to use: do not use installation to refresh Unity or verify runtime state. Negative example: installed files do not prove Unity has detected the package.",
        "medium",
        package_install_approved_write.execute, batch_independent=True,
        request_preparer=package_install_approved_write.prepare,
        closed_project_archive_check=unity_checkpoint_io._checkpoint_restore_editor_is_definitely_closed,
        external_mcp_capability="sealed_vrc_get_install_v1",
    )
    register_write_handler(
        "vrcforge_refresh_asset_database",
        "when-to-use: refresh one exact selected Unity project's AssetDatabase after externally installed or replaced assets must be discovered, optionally resolving Package Manager dependencies only when requested. when-NOT-to-use: do not call it just to inspect project state, do not enable package resolution unless needed, and do not treat a successful refresh as proof that compilation succeeded. Negative example: do not refresh an unrelated project because another Unity window has stale assets. This is a low-risk editor refresh atom; compilation or initialization is reported separately and does not make the refresh itself destructive.",
        "low",
        unity_import_jobs.refresh_asset_database_sync, batch_independent=True,
        approved_execution_plan_builder=unity_import_jobs.build_refresh_asset_database_execution_plan,
        pre_write_checkpoint_required=unity_import_jobs._refresh_asset_database_checkpoint_required,
        verification_profile="unity_refresh_console",
        verification_finalize_handler=lambda arguments, baseline, result: unity_console_completion_verifier.finalize(
            "unity_refresh_console", arguments, baseline, result,
        ),
    )
    register_write_handler(
        "vrcforge_configure_optimizer_component",
        "Configure one delegated optimizer component on an avatar after approval; no external agent direct apply is exposed.",
        "high",
        unity_optimization.configure_optimizer_component_sync,
        request_preparer=unity_optimization.prepare_configure_optimizer_component_request,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_prepared_execution_plan,
    )
    register_write_handler(
        "vrcforge_restore_safe_backup",
        "Restore files from a safe backup snapshot through VRCForge.",
        "high",
        unity_backup.restore_safe_backup_sync,
    )
    register_checkpoint_writes(register_write_handler, approvals, checkpoint_recovery)
    register_write_handler(
        "vrcforge_save_asset",
        "When to use: preview and save one exact existing dirty project asset in the authorized task through the active permission mode. It saves only that asset, and a clean asset is a no-op. When NOT to use: do not use for Scenes, project-wide SaveAssets, implicit persistence, or a different path. Negative example: use vrcforge_scene_save for a Scene and do not save other dirty assets as a side effect.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=lambda params, _preview: (build_save_asset_wrapper_arguments(params or {}), None),
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_scene_transition",
        "When to use: after preview and approval, use one exact scene operation. For a dirty loaded scene, call set_active only to select the already-loaded scene, then call vrcforge_scene_save separately to persist it; set_active itself never saves. When NOT to use: never open_single, new_saved, or reload_saved while any loaded scene is dirty; never unload a dirty target or the last loaded scene; do not substitute a transition for vrcforge_scene_save. Negative example: do not reload a dirty scene to discard edits.",
        "high",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=lambda params, preview: unity_approved_writes.prepare_stage1_atomic_request(params, preview, SCENE_TRANSITION_TOOL),
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
        fresh_readback_required=True,
    )
    register_write_handler(
        "vrcforge_texture_patch",
        "When to use: create a new PNG by applying a uniform color to one bounded region or mask of an exact source texture, preserving pixels outside the patch and in protected regions. When NOT to use: do not alpha composite two color images, bake material layers, inpaint, generate imagery, overwrite a source/output, edit non-PNG assets, or bind a material. Negative example: do not use this to redesign a whole texture or replace vrcforge_set_material_texture.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=lambda params, preview: unity_approved_writes.prepare_stage1_atomic_request(params, preview, TEXTURE_PATCH_TOOL),
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
        fresh_readback_required=True,
    )
    register_write_handler(
        "vrcforge_user_adjustment_handoff",
        "When to use: prepare, finalize, or abort a checkpointed cross-turn Unity Scene handle that lets the user manually drag one exactly identified Transform, skinned bone, constrained object, or PhysBone chain. When NOT to use: do not guess by hierarchy path, continue after Scene/Avatar/object replacement, or delete user changes on finalize failure. Negative example: do not use this for unattended automatic placement.",
        "high",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=lambda params, preview: unity_approved_writes.prepare_stage1_atomic_request(params, preview, USER_ADJUSTMENT_HANDOFF_TOOL),
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
        fresh_readback_required=True,
    )
    register_write_handler(
        "vrcforge_save_new_scene",
        "when-to-use: save the active unsaved Unity scene to an exact new Assets .unity path and persist the assets listed in the approval. when-NOT-to-use: do not overwrite an existing scene or metadata file, replace scene contents, or save assets outside the approved list. Negative example: do not call this to inspect a scene.",
        "medium",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=unity_approved_writes.prepare_save_new_scene_request,
        batch_independent=True,
        batch_boundary="The first save binds an unsaved scene handle and a new destination separately.",
        checkpoint_prepare_handler=unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        "vrcforge_unity_mcp_write",
        "Run a static VRCForge Unity MCP write with approval and the selected operation's rollback policy.",
        "high",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=unity_approved_writes.prepare_unity_mcp_write_request,
        manual_approval_resolver=unity_approved_writes.unity_mcp_manual_approval_reason,
        checkpoint_prepare_handler=unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_unity_mcp_write_execution_plan,
    )
    register_write_handler(
        GENERATED_ASSET_RELOCATION_TOOL.replace("vrc_", "vrcforge_", 1),
        "Relocate exact generated Unity assets out of the VRCForge plugin directory while preserving GUIDs.",
        "high",
        unity_approved_writes.unity_mcp_write_sync,
        request_preparer=lambda params, caller_preview: unity_approved_writes.prepare_unity_mcp_write_request(
            build_generated_asset_relocation_wrapper_arguments(params or {}),
            caller_preview,
        ),
        manual_approval_resolver=unity_approved_writes.unity_mcp_manual_approval_reason,
        checkpoint_prepare_handler=unity_checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=build_generated_asset_relocation_execution_plan,
    )
    register_write_handler(
        "vrcforge_export_vrm",
        "Export one selected humanoid scene avatar as validated VRM 1.0 through an installed compatible UniVRM package. Requires author metadata, confirmRights=true, approval, and a pre-write checkpoint.",
        "medium",
        unity_approved_writes.export_vrm_sync,
        risk_level_resolver=lambda params: "high" if normalize_bool(params.get("overwrite")) else "medium",
        requires_approved_execution_context=True,
        approved_execution_plan_builder=unity_approved_writes.build_export_vrm_execution_plan,
    )
    register_write_handler(
        "vrcforge_toggle_scene_object",
        "When to use: toggle one or a batch (items) of exact scene objects in memory within a single Unity Undo group (edit-mode preview; restore with restoreItems or Undo). "
        "When NOT to use: this never saves the scene, even when saveAssets is supplied, and does not replace hideRendererPaths for MA Shape Changer occlusion checks.",
        "medium",
        unity_backup.toggle_scene_object_sync,
        unity_undo_tool="vrc_toggle_scene_object",
    )
    register_write_handler(
        "vrcforge_remap_skinned_mesh_bone",
        "When to use: remap one exact SkinnedMeshRenderer bone slot or a chain via items on one renderer with one Undo through approval. When NOT to use: do not guess slots, mix renderers, or bypass atomic readback. Negative example: do not call this without a confirmed expectedCurrentBonePath and expectedMeshName.",
        "high",
        unity_skinning.remap_skinned_mesh_bone_sync,
        unity_undo_tool="vrc_remap_skinned_mesh_bone",
    )
    register_write_handler(
        "vrcforge_shell_execute",
        "Execute an approved high-risk shell command.",
        "high",
        execute_shell_payload,
    )
    missing_core_targets = core_write_targets.difference(
        approvals.registered_write_target_names()
    )
    if missing_core_targets:
        raise RuntimeError(
            "VRCForge Unity write registry is incomplete: "
            + ", ".join(sorted(missing_core_targets))
        )
