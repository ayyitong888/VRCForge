"""World simulation and local test inputs shared by both tool catalogs."""

from unity_shared_input_schemas import _PROJECT_PATH_PROPERTY

WORLD_RUNTIME_READ_SCHEMAS = {
    "vrcforge_get_clientsim_state": {
        "type": "object", "additionalProperties": False, "required": ["projectPath"],
        "properties": {"projectPath": _PROJECT_PATH_PROPERTY},
    },
    "vrcforge_get_world_runtime_state": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "scenePath", "objectPath"],
        "properties": {
            "projectPath": _PROJECT_PATH_PROPERTY,
            "scenePath": {"type": "string", "minLength": 1},
            "objectPath": {"type": "string", "minLength": 1, "description": "Exact root/child hierarchy path."},
            "fields": {"type": "array", "items": {"type": "string", "minLength": 1}, "maxItems": 64},
        },
    },
}

WORLD_RUNTIME_WRITE_SCHEMAS = {
    "vrcforge_build_test_world": {
        "type": "object", "additionalProperties": False,
        "required": ["projectPath", "scenePath", "clientCount"],
        "properties": {
            "projectPath": {"type": "string", "minLength": 1},
            "scenePath": {"type": "string", "minLength": 1, "description": "Saved active World scene asset path."},
            "clientCount": {"type": "integer", "minimum": 1, "maximum": 8},
        },
    },
}
