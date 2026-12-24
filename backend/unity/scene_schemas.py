"""Scene discovery, physics and object editing inputs shared by both Agent surfaces."""

from backend.unity.visibility_batch import EDIT_MODE_PREVIEW_PROPERTY, SET_GAMEOBJECT_ACTIVE_ITEMS_SCHEMA
from unity_shared_input_schemas import _GAME_OBJECT_PATH_PROPERTY, _PROJECT_PATH_PROPERTY


_SCENE_SCOPE_PATH_PROPERTY = {
    "type": "string",
    "description": "Exact hierarchy path of an Avatar or any object in the loaded scene, with forward slashes between object names.",
}

SCENE_READ_SCHEMAS = {
    "vrcforge_get_gameobject": {
        "type": "object",
        "additionalProperties": False,
        "required": ["projectPath"],
        "anyOf": [{"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]}],
        "properties": {
            "scenePath": {"type": "string"},
            "globalObjectId": {"type": "string", "minLength": 1},
            "projectPath": _PROJECT_PATH_PROPERTY,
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
