"""Generic component property batch schema, identity, and forwarding contract."""

from copy import deepcopy

from backend.unity import editor as unity_editor
import jsonschema
import pytest

from backend.common import values as backend_values
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS


def target(index=0):
    return {
        "schema": "vrcforge.execution_target.v1", "namespace": f"fixture/{index}", "scope": "component",
        "project": {"root": "Project", "projectId": "project"},
        "editor": {"unityPid": 1, "processStartTime": "start", "coreInstanceId": "core"},
        "scene": {"guid": "scene", "assetPath": "Assets/Main.unity", "absolutePath": "Project/Assets/Main.unity", "revision": "1", "digest": "digest"},
        "avatar": {"globalObjectId": "avatar", "exactHierarchyPath": "Avatar"},
        "object": {"globalObjectId": f"object-{index}", "exactHierarchyPath": f"Avatar/Part{index}"},
        "component": {"globalObjectId": f"component-{index}", "type": "UnityEngine.SkinnedMeshRenderer"},
    }


def request(count=2):
    return {"projectPath": "Project", "executionTarget": target(), "queries": [
        {"gameObjectPath": f"Avatar/Part{i}", "componentType": "UnityEngine.SkinnedMeshRenderer",
         "componentIndex": 0, "propertyNames": ["rootBone", "localBounds"], "executionTarget": target(i)}
        for i in range(count)
    ]}


def test_batch_schema_accepts_bound_components_and_preserves_scalar_requirements():
    schema = UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_get_property"]
    jsonschema.validate(request(), schema)
    scalar = {"projectPath": "Project", "gameObjectPath": "Avatar/Part0", "componentType": "Transform", "propertyPath": "position"}
    jsonschema.validate(scalar, schema)
    jsonschema.validate({k: v for k, v in scalar.items() if k != "projectPath"}, schema)
    for key in ("gameObjectPath", "componentType", "propertyPath"):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({k: v for k, v in scalar.items() if k != key}, schema)


def test_scalar_serialized_path_schema_is_mutually_exclusive_with_direct_and_batch():
    schema = UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_get_property"]
    scalar = {"projectPath": "Project", "gameObjectPath": "Avatar/Part0", "componentType": "Example",
              "serializedPropertyPath": "settings.entries.Array.data[2].weight"}
    jsonschema.validate(scalar, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**scalar, "propertyPath": "weight"}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**request(), "serializedPropertyPath": "settings.value"}, schema)

    write_schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_set_property"]
    write = {"projectPath": "Project", "gameObjectPath": "Avatar/Part0", "componentType": "Example",
             "serializedPropertyPath": "settings.entries.Array.data[2].weight", "value": 0.5}
    jsonschema.validate(write, write_schema)
    jsonschema.validate({k: v for k, v in {**write, "propertyPath": "weight"}.items() if k != "serializedPropertyPath"}, write_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**write, "propertyPath": "weight"}, write_schema)


def test_atomic_field_changes_use_one_approved_plan_and_one_core_call(monkeypatch):
    from backend.unity import scene
    from unity_execution_plans_scene import build_scene_execution_plan

    args = {"gameObjectPath": "Avatar/Settings", "componentType": "Example",
            "changes": [{"propertyPath": "weight", "value": 0.25}, {"propertyPath": "entries", "value": []}]}
    schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_set_property"]
    jsonschema.validate(args, schema)
    for extra in ({"value": 2}, {"propertyPath": "weight"}, {"changes": []}, {"changes": [{"propertyPath": "weight"}]}):
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate({**args, **extra}, schema)
    with pytest.raises(ValueError, match="distinct"):
        build_scene_execution_plan("vrcforge_set_property", {**args, "changes": args["changes"] * 2})
    calls = []
    monkeypatch.setattr(scene, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(scene, "emit_log", lambda *_: None)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)

    def invoke(settings, name, params, **kwargs):
        calls.append((name, params))
        return {"inMemoryReadback": True, "readbackVerified": True, "changes": [{"propertyPath": "weight", "after": 0.25}]}

    monkeypatch.setattr(scene, "invoke_unity_mcp", invoke)
    result = scene.set_component_property_sync(args)
    assert calls == build_scene_execution_plan("vrcforge_set_property", args)
    assert len(calls) == 1 and calls[0][1]["changes"] == args["changes"]
    assert result["readback"]["changes"] == result["changes"]


@pytest.mark.parametrize("field,value", [("propertyPath", "position"), ("gameObjectPath", "Avatar"), ("componentIndex", 0), ("maxItems", 10)])
def test_schema_rejects_mixed_scalar_and_batch(field, value):
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**request(), field: value}, UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_get_property"])


def prepared(monkeypatch, value):
    import component_property_batch as batch
    checks = []
    monkeypatch.setattr(batch, "validate_execution_target", lambda t, **kw: checks.append(kw.get("required_scope")) or deepcopy(t))
    return batch.prepare_component_property_batch(value), checks


def test_batch_checks_all_identities_and_projects_compact_core_rows(monkeypatch):
    result, checks = prepared(monkeypatch, request())
    assert checks == ["component", "component", "component"]
    assert len(result["queries"]) == 2
    row = result["queries"][1]
    assert row["objectGlobalObjectId"] == "object-1"
    assert row["componentGlobalObjectId"] == "component-1"
    assert row["sceneGuid"] == "scene"
    assert "executionTarget" not in row
    assert row["propertyNames"] == ["rootBone", "localBounds"]


@pytest.mark.parametrize("group,key,value", [
    ("project", "projectId", "other"), ("editor", "coreInstanceId", "other"),
    ("scene", "guid", "other"), ("scene", "assetPath", "Assets/Other.unity"),
    ("avatar", "globalObjectId", "other"), ("object", "exactHierarchyPath", "Other/Part"),
    ("component", "type", "UnityEngine.Transform"),
])
def test_batch_rejects_mixed_scope_and_changed_target_before_core(monkeypatch, group, key, value):
    args = request()
    args["queries"][1]["executionTarget"][group][key] = value
    with pytest.raises(ValueError):
        prepared(monkeypatch, args)


def test_batch_reuses_bound_components_after_scene_save_without_comparing_content(monkeypatch):
    args = request()
    args["executionTarget"]["scene"].pop("digest")
    args["executionTarget"]["scene"].pop("revision")
    args["queries"][1]["executionTarget"]["scene"].update(digest="new saved contents", revision="new save")
    result, checks = prepared(monkeypatch, args)
    assert len(result["queries"]) == 2
    assert checks == ["component", "component", "component"]


def test_batch_rejects_actual_property_budget_and_duplicates(monkeypatch):
    args = request(33)
    for row in args["queries"]:
        row["propertyNames"] = [f"field{i}" for i in range(16)]
    with pytest.raises(ValueError, match="512"):
        prepared(monkeypatch, args)
    args = request()
    args["queries"][1] = deepcopy(args["queries"][0])
    with pytest.raises(ValueError, match="Duplicate"):
        prepared(monkeypatch, args)


@pytest.mark.parametrize("change", ["empty", "many", "properties", "nested", "unknown", "missing_target"])
def test_public_schema_rejects_invalid_batch_shape(change):
    args = request()
    if change == "empty": args["queries"] = []
    elif change == "many": args = request(129)
    elif change == "properties":
        args["queries"][0]["propertyNames"] = [f"field{i}" for i in range(17)]
        jsonschema.validate(args, UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_get_property"])
        return
    elif change == "nested": args["queries"][0]["propertyNames"] = ["rootBone.localToWorldMatrix"]
    elif change == "unknown": args["queries"][0]["unknown"] = True
    else: del args["queries"][0]["executionTarget"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(args, UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_get_property"])


def test_handler_forwards_one_core_call_only_after_all_identity_checks(monkeypatch):
    import component_property_batch as batch
    import dashboard_server as dashboard
    checks, calls = [], []
    monkeypatch.setattr(batch, "validate_execution_target", lambda t, **kw: checks.append("row") or deepcopy(t))
    monkeypatch.setattr(unity_editor, "load_dashboard_settings", lambda _: object())
    def invoke(settings, name, args):
        assert checks == ["row", "row", "row"]
        calls.append((name, args))
        return {"successCount": 3, "failureCount": 1, "allSucceeded": False}
    monkeypatch.setattr(unity_editor, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda value: value)
    result = unity_editor.read_component_property_sync(request())
    assert result["allSucceeded"] is False and result["failureCount"] == 1
    assert len(calls) == 1 and calls[0][0] == "vrc_get_property"
    bad = request()
    bad["queries"][1]["executionTarget"]["scene"]["guid"] = "other"
    with pytest.raises(ValueError):
        unity_editor.read_component_property_sync(bad)
    assert len(calls) == 1


def test_rejected_query_identifies_exact_row_and_correction_then_accepts_it(monkeypatch):
    args = request()
    args["queries"][1]["propertyName"] = "enabled"
    with pytest.raises(ValueError) as error:
        prepared(monkeypatch, args)
    assert "queries[1]" in str(error.value)
    assert "propertyName" in str(error.value) and "propertyNames" in str(error.value)
    del args["queries"][1]["propertyName"]
    assert len(prepared(monkeypatch, args)[0]["queries"]) == 2


def test_identity_mismatch_reports_bound_field_and_does_not_suggest_editing_identity(monkeypatch):
    args = request()
    args["queries"][1]["gameObjectPath"] = "Avatar/Guessed"
    with pytest.raises(ValueError) as error:
        prepared(monkeypatch, args)
    assert "queries[1].gameObjectPath/componentType" in str(error.value)
    assert "Avatar/Part1" in str(error.value) and "do not edit identity fields" in str(error.value)
    args["queries"][1]["gameObjectPath"] = args["queries"][1]["executionTarget"]["object"]["exactHierarchyPath"]
    assert len(prepared(monkeypatch, args)[0]["queries"]) == 2
