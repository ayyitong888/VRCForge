"""Register shared scene authoring commands on the existing supervised gateway."""
from functools import partial

from backend.unity import (
    approved_writes, batch_members, checkpoint_io, import_jobs, scene as scene_objects,
    scene_authoring as scene, transaction,
)
from backend.unity.transaction_contract import NAME, PREVIEW
from backend.unity.job_status import AsyncJobWriter


def register_authoring_reads(registry):
    registry.register_tool(
        PREVIEW, "When to use: inspect a grouped Unity transaction diff without mutation. "
        "When NOT to use: never execute arbitrary commands. Negative example: no shell or package import.",
        "plan/preview", transaction.public_preview, write=False, preview_for=NAME,
    )
    registry.register_tool(
        "vrcforge_get_render_settings",
        "When to use: read the active scene's skybox material, ambient lighting and fog, baked lightmaps and lighting data. "
        "When NOT to use: do not edit settings or inspect per-object lights. Negative example: use a component read for one Point Light.",
        "read/debug", partial(scene.read, "vrcforge_get_render_settings"), write=False,
    )
    registry.register_tool(
        "vrcforge_get_lightmap_bake_settings",
        "When to use: read the active scene's lightmap resolution, samples, atlas size, CPU/GPU and automatic baking mode. "
        "When NOT to use: do not edit settings or start baking. Negative example: use get_lightmap_bake_status to poll a job.",
        "read/debug", partial(scene.read, "vrcforge_get_lightmap_bake_settings"), write=False,
    )
    registry.register_tool(
        scene.BAKE_STATUS,
        "When to use: poll a lightmap bake job by jobId for progress, completion and generated lighting assets. "
        "When NOT to use: do not start or stop baking. Negative example: running or 100% progress alone does not prove completion.",
        "read/debug", partial(scene.read, scene.BAKE_STATUS), write=False, polling=True,
        progress_diagnostic_fields=("progress", "status"),
    )


def register_authoring_writes(registry, register_write_handler):
    register_write_handler(
        NAME, "When to use: apply 1–32 typed Unity edits together under the strictest step policy and the user's checkpoint choice. "
        "When NOT to use: no arbitrary methods, deletion, source execution, packages or publication. "
        "Negative example: never wrap an upload.", "low", partial(scene.execute, NAME),
        request_preparer=transaction.prepare, approved_execution_plan_builder=partial(scene.plan, NAME),
        checkpoint_prepare_handler=transaction.checkpoint,
        pre_write_checkpoint_required=True,
    )
    register_write_handler(
        "vrcforge_instantiate_prefab",
        "When to use: instantiate a prefab into the scene, optionally under a parent, without saving. "
        "When NOT to use: do not replace an existing object or save the scene implicitly. "
        "Negative example: do not instantiate a second copy to rename a scene object.",
        "medium",
        import_jobs.instantiate_prefab_sync,
        batch_member=batch_members.instantiate, batch_verify=batch_members.verify_instantiate,
        batch_independent=True,
        unity_undo_tool="vrc_instantiate_prefab",
    )
    register_write_handler(
        "vrcforge_delete_gameobject",
        "When to use: delete one exact approved scene GameObject and its children by globalObjectId or hierarchy path and scenePath. When NOT to use: do not delete asset files or guess among ambiguous objects. Negative example: do not remove every Body object in loaded scenes.",
        "high",
        scene_objects.delete_gameobject_sync,
        batch_member=batch_members.delete_object, batch_verify=batch_members.verify_delete,
        batch_independent=True,
        unity_undo_tool="vrc_delete_gameobject",
        verification_profile="persisted_scene_write_console",
        verification_finalize_handler=checkpoint_io.finalize_persisted_scene_console_verification,
    )
    register_write_handler(
        "vrcforge_scene_save",
        "When to use: explicitly save the active scene or save_as to a new Assets scene. The preview lists dirty assets selected by GUID, or all eligible dirty assets with saveProjectAssets=true. VPM package assets stay in memory. When NOT to use: never save implicitly or overwrite a different scene. Negative example: an unrelated dirty material stays in memory.",
        "high",
        approved_writes.unity_mcp_write_sync,
        request_preparer=partial(approved_writes.prepare_stage1_atomic_request, tool_name=approved_writes.SCENE_SAVE_TOOL),
        batch_member=batch_members.save_scene, batch_verify=batch_members.verify_scene,
        batch_independent=True,
        approved_execution_plan_builder=approved_writes.build_unity_mcp_write_execution_plan,
        fresh_readback_required=True,
    )
    descriptions = {
        "vrcforge_create_animator_controller": (
            "create an empty Animator Controller at a new Assets/*.controller path",
            "do not edit an existing controller", "use manage_fx_animator to edit a state"),
        "vrcforge_create_material": (
            "create a material asset with an installed shader and optional color, numeric and texture properties",
            "do not overwrite an existing material", "use set_material_shader to switch an existing shader"),
        "vrcforge_set_static_editor_flags": (
            "set Unity static flags such as ContributeGI on one scene object, optionally including its hierarchy, with Unity Undo",
            "do not edit model import settings", "generate lightmap UVs through set_model_import_settings"),
        "vrcforge_set_render_settings": (
            "edit the active scene skybox, ambient lighting or fog with Unity Undo without saving the scene",
            "do not change a light component or bake lightmaps", "use get_render_settings for inspection"),
        "vrcforge_set_lightmap_bake_settings": (
            "edit lightmap resolution, direct, indirect and environment samples, atlas size, CPU/GPU or automatic baking "
            "with Unity Undo. An assigned Lighting Settings asset may be shared by multiple scenes",
            "do not save or start a bake", "use get_lightmap_bake_settings to inspect the current values"),
        scene.BAKE_START: (
            "start asynchronous lightmap baking with all loaded scenes saved. Only a completed bake saves lighting references. The checkpoint covers the scenes, lighting data and lightmaps. "
            "Poll get_lightmap_bake_status using the returned jobId",
            "do not start another job to check progress", "a started bake is still pending"),
        scene.BAKE_CANCEL: (
            "cancel an active VRCForge lightmap bake by jobId using the original bake checkpoint",
            "do not undo completed bakes", "use a checkpoint restore to revert a completed bake"),
    }
    for name, (purpose, avoid, example) in descriptions.items():
        handler = partial(scene.execute, name)
        if name == scene.BAKE_START:
            handler = AsyncJobWriter(handler, registry.external_catalog.tool_by_name(scene.BAKE_STATUS))
        undo = name in {"vrcforge_set_static_editor_flags", "vrcforge_set_render_settings", "vrcforge_set_lightmap_bake_settings"}
        register_write_handler(
            name, f"When to use: through approval, {purpose}. When NOT to use: {avoid}. Negative example: {example}.",
            "high" if name == scene.BAKE_START else "medium", handler,
            request_preparer=partial(scene.prepare, name), approved_execution_plan_builder=partial(scene.plan, name),
            unity_undo_tool=scene.core_name(name) if undo else "",
            pre_write_checkpoint_required=name != scene.BAKE_CANCEL,
        )
