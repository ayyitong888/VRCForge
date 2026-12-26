"""Scene discovery, physics and object editing inputs shared by both Agent surfaces."""

from backend.unity.visibility_batch import EDIT_MODE_PREVIEW_PROPERTY, SET_GAMEOBJECT_ACTIVE_ITEMS_SCHEMA
from unity_shared_input_schemas import _GAME_OBJECT_PATH_PROPERTY, _PROJECT_PATH_PROPERTY


_SCENE_SCOPE_PATH_PROPERTY = {
    "type": "string",
    "description": "Exact hierarchy path of an Avatar or any object in the loaded scene, with forward slashes between object names.",
}

_ACTIVE_SCENE = {"type": "string", "description": "Optional path of the active scene, for example Assets/Room.unity."}
_BAKE_JOB = {"type": "string", "minLength": 1, "description": "jobId from start_lightmap_bake."}
_RGBA = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
         "description": "RGBA color as four numbers, for example [0.75, 0.8, 1, 1]."}

SCENE_READ_SCHEMAS = {
    "vrcforge_scan_avatar_reference_diagnostics": {
        "type": "object", "additionalProperties": False, "required": [],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "gameObjectPath": {"type": "string", "minLength": 1, "description": "Optional exact hierarchy path of any scene object. Omit to scan loaded scenes."},
            "avatarPath": {"type": "string", "minLength": 1, "description": "Compatibility alias for gameObjectPath."},
            "scenePath": {"type": "string", "description": "Optional exact loaded scene asset path when scanning whole scenes."},
        },
    },
    "vrcforge_get_render_settings": {
        "type": "object", "additionalProperties": False, "required": ["projectPath"],
        "properties": {"projectPath": _PROJECT_PATH_PROPERTY, "scenePath": _ACTIVE_SCENE},
    },
    "vrcforge_get_lightmap_bake_settings": {
        "type": "object", "additionalProperties": False, "required": ["projectPath"],
        "properties": {"projectPath": _PROJECT_PATH_PROPERTY, "scenePath": _ACTIVE_SCENE},
    },
    "vrcforge_get_lightmap_bake_status": {
        "type": "object", "additionalProperties": False, "required": ["projectPath", "jobId"],
        "properties": {"projectPath": _PROJECT_PATH_PROPERTY, "jobId": _BAKE_JOB},
    },
    "vrcforge_get_gameobject": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "anyOf": [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}],
        "properties": {
            "scenePath": {"type": "string"},
            "globalObjectId": {"type": "string", "minLength": 1},
            "projectPath": _PROJECT_PATH_PROPERTY,
            "includeComponentHelp": {"type": "boolean", "description": "Include Unity help kind and HTTP(S) URL per component without opening links."},
            "gameObjectPath": {"type": "string", "pattern": r"[^/\\\s]", "description": "Exact hierarchy path or unique scene GameObject name."},
        },
    },
    "vrcforge_physics_query": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "queryType", "layerMask", "triggerPolicy"],
        "oneOf": [
            {"properties": {"queryType": {"const": "raycast"}}, "required": ["origin", "direction", "distance"]},
            {"properties": {"queryType": {"const": "overlapBox"}}, "required": ["center", "halfExtents", "rotation"]},
        ],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "scenePath": {"type": "string", "description": "Loaded scene asset path. Defaults to active scene."},
            "queryType": {"type": "string", "enum": ["raycast", "overlapBox"]},
            **{key: {"type": "object", "additionalProperties": False, "required": ["x", "y", "z"],
                     "properties": {axis: {"type": "number"} for axis in "xyz"},
                     "description": "World Euler angles in degrees." if key == "rotation" else "World space vector."}
               for key in ("origin", "direction", "center", "halfExtents", "rotation")},
            "distance": {"type": "number", "exclusiveMinimum": 0},
            "layerMask": {"type": "integer", "minimum": -2147483648, "maximum": 2147483647},
            "triggerPolicy": {"type": "string", "enum": ["Ignore", "Collide", "UseGlobal"]},
            "maxItems": {"type": "integer", "minimum": 1, "maximum": 128, "default": 50},
        },
    },
    "vrcforge_list_execution_targets": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "scope": {"type": "string", "enum": ["project", "scene", "avatar", "object", "component"], "default": "avatar",
                      "description": "Exact kind of execution target to list."},
            "sceneSearch": {"type": "boolean", "description": "Enumerate scope=object or component without Avatar. Defaults to active scene."},
            "scenePath": {"type": "string", "description": "Exact loaded scene asset path."},
            "parentGlobalObjectId": {"type": "string", "description": "Restrict to direct children."},
            "name": {"type": "string", "description": "Exact object name, including duplicates."},
            "avatarGlobalObjectId": {"type": "string"},
            "objectGlobalObjectId": {"type": "string"},
            "componentGlobalObjectId": {"type": "string"},
            "componentType": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "Zero-based page offset for scene search or Avatar component discovery."},
            "maxItems": {"type": "integer", "minimum": 1, "maximum": 128, "default": 50, "description": "Maximum exact component targets returned in one page."},
        },
    },
}


_SCENE_OBJECT_SELECTOR = {
    "gameObjectPath": _GAME_OBJECT_PATH_PROPERTY,
    "scenePath": {"type": "string", "description": "Exact loaded scene asset path, e.g. Assets/Avatar.unity."},
    "globalObjectId": {"type": "string", "description": "Exact Unity GlobalObjectId; the hierarchy path may be omitted."},
}
_SCENE_OBJECT_REQUIRED = [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}]


SCENE_WRITE_SCHEMAS = {
    "vrcforge_create_animator_controller": {
        "type": "object", "additionalProperties": False, "required": ["projectPath", "controllerPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "controllerPath": {"type": "string", "description": "New .controller path under Assets/. Missing subfolders are created."},
        },
    },
    "vrcforge_create_material": {
        "type": "object", "additionalProperties": False, "required": ["projectPath", "materialPath", "shaderName"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "materialPath": {"type": "string", "description": "New .mat path under Assets/. Missing subfolders are created."},
            "shaderName": {"type": "string", "description": "Installed shader name, for example Standard or Skybox/Procedural."},
            "colors": {"type": "object", "additionalProperties": _RGBA, "description": "Shader color property names mapped to RGBA arrays."},
            "floats": {"type": "object", "additionalProperties": {"type": "number"}, "description": "Shader float or range property names mapped to numbers."},
            "textures": {"type": "object", "additionalProperties": {"type": "string"}, "description": "Texture property names mapped to project asset paths."},
        },
    },
    "vrcforge_set_static_editor_flags": {
        "type": "object", "additionalProperties": False, "required": ["projectPath", "gameObjectPath", "flags"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY, "gameObjectPath": _GAME_OBJECT_PATH_PROPERTY,
            "scenePath": {"type": "string", "description": "Optional loaded scene containing the object."},
            "flags": {"type": "array", "items": {"type": "string"},
                      "description": "Complete set of Unity StaticEditorFlags names, e.g. ContributeGI and BatchingStatic. An empty array clears them."},
            "includeChildren": {"type": "boolean", "default": False},
        },
    },
    "vrcforge_set_render_settings": {
        "type": "object", "additionalProperties": False, "required": ["projectPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY, "scenePath": _ACTIVE_SCENE,
            "skyboxMaterialPath": {"type": "string", "description": "Project skybox material path. An empty string clears the skybox."},
            "ambientMode": {"type": "string", "description": "Unity ambient mode, e.g. Skybox, Trilight or Flat."},
            "ambientLight": _RGBA, "ambientSkyColor": _RGBA, "ambientEquatorColor": _RGBA, "ambientGroundColor": _RGBA,
            "ambientIntensity": {"type": "number"}, "fog": {"type": "boolean"},
            "fogMode": {"type": "string", "description": "Linear, Exponential or ExponentialSquared."},
            "fogColor": _RGBA, "fogDensity": {"type": "number"},
            "fogStartDistance": {"type": "number"}, "fogEndDistance": {"type": "number"},
        },
    },
    "vrcforge_set_lightmap_bake_settings": {
        "type": "object", "additionalProperties": False, "required": ["projectPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY, "scenePath": _ACTIVE_SCENE,
            "lightmapResolution": {"type": "number", "description": "Lightmap texels per world unit."},
            "directSampleCount": {"type": "integer", "minimum": 1, "description": "Direct lighting samples."},
            "indirectSampleCount": {"type": "integer", "minimum": 1, "description": "Indirect lighting samples."},
            "environmentSampleCount": {"type": "integer", "minimum": 1, "description": "Environment lighting samples."},
            "lightmapMaxSize": {"type": "integer", "minimum": 1, "description": "Maximum lightmap dimension in pixels."},
            "lightmapper": {"type": "string", "enum": ["CPU", "GPU"], "description": "Progressive lightmapper device."},
            "autoGenerate": {"type": "boolean", "description": "False disables automatic baking. True bakes on changes in Unity 2022.3 or on scene load when data is missing in Unity 6."},
        },
    },
    "vrcforge_start_lightmap_bake": {
        "type": "object", "additionalProperties": False, "required": ["projectPath"],
        "properties": {"projectPath": _PROJECT_PATH_PROPERTY, "scenePath": _ACTIVE_SCENE},
    },
    "vrcforge_cancel_lightmap_bake": {
        "type": "object", "additionalProperties": False, "required": ["projectPath", "jobId"],
        "properties": {"projectPath": _PROJECT_PATH_PROPERTY, "jobId": _BAKE_JOB},
    },
    "vrcforge_reparent_gameobject": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "anyOf": _SCENE_OBJECT_REQUIRED,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            **_SCENE_OBJECT_SELECTOR,
            "newParentPath": {**_GAME_OBJECT_PATH_PROPERTY, "description": "Exact destination parent hierarchy path within the source scene. Omit both destination parent selectors to make the object a scene root."},
            "newParentScenePath": {"type": "string", "description": "Exact destination scene asset path. It must be the same loaded scene as the source."},
            "newParentGlobalObjectId": {"type": "string", "description": "Exact Unity GlobalObjectId of the destination parent."},
            "worldPositionStays": {"type": "boolean", "default": True},
            "siblingIndex": {"type": "integer", "minimum": 0, "description": "Optional zero-based destination index. For sorting while preserving animation paths, supply the object's current parent as newParentPath. Requires Core contract 175."},
        },
    },
    "vrcforge_set_gameobject_layer": {
        "type": "object", "additionalProperties": False, "required": ["projectPath", "layer"],
        "anyOf": _SCENE_OBJECT_REQUIRED,
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY, **_SCENE_OBJECT_SELECTOR,
            "layer": {"type": "integer", "minimum": 0, "maximum": 31},
        },
    },
    "vrcforge_set_gameobject_active": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "oneOf": [
            {"required": ["active"], "anyOf": _SCENE_OBJECT_REQUIRED, "not": {"required": ["items"]}},
            {"required": ["items"], "not": {"anyOf": [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}, {"required": ["active"]}]}},
        ],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            **_SCENE_OBJECT_SELECTOR,
            "active": {"type": "boolean"},
            "items": SET_GAMEOBJECT_ACTIVE_ITEMS_SCHEMA,
            "editModePreview": EDIT_MODE_PREVIEW_PROPERTY,
        },
    },
}
