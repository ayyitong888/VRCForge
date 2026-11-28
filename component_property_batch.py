"""Bounded read batching; every component retains its exact bound identity."""
from collections.abc import Mapping
import re

from execution_target import scene_identity_matches, validate_execution_target
from unity_shared_input_schemas import _GAME_OBJECT_PATH_PROPERTY


def _fields(*names):
    return {name: {"type": "string", "minLength": 1} for name in names}


COMPONENT_PROPERTY_TARGET_SCHEMA = {
    "type": "object", "additionalProperties": True,
    "description": "Component executionTarget when supplied.",
    "required": ["schema", "namespace", "scope", "project", "editor", "scene", "object", "component"],
    "properties": {
        "schema": {"const": "vrcforge.execution_target.v1"}, "scope": {"const": "component"},
        "namespace": {"type": "string", "minLength": 1},
        "project": {"type": "object", "required": ["root", "projectId"], "properties": _fields("root", "projectId")},
        "editor": {"type": "object", "required": ["unityPid", "processStartTime", "coreInstanceId"],
                   "properties": {**_fields("processStartTime", "coreInstanceId"), "unityPid": {"type": "integer", "minimum": 1}}},
        "scene": {"type": "object", "required": ["assetPath", "guid", "revision", "digest"],
                  "properties": {"assetPath": {"type": "string", "minLength": 1, "description": "Exact project-relative scene asset path from the binding receipt."},
                                 "absolutePath": {"type": "string", "minLength": 1, "description": "Exact absolute filesystem scene path if supplied in the binding receipt."},
                                 **_fields("guid", "revision", "digest")}},
        "avatar": {"type": "object", "required": ["globalObjectId", "exactHierarchyPath"],
                   "properties": {**_fields("globalObjectId"), "exactHierarchyPath": {
                       **_GAME_OBJECT_PATH_PROPERTY, "minLength": 1}}},
        "object": {"type": "object", "required": ["globalObjectId", "exactHierarchyPath"],
                   "properties": {**_fields("globalObjectId"), "exactHierarchyPath": {
                       **_GAME_OBJECT_PATH_PROPERTY, "minLength": 1}}},
        "component": {"type": "object", "required": ["globalObjectId", "type"], "properties": _fields("globalObjectId", "type")},
    },
}

COMPONENT_PROPERTY_QUERIES_SCHEMA = {
    "type": "array", "minItems": 1, "maxItems": 128,
    "description": "Read up to 128 bound components and 512 total simple properties in one synchronous Core call. Each row needs its own component executionTarget in the anchor's project/editor/scene/avatar namespace. No nested paths, collections, or automatic binding.",
    "items": {
        "type": "object", "additionalProperties": False,
        "required": ["gameObjectPath", "componentType", "propertyNames", "executionTarget"],
        "properties": {
            "gameObjectPath": {**_GAME_OBJECT_PATH_PROPERTY, "minLength": 1},
            "componentType": {"type": "string", "minLength": 1, "description": "Exact fully qualified type in the component identity."},
            "componentIndex": {"type": "integer", "minimum": 0, "default": 0},
            "propertyNames": {"type": "array", "minItems": 1, "uniqueItems": True,
                              "items": {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"}},
            "executionTarget": COMPONENT_PROPERTY_TARGET_SCHEMA,
        },
    },
}


def prepare_component_property_batch(params):
    """Validate the complete batch before invoking Core, without repeated scene hashing."""
    scalar_keys = {"gameObjectPath", "game_object_path", "componentType", "component_type", "componentIndex", "component_index",
                   "propertyPath", "property_path", "maxItems", "max_items"}
    mixed_fields = sorted(scalar_keys.intersection(params))
    if mixed_fields:
        raise ValueError(f"queries cannot be combined with scalar fields {mixed_fields}. Remove these fields or use one scalar property read without queries.")
    queries = params.get("queries")
    if not isinstance(queries, list) or not 1 <= len(queries) <= 128:
        raise ValueError("queries must contain 1–128 components.")
    project_root = params.get("projectPath")
    if not isinstance(project_root, str) or not project_root.strip():
        raise ValueError("projectPath is required.")
    anchor = validate_execution_target(params.get("executionTarget"), project_root=project_root, required_scope="component")
    if anchor.get("scope") != "component":
        raise ValueError("The batch anchor must be an exact component executionTarget.")
    projected, seen, property_count = [], set(), 0
    for index, query in enumerate(queries):
        location = f"queries[{index}]"
        if not isinstance(query, Mapping):
            raise ValueError(f"{location} must be an object containing one bound component and its propertyNames.")
        allowed_fields = COMPONENT_PROPERTY_QUERIES_SCHEMA["items"]["properties"]
        unknown_fields = sorted(set(query) - allowed_fields.keys())
        if unknown_fields:
            raise ValueError(f"{location} contains unsupported fields {unknown_fields}. Use only {list(allowed_fields)}; propertyNames is an array of simple field names.")
        names = query.get("propertyNames")
        if (not isinstance(names, list) or not names
                or any(not isinstance(name, str) or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) is None for name in names)
                or len(set(names)) != len(names)):
            raise ValueError(f"{location}.propertyNames must contain distinct simple property names. Use one scalar get_property read for a nested path or collection.")
        property_count += len(names)
        if property_count > 512:
            raise ValueError(f"{location}.propertyNames raises the batch total to {property_count}; split the request into batches of at most 512 properties.")
        component_index = query.get("componentIndex", 0)
        if type(component_index) is not int or component_index < 0:
            raise ValueError(f"{location}.componentIndex must be a nonnegative integer from inspection, not a string or a guessed component index.")
        target = validate_execution_target(query.get("executionTarget"), project_root=project_root, required_scope="component")
        if (target.get("scope") != "component"
                or any(target.get(group) != anchor.get(group) for group in ("project", "editor", "avatar"))
                or not scene_identity_matches(target.get("scene"), anchor.get("scene"))):
            raise ValueError(f"{location}.executionTarget must share the verified anchor project/editor/scene/avatar identity. Rebind this component in the anchor's current scene or read it in a separate batch; do not edit identity fields.")
        if query.get("gameObjectPath") != target["object"]["exactHierarchyPath"] or query.get("componentType") != target["component"]["type"]:
            raise ValueError(f"{location}.gameObjectPath/componentType differs from its bound component identity. Expected gameObjectPath={target['object']['exactHierarchyPath']!r}, componentType={target['component']['type']!r}. Bind the intended component and copy its returned path/type; do not edit identity fields.")
        component_id = target["component"]["globalObjectId"]
        if component_id in seen:
            raise ValueError(f"Duplicate component query at {location}; combine its propertyNames into the earlier query for this same component.")
        seen.add(component_id)
        projected.append({
            "gameObjectPath": query["gameObjectPath"], "componentType": query["componentType"],
            "componentIndex": component_index, "propertyNames": list(names),
            "objectGlobalObjectId": target["object"]["globalObjectId"], "componentGlobalObjectId": component_id,
            "scenePath": target["scene"]["assetPath"], "sceneGuid": target["scene"]["guid"],
            **({"avatarGlobalObjectId": target["avatar"]["globalObjectId"], "avatarPath": target["avatar"]["exactHierarchyPath"]} if target.get("avatar") else {}),
        })
    return {"queries": projected}
