"""Supervised GM observations, shared by native and external tool catalogs."""
from unity_shared_input_schemas import (
    SKINNED_DEFORMATION_INPUT_SCHEMA, _PROJECT_PATH_PROPERTY, _AVATAR_PATH_PROPERTY, _GAME_OBJECT_PATH_PROPERTY,
)

REVIEW_GUIDANCE = (
    "Review actual parameter values, state transitions, clip details and measured geometry per sample. "
    "settledSampleIndices identifies delayed samples that meet the runtime timing and state-consistency checks; "
    "it is only a review cue, not visual acceptance. Preserve measured protrusion evidence even when another "
    "sample is transient or incomplete. "
)


_OBSERVATION_VIEW = {
    "fieldOfView": {"type": "number", "minimum": 1, "maximum": 179},
    **{key: {"type": "object", "properties": {axis: {"type": "number"} for axis in ("x", "y", "z")},
             "required": ["x", "y", "z"], "additionalProperties": False}
       for key in ("cameraPosition", "targetPosition", "upVector")},
}

OBSERVATION_SCHEMA = {
    "x-vrcforge-directory": "Bound GM Play: stateBatch:{states:[{parameterName,value}]} for independent views or stateBatch:{} with parameterSteps for continuous actions. Both restore values. Wait or poll unity_get_runtime_observation.",
    "type": "object", "properties": {
        "stateDetail": {"type": "string", "enum": ["resource", "inline"], "default": "resource", "description": "Resource returns state counts and bounded resources/read page URIs; inline preserves full states arrays."},
        "projectPath": _PROJECT_PATH_PROPERTY, "avatarPath": {**_AVATAR_PATH_PROPERTY, "minLength": 1, "description": "Exact Avatar path without leading or trailing whitespace."},
        "parameterName": {"type": "string", "minLength": 1}, "value": {"type": "number"},
        "durationSeconds": {"type": "number", "minimum": 0.1, "maximum": 10},
        "frameCount": {"type": "integer", "description": "Required for timed sampling (2–32). Omit with stateBatch. The initial write and each parameter step are sampled once regardless of this value."},
        "width": {"type": "integer", "minimum": 128, "maximum": 2048, "default": 512}, "height": {"type": "integer", "minimum": 128, "maximum": 2048, "default": 768},
        "settleDelaySeconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 10, "default": 1.1,
                               "description": "Only for stateBatch.states. Minimum delay from each actual write to its paired follow-up sample, in seconds. Defaults to 1.1."},
        **_OBSERVATION_VIEW,
        "stateBatch": {
            "type": "object", "additionalProperties": False,
            "description": "Use states for independent GM switches with paired samples and automatic capacity splitting. Otherwise opt in to an initial baseline and one evaluated sample per trigger, including each parameterStep in order. Step times are earliest offsets, not a fixed cadence. Each sample includes the primary view and every additional view at the same resolution. Budget including baseline: 33 PNGs and 24 MiB raw. Restores touched GM parameters on finish or cancellation while still bound. Check stability, omissions, actual values and restoration separately.",
            "properties": {
                "states": {"type": "array", "minItems": 1,
                    "description": "Ordered independent GM settings, restored between tasks. Omit top-level value, parameterName, frameCount, durationSeconds and parameterSteps. Omit all camera fields for automatic full/upper/lower at 512x768 by default. settleDelaySeconds sets the minimum delay before each paired follow-up and defaults to 1.1 seconds. Up to eight tasks per Play request.",
                    "items": {"type": "object", "additionalProperties": False, "required": ["parameterName", "value"],
                              "properties": {"parameterName": {"type": "string", "minLength": 1}, "value": {"type": "number"}}}},
                "additionalViews": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                    "required": list(_OBSERVATION_VIEW), "properties": _OBSERVATION_VIEW}},
                "regions": {"type": "array", "description": "Per-state skinned deformation and layer fit on exact Avatar paths.",
                    "items": {**SKINNED_DEFORMATION_INPUT_SCHEMA, "required": ["gameObjectPath", "componentIndex", "boneRegion"],
                              "properties": {k: v for k, v in SKINNED_DEFORMATION_INPUT_SCHEMA["properties"].items() if k != "projectPath"}}},
            },
        },
        "parameterSteps": {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["timeSeconds", "parameterName", "value"], "properties": {"timeSeconds": {"type": "number", "minimum": 0}, "parameterName": {"type": "string", "minLength": 1}, "value": {"type": "number"}}}},
        "rendererProbes": {"type": "array", "description": "Optional exact Avatar descendant renderer/material probes captured with each frame; read-only shared material and effective property block values. A SkinnedMeshRenderer may also request exact blendShapeNames for per-frame weights. *_ST may refer to a declared texture's scale/offset.", "items": {
            "type": "object", "additionalProperties": False, "required": ["rendererPath", "materialIndex", "propertyNames"], "properties": {
                "rendererPath": {**_GAME_OBJECT_PATH_PROPERTY, "minLength": 1, "maxLength": 2048, "description": "Exact Avatar descendant path without leading or trailing whitespace."},
                "materialIndex": {"type": "integer", "minimum": 0},
                "rendererComponentIndex": {"type": "integer", "minimum": 0, "description": "Required if multiple Renderer components exist on the exact object."},
                "propertyNames": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]{0,127}$"}},
                "blendShapeNames": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {"type": "string", "minLength": 1, "maxLength": 128}}
            }}},
    },
    "required": ["projectPath", "avatarPath"],
    "if": {"required": ["stateBatch"], "properties": {"stateBatch": {"required": ["states"]}}},
    "then": {"not": {"anyOf": [{"required": [key]} for key in ("parameterName", "value", "durationSeconds", "frameCount", "parameterSteps")]},
             "if": {"anyOf": [{"required": [key]} for key in _OBSERVATION_VIEW] +
                             [{"properties": {"stateBatch": {"required": ["additionalViews"]}}}]},
             "then": {"required": list(_OBSERVATION_VIEW)}},
    "else": {"required": ["parameterName", "value", "durationSeconds", "width", "height", *_OBSERVATION_VIEW],
             "if": {"required": ["stateBatch"]},
             "else": {"required": ["frameCount"], "properties": {"frameCount": {"minimum": 2, "maximum": 32}}}},
}


def gesture_manager_control_arguments(params):
    """Project the same control choice for the approved plan and the Core request."""
    request = {"avatarPath": str(params.get("avatar_path") or params.get("avatarPath") or "")}
    if "menuPath" in params:
        if "parameterName" in params or "parameter_name" in params or "value" in params:
            raise ValueError("Use menuPath or parameterName and value, never both.")
        request["menuPath"] = params["menuPath"]
    else:
        request.update(parameterName=str(params.get("parameter_name") or params.get("parameterName") or "").strip(),
                       value=params.get("value"))
    return request
