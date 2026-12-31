"""Shared transaction schemas and supervised actions."""
NAME = "vrcforge_execute_transaction"
PREVIEW = "vrcforge_preview_execute_transaction"
CORE = "vrc_execute_transaction"


def public_scope(scope):
    """Keep the scene identity and digest, never its host-only reload witness."""
    memory = scope.get("memory") if isinstance(scope, dict) else None
    scene = memory.get("scene") if isinstance(memory, dict) else None
    if not isinstance(scene, dict) or "transformState" not in scene:
        return scope
    visible = {key: value for key, value in scene.items() if key != "transformState"}
    return {**scope, "memory": {**memory, "scene": visible}}


def public_transaction_receipt(value):
    """A plan can occur in the preview, prepared arguments and approved calls."""
    if isinstance(value, list):
        return [public_transaction_receipt(item) for item in value]
    if isinstance(value, dict):
        return {key: public_scope(item) if key == "scope" else public_transaction_receipt(item)
                for key, item in value.items()}
    return value


# Only operations with a matching Core planner and a supervised writer can be composed.
MATERIAL_VALUES = "{Color?,Vector?,Texture?,Keyword?,Float?,Range?,Int?,RenderQueue?,GlobalIlluminationFlags?:integer MaterialGlobalIlluminationFlags bitmask; scalar names must be declared by the current shader}"
OPERATIONS = {
    "create": ("vrcforge_create_gameobject", "name, primitive?, parent?, position?, scale? -> object, transform"),
    "instantiate": ("vrcforge_instantiate_prefab", "assetPath, name, parent? -> object, transform"),
    "parent": ("vrcforge_reparent_gameobject", "target, parent"),
    "active": ("vrcforge_set_gameobject_active", "target, active"),
    "component": ("vrcforge_add_component", "target, type (fully-qualified or unique short UnityEngine.Component type), values?:{serializedPropertyPath:value} -> component"),
    "properties": ("vrcforge_set_property", "edits:[{target:component ID, values:{serializedPath:value}}]"),
    "material": ("vrcforge_create_material", f"path (new .mat), shader, values?:{MATERIAL_VALUES} -> material"),
    "surface": ("vrcforge_apply_shader_tuning", f"path (existing .mat), values:{MATERIAL_VALUES} -> material"),
    "slot": ("vrcforge_set_renderer_material_slot", "target, material, index?"),
    "blend": ("vrcforge_apply_blendshapes", "target (renderer ID), name, weight"),
    "wardrobe": ("vrcforge_manage_wardrobe", "target (avatar), parameter, value, name?, makeDefault?, clip? -> existing menu/FX option"),
    "curve": ("vrcforge_write_animation_curve", "path (.anim), root, curves:[{path,type,property,keys:[{time,value}]}] -> clip"),
    "prefab": ("vrcforge_save_scene_object_as_prefab", "target, path (new .prefab, final state after all edits only, no intermediate snapshots)"),
    "bind": ("vrcforge_bind_udonsharp", "target, scriptPath, scriptGuid, programGuid -> behaviour"),
    "variables": ("vrcforge_set_udonsharp_variable", "target (behaviour), variables:[{variable,declaredType,value,index?}]"),
}
DESCRIPTION = " ".join(f"{name}({spec});" for name, (_, spec) in OPERATIONS.items())
SCHEMA = {
    "x-vrcforge-directory": "Group compatible saved edits in one checkpoint. Load op specs. Steps {id,op,args}; properties: edits:[{target:component GlobalObjectId,values:{exactSerializedPath:value}}].",
    "type": "object", "additionalProperties": False, "required": ["steps"],
    "properties": {
        "projectPath": {"type": "string"},
        "steps": {"type": "array", "minItems": 1, "maxItems": 32,
                  "description": 'Targets use exact GlobalObjectId or {"$ref":"priorId.output"}. '
                                 'Apply requires each underlying writer in the current tool scope. '
                                 'Scene edits save the active clean scene. ' + DESCRIPTION,
                  "items": {"type": "object", "additionalProperties": False, "required": ["id", "op", "args"],
                            "properties": {"id": {"type": "string", "minLength": 1},
                                           "op": {"enum": list(OPERATIONS), "type": "string"},
                                           "args": {"type": "object"}}}},
    },
}
