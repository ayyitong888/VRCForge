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


_PATH = {"type": "string", "minLength": 1}
_VECTOR = {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}


def _object(required, **properties):
    return {"type": "object", "additionalProperties": False, "required": list(required), "properties": properties}


def _scene(required=(), **properties):
    return _object(("projectPath", "scenePath", *required), projectPath=_PROJECT_PATH_PROPERTY, scenePath=_PATH, **properties)


_VIEWS = {"type": "array", "minItems": 1, "maxItems": 16, "items": _object(
    ("position", "target"), position=_VECTOR, target=_VECTOR,
    fieldOfView={"type": "number", "minimum": 1, "maximum": 179, "description": "Vertical field of view in degrees."},
    diagnostic={"type": "string", "enum": ["colliders", "lighting"]})}

_CAPTURE_EDGE = {"type": "integer", "minimum": 128, "maximum": 2048}

SCENE_DIAGNOSTIC_READ_SCHEMAS = {
    "vrcforge_capture_views": {
        **_object(("projectPath",), projectPath=_PROJECT_PATH_PROPERTY, scenePath=_PATH,
                  avatarPath={**_PATH, "description": "Exact active avatar. Omit views for full, upper and lower portraits with a foot check when Humanoid foot bones are available in one call. Defaults to 960 x 1280."},
                  views=_VIEWS, innerPath=_PATH, outerPath=_PATH, width=_CAPTURE_EDGE, height=_CAPTURE_EDGE),
        "anyOf": [{"required": ["avatarPath"]}, {"required": ["scenePath", "views"]},
                  {"required": ["scenePath", "innerPath", "outerPath"]}],
        "dependentRequired": {"innerPath": ["outerPath"], "outerPath": ["innerPath"]},
    },
    "vrcforge_solve_mesh_fit": _scene(
        ("innerPath", "outerPath"), innerPath=_PATH, outerPath=_PATH,
        poses={"type": "array", "maxItems": 4, "description": "Independent local rotation offsets in degrees to retest the candidate on copied bones.",
               "items": _object(("bonePath", "deltaEuler"), bonePath=_PATH, deltaEuler=_VECTOR)}),
    "vrcforge_inspect_ndmf_dry_run": _scene(("avatarPath",), avatarPath=_PATH, full={"type": "boolean"}),
    "vrcforge_inspect_world_lighting": _scene(budgets=_object((), **{k: {"type": "integer", "minimum": 0}
                                               for k in ("lights", "triangles", "textureBytes")})),
    "vrcforge_get_world_observation": _scene(("jobId",), jobId={"type": "string", "pattern": "^[0-9a-f]{32}$"}),
}
WORLD_RUNTIME_READ_SCHEMAS.update(SCENE_DIAGNOSTIC_READ_SCHEMAS)
WORLD_RUNTIME_WRITE_SCHEMAS["vrcforge_observe_world_batch"] = _scene(
    ("objects", "steps", "views"), views={**_VIEWS, "minItems": 0,
        "description": "Up to 16 images across all steps. Use [] only for named fields on every object."},
    objects={"type": "array", "minItems": 1, "maxItems": 32, "items": _object(
        ("objectPath",), objectPath=_PATH, fields={"type": "array", "items": _PATH, "maxItems": 64})},
    steps={"type": "array", "minItems": 1, "maxItems": 16, "items": _object(
        ("action",), action={"type": "string", "enum": ["observe", "interact", "event", "useStation", "exitStation", "teleport"]},
        objectPath=_PATH, componentIndex={"type": "integer", "minimum": 0}, eventName=_PATH,
        position=_VECTOR, rotation=_VECTOR, waitFrames={"type": "integer", "minimum": 1, "maximum": 120})})

WORLD_RUNTIME_WRITE_SCHEMAS["vrcforge_observe_world_batch"]["anyOf"] = [
    {"properties": {"views": {"minItems": 1}}},
    {"properties": {"objects": {"items": {"required": ["fields"], "properties": {"fields": {"minItems": 1}}}}}},
]
