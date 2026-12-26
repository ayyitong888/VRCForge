from __future__ import annotations

from backend.unity import import_jobs as unity_import_jobs, tuning as avatar_tuning
from backend.workspace import projects as workspace_projects
from backend.workspace.connection import (
    build_agent_dashboard_request,
    build_agent_shader_request,
)
from scene_object_copy import (
    DUPLICATE_TOOL_NAME as DUPLICATE_SCENE_OBJECT_TOOL,
    PREFAB_TOOL_NAME as SAVE_SCENE_OBJECT_AS_PREFAB_TOOL,
)


def register_previews(
    *,
    register_write_handler,
    registry,
    preview_atomic_reference_rename_sync,
    preview_component_feature_sync,
    preview_constraint_sources_sync,
    preview_material_texture_assignment_sync,
    preview_material_variant_flatten_sync,
    preview_model_import_settings_sync,
    preview_parameter_bit_packing_sync,
    preview_project_asset_copy_sync,
    preview_renderer_material_slot_sync,
    preview_scene_asset_duplicate_sync,
    preview_scene_object_copy_sync,
    preview_texture_import_settings_sync,
    shader_vision_protection,
) -> None:
    registry.register_tool("vrcforge_plan_face_tuning", "Generate a face tuning plan without applying it.", "plan/preview", lambda params: avatar_tuning.AVATAR_TUNING_WORKFLOWS.plan_face_tuning(build_agent_dashboard_request(params)), write=False)
    registry.register_tool("vrcforge_plan_shader_tuning", "Generate a shader/material tuning plan without applying it.", "plan/preview", lambda params: shader_vision_protection.generate_shader_material_plan(build_agent_shader_request(params)), write=False)
    registry.register_tool("vrcforge_preview_blendshape_apply", "When to use: preview exact BlendShape changes without writing; a live project preview returns each target's previous and target weights. When NOT to use: do not apply changes or treat a preview as a completed edit. Negative example: asking for a preview does not authorize modifying the avatar.", "plan/preview", avatar_tuning.AVATAR_TUNING_WORKFLOWS.preview_agent_blendshape_apply, write=False)
    registry.register_tool("vrcforge_preview_shader_apply", "Preview shader/material apply payload without writing to Unity.", "plan/preview", shader_vision_protection.preview_shader_apply, write=False)
    registry.register_tool(
        "vrcforge_preview_material_shader_assignment",
        "When to use: preview one persistent material selector or up to 128 pure asset shader assignments and their shared impact without writing; or preview keywordChanges or propertyChanges with optional renderQueue on one saved independent material without changing its shader. For a lilToon second or third main texture layer, preview its declared scalar enable switch in propertyChanges (e.g. _UseMain2ndTex=1) and apply via vrcforge_set_material_shader. Preview the overlay texture binding separately. When NOT to use: do not mix these modes, edit undeclared/non-scalar properties through propertyChanges, batch renderer selectors, or treat preview as a write. Negative example: do not change every shader to fix one missing texture.",
        "plan/preview",
        shader_vision_protection.preview_material_shader_assignment,
        write=False, preview_for="vrcforge_set_material_shader",
    )
    registry.register_tool(
        "vrcforge_preview_material_variant_flatten",
        "When to use: preview flattening one exact persistent Material Variant while preserving effective values. When NOT to use: do not use for shader assignment, reparenting, creation, or batches. Negative example: do not flatten every material in an avatar.",
        "plan/preview", preview_material_variant_flatten_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_preview_material_texture_assignment",
        "When to use: preview one existing project Material texture binding or 1..128 assignments, each binding an exact persistent Material, an installed shader Texture property, and an existing Texture2D, without writing. For a transparent PNG overlay, preview binding it to a verified second or third main texture layer (e.g. lilToon _Main2ndTex), keeping the base texture. This can show the overlay on the material without baking or merging image files. Apply via vrcforge_set_material_texture. For a separate enable switch, use vrcforge_preview_material_shader_assignment. When NOT to use: do not use for PNG alpha compositing to a new file, mix assignments with single-target fields, edit pixels, create textures, change shader parameters, or treat a preview as an applied assignment. Negative example: do not call it to repaint a face texture.",
        "plan/preview",
        preview_material_texture_assignment_sync,
        write=False, preview_for="vrcforge_set_material_texture",
    )
    registry.register_tool(
        "vrcforge_preview_renderer_material_slot",
        "When to use: preview one exact Renderer slot or up to 256 assignments in one saved scene. Single mode targets one Renderer by rendererPath and slotIndex; batch rows each require rendererPath plus rendererComponentId from read/preview. Batch mode takes no scenePath/avatarPath selector and binds one scene resolved from the paths; its executionTarget scope must be scene or avatar (not component). The preview binds renderer identities, scene state, and material evidence for approval. When NOT to use: do not mutate, mix scenes, target a batch by hierarchy alone, or tune shader properties. Negative example: do not replace every face material because one expression overlay is opaque.",
        "plan/preview",
        preview_renderer_material_slot_sync,
        write=False, preview_for="vrcforge_set_renderer_material_slot",
    )
    registry.register_tool(
        "vrcforge_preview_scene_object_duplicate",
        "Preview one create-new scene object duplicate without writing project files.",
        "plan/preview",
        lambda params: preview_scene_object_copy_sync(params or {}, DUPLICATE_SCENE_OBJECT_TOOL),
        write=False, preview_for="vrcforge_duplicate_scene_object",
    )
    registry.register_tool(
        "vrcforge_preview_scene_object_prefab",
        "Preview saving one scene object as a create-new generated prefab without writing project files.",
        "plan/preview",
        lambda params: preview_scene_object_copy_sync(params or {}, SAVE_SCENE_OBJECT_AS_PREFAB_TOOL),
        write=False, preview_for="vrcforge_save_scene_object_as_prefab",
    )
    registry.register_tool(
        "vrcforge_preview_unpack_prefab",
        "When to use: inspect one exact prefab instance under the bound Avatar before requesting unpack approval; returns the current object, prefab and saved-scene identities without writing. When NOT to use: do not use to unpack, guess an object identity, or retry an already unpacked object as if it were a prefab. Negative example: preview=true on vrcforge_unpack_prefab is not the read-only entry; call this tool instead.",
        "plan/preview",
        unity_import_jobs.preview_unpack_prefab_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_preview_project_asset_duplicate",
        "When to use: preview one create-new copy, or a bounded copies array with existing parents, of materials (.mat), controllers, ScriptableObject assets, animations, or override controllers in Assets/VRCForgeGenerated before deriving final Avatar assets. Choose an existing folder classified by Avatar and asset type; never place project output in Assets/VRCForge. "
        "When NOT to use: do not overwrite or modify the source material, move, merge, import, or copy scripts, DLLs, prefabs, textures, or arbitrary files. "
        "Negative example: do not call this tool to replace an existing FX controller in place.",
        "plan/preview",
        preview_project_asset_copy_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_preview_scene_asset_duplicate",
        "When to use: preview one create-new copy of an exact saved Assets scene and optionally bind opening the copy as the only active scene. "
        "When NOT to use: do not overwrite, move, rename, merge, save dirty scenes, or copy arbitrary files. "
        "Negative example: do not call it with an existing destination scene.",
        "plan/preview",
        preview_scene_asset_duplicate_sync,
        write=False, preview_for="vrcforge_duplicate_scene_asset",
    )
    registry.register_tool(
        "vrcforge_preview_texture_import_settings",
        "Preview one bounded texture importer settings change without writing project files.",
        "plan/preview",
        preview_texture_import_settings_sync,
        write=False, preview_for="vrcforge_set_texture_import_settings",
    )
    registry.register_tool(
        "vrcforge_preview_model_import_settings",
        "Preview the isReadable setting for one exact model asset. Use this for script access to imported mesh data; do not use it for Streaming Mip Maps or batches.",
        "plan/preview",
        preview_model_import_settings_sync,
        write=False, preview_for="vrcforge_set_model_import_settings",
    )
    registry.register_tool(
        "vrcforge_preview_constraint_sources",
        "Preview one exact ordered constraint-source replacement without writing project files.",
        "plan/preview",
        preview_constraint_sources_sync,
        write=False, preview_for="vrcforge_set_constraint_sources",
    )
    registry.register_tool(
        "vrcforge_preview_component_feature",
        "When to use: preview one exact VRCFury Toggle or Armature Link creation through the installed VRCFury public API, including package/API compatibility and persisted-scene preconditions. When NOT to use: do not call it when VRCFury is absent, to edit an existing VRCFury feature, or for a plain Unity/Modular Avatar component. Negative example: do not use this preview to add a Modular Avatar Merge Armature.",
        "plan/preview",
        preview_component_feature_sync,
        write=False, preview_for="vrcforge_create_component_feature",
    )
    registry.register_tool(
        "vrcforge_preview_parameter_bit_packing",
        "Preview one source-preserving parameter bit-packing build on a temporary avatar clone without writing project files.",
        "plan/preview",
        preview_parameter_bit_packing_sync,
        write=False,
    )
    registry.register_tool(
        "vrcforge_preview_atomic_reference_rename",
        "Preview one complete object or parameter reference migration without writing project files.",
        "plan/preview",
        preview_atomic_reference_rename_sync,
        write=False, preview_for="vrcforge_atomic_reference_rename",
    )
    register_write_handler(
        "vrcforge_create_project",
        "when-to-use: create one requested Unity/VRChat project at an exact absent path from a validated installed or explicit local template, publish it atomically, and register it in VRCForge. when-NOT-to-use: do not use it to overwrite, move, rename, or delete an existing project. Negative example: do not call it when the user only asks which templates are installed. External VCC, ALCOM, and Unity Hub catalogues are reported as explicit capabilities or handoffs rather than assumed.",
        "medium",
        workspace_projects.create_project_lifecycle_sync,
        request_preparer=workspace_projects.PROJECT_LIFECYCLES.prepare_create,
        pre_write_checkpoint_required=False,
    )
