from __future__ import annotations

from functools import partial

from backend.application import recoveries
from backend.common.values import ensure_dict
from backend.host.register_writes import COMPONENT_CONFIGURATION_GUIDANCE
from backend.sessions import project_index, repair as session_repair
from backend.transport.errors import with_unity_http_errors
from backend.unity import (
    animation as unity_animation,
    approved_writes as unity_approved_writes,
    backup as unity_backup,
    build as unity_build,
    capture as unity_capture,
    core_install,
    editor as unity_editor,
    inspection as unity_inspection,
    job_status as unity_job_status,
    scene as unity_scene,
    skinning as unity_skinning,
    tuning as avatar_tuning,
    validation as unity_validation,
)
from backend.workspace import (
    processes as workspace_processes,
    projects as workspace_projects,
)
from backend.workspace.connection import build_agent_dashboard_request
from dashboard_api_models import (
    AvatarBlendshapeListRequest,
    AvatarEncryptionPlanRequest,
    AvatarEncryptionPreviewRequest,
    AvatarEncryptionResearchRequest,
    AvatarEncryptionScanRequest,
    ShaderMaterialScanRequest,
    VisionCaptureStatusRequest,
)
from optimization_service import (
    OPTIMIZATION_TOOL_DEFINITIONS,
    STABLE_OPTIMIZATION_APPLY_REQUEST_DEFINITIONS,
)
from project_chat_store_read_service import inspect_project_chat_store
from tuning_record_discovery import page_tuning_records


def register_avatar_workflows(
    *,
    registry,
    addon_inspection,
    build_test_readiness_sync,
    build_validation_report_sync,
    checkpoint_recovery,
    external_catalog,
    gesture_manager_status_sync,
    optimization,
    package_install_workflows,
    package_search,
    recheck_interrupted_apply_recovery,
    shader_vision_protection,
    wardrobe_outfit_workflows,
) -> None:
    registry.register_tool("vrcforge_list_avatars", "List avatars from the current Unity project.", "read/debug", lambda params: avatar_tuning.AVATAR_TUNING_WORKFLOWS.read_avatars(build_agent_dashboard_request(params)), write=False)
    registry.register_tool(
        "vrcforge_scan_blendshapes",
        "Read avatar blendshape names, current weights, authored frameWeights and renderer identity. For possible overrides inspect vrcforge_scan_blendshape_drivers. "
        "When to use: pass blendshapeNames for known exact case-sensitive names and rendererPaths for known renderers "
        "(filtered scans also return otherActiveBlendshapes for non-zero sibling keys); "
        "pass nonZeroOnly=true to list Edit-mode static non-zero weights grouped by renderer with counts (excludes FX/MA/AAO drivers). "
        "scope=face lists face-related shapes including expressions; scope=face_static lists evidence-classified "
        "static sculpt candidates and a bounded preview of ambiguous shapes; use scope=face_unknown to inspect "
        "the full ambiguous set; scope=all preserves the complete inventory. "
        "When NOT to use: do not treat face as a static-sculpt filter, assume nonZeroOnly covers FX/MA/AAO drivers, or use this read tool to change weights/materials. "
        "Negative example: 'set the dress blendshape to 100' requires a separate approved write.",
        "read/debug",
        lambda params: avatar_tuning.AVATAR_TUNING_WORKFLOWS.read_avatar_blendshapes(AvatarBlendshapeListRequest(
            **build_agent_dashboard_request(params).model_dump(),
            rendererPaths=params.get("rendererPaths"),
            blendshapeNames=params.get("blendshapeNames"),
            nonZeroOnly=params.get("nonZeroOnly", False),
        )),
        write=False,
    )
    registry.register_tool("vrcforge_scan_materials", "When to use: read actual material slots, shader names, and null slots for specific renderers. For a face/body or other named object, first discover its exact path with vrcforge_get_gameobject, then pass rendererPaths for only those objects. Use indexOnly to inventory or tune materials of an Avatar or any scene object. When NOT to use: do not use inventory pages to infer whether a specific slot is empty, or use the scan to assign materials. Negative example: a missing inventory row does not prove a null material slot.", "read/debug", lambda params: shader_vision_protection.scan_shader_materials(ShaderMaterialScanRequest(**params)), write=False)
    registry.register_tool(
        "vrcforge_inspect_blendshape_impact",
        "When to use: measure affected bone paths and humanoid regions, inward or outward deltas, and exact vertex overlap "
        "for active shape keys and any explicitly selected keys on the same mesh. Follow the page offsets. Check occluded areas separately with boneRegion on the evaluated pose. "
        "When NOT to use: do not infer exclusivity, built avatar appearance, or edit weights. "
        "Negative example: an overlapping pair does not authorize resetting either shape.",
        "read/debug", partial(unity_inspection.read_blendshape_facts_sync, "vrc_inspect_blendshape_impact"), write=False,
    )
    registry.register_tool(
        "vrcforge_scan_blendshape_drivers",
        "When to use: inspect exact renderer paths and shape names in Edit Mode, then repeat the same query in Play. "
        "Separate prefab source, instance, FX conditions and curves, live bindings, weights including zero and observed mesh topology. "
        "Check evidenceScope and omissions. Observed topology alone does not verify the final build. "
        "Follow nextFxClipOffset as fxClipOffset with unchanged filters until null. Only continuous readable pages from zero complete a scan. "
        "unresolvedFxTargets lists targets not visible under the current root. Multiple drivers do not prove a conflict. Reports FX, Merge Animator, MA Shape Changer and Sync, and Avatar Optimizer mesh removal as separate authored facts. "
        "When NOT to use: do not assume authored drivers are evaluating live, switch wardrobe settings, or edit assets. "
        "Negative example: an inactive Shape Changer's authored Delete is not a live deletion.",
        "read/debug", partial(unity_inspection.read_blendshape_facts_sync, "vrc_scan_blendshape_drivers"), write=False,
    )
    for name, reader, collection in (
        ("vrcforge_list_shader_tuning_history", shader_vision_protection.read_shader_tuning_history, "records"),
        ("vrcforge_list_shader_tuning_presets", shader_vision_protection.read_shader_tuning_presets, "presets"),
        ("vrcforge_list_tuning_history", avatar_tuning.AVATAR_TUNING_WORKFLOWS.list_tuning_history, "records"),
        ("vrcforge_list_tuning_presets", avatar_tuning.AVATAR_TUNING_WORKFLOWS.list_tuning_presets, "presets"),
    ):
        registry.register_tool(
            name,
            "Read saved " + ("shader/material" if "shader" in name else "face/blendshape")
            + " tuning " + collection + " with exact IDs and paginated changes. "
            "when-to-use: discover an existing historyId or presetId before selecting a saved tuning operation; follow nextOffset while hasMore. "
            "when-NOT-to-use: do not use to apply or undo changes, inspect live values, or claim records belong to the current project; applying a preset requires a separate approved write.",
            "read/debug",
            lambda params, reader=reader, collection=collection: page_tuning_records(reader, collection, params),
            write=False,
        )
    registry.register_tool("vrcforge_scan_modular_avatar", "Detect the Modular Avatar package and scan avatars for Modular Avatar components.", "read/debug", lambda params: addon_inspection.scan_addon_framework_sync("modular_avatar", params or {}), write=False)
    registry.register_tool("vrcforge_inspect_modular_avatar_component", "when-to-use: read a Modular Avatar component's presence, count, type, scene dirty state, references and writable nested field shapes before configuring it. For empty or unresolved references, read the intended root with vrcforge_read_avatar_descriptor, then check the target hierarchy with vrcforge_get_gameobject and the field value with vrcforge_get_property; reuse evidence already read. VCC installing the SDK does not attach a Descriptor to arbitrary objects. when-NOT-to-use: inspection does not write; for example, do not use it to apply a Bindings or Objects change.", "read/debug", unity_backup.inspect_modular_avatar_component_sync, write=False)
    registry.register_tool("vrcforge_scan_vrcfury", "Detect the VRCFury package and scan avatars for VRCFury components.", "read/debug", lambda params: addon_inspection.scan_addon_framework_sync("vrcfury", params or {}), write=False)
    registry.register_tool("vrcforge_scan_avatar_items", "Scan avatar hierarchy items including wardrobe-related objects and component types.", "read/debug", wardrobe_outfit_workflows.scan_avatar_items, write=False)
    registry.register_tool("vrcforge_scan_fx_animator", "When to use: inspect any exact AnimatorController with controllerPath, or omit it to inspect the Avatar FX controller when available, including whether Write Defaults (WD) are mixed. For author prefab weights, pass avatarPath and authorDefaultsRendererPath with exact authorDefaultsBlendshapeNames or measureSourceChestSizeKeys=true. Use writeDefaultsStatus, observed counts and state examples. Incomplete samples do not establish a convention. When NOT to use: do not modify controller assets or infer runtime behavior from an asset scan. Negative example: an empty transition list does not prove a scene object is wired to the controller.", "read/debug", unity_inspection.scan_fx_animator_sync, write=False)
    registry.register_tool("vrcforge_scan_animation_bindings", "When to use: inspect exact bindings and keys in named AnimationClips, or discover bindings on an avatar/controller; prefer clipPaths plus case-sensitive bindingSelectors for a narrow read, then bindingView=index/details and follow paging.nextRequest or each binding's nextKeyRequest. With avatarPath, bindingTargets reports object resolution for returned rows (all scanned bindings in legacy mode). Unresolved paths are relative to that root at read time. When NOT to use: mesh geometry, shader/material properties, or paging through unrelated clips to answer a few known bindings. Negative example: for one named clip's m_IsActive curve, do not enumerate the whole project; select that exact clip and binding.", "read/debug", unity_inspection.scan_animation_bindings_sync, write=False)
    registry.register_tool("vrcforge_scan_avatar_controls", "When to use: inspect menuPages against SDK menuCapacity, traversal omissions, controls, parameter bindings and defaults. When NOT to use: do not infer live behavior. Negative example: a menu entry alone does not prove its FX transition runs.", "read/debug", wardrobe_outfit_workflows.scan_avatar_controls, write=False)
    registry.register_tool(
        "vrcforge_scan_avatar_reference_diagnostics",
        "When to use: inspect one scene object's hierarchy or loaded scenes for Unity-reported missing scripts and broken serialized references, including inactive objects. For loaded Avatar targets, also read menu parameter declaration facts when the Avatar SDK is available. When NOT to use: do not treat ordinary unassigned fields or implicit SDK parameters as errors, scan project assets, or use this optional diagnostic as a prerequisite for normal editing. Negative example: a null optional field does not mean the scene object is broken.",
        "read/debug", unity_animation.scan_avatar_reference_diagnostics_sync,
        write=False,
    )
    registry.register_tool("vrcforge_scan_wardrobe", "When to use: Inspect Int wardrobe patterns across menu values, FX AnyState and ordinary-state Equals transitions, clip object toggles, and Write Defaults for resolved destinations across all matching layers. Layer-qualified candidates include transition conditions and activation curves. Check shared object paths and clips across outfits before editing. Multiple or unresolved destinations remain ambiguous and require further FX/clip reads. When NOT to use: Do not infer complete topology or live switching effects from this scan alone. Negative example: an ambiguous candidate is not a verified safe switching sequence.", "read/debug", wardrobe_outfit_workflows.scan_wardrobe, write=False)
    registry.register_tool(
        "vrcforge_scan_parameters",
        (
            "When to use: Inspect an avatar's VRChat Expression Parameters asset, including "
            "types, defaults, sync, cost, observed menu values, sub-parameter references and Animator conditions.\n"
            "When NOT to use: Do not use to inspect FX Animator layers/states or expression "
            "menu controls; use their dedicated read tools instead.\n"
            "Negative example: Read the FX Animator state machine."
        ),
        "read/debug",
        unity_animation.scan_avatar_parameters_gateway_sync,
        write=False,
    )
    registry.register_tool("vrcforge_run_validation_report", "When to use: inspect validation checks for the selected Unity project. Avatar projects include avatar checks and the existing SDK Builder alert cache; World projects check the VRChat Worlds SDK without requiring an avatar path; plain Unity projects omit VRChat SDK and avatar-only checks. Unknown Avatar SDK panel coverage is incomplete, not a clean result. When NOT to use: do not refresh the SDK panel, fix assets, build, or treat cached checks as Build & Test success. Negative example: compile-clean alone does not establish Avatar SDK-panel readiness.", "read/debug", build_validation_report_sync, write=False)
    registry.register_tool("vrcforge_build_test_readiness", "When to use: inspect local Build & Test readiness with scenePath for World or avatarPath for Avatar. When NOT to use: do not build or publish. Negative example: readiness does not confirm launch.", "read/debug", build_test_readiness_sync, write=False)
    registry.register_tool("vrcforge_optimization_plan", "Build the read-only vrcforge.optimization.v1 model optimization dashboard plan and recommended step order without modifying the Unity project.", "plan/preview", optimization.build_plan, write=False)
    registry.register_tool("vrcforge_optimization_validation_delta", "Compare before/after/rollback vrcforge.validation.v1 reports for one optimizer step without writing project files.", "read/debug", optimization.build_validation_delta, write=False)
    for definition in OPTIMIZATION_TOOL_DEFINITIONS:
        gateway_tool = definition["gatewayName"]
        external_tool = definition["externalName"]
        registry.register_tool(
            gateway_tool,
            definition["description"],
            definition["category"],
            lambda params, _tool=external_tool: optimization.build_tool(
                _tool,
                params or {},
            ),
            write=False,
        )
    for definition in STABLE_OPTIMIZATION_APPLY_REQUEST_DEFINITIONS:
        gateway_tool = str(definition["gatewayName"])
        external_tool = str(definition["externalName"])
        registry.register_tool(
            gateway_tool,
            str(definition["description"]),
            "supervised-write",
            lambda params, _tool=external_tool: optimization.request_apply(
                {**ensure_dict(params or {}), "tool": _tool},
                agent_name=str(ensure_dict(params or {}).get("agent_name") or ensure_dict(params or {}).get("agentName") or "external-agent"),
            ),
            write=True,
        )
    registry.register_tool(
        "vrcforge_avatar_encryption_research_report",
        "Build the read-only Avatar Encryption / Anti-Rip addon research packet.",
        "read/debug",
        lambda params: shader_vision_protection.build_protection_research_report(AvatarEncryptionResearchRequest(**(params or {}))),
        write=False,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_scan",
        "Scan shader material inventory for lilToon/Poiyomi avatar-encryption candidates and compatibility-only blockers.",
        "read/debug",
        lambda params: shader_vision_protection.scan_protection_candidates(AvatarEncryptionScanRequest(**(params or {}))),
        write=False,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_plan",
        "Build a read-only Avatar Encryption / Anti-Rip addon plan without writing Unity assets.",
        "plan/preview",
        lambda params: shader_vision_protection.plan_protection(AvatarEncryptionPlanRequest(**(params or {}))),
        write=False,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_preview",
        "Preview future avatar-encryption mesh/material write targets without writing Unity assets.",
        "plan/preview",
        lambda params: shader_vision_protection.preview_protection(AvatarEncryptionPreviewRequest(**(params or {}))),
        write=False,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_addon_status",
        "Read the private Avatar Encryption addon connector status.",
        "read/debug",
        lambda params: shader_vision_protection.read_protection_addon_status(),
        write=False,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_liltoon_apply_request",
        "Request supervised lilToon Avatar Encryption apply through approval, checkpoint, generated copies, and rollback.",
        "supervised-write",
        lambda params: shader_vision_protection.request_protection_apply(
            ensure_dict(params or {}),
            "liltoon",
            agent_name=str(ensure_dict(params or {}).get("agent_name") or ensure_dict(params or {}).get("agentName") or "external-agent"),
        ),
        write=True,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_poiyomi_apply_request",
        "Request supervised Poiyomi Avatar Encryption apply through approval, checkpoint, generated copies, and rollback.",
        "supervised-write",
        lambda params: shader_vision_protection.request_protection_apply(
            ensure_dict(params or {}),
            "poiyomi",
            agent_name=str(ensure_dict(params or {}).get("agent_name") or ensure_dict(params or {}).get("agentName") or "external-agent"),
        ),
        write=True,
    )
    registry.register_tool(
        "vrcforge_avatar_encryption_remove_request",
        "Request supervised Avatar Encryption remove/restore through approval, checkpoint, and generated asset cleanup.",
        "supervised-write",
        lambda params: shader_vision_protection.request_protection_remove(
            ensure_dict(params or {}),
            agent_name=str(ensure_dict(params or {}).get("agent_name") or ensure_dict(params or {}).get("agentName") or "external-agent"),
        ),
        write=True,
    )
    registry.register_tool("vrcforge_preview_ensure_expression_parameter", "Preview creating or updating an avatar expression parameter without writing.", "plan/preview", lambda params: unity_animation.ensure_expression_parameter_sync(params, preview=True), write=False, preview_for="vrcforge_ensure_expression_parameter")
    registry.register_tool(
        "vrcforge_preview_save_asset",
        "When to use: preview saving one exact existing dirty Unity project asset after the user explicitly asked to persist that asset. This preview reads the loaded asset's dirty state and never writes. When NOT to use: do not use it for a Scene, for all dirty assets, or to trigger implicit autosave. Negative example: if the target is clean, report that no save is needed.",
        "plan/preview",
        unity_approved_writes.preview_save_asset_sync,
        write=False,
    )
    registry.register_tool("vrcforge_preview_ensure_expression_menu_control", "Preview creating or updating an expression menu control without writing.", "plan/preview", lambda params: unity_animation.ensure_expression_menu_control_sync(params, preview=True), write=False, preview_for="vrcforge_ensure_expression_menu_control")
    registry.register_tool("vrcforge_preview_ensure_animator_state", "When to use: preview one state and optional transition on an exact controllerPath, or omit controllerPath to use the Avatar FX controller when available. Omit writeDefaults to preserve an existing state or resolve the Avatar convention for a new one. A generated Off-state motion includes a placeholder timing curve. When NOT to use: do not use this preview to apply an edit or normalize existing states. Negative example: previewing a transition does not approve changing Write Defaults.", "plan/preview", lambda params: unity_animation.ensure_animator_state_sync(params, preview=True), write=False, preview_for="vrcforge_ensure_animator_state")
    registry.register_tool("vrcforge_read_avatar_descriptor", "Read VRCAvatarDescriptor viewpoint, lip sync, visemes, expression assets, playable layers, and eye-look summary.", "read/debug", unity_animation.read_avatar_descriptor_sync, write=False)
    registry.register_tool("vrcforge_preview_write_avatar_descriptor", "Preview changing selected VRCAvatarDescriptor fields without writing.", "plan/preview", lambda params: unity_animation.write_avatar_descriptor_sync(params, preview=True), write=False, preview_for="vrcforge_write_avatar_descriptor")
    registry.register_tool("vrcforge_preview_write_animation_curve", "Preview one AnimationClip binding edit or an atomic curves batch without writing. For shader Color/Vector animation, supply explicit curves for every component to preserve; alpha-only animation can leave RGB zero rather than inherit the material. See the input schema example; substitute inspected original values. bindingTargetValidated checks binding resolution, not runtime MaterialPropertyBlock values or transitions. Static material values are not runtime override values.", "plan/preview", lambda params: unity_animation.write_animation_curve_sync(params, preview=True), write=False, preview_for="vrcforge_write_animation_curve")
    registry.register_tool("vrcforge_preview_manage_expression_parameters", "Preview deleting, renaming, reordering, or updating existing expression parameters without writing.", "plan/preview", lambda params: unity_animation.manage_expression_parameters_sync(params, preview=True), write=False, preview_for="vrcforge_manage_expression_parameters")
    registry.register_tool("vrcforge_preview_manage_expression_menu", "Preview expression menu control create/update/delete/reorder without writing.", "plan/preview", lambda params: unity_animation.manage_expression_menu_sync(params, preview=True), write=False, preview_for="vrcforge_manage_expression_menu")
    registry.register_tool("vrcforge_preview_manage_fx_animator", "When to use: preview one edit or an atomic ordered batch on the exact controllerPath, or omit controllerPath to use the Avatar FX controller when available. Single ensure_layer creates only that layer; single ensure_state can create a missing layer and state. Batch mode requires an existing controllerPath and existing unambiguous layers. A single state edit returns stateChange.before/after; compare expectedSpeed for a pre-write speed check. When NOT to use: do not treat this preview as write approval or infer prior state from requested values. Negative example: a changed controller requires a new preview.", "plan/preview", lambda params: unity_animation.manage_fx_animator_sync(params, preview=True), write=False, preview_for="vrcforge_manage_fx_animator")
    registry.register_tool("vrcforge_preview_restore_backup", "Preview which files a safe backup restore would overwrite, without writing.", "plan/preview", unity_backup.preview_safe_backup_restore_sync, write=False)
    registry.register_tool("vrcforge_scan_avatar_performance", "When to use: read SDK ratings for the loaded avatar and chosen PC or mobile limits. When NOT to use: do not infer final build performance. Negative example: a missing rating is not a pass.", "read/debug", unity_backup.scan_avatar_performance_sync, write=False)
    registry.register_tool(
        "vrcforge_package_search",
        "when-to-use: search cached VPM repositories by display name, package ID or description with vrc-get. "
        "If the ID is uncertain, search before planning or requesting an install and use the matching packageId. "
        "when-NOT-to-use: do not use this offline lookup to install packages or check installed versions. "
        "Negative example: no cached match does not establish that a package is unavailable online.",
        "read/debug", package_search, write=False,
    )
    registry.register_tool("vrcforge_package_manager_status", "when-to-use: inspect VPM tools, installed packages, or an active install on this project. packageProgress reports the phase, package names, completed/total packages and observed bytes when available. when-NOT-to-use: do not start an install here or treat a download as proof of installation.", "read/debug", package_install_workflows.package_manager_status, write=False)
    registry.register_tool(
        "vrcforge_external_tool_blocks",
        "when-to-use: discover the compact external MCP tool-block tree before loading one relevant block with tools/list. when-NOT-to-use: do not call it repeatedly after the needed block name is already known, and do not treat it as a Unity or project mutation tool. Negative example: do not load every block merely because one avatar property must be read.",
        "read/debug",
        external_catalog.external_mcp_tool_block_index,
        write=False,
    )
    registry.register_tool(
        "vrcforge_inspect_project_chat_store",
        "when-to-use: inspect one selected project's chat-store integrity before requesting a repair. when-NOT-to-use: do not use to read chat content or mutate the store. Negative example: do not inspect an unselected or guessed project path.",
        "read/debug",
        lambda params: inspect_project_chat_store(
            params,
            resolve_project_root=project_index.resolve_chat_project_root,
            target_factory=session_repair.project_chat_repair_target,
        ),
        write=False,
    )
    registry.register_tool(
        "vrcforge_project_lifecycle_status",
        "when-to-use: inspect installed local Unity/VRChat project templates and backend-neutral registration capabilities before creating a project. when-NOT-to-use: do not use it to create, move, rename, or delete a project. Negative example: do not call it merely to explain what a Unity project is.",
        "read/debug",
        workspace_projects.PROJECT_LIFECYCLES.status,
        write=False,
    )
    registry.register_tool(
        "vrcforge_project_create_plan",
        "when-to-use: validate an exact absent projectPath and local template before a requested project creation. when-NOT-to-use: do not use it for an existing project, project deletion, or a hypothetical request. Negative example: do not plan creation when the user only asks where projects are stored.",
        "plan/preview",
        workspace_projects.PROJECT_LIFECYCLES.plan_create,
        write=False,
    )
    registry.register_tool(
        "vrcforge_project_catalog_registration_status",
        "when-to-use: inspect whether one existing Unity project is registered in the installed VCC, ALCOM/vrc-get, and Unity Hub catalogues without changing them. when-NOT-to-use: do not use it to create, open, move, rename, delete, or register a project. Negative example: do not call it merely because a user mentions VCC.",
        "read/debug",
        workspace_projects.PROJECT_CATALOG_REGISTRATIONS.status,
        write=False,
    )
    registry.register_tool("vrcforge_package_install_plan", "when-to-use: inspect VPM install or requested upgrade readiness by exact package ID. For VPM plans, omit repository to use configured sources and set preferredManager=vrc-get when available. when-NOT-to-use: do not use it for manifest edits, adding a repository, importing a UnityPackage, or upgrading without upgrade=true and a target packageVersion. Negative example: a repository link found during package discovery is not an install argument.", "plan/preview", package_install_workflows.plan_install, write=False)
    registry.register_tool("vrcforge_package_install_request", "when-to-use: request supervised VPM package installation or an explicitly requested package upgrade through the selected package manager; creates an approval request only. when-NOT-to-use: do not use it for direct manifest edits, arbitrary UnityPackages, or an upgrade without a newer packageVersion and upgrade=true. Negative example: do not call it to bypass the installed-package-first safety gate.", "supervised-write", lambda params: package_install_workflows.request_install(params or {}, agent_name=str((params or {}).get("agent_name") or (params or {}).get("agentName") or "external-agent")), write=True, batch_independent=True)
    registry.register_tool("vrcforge_diagnose_package_install_errors", "Read package-manager output and Unity compile errors to explain plugin/package install failures without repairing automatically.", "read/debug", package_install_workflows.diagnose_install, write=False)
    registry.register_tool("vrcforge_preview_setup_outfit", "Check Modular Avatar Setup Outfit readiness for an outfit object, without writing.", "plan/preview", wardrobe_outfit_workflows.preview_setup_outfit, write=False, preview_for="vrcforge_setup_outfit")
    registry.register_tool("vrcforge_preview_add_wardrobe_outfit", "when-to-use: preview adding an already installed outfit to an existing Int parameter and FX Equals layer, including the first outfit on a newly created skeleton; supply verified object paths and the approved explicit value. Review existingClipChanges for missing mutual-exclusion and restoration bindings in existing clips. Authored curves are preserved. when-NOT-to-use: do not use to instantiate or fit a prefab, infer object paths, or treat preview as runtime acceptance. Negative example: an empty strict scan is not permission to recreate an existing skeleton.", "plan/preview", wardrobe_outfit_workflows.preview_add_wardrobe_outfit, write=False, preview_for="vrcforge_add_wardrobe_outfit")
    registry.register_tool("vrcforge_preview_add_outfit_part", "Preview adding an int-gated part toggle (e.g. a hat) to one outfit value of an int-exclusive wardrobe: Bool parameter, dedicated FX layer (int Equals N AND bool gating), on/off clips, and menu toggle, without writing.", "plan/preview", wardrobe_outfit_workflows.preview_add_outfit_part, write=False, preview_for="vrcforge_add_outfit_part")
    registry.register_tool("vrcforge_preview_add_modular_avatar_component", "When to use: preview adding or updating an installed Modular Avatar component by supported alias or fully-qualified nadena.dev.modular_avatar.core type on an exact scene object, without writing. action=update requires the existing componentIndex and expectedComponentGlobalObjectId obtained by inspection; it changes fields/references on that instance. When NOT to use: do not use it for VRCFury features, other namespaces, or bulk avatar conversion. Negative example: do not use generic add_component for MA, create duplicate components, or use generic set_property to update existing MA structured fields.", "plan/preview", wardrobe_outfit_workflows.preview_add_modular_avatar_component, write=False, preview_for="vrcforge_add_modular_avatar_component")
    registry.register_tool("vrcforge_preview_manage_wardrobe", "Preview destructive or structural wardrobe management actions (remove/rename/reorder outfits, set default value, delete wardrobe) without writing.", "plan/preview", wardrobe_outfit_workflows.preview_manage_wardrobe, write=False, preview_for="vrcforge_manage_wardrobe")
    registry.register_tool("vrcforge_preview_create_wardrobe", "when-to-use: preview an explicitly requested new one-value wardrobe skeleton (Int parameter, default FX state and menu). It is not a strict verified wardrobe; install the first outfit separately and use preview_add_wardrobe_outfit/add_wardrobe_outfit. when-NOT-to-use: do not repeat creation after a zero strict scan or assume the skeleton permits full add_outfit. Negative example: existing menu/FX evidence must not be overwritten because no wardrobe was recognized.", "plan/preview", wardrobe_outfit_workflows.preview_create_wardrobe, write=False, preview_for="vrcforge_create_wardrobe")
    registry.register_tool("vrcforge_preview_add_outfit", "when-to-use: preview exact prefab installation and optional Setup Outfit. manageWardrobe=true requires an existing strict verified wardrobe; manageWardrobe=false installs without binding and supports first-outfit preparation. No wardrobe is auto-created. For a new skeleton, follow installation with preview_add_wardrobe_outfit/add_wardrobe_outfit and complete approved mutual-exclusion curves before a fresh scan. when-NOT-to-use: do not use to bind an already installed outfit or bootstrap a skeleton with manageWardrobe=true. Negative example: repeating create_wardrobe cannot satisfy the strict scan.", "plan/preview", wardrobe_outfit_workflows.preview_add_outfit, write=False, preview_for="vrcforge_add_outfit")
    registry.register_tool("vrcforge_list_checkpoints", "List retained VRCForge restore points, including project-file archives, local-state archives, and project chat archives. Each entry reports its checkpoint strategy and restore scope.", "read/debug", lambda params: checkpoint_recovery.list_checkpoints(params or {}), write=False)
    registry.register_tool("vrcforge_preview_restore_checkpoint", "Preview restoring Assets/Packages/ProjectSettings from a VRCForge checkpoint.", "plan/preview", lambda params: checkpoint_recovery.preview_restore_checkpoint(params or {}), write=False)
    registry.register_tool(
        "vrcforge_list_interrupted_apply_recoveries",
        "When to use: inspect interrupted, partial, or unverified approved writes scoped to the current Unity project instance so the agent can check status, poll an existing job, or inspect affected assets. When NOT to use: do not call this expecting unrelated deleted-project history or assume it blocks normal writes. Negative example: do not re-import a package solely because a prior import shows partial readback; inspect the existing job or assets first.",
        "read/debug",
        lambda params: checkpoint_recovery.list_interrupted_apply_recoveries(params or {}),
        write=False,
    )
    registry.register_tool("vrcforge_preview_interrupted_apply_recovery", "Preview the checkpoint restore path for an interrupted approved write.", "plan/preview", lambda params: checkpoint_recovery.preview_interrupted_apply_recovery(params or {}), write=False)
    registry.register_tool(
        "vrcforge_recheck_interrupted_apply_recovery",
        "When to use: recheck one exact active interrupted/partial write recovery by recoveryId against current Unity and disk evidence so the agent can verify and settle it without asking the user to click UI buttons. When NOT to use: do not call this to restore files, mutate Unity assets, or guess a missing recoveryId. Negative example: do not recheck an unrelated or already settled recovery instead of inspecting vrcforge_list_interrupted_apply_recoveries first.",
        "read/debug",
        recheck_interrupted_apply_recovery,
        write=False,
    )
    registry.register_tool("vrcforge_export_interrupted_apply_incident_bundle", "Export a local incident bundle for an interrupted approved write.", "read/debug", lambda params: checkpoint_recovery.export_interrupted_apply_incident_bundle(params or {}), write=False, effect="write")
    registry.register_tool("vrcforge_capture_status", "Read current Play Mode / Gesture Manager capture status.", "read/debug", lambda params: shader_vision_protection.read_vision_capture_status(VisionCaptureStatusRequest(**params)), write=False)
    registry.register_tool(
        "vrcforge_gesture_manager_status",
        "When to use: inspect Gesture Manager in Edit or Play Mode. An install receipt's unityRefreshRequired concerns package files. packageDetected reports Unity recognition and isPlayMode reports Play independently. null means unobserved. "
        "sceneManagerCount and enabledManagerCount cover the scene, while detected and managerCount are filtered by avatarPath. bindingState and targetManagerCount show whether the requested avatar is connected. Generic Play does not establish this binding. Read the connected avatar, its bounded recursive menu tree, expression-parameter asset identity, and selected runtime parameters. Use parameterNames or parameterPrefix before includeParameters to keep context focused. When NOT to use: do not call it outside a Unity project, to persist Animator/menu/assets, or request every parameter when a narrow selection answers the question. Negative example: a package file on disk does not establish an active scene instance.",
        "read/debug",
        gesture_manager_status_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_vision_audit",
        "When to use: run an advisory Vision audit on the latest VRCForge-managed screenshot. When NOT to use: do not provide or upload an arbitrary local image path. Negative example: do not use this tool to inspect a file outside the VRCForge capture directory.",
        "read/debug",
        with_unity_http_errors(unity_capture.audit_latest_managed_screenshot_for_agent),
        write=False,
    )


def register_unity_workflows(
    *,
    registry,
    dashboard_logs,
    get_unitypackage_import_status_sync,
    preview_move_asset_sync,
    publish_project_selection_state,
    read_recent_logs_tool,
) -> None:
    from unity_host_diagnostics import register_host_diagnostic_tools
    register_host_diagnostic_tools(registry)
    from unity_yaml_inspection import register_yaml_inspection
    register_yaml_inspection(
        registry,
        workspace_projects.resolve_target_project,
        live_inspector=unity_scene._inspect_open_unity_asset_in_memory,
    )
    registry.register_tool("vrcforge_scan_thry_avatar_performance", "Call VRC Avatar Performance Tools / Thry read-only VRAM and mesh memory calculator for an avatar.", "read/debug", unity_validation.scan_thry_avatar_performance_sync, write=False)
    registry.register_tool(
        "vrcforge_read_recent_logs",
        "Read recent VRCForge dashboard logs. When to use: use the default memory source for current in-process entries, or explicitly select disk and a filename from its retained-log listing for historical entries. When NOT to use: do not provide arbitrary host paths, silently fall back between sources, or use this for raw stdout/stderr. Negative example: do not guess a log filename; select one from the disk listing first.",
        "read/debug",
        read_recent_logs_tool,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_compile_errors",
        "When to use: read Unity C# compiler errors and warnings before or after a change. For SDK Builder errors use vrcforge_read_vrchat_sdk_builder_alerts; for NDMF use vrcforge_get_ndmf_errors. When NOT to use: do not clear Console rows, change scripts, or treat compilation as SDK-panel validation. Negative example: zero compiler errors does not mean the SDK Builder has no alerts.",
        "read/debug",
        unity_job_status.read_agent_compile_errors,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_ndmf_errors",
        "When to use: read errors from NDMF's last report currently retained in memory, matching the report shown by Show NDMF Console, with its original message, severity, avatar, plugin and pass. When NOT to use: do not start a build, enter Play, clear errors, or use this to inspect native modal dialogs. Negative example: do not call this tool to fix or rerun a failed build.",
        "read/debug",
        unity_job_status.read_agent_ndmf_errors,
        write=False,
    )
    from core_upgrade_readiness import await_core_upgrade_snapshot

    registry.register_tool(
        "vrcforge_core_upgrade_status",
        "When to use: check Core connectivity after opening the matching Editor, or verify compilation after a Core installation. For an existing installation, omit installedAt and use the live Core read in the ready receipt. After installing or updating Core, use projectPath and installedAt from the install receipt. To date compilation evidence after an AssetDatabase refresh, pass the refresh time as refreshedAt. If compileSnapshotAfterRefresh is null, the receipt does not establish whether that refresh was followed by a compilation. When NOT to use: do not reinstall or restart the Editor solely because a reload is pending. Negative example: do not check Core startup again before ordinary scene edits when the current connection already works.",
        "read/debug",
        partial(core_install.agent_core_upgrade_status_sync, confirm_selection=partial(
            workspace_processes.confirm_agent_project_selection, logs=dashboard_logs, publish_state=publish_project_selection_state,
        )),
        await_observation=await_core_upgrade_snapshot,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_refresh_asset_database_status",
        "When to use: read an existing AssetDatabase refresh after a wait or reconnect using its original projectPath and jobId. When NOT to use: do not start or retry a refresh, or poll a different kind of job. Negative example: do not query a UnityPackage import ID with this tool.",
        "read/debug",
        partial(recoveries.get_refresh_asset_database_status_sync, approvals=registry.approval_transactions),
        polling=True,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_unitypackage_import_status",
        "When to use: resume read-only status polling for an existing VRCForge UnityPackage import after a timeout or reconnect, using its exact jobId. When NOT to use: do not use it to start or retry an import, guess a jobId, restore a checkpoint, or dismiss a recovery record. Negative example: do not call this tool with a package path when no import job has been started.",
        "read/debug",
        get_unitypackage_import_status_sync,
        polling=True,
        write=False,
    )
    registry.register_tool(
        "vrcforge_get_setup_outfit_status",
        "When to use: read one existing Modular Avatar Setup Outfit job by its exact jobId (include buildTool=vrc_build_test_world for World) after a timeout or reconnect. When NOT to use: do not start, retry, cancel, approve, restore, or infer completion from a missing job. Negative example: do not call it with an outfit path or without the exact project executionTarget.",
        "read/debug",
        unity_job_status.get_setup_outfit_status_sync,
        polling=True,
        write=False,
    )
    registry.register_tool(
        unity_build.BUILD_TEST_STATUS_TOOL,
        "When to use: wait for one existing local VRChat SDK Build & Test job by its exact jobId and read the result. When NOT to use: do not start another build, guess a jobId, upload, publish, retry automatically, or restore the project. Negative example: do not call it with an avatar path before a build has returned a jobId.",
        "read/debug",
        unity_build.wait_build_test_status_sync,
        polling=True,
        write=False,
    )
    registry.register_tool(
        "vrcforge_read_vrchat_sdk_builder_alerts",
        "When to use: use scenePath for cached World blockers and local prerequisites, or after the VRChat SDK Builder has already completed Review Any Alerts for one exact selected Avatar, read every cached project/avatar error, warning, performance, info, and link entry with its original message, blocker state, target, and Select/Auto Fix availability. When NOT to use: do not open or refresh the SDK panel, select another Avatar, execute Select/Auto Fix, build, upload, or treat an unavailable/stale cache as an empty clean result. Negative example: this read does not repair a constraint warning. Use the diagnostic fix tool for the exact reported action when it is in scope of the task.",
        "read/debug",
        unity_build.read_vrchat_sdk_builder_alerts_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_avatar_upload_readiness",
        "When to use: inspect one exact private-or-public VRChat avatar upload request, including selected-avatar identity, account, active platform, metadata, styles, content warnings, author tags, thumbnail, and explicit public-SDK coverage limits. thumbnail.sizeBytes measures only the replacement image in bytes and is null when unmeasured. Bundle size requires a build. When NOT to use: do not upload, change metadata, enumerate private SDK-panel Alerts/Auto Fix, or infer remote success. Negative example: do not call it when the user only wants local Build & Test.",
        "read/debug",
        unity_build.avatar_upload_readiness_sync,
        write=False,
    )
    registry.register_tool(
        unity_build.AVATAR_UPLOAD_STATUS_TOOL,
        "When to use: poll one existing VRChat avatar upload job by its exact jobId and report its Core build/upload phase and remote commit uncertainty. When NOT to use: do not start or retry an upload, guess a jobId, change visibility, or restore local files. Negative example: do not call it with an avatar path before vrcforge_build_and_upload_avatar returns a jobId.",
        "read/debug",
        unity_build.get_avatar_upload_status_sync,
        polling=True,
        write=False,
    )
    registry.register_tool(
        "vrcforge_preview_unity_constraint_conversion",
        "When to use: inspect one exact Unity IConstraint, its ordered sources, scene identity, and SDK-equivalent VRChat constraint before conversion. When NOT to use: do not mutate, bulk-convert an avatar, target an already-VRChat constraint, or infer a component index. Negative example: do not call it for a PhysBone warning.",
        "plan/preview",
        unity_build.preview_unity_constraint_conversion_sync,
        write=False, preview_for="vrcforge_convert_unity_constraint",
    )
    registry.register_tool("vrcforge_get_property", f"When to use: {COMPONENT_CONFIGURATION_GUIDANCE} read a bound component using propertyPath for a direct field/property, including Transform localPosition, localRotation, localScale and lossyScale for position, rotation, scale and bone proportions; or serializedPropertyPath for a nested serialized leaf or Array.data[n] element; object references retain exact identities. Use scan with paths/types/fields for serialized leaves and exact component IDs. Use queries for one sample of simple properties across bound components. When NOT to use: do not write, mix scalar and batch arguments, or use nested paths inside queries. Negative example: assigning a renderer value requires the approved setter.", "read/debug", unity_editor.read_component_property_sync, write=False, capabilities=("independent_read",))
    registry.register_tool("vrcforge_preview_diagnostic_fix", "When to use: resolve one autoFix.action from the current NDMF or SDK report without invoking it; retain its original message and actual targets. Native callback scope is opaque. When NOT to use: do not guess actions or treat a retained NDMF report as a fresh build. Negative example: availability does not prove the action will resolve the issue.", "plan/preview", lambda params: unity_editor.diagnostic_fix_sync(params, preview=True), write=False, preview_for="vrcforge_apply_diagnostic_fix")
    registry.register_tool("vrcforge_inspect_editor_capabilities", "When to use: discover loaded Unity plugin MenuItem metadata or open Editor windows before selecting an exact entry point. When NOT to use: do not invoke callbacks or treat discovery as completed setup. Negative example: triggering a listed setup menu requires approval.", "read/debug", unity_editor.inspect_editor_capabilities_sync, write=False)
    registry.register_tool("vrcforge_inspect_editor_ui", "When to use: inspect visible Unity Editor UI Toolkit elements, main Toolbar controls, DockArea panel tabs, SceneView overlays, UI Toolkit popups/dropdowns, and IMGUIContainer host bounds with Win32 windowHandle and vision/capture pixel rectangles before clicking via vrcforge_agent_desktop_action. When NOT to use: do not mutate Editor state, inspect native Win32 dialogs (use vrcforge_inspect_unity_editor_dialogs), or guess individual IMGUI row coordinates inside an IMGUIContainer (use OCR on the screenshot instead). Negative example: do not call this to edit Inspector values or click buttons directly.", "read/debug", unity_editor.inspect_editor_ui_sync, write=False)
    registry.register_tool("vrcforge_inspect_material_properties", "When to use: inspect one exact Assets/*.mat: Shader properties and Stencil values, shader.assetPath, shader.defaultRenderQueue, renderQueue.effective, and renderQueue.materialOverride (-1 follows the Shader queue). Queue values describe current Editor material state; use search and offset/limit to narrow property rows. For lilToon second or third main texture layers, inspect the existing base texture, overlay texture slot and scalar enable switch before binding or enabling the layer. When NOT to use: do not assign values, infer fields from plugin names, or claim GPU/rendered state. Negative example: to check a material's stencil reference, inspect its exact .mat and follow the returned page; do not infer it from the shader or material name.", "read/debug", unity_editor.inspect_material_properties_sync, write=False)
    registry.register_tool(
        "vrcforge_scan_inbound_reference_closure",
        "When to use: prove which serialized object references, animation binding paths, framework paths, and PhysBone/Contact parameter consumers still point into exact scene roots or components before cleanup. "
        "When NOT to use: do not treat it as deletion approval, do not use an indeterminate result as proof, and do not use it to mutate or restore a scene. "
        "Negative example: do not delete a component merely because its name looks unused.",
        "read/debug",
        unity_inspection.scan_inbound_reference_closure_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_inspect_skinned_mesh_bone_usage",
        "When to use: inspect the exact renderer bone-array indices referenced by non-zero SkinnedMeshRenderer weights before bone remapping or cleanup. "
        "When NOT to use: do not use for general hierarchy listing, mesh geometry extraction, or modifying renderer bones. "
        "Negative example: list every GameObject under an avatar.",
        "read/debug",
        unity_skinning.inspect_skinned_mesh_bone_usage_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_inspect_skinned_mesh_deformation",
        "When to use: measure an evaluated renderer with clothing and drivers active. Use an exact bone hierarchy path in boneRegion and referenceGameObjectPath for matched regional displacement and topology, blendshapeNames with an explicit exclusiveBlendshapeNames group for shape facts, orderedLayerRendererPaths for exact inner/outer garment clearance and crossing, and referencePlane for exact signed distances on the selected region and each supplied ordered outer Renderer. footwearRendererPaths remains the explicit legacy foot readback input. chestBlendshapeNames remains the explicit chest-contour specialization. When NOT to use: do not infer build-time results from an unprocessed Edit Mode mesh or alter any scene or mesh. Negative example: do not call it to repair a deformed mesh.",
        "read/debug",
        unity_skinning.inspect_skinned_mesh_deformation_sync,
        write=False,
    )
    registry.register_tool("vrcforge_get_gameobject", "When to use: read a GameObject, hierarchy and component identities. Request includeComponentHelp=true for Unity help per instance. Author links, Unity targets, generic pages and unavailable links are distinguished. When NOT to use: do not open links or infer their contents. Negative example: a Unity redirect does not prove a dedicated page exists.", "read/debug", unity_scene.get_gameobject_sync, write=False, capabilities=("independent_read",))
    registry.register_tool("vrcforge_find_assets", "When to use: find Unity project assets with AssetDatabase query, type, and optional folder filters before inspecting exact results. When NOT to use: ordinary filename/content search outside the Unity asset database (use Files search), or reading asset contents (use get_asset_info). Negative example: to locate a shader or AnimationClip under Assets, use this instead of `rg --files`; to find a filename in arbitrary project docs, use Files search.", "read/debug", unity_scene.find_assets_sync, write=False)
    registry.register_tool("vrcforge_get_asset_info", "When to use: inspect one exact Unity asset by path/GUID for metadata, or read supported Assets UTF-8 shader, preset, .mat, and .anim source with includeText/textSearch; optionally read its adjacent .meta with includeMetaText. Use a literal textSearch and bounded line/byte windows, then continue from returned match/page offsets or read the immutable Resource chunks until complete. When NOT to use: find candidate paths (use find_assets), inspect imported/GPU/runtime shader state (use material/renderer inspection), or dump many unrelated files. Negative example: search a known .shader for one Stencil declaration with textSearch rather than requesting a broad full-text dump.", "read/debug", partial(unity_scene.get_asset_info_sync, registry=registry.resources.registry), write=False)
    registry.register_tool(
        "vrcforge_preview_move_asset",
        "When to use: validate an exact existing Unity asset or folder, its GUID, and a new destination within Assets without moving anything. When not to use: searching by approximate name, selecting a scene object, or replacing an existing destination. Negative example: inspect a vague folder name with find_assets before previewing a move.",
        "read/debug", preview_move_asset_sync, write=False, preview_for="vrcforge_move_asset",
    )


def register_vision_audit(register_tool, audit_managed_avatar_multi_screenshot_for_agent) -> None:
    register_tool(
        "vrcforge_vision_audit_multi",
        (
            "Audit one frozen fixed-angle avatar capture produced by the approved VRCForge capture tool. "
            "When to use: use reviewMode=whole_group (default) when every frozen angle must independently pass; "
            "a verificationQuestion may still name the issue each angle must answer. "
            "Use reviewMode=targeted_question with verificationQuestion only when the task asks one localized question; "
            "that answer reports uncovered angles and never sets whole-group visualVerified. "
            "When NOT to use: do not provide local paths, reuse an old receipt, capture screenshots, or audit a partial image set. "
            "Negative example: do not call this tool with imagePaths from the user's filesystem."
        ),
        "read/debug",
        audit_managed_avatar_multi_screenshot_for_agent,
        write=False,
    )
