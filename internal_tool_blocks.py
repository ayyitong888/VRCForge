"""The single canonical Tool Tree used by internal and external Agents.

Tool definitions and handlers remain in their existing registries.  This
module owns only routing metadata and compatibility aliases; projections apply
mode/permission filtering after a leaf is lazily loaded.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping
from agent_memory_tool_contract import MEMORY_TOOL_NAMES


def group_tool_selection(
    requested: Iterable[str], owners: Mapping[str, str],
) -> tuple[dict[str, list[str]], list[str]]:
    """Group exact visible names by loadable owner; retain unresolved names separately."""
    groups: dict[str, list[str]] = {}
    unavailable: list[str] = []
    for name in dict.fromkeys(requested):
        owner = owners.get(name)
        if owner in CANONICAL_TOOL_LEAVES or owner == MCP_SERVER_BLOCK:
            groups.setdefault(owner, []).append(name)
        else:
            unavailable.append(name)
    return groups, unavailable


INTERNAL_DEFAULT_TOOL_BLOCK = "core"
MCP_SERVER_BLOCK = "mcp/servers"

ROUTING_FIELDS = ("useWhen", "doNotUse", "provides", "planningExposure", "executionExposure")


def _routing(use_when: tuple[str, ...], do_not_use: tuple[str, ...], provides: tuple[str, ...], planning: str, execution: str) -> dict[str, Any]:
    return {
        "useWhen": use_when,
        "doNotUse": do_not_use,
        "provides": provides,
        "planningExposure": planning,
        "executionExposure": execution,
    }


# Parent nodes are routing-only.  Leaf IDs intentionally remain stable and
# may contain the older registry names so existing lazy-load callers continue
# to work while the first level has exactly six capability categories.
CANONICAL_TOOL_BLOCKS: dict[str, dict[str, Any]] = {
    "avatar_structure": {"title": "Unity Scene & Avatar Structure", "children": ("hierarchy_components", "rig_constraints", "mesh_shape_data"), "routing": _routing(("Unity hierarchy, GameObjects, components, scene identity, physics, rig, mesh or constraints",), ("materials, animation logic, files, web research, builds",), ("scene and object identity, physics queries, hierarchy, components, rig and mesh inspection",), "read, inspect, and preview only", "approved structural writes only")},
    "appearance": {"title": "Appearance", "children": ("renderers", "materials_shaders", "textures_visual_properties"), "routing": _routing(("materials, shaders, textures, renderers, lighting, visual seams, or a solid-color/full-red/opaque-overlay artifact even when an expression triggers it",), ("rig, mesh topology, Animator control logic, files, packages, builds",), ("visual state inspection, comparison, and previews",), "read, inspect, and preview only", "approved appearance writes only")},
    "behavior": {"title": "Behavior", "children": ("animator_clips_bindings", "parameters_menus_layers", "face_eye_lipsync", "interaction_generated_systems"), "routing": _routing(("UdonSharp scripts and interactions, Animator, FX, parameters, menus, visemes, eye-look, or supervised avatar protection",), ("mesh geometry, shader tuning, or visible solid-color/full-red/opaque-overlay artifacts; route those to Appearance even if an expression triggers them",), ("control graphs, bindings, integration-backed behavior, and supervised avatar protection workflows",), "read, inspect, and preview only", "approved behavior writes only")},
    "project_environment": {"title": "Project & Environment", "children": ("assets_packages", "conversations", "files", "shell"), "routing": _routing(("Unity project files, assets, packages, dependencies, installed VRCForge .vsk capability package state, installed Skills, user-started Computer Use, or controlled local tooling",), ("live Avatar mutation, materials, Animator authoring, web research, canonical builds",), ("local project inspection, asset/package inventory, cross-session conversation access, installed Skill discovery and support files, VRCForge capability package enablement, bounded files, user-started Computer Use, and profiled commands",), "read, inspect, and preview only", "approved file writes, controlled commands, and explicitly activated desktop actions only")},
    "diagnostics_build": {"title": "Diagnostics & Build", "children": ("compile_logs", "validation_performance", "checkpoints_history", "build_runtime"), "routing": _routing(("VRCForge Doctor reports and Unity right sidebar warnings, compile errors, exact execution-target or property reads, validation, performance, attachment inspection/materialization, checkpoints, builds, play mode, exports, verification, or discovering and invoking user-defined Unity tools",), ("ordinary Avatar edits, raw file maintenance, material tuning, web research",), ("diagnostics, identity/property reads, validation, attachment inspection/materialization, recovery, build previews, receipts, and user-defined Unity tool discovery/invocation; core reads remain resident without lazy loading",), "diagnostics, validation, history, and previews only", "approved recovery, test, build, upload, or user-defined Unity tool actions")},
    "research": {"title": "Documentation & Web Research", "children": ("web_research",), "routing": _routing(("official documentation, current compatibility, tutorials, examples, or cited web evidence",), ("local installed state, project files, commands, or Unity mutation",), ("read-only external sources with provenance",), "read-only search and retrieval", "read-only search and retrieval")},
}

CANONICAL_TOOL_LEAVES: dict[str, dict[str, Any]] = {
    "avatar_structure/hierarchy_components": {"title": "Hierarchy & Components", "routing": _routing(("find objects or components in a Unity scene, inspect identity, test ray hits or check clearances",), ("materials, animation graphs, project files, or builds",), ("scene search, primitives, layer settings, physics, Avatar roots, components and exact target identity",), "read, inspect, and preview only", "approved hierarchy/component and scene-lifecycle writes only")},
    "avatar_structure/rig_constraints": {"title": "Rig & Constraints", "routing": _routing(("inspect or change bones, humanoid rig mappings, constraints, or PhysBones",), ("materials, textures, menus, files, or builds",), ("rig, bone, constraint, and physics-component operations",), "read, inspect, and preview only", "approved rig or constraint writes only")},
    "avatar_structure/mesh_shape_data": {"title": "Mesh & Shape Data", "routing": _routing(("inspect meshes, blendshapes, bounds, or vertex-level compatibility evidence",), ("shader tuning, Animator logic, files, or package management",), ("mesh and blendshape inspection plus bounded structural operations",), "read, inspect, and preview only", "approved mesh/shape writes only")},
    "appearance/renderers": {"title": "Renderers", "routing": _routing(("inspect Renderer state, diagnose a wrong material assignment or opaque overlay, or replace one verified material slot",), ("mesh topology, Animator control logic, raw file edits, or builds",), ("renderer identities, slot inventories, previews, and exact slot writes",), "read, inspect, and preview only", "approved renderer writes with fresh readback")},
    "appearance/materials_shaders": {"title": "Materials & Shaders", "routing": _routing(("inspect or tune materials, shaders, render queues, transparency, or a face/body that becomes solid red or opaque; use inspect_material_properties for exact scalar, enum, and Stencil values on one .mat",), ("rigging, menus, project files, builds, or inferring shader behavior from a material name",), ("material/shader evidence, including exact serialized scalar and Stencil properties, plus bounded material operations",), "read, inspect, and preview only", "approved material writes with fresh readback")},
    "appearance/textures_visual_properties": {"title": "Textures & Visual Properties", "routing": _routing(("inspect textures or change bounded visual properties such as color, masks, or dissolve inputs",), ("hierarchy, Animator graph structure, shell commands, or builds",), ("texture metadata, visual-property previews, and exact patches",), "read, inspect, and preview only", "approved visual-property writes only")},
    "behavior/animator_clips_bindings": {"title": "Animator, Clips & Bindings", "routing": _routing(("inspect or author Animator state machines, clips, transitions, or animation bindings; use scan_animation_bindings for exact clip paths, selectors and paged key details",), ("mesh geometry, shader tuning, files, package installation, or enumerating unrelated clips for a few known bindings",), ("Animator graphs, clips, exact bindings and bounded paged keyframe details",), "read, inspect, and preview only", "approved animation writes only")},
    "behavior/parameters_menus_layers": {"title": "Parameters, Menus & Layers", "routing": _routing(("inspect or modify expression parameters, menus, playable layers, wardrobe controls, or clothing FX",), ("mesh, materials, files, or web research",), ("parameter budgets, menu controls, layers, wardrobe behavior, and clothing FX",), "read, inspect, and preview only", "approved parameter/menu/layer writes only")},
    "behavior/face_eye_lipsync": {"title": "Face, Eye & Lip Sync", "routing": _routing(("inspect or migrate face tracking, eye look, visemes, lip sync, facial-expression control/bindings, or face-tuning presets",), ("a facial expression merely triggers a solid-red, solid-color, opaque-overlay, transparency, render-queue, shader, or material-slot artifact; use Appearance/Renderers or Appearance/Materials & Shaders",), ("facial behavior evidence, face-tuning presets, and bounded migration operations",), "read, inspect, and preview only", "approved face/eye/lip-sync writes only")},
    "behavior/interaction_generated_systems": {"title": "Interactions & Generated Systems", "routing": _routing(("edit World UdonSharp scripts, programs, bindings and variables, or work with Modular Avatar, VRCFury, Gesture Manager, contacts, toggles or avatar protection",), ("plain mesh editing, shader tuning, raw files, or web-only research",), ("UdonSharp source and diagnostics, World interactions, Avatar integrations and generated systems",), "read, inspect, and preview only", "approved integration-backed writes only")},
    "project_environment/assets_packages": {"title": "Assets & Packages", "routing": _routing(("inspect local project templates or create, register, or select an exact Unity project", "find Unity assets by AssetDatabase query/type/folder, inspect one exact asset, read supported UTF-8 shader/preset/material/animation source, search cached VPM repositories for package IDs, or inspect packages and imports"), ("ordinary filename search that belongs in Files, arbitrary shell commands, live Avatar component edits, material property inspection/tuning, or broad text dumps when a narrow literal search or page will answer",), ("host project setup, AssetDatabase asset search, exact asset metadata and supported UTF-8 source reads with bounded literal search and continuation, plus package inventory",), "read, inspect, and preview only", "approved project setup and asset/package writes")},
    "project_environment/conversations": {"title": "Conversations", "routing": _routing(("list or read conversation history, create an empty conversation, leave a queued message, or request a target turn in the trusted current project scope",), ("Unity assets, unrelated projects, copying complete chat history, or transferring approvals and write authority",), ("bounded public history and attributed agent messages between project-scoped sessions",), "bounded conversation listing and history reads", "create an empty conversation, queue an attributed note with send_message, or queue a separate turn with followup_task")},
    "project_environment/files": {"title": "Files", "routing": _routing(("read, search, or patch ordinary project files through a bounded root and relative path; discover installed Skills, support files, and supervised user Unity-tool installation",), ("Unity serialized scenes, prefabs, materials, arbitrary host paths, or command execution",), ("bounded file reads, installed Skill discovery/support, supervised Skill authoring, user Unity-tool installation, and atomic modular patch sets",), "read and search only", "approved atomic file writes and supervised Skill/tool installation only")},
    "project_environment/shell": {"title": "Shell", "routing": _routing(("run a profiled local observation or a specifically approved command needed by the workflow",), ("the active window calls for Computer Use, a purpose-built tool covers the operation, the command is unbounded, or planning mode would mutate state",), ("classified commands, owned processes, and captured command receipts",), "observation profiles only", "approved controlled commands")},
    "diagnostics_build/compile_logs": {"title": "Compile & Logs", "routing": _routing(("read VRCForge Doctor findings or the Unity right sidebar with doctor_report, inspect compile errors, Console evidence, service health, runtime logs, bind or refresh an exact execution target, read an exact property, or discover and invoke user-defined Unity tools",), ("ordinary Avatar edits, material tuning, or file mutation",), ("compile, log, connector, runtime diagnostics, exact identity/property reads, and user-defined Unity tool discovery/invocation",), "read-only diagnostics and user-defined Unity tool planning", "read-only diagnostics plus approved user-defined Unity tool invocation")},
    "diagnostics_build/validation_performance": {"title": "Validation & Performance", "routing": _routing(("validate an Avatar, inspect performance, compare screenshots, inspect an attached image/archive, or verify a completed operation",), ("unverified mutation, package installation, or web research",), ("validation findings, visual evidence, performance analysis, managed attachment inspection, and approved project-materialization evidence",), "read-only validation and previews", "approved validation, managed capture, or project-materialization writes")},
    "diagnostics_build/checkpoints_history": {"title": "Checkpoints & History", "routing": _routing(("create or inspect recovery evidence, checkpoints, operation history, or receipts",), ("automatic rollback without approval or ordinary editing",), ("checkpoints, history, receipts, and explicit recovery",), "read history and preview recovery", "approved checkpoint or restore actions only")},
    "diagnostics_build/build_runtime": {"title": "Build & Runtime", "routing": _routing(("inspect ClientSim, World runtime state, local World or Avatar Build & Test, Play mode, Avatar export or upload",), ("Gesture Manager avatar binding (see behavior/interaction_generated_systems), ordinary authoring before validation or planning-mode execution",), ("build/runtime previews, play-mode control, execution, and receipts",), "build and runtime previews only", "approved build, export, upload, play-mode, or runtime actions")},
    "research/web_research": {"title": "Documentation & Web Research", "routing": _routing(("find official documentation, current compatibility notes, tutorials, or cited community evidence", "open a rendered page or handle a site prompt in an App conversation"), ("local installed state, project files, shell commands, or Unity mutation",), ("sources with URLs and provenance; browser access and clicks use the App's user confirmation",), "search, fetch, and supervised browsing", "search, fetch, and supervised browsing")},
}

CANONICAL_TOOL_BLOCK_ALIASES = {
    "project": "project_environment/assets_packages",
    "avatar": "avatar_structure/hierarchy_components",
    "assets": "project_environment/assets_packages",
    "materials": "appearance/materials_shaders",
    "integrations": "behavior/interaction_generated_systems",
    "optimization": "diagnostics_build/validation_performance",
    "checkpoint": "diagnostics_build/checkpoints_history",
    "encryption": "behavior/interaction_generated_systems",
    "skills": "project_environment/files",
    "web": "research/web_research",
    "files": "project_environment/files",
    "shell": "project_environment/shell",
    "diagnostics": "diagnostics_build/compile_logs",
    "integrations/modular-avatar": "behavior/interaction_generated_systems",
    "integrations/vrcfury": "behavior/interaction_generated_systems",
    "integrations/gesture-manager": "behavior/interaction_generated_systems",
    "skills/vsk": "project_environment/files",
    "skills/installed": "project_environment/files",
    "unity/project": "project_environment/assets_packages",
    "unity/avatar": "avatar_structure/hierarchy_components",
    "unity/assets": "project_environment/assets_packages",
    "unity/materials": "appearance/materials_shaders",
    "unity/integrations": "behavior/interaction_generated_systems",
    "unity/optimization": "diagnostics_build/validation_performance",
    "unity/checkpoint": "diagnostics_build/checkpoints_history",
    "unity/diagnostics": "diagnostics_build/compile_logs",
    "unity/encryption": "behavior/interaction_generated_systems",
}


def canonical_external_block(value: Any) -> str:
    """Map legacy gateway block IDs to one canonical leaf/root ID."""
    raw = str(value or "").strip().casefold()
    if raw in CANONICAL_TOOL_BLOCKS:
        return raw
    return canonical_leaf_id(raw)


def canonical_block_routing(value: Any) -> dict[str, Any]:
    block = canonical_external_block(value)
    if block in CANONICAL_TOOL_LEAVES:
        return dict(CANONICAL_TOOL_LEAVES[block]["routing"])
    root = block.split("/", 1)[0]
    return dict(CANONICAL_TOOL_BLOCKS.get(root, {}).get("routing", {}))


def canonical_tool_tree() -> dict[str, Any]:
    """Return a JSON-safe copy of the routing-only canonical block graph."""
    roots = []
    for block_id, spec in CANONICAL_TOOL_BLOCKS.items():
        roots.append({"id": block_id, "parentId": None, "depth": 1, "title": spec["title"], "childBlockIds": list(spec["children"]), "ownedToolNames": [], "routingDescription": dict(spec["routing"])})
        for leaf in spec["children"]:
            leaf_id = f"{block_id}/{leaf}"
            leaf_spec = CANONICAL_TOOL_LEAVES[leaf_id]
            roots.append({"id": leaf_id, "parentId": block_id, "depth": 2, "title": leaf_spec["title"], "childBlockIds": [], "ownedToolNames": [], "routingDescription": dict(leaf_spec["routing"])})
    return {"schema": "vrcforge.canonical_tool_tree.v1", "roots": roots}


def canonical_leaf_id(value: Any) -> str:
    value = str(value or "").strip().casefold()
    return CANONICAL_TOOL_BLOCK_ALIASES.get(value, value)


def canonical_tool_block_description(block_id: str) -> str:
    canonical = canonical_leaf_id(block_id)
    spec = CANONICAL_TOOL_LEAVES.get(canonical) or CANONICAL_TOOL_BLOCKS.get(canonical)
    if not spec:
        return ""
    route = spec["routing"]
    return "Use when: {}. Do not use when: {}. Provides: {} Planning: {} Execution: {}.".format(
        " / ".join(route["useWhen"]), " / ".join(route["doNotUse"]), " / ".join(route["provides"]), route["planningExposure"], route["executionExposure"]
    )


_EXACT_TOOL_OWNERS: dict[str, str] = {}
for _runtime_name, _owner in {
    "vrcforge_query_engram": "core",
    "vrcforge_create_material": "appearance/materials_shaders",
    "vrcforge_create_animator_controller": "behavior/animator_clips_bindings",
    "vrcforge_set_static_editor_flags": "avatar_structure/hierarchy_components",
    "vrcforge_get_render_settings": "appearance/materials_shaders",
    "vrcforge_set_render_settings": "appearance/materials_shaders",
    "vrcforge_get_lightmap_bake_settings": "appearance/materials_shaders",
    "vrcforge_set_lightmap_bake_settings": "appearance/materials_shaders",
    "vrcforge_start_lightmap_bake": "appearance/materials_shaders",
    "vrcforge_get_lightmap_bake_status": "appearance/materials_shaders",
    "vrcforge_cancel_lightmap_bake": "appearance/materials_shaders",
    "vrcforge_inspect_editor_capabilities": "project_environment/assets_packages",
    "vrcforge_inspect_editor_ui": "project_environment/assets_packages",
    "vrcforge_preview_move_asset": "project_environment/assets_packages",
    "vrcforge_move_asset": "project_environment/assets_packages",
    "vrcforge_get_scene_view_display": "diagnostics_build/validation_performance",
    "vrcforge_restore_scene_view_shaded": "diagnostics_build/validation_performance",
    "vrcforge_preview_diagnostic_fix": "diagnostics_build/build_runtime",
    "vrcforge_apply_diagnostic_fix": "diagnostics_build/build_runtime",
    "vrcforge_execute_unity_editor_menu": "project_environment/assets_packages",
    "vrcforge_inspect_material_properties": "appearance/materials_shaders",
    "vrcforge_inspect_blendshape_impact": "avatar_structure/mesh_shape_data",
    "vrcforge_scan_blendshape_drivers": "avatar_structure/mesh_shape_data",
    "vrcforge_avatar_upload_readiness": "diagnostics_build/build_runtime",
    "vrcforge_get_avatar_upload_status": "diagnostics_build/build_runtime",
    "vrcforge_build_and_upload_avatar": "diagnostics_build/build_runtime",
    "vrcforge_capture_views": "diagnostics_build/validation_performance",
    "vrcforge_solve_mesh_fit": "avatar_structure/mesh_shape_data",
    "vrcforge_inspect_ndmf_dry_run": "diagnostics_build/build_runtime",
    "vrcforge_inspect_world_lighting": "diagnostics_build/validation_performance",
    "vrcforge_get_world_observation": "diagnostics_build/build_runtime",
    "vrcforge_observe_world_batch": "diagnostics_build/build_runtime",
    "vrcforge_get_clientsim_state": "diagnostics_build/build_runtime",
    "vrcforge_get_world_runtime_state": "diagnostics_build/build_runtime",
    "vrcforge_build_test_world": "diagnostics_build/build_runtime",
    "vrcforge_build_test_avatar": "diagnostics_build/build_runtime",
    "vrcforge_scene_transition": "avatar_structure/hierarchy_components",
    "vrcforge_get_property": "avatar_structure/hierarchy_components",
    "vrcforge_preview_execute_transaction": "avatar_structure/hierarchy_components",
    "vrcforge_execute_transaction": "avatar_structure/hierarchy_components",
    "vrcforge_set_play_mode": "diagnostics_build/build_runtime",
    "vrcforge_avatar_encryption_liltoon_apply_request": "behavior/interaction_generated_systems",
    "vrcforge_avatar_encryption_poiyomi_apply_request": "behavior/interaction_generated_systems",
    "vrcforge_avatar_encryption_remove_request": "behavior/interaction_generated_systems",
    "vrcforge_scan_avatar_performance": "diagnostics_build/validation_performance",
    "vrcforge_scan_thry_avatar_performance": "diagnostics_build/validation_performance",
    "vrcforge_apply_clothing_fx": "behavior/parameters_menus_layers",
    "vrcforge_inspect_outfit_package": "project_environment/assets_packages",
    "vrcforge_plan_outfit_import": "project_environment/assets_packages",
    "vrcforge_import_outfit_package": "project_environment/assets_packages",
    "vrcforge_apply_tuning_preset": "behavior/face_eye_lipsync",
    # VSK preview/import/export is shared with external MCP's skills/vsk
    # leaf, whose canonical internal route is the Files leaf.
    "vrcforge_preflight_skill_package": "project_environment/files",
    "vrcforge_compare_skill_versions": "project_environment/files",
    "vrcforge_import_skill_package": "project_environment/files",
    "vrcforge_save_personal_skill_fusion": "project_environment/files",
    "vrcforge_rollback_personal_skill_version": "project_environment/files",
    "vrcforge_export_skill_package": "project_environment/files",
    "vrcforge_set_skill_package_enabled": "project_environment/files",
    **{name: "project_environment/conversations" for name in (
        "vrcforge_list_conversations",
        "vrcforge_read_conversation",
        "vrcforge_create_conversation",
        "vrcforge_fork_conversation",
        "vrcforge_send_message",
        "vrcforge_followup_task",
    )},
}.items():
    _EXACT_TOOL_OWNERS[_runtime_name] = _owner
    _EXACT_TOOL_OWNERS[_runtime_name.replace("vrcforge_", "unity_", 1)] = _owner


def canonical_tool_owner(block: str, name: str) -> str:
    # Internal Unity projections namespace the same legacy external block.
    # Remove that transport prefix before applying its routing semantics.
    block = str(block or "").strip().casefold().removeprefix("unity/")
    canonical_block = canonical_external_block(block)
    if str(block or "").strip().casefold() in CANONICAL_TOOL_LEAVES:
        return canonical_block
    raw_block = str(block or "").strip().casefold()
    lowered = str(name or "").casefold()
    exact_owner = _EXACT_TOOL_OWNERS.get(lowered)
    if exact_owner:
        return exact_owner
    # Legacy integration and Skill leaves already declare a precise owner.
    # Tool-name keywords must not reroute their tools into unrelated leaves.
    if raw_block.startswith(("skills/", "integrations/")) and canonical_block in CANONICAL_TOOL_LEAVES:
        return canonical_block
    if "renderer_material_slot" in lowered or "renderer" in lowered:
        return "appearance/renderers"
    if "texture" in lowered:
        return "appearance/textures_visual_properties"
    if "material" in lowered or "shader" in lowered:
        return "appearance/materials_shaders"
    if any(token in lowered for token in ("vrcfury", "modular_avatar", "gesture", "contact", "interaction", "generated")) or raw_block in {"integrations", "encryption", "skills"}:
        return "behavior/interaction_generated_systems"
    if any(token in lowered for token in ("face", "viseme", "eye_look", "lipsync", "lip_sync")):
        return "behavior/face_eye_lipsync"
    if any(token in lowered for token in ("animat", "clip", "binding", "transition", "state_machine")):
        return "behavior/animator_clips_bindings"
    if "parameter" in lowered or "menu" in lowered or "playable_layer" in lowered or "wardrobe" in lowered or "outfit" in lowered:
        return "behavior/parameters_menus_layers"
    if "mesh" in lowered or "blendshape" in lowered or "bounds" in lowered:
        return "avatar_structure/mesh_shape_data"
    if "bone" in lowered or "constraint" in lowered or "physbone" in lowered or "rig" in lowered:
        return "avatar_structure/rig_constraints"
    if "hierarchy" in lowered or "gameobject" in lowered or "component" in lowered or "avatar" in lowered:
        return "avatar_structure/hierarchy_components"
    if raw_block in {"files", "project", "assets", "assets_packages"} or any(token in lowered for token in ("package", "asset", "prefab", "vpm", "project")):
        return "project_environment/files" if raw_block == "files" else "project_environment/assets_packages"
    if raw_block == "shell" or "shell" in lowered:
        return "project_environment/shell"
    if raw_block in {"web", "web_research"}:
        return "research/web_research"
    if "skill" in lowered:
        return "project_environment/files"
    if raw_block == "checkpoint" or any(token in lowered for token in ("checkpoint", "backup", "restore", "history", "receipt")):
        return "diagnostics_build/checkpoints_history"
    if any(token in lowered for token in ("build", "upload", "export", "runtime", "play_mode")):
        return "diagnostics_build/build_runtime"
    if raw_block == "optimization" or any(token in lowered for token in ("validation", "optim", "performance", "screenshot", "vision")):
        return "diagnostics_build/validation_performance"
    if raw_block in {"diagnostics", "compile_logs", "core"} or any(token in lowered for token in ("compile", "console", "health", "log")):
        return "diagnostics_build/compile_logs"
    if raw_block == "avatar":
        return "avatar_structure/hierarchy_components"
    return "diagnostics_build/validation_performance"

INTERNAL_LOADABLE_TOOL_BLOCKS = frozenset(
    {f"{root}/{leaf}" for root, spec in CANONICAL_TOOL_BLOCKS.items() for leaf in spec["children"]}
    | {INTERNAL_DEFAULT_TOOL_BLOCK, MCP_SERVER_BLOCK}
)

_SELECTORS = {name.casefold(): name for name in INTERNAL_LOADABLE_TOOL_BLOCKS}
_SELECTORS.update({alias.casefold(): target for alias, target in CANONICAL_TOOL_BLOCK_ALIASES.items()})

_CORE_TOOLS = frozenset(
    {
        # Basic bounded reads need no discovery round trip. Their handlers
        # still enforce the same path authorization and project boundaries.
        "vrcforge_list_directory",
        "vrcforge_read_text_file",
        "vrcforge_read_tool_result",
        "vrcforge_query_engram",
        "vrcforge_find_files",
        "vrcforge_search_text",
        "vrcforge_get_goal",
        "vrcforge_create_goal",
        "vrcforge_update_goal",
        "vrcforge_progress_list",
        "vrcforge_progress_replace",
        "vrcforge_progress_create",
        "vrcforge_progress_update",
        "vrcforge_progress_delete",
        "vrcforge_visual_feedback",
        "vrcforge_ask_user",
        "vrcforge_agent_desktop_action",
        "vrcforge_call_user",
        "vrcforge_request_project_selection",
        "vrcforge_delegate_subagent",
        "vrcforge_resume_subagent",
        "vrcforge_read_subagent",
        "vrcforge_list_internal_tool_blocks",
        "vrcforge_load_internal_tool_block",
        "vrcforge_unload_internal_tool_block",
        "vrcforge_exit_skill",
    }
)
CONVERSATION_TOOL_NAMES = frozenset({
    "vrcforge_list_conversations",
    "vrcforge_read_conversation",
    "vrcforge_create_conversation",
    "vrcforge_fork_conversation",
    "vrcforge_send_message",
    "vrcforge_followup_task",
})
_FILE_TOOLS = frozenset(
    {
        "vrcforge_list_directory",
        "vrcforge_read_text_file",
        "vrcforge_find_files",
        "vrcforge_search_text",
        "vrcforge_edit_file",
        "vrcforge_write_file",
        "vrcforge_delete_path",
        "vrcforge_move_path",
        "vrcforge_apply_patch",
    }
)
_WEB_TOOLS = frozenset({"vrcforge_web_fetch", "vrcforge_web_search", "vrcforge_browser"})
_SHELL_TOOLS = frozenset(
    {
        "vrcforge_classify_shell",
        "vrcforge_execute_shell",
        "vrcforge_execute_approved_shell",
        "vrcforge_shell_process",
    }
)
_ATTACHMENT_TOOLS = frozenset(
    {
        "vrcforge_capture_multi_screenshot",
        "vrcforge_capture_screenshot",
        "vrcforge_capture_status",
        "vrcforge_inspect_chat_attachment",
        "vrcforge_vision_audit",
        "vrcforge_vision_audit_multi",
    }
)
_DIAGNOSTIC_TOOLS = frozenset(
    {
        "vrcforge_get_ndmf_errors",
        "vrcforge_agent_observe",
        "vrcforge_apply_approved",
        "vrcforge_doctor_report",
        "vrcforge_doctor_safe_fix",
        "vrcforge_export_skill_package",
        "vrcforge_external_agent_connectors",
        "vrcforge_health",
        "vrcforge_import_skill_package",
        "vrcforge_list_skill_packages",
        "vrcforge_list_installed_skills",
        "vrcforge_list_user_unity_tools",
        "vrcforge_invoke_user_unity_tool",
        "vrcforge_read_installed_skill",
        "vrcforge_mcp_write",
        "vrcforge_preflight_skill_package",
        "vrcforge_preview_path_to_skill",
        "vrcforge_read_recent_logs",
        "vrcforge_read_unity_log",
        "vrcforge_recheck_interrupted_apply_recovery",
        "vrcforge_get_last_unity_crash",
        "vrcforge_check_vrchat_connectivity",
        "vrcforge_inspect_unity_yaml",
        "vrcforge_request_apply",
        "vrcforge_set_skill_package_enabled",
        "vrcforge_skill_check",
        "vrcforge_skill_manifest",
        "vrcforge_tool_registry",
        "vrcforge_uninstall_skill_package",
        "vrcforge_write_path_to_skill",
    }
)

INTERNAL_GENERAL_TOOL_NAMES = frozenset(
    _CORE_TOOLS
    | _FILE_TOOLS
    | _WEB_TOOLS
    | _SHELL_TOOLS
    | _ATTACHMENT_TOOLS
    | _DIAGNOSTIC_TOOLS
    | CONVERSATION_TOOL_NAMES
)


def resolve_internal_tool_block_selector(value: Any) -> str:
    """Resolve one loadable block by index or name; branch-only nodes return empty."""
    raw = str(value or "").strip().casefold()
    if raw in CANONICAL_TOOL_BLOCK_ALIASES:
        return canonical_leaf_id(raw)
    return _SELECTORS.get(raw, "")


def normalize_internal_tool_blocks(value: Any) -> frozenset[str]:
    if value is None:
        return frozenset({INTERNAL_DEFAULT_TOOL_BLOCK})
    raw = [value] if isinstance(value, str) else list(value) if isinstance(value, Iterable) else []
    blocks = {
        resolved
        for item in raw
        for resolved in [resolve_internal_tool_block_selector(item)]
        if resolved
    }
    return frozenset(blocks | {INTERNAL_DEFAULT_TOOL_BLOCK})


def _unity_leaf_for_name(name: str) -> str:
    return canonical_tool_owner("avatar", name)


def internal_tool_block_for_name(name: str, tool_set: str) -> str:
    """Classify one internal model tool without changing handler ownership."""

    normalized_name = str(name or "").strip()
    if normalized_name.startswith("mcp__"):
        return MCP_SERVER_BLOCK
    if normalized_name in CONVERSATION_TOOL_NAMES:
        return "project_environment/conversations"
    if normalized_name in _CORE_TOOLS or normalized_name in MEMORY_TOOL_NAMES:
        return "core"
    if normalized_name in _FILE_TOOLS:
        return "project_environment/files"
    if normalized_name in _WEB_TOOLS:
        return "research/web_research"
    if normalized_name in _SHELL_TOOLS:
        return "project_environment/shell"
    if normalized_name in _ATTACHMENT_TOOLS:
        return "diagnostics_build/validation_performance"
    if normalized_name in _DIAGNOSTIC_TOOLS:
        return canonical_tool_owner("diagnostics", normalized_name)
    if str(tool_set or "").strip().casefold() == "unity":
        return _unity_leaf_for_name(normalized_name)
    return "diagnostics_build/compile_logs"


def build_internal_tool_block_tree(
    *,
    selector: Any = None,
    loaded_blocks: Iterable[str] = (),
    leaves: Iterable[dict[str, Any]] = (),
) -> dict[str, Any]:
    """Build a compact tree with names for discovery and schemas only after load."""

    # The public tree is canonical and intentionally contains no Tool schemas.
    # Legacy block names are accepted as selectors and mapped to their owner
    # leaf, so existing lazy-load calls remain valid during the transition.
    loaded = set(normalize_internal_tool_blocks(loaded_blocks))
    leaf_items = [dict(item) for item in leaves]
    # The Gateway consumes the canonical maps directly. Extend only this scoped view.
    roots = CANONICAL_TOOL_BLOCKS
    leaf_specs = CANONICAL_TOOL_LEAVES
    if any(item.get("block") == MCP_SERVER_BLOCK for item in leaf_items):
        roots = {**roots, "mcp": {"title": "MCP", "children": ["servers"]}}
        leaf_specs = {**leaf_specs, MCP_SERVER_BLOCK: {"title": "Connected MCP servers"}}
    canonical_leaves: dict[str, list[dict[str, Any]]] = {leaf: [] for leaf in leaf_specs}
    for item in leaf_items:
        name = str(item.get("name") or "").strip()
        # Core reads are resident and remain available through block=core. Do
        # not misrepresent them as owned by a lazy capability leaf.
        if str(item.get("block") or "").strip().casefold() == INTERNAL_DEFAULT_TOOL_BLOCK:
            continue
        owner = str(item.get("block") or "")
        if owner != MCP_SERVER_BLOCK:
            owner = canonical_tool_owner(owner, name)
        if owner in canonical_leaves and name:
            canonical_leaves[owner].append(item)
    selected = canonical_leaf_id(selector) if selector is not None and str(selector).strip() else ""
    def description(block: str) -> str:
        if block in {"mcp", MCP_SERVER_BLOCK}:
            return "Tools from connected MCP servers. Select exact names. Writes require execution mode."
        return canonical_tool_block_description(block)

    children = []
    for root_id, spec in roots.items():
        children.append({
            "id": root_id,
            "name": root_id,
            "title": spec["title"],
            "depth": 1,
            "description": description(root_id),
            "loaded": any(f"{root_id}/{leaf}" in loaded for leaf in spec["children"]),
            "expandable": True,
            "children": [
                {
                    "id": f"{root_id}/{leaf}", "name": f"{root_id}/{leaf}", "depth": 2,
                    "title": leaf_specs[f"{root_id}/{leaf}"]["title"],
                    "description": description(f"{root_id}/{leaf}"),
                    "loaded": f"{root_id}/{leaf}" in loaded,
                    "toolNames": [str(item.get("name")) for item in sorted(canonical_leaves[f"{root_id}/{leaf}"], key=lambda v: str(v.get("name") or ""))],
                    "loadCall": {"skill_tool": "load_internal_tool_block", "skill_params": {"block": f"{root_id}/{leaf}", "tools": [str(item.get("name")) for item in sorted(canonical_leaves[f"{root_id}/{leaf}"], key=lambda v: str(v.get("name") or ""))]}},
                }
                for leaf in spec["children"]
            ],
        })
    tree: dict[str, Any] = {"index": "0", "name": "internal", "children": children}
    if selected in roots:
        tree = next(item for item in children if item["name"] == selected)
    if selected in canonical_leaves:
        tree = {"index": selected, "name": selected, "depth": 2, "loaded": selected in loaded, "description": description(selected), "tools": [{"index": f"{selected}.{i}", **item} for i, item in enumerate(sorted(canonical_leaves[selected], key=lambda v: str(v.get("name") or "")), 1)]}
    if selected == INTERNAL_DEFAULT_TOOL_BLOCK:
        tree = {"name": selected, "loaded": True, "tools": [item for item in leaf_items if item.get("block") == selected]}
    return {"ok": True, "schema": "vrcforge.internal_tool_blocks.v1", "loadedBlocks": sorted(loaded), "blocks": children, "tree": tree}


def project_internal_tool_block_level(directory: dict[str, Any]) -> dict[str, Any]:
    """Show one canonical navigation level; full tool metadata stays at its leaf."""
    tree = directory.get("tree")
    roots = directory.get("blocks")
    if (directory.get("ok") is not True
        or directory.get("schema") != "vrcforge.internal_tool_blocks.v1"
        or not isinstance(tree, dict) or not isinstance(roots, list)
        or [node.get("id") for node in roots if isinstance(node, dict)] not in (
            list(CANONICAL_TOOL_BLOCKS), [*CANONICAL_TOOL_BLOCKS, "mcp"])):
        return directory
    name = tree.get("name")
    if not isinstance(name, str):
        return directory
    if name == "internal" and tree.get("children") == roots:
        nodes = roots
    elif name in (*CANONICAL_TOOL_BLOCKS, "mcp") and isinstance(tree.get("children"), list):
        nodes = tree["children"]
    elif name in INTERNAL_LOADABLE_TOOL_BLOCKS and isinstance(tree.get("tools"), list):
        return {**directory, "blocks": [], "view": "selected_leaf"}
    else:
        return directory
    rows = []
    expose_leaf_names = name != "internal"
    for node in nodes:
        if not isinstance(node, dict) or not node.get("id"):
            return directory
        hidden_keys = {"children", "loadCall"}
        if not expose_leaf_names:
            hidden_keys.add("toolNames")
        row = {key: value for key, value in node.items() if key not in hidden_keys}
        row["expandArguments"] = {"block": node["id"], "tools": []}
        rows.append(row)
    selected = {key: value for key, value in tree.items() if key != "children"}
    selected["childrenRef"] = "blocks"
    return {**directory, "blocks": rows, "tree": selected, "view": "next_level"}


__all__ = [
    "INTERNAL_DEFAULT_TOOL_BLOCK",
    "INTERNAL_GENERAL_TOOL_NAMES",
    "CONVERSATION_TOOL_NAMES",
    "INTERNAL_LOADABLE_TOOL_BLOCKS",
    "CANONICAL_TOOL_BLOCKS",
    "CANONICAL_TOOL_LEAVES",
    "build_internal_tool_block_tree",
    "canonical_block_routing",
    "canonical_external_block",
    "canonical_tool_owner",
    "internal_tool_block_for_name",
    "normalize_internal_tool_blocks",
    "resolve_internal_tool_block_selector",
]
