"""Mutually exclusive scalar, exact component batch and active-scene field reads."""
from component_property_batch import COMPONENT_PROPERTY_QUERIES_SCHEMA, COMPONENT_PROPERTY_TARGET_SCHEMA
from unity_shared_input_schemas import _GAME_OBJECT_PATH_PROPERTY, _PROJECT_PATH_PROPERTY


COMPONENT_READ_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": [],
    "oneOf": [
        {"required": ["componentType", "propertyPath"], "anyOf": [
            {"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]},
        ], "not": {"anyOf": [
            {"required": ["scan"]}, {"required": ["queries"]}, {"required": ["serializedPropertyPath"]},
        ]}},
        {"required": ["componentType", "serializedPropertyPath"], "anyOf": [
            {"required": ["gameObjectPath"]}, {"required": ["globalObjectId"]},
        ], "not": {"anyOf": [
            {"required": ["scan"]}, {"required": ["queries"]}, {"required": ["propertyPath"]},
        ]}},
        {"required": ["scan"], "not": {"anyOf": [{"required": [field]} for field in (
            "scenePath", "componentIndex", "executionTarget", "maxItems", "queries", "componentType", "propertyPath", "serializedPropertyPath", "gameObjectPath", "globalObjectId")]}},
        {"required": ["queries", "executionTarget"], "not": {"anyOf": [
            {"required": [field]} for field in ("scan", "gameObjectPath", "componentType", "propertyPath", "serializedPropertyPath", "componentIndex", "maxItems")
        ]}},
    ],
    "properties": {
        "projectPath": {**_PROJECT_PATH_PROPERTY, "description": "Optional when exactly one Unity project is connected."},
        "scan": {"type": "object", "additionalProperties": False,
                 "description": "Active scene serialized fields, including nested leaves. Filter before paging.",
                 "properties": {
                     **{key: {"type": "array", "items": {"type": "string", "minLength": 1}}
                        for key in ("paths", "types", "fields")},
                     "offset": {"type": "integer", "minimum": 0}, "limit": {"type": "integer", "minimum": 1, "maximum": 1024}}},
        "queries": COMPONENT_PROPERTY_QUERIES_SCHEMA,
        "executionTarget": {**COMPONENT_PROPERTY_TARGET_SCHEMA, "description": "Optional component identity. For queries this is a same-namespace anchor."},
        "scenePath": {"type": "string", "description": "Optional Unity scene asset path (e.g. Assets/Scenes/Main.unity) used when multiple objects share a hierarchy path."},
        "globalObjectId": {"type": "string", "description": "Optional Unity GlobalObjectId selector for unambiguous target resolution."},
        "gameObjectPath": _GAME_OBJECT_PATH_PROPERTY,
        "componentType": {"type": "string"},
        "propertyPath": {"type": "string", "description": "Direct public field/property name. Provide exactly one of this and serializedPropertyPath."},
        "serializedPropertyPath": {"type": "string", "minLength": 1, "description": "Serialized leaf path, including nested fields and Array.data[index] elements; mutually exclusive with propertyPath."},
        "componentIndex": {"type": "integer", "minimum": 0, "default": 0},
        "maxItems": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 50},
    },
}
