from __future__ import annotations
from backend.unity import write_previews
from backend.unity import approved_writes, checkpoint_footprint

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from fastapi.testclient import TestClient

from backend.common import values as backend_values
from backend.unity import asset_previews
from backend.host import composition
from backend.host.gateway import AgentGateway
from approved_unity_execution import current_approved_unity_execution
from atomic_reference_rename import (
    APPROVAL_PREVIEW_SCHEMA,
    RESULT_SCHEMA,
    TOOL_NAME,
    AtomicReferenceRenameError,
    bind_authoritative_preview,
    build_preview_arguments,
    build_wrapper_arguments,
    normalize_request,
    validate_apply_result,
    validate_authoritative_apply_result,
)


PROJECT_PATH = "D:/DisposableUnityProject"
SCENE_PATH = "Assets/VRCForge/Generated/AtomicRenameProbe.unity"
AVATAR_PATH = "Avatar"
OUTFIT_NAMING_WORKFLOW = (
    Path(__file__).resolve().parents[1]
    / "examples"
    / "skill-packages"
    / "outfit-naming-helper"
    / "workflows"
    / "outfit-naming-helper.json"
)


def object_request() -> dict:
    return {
        "operationKind": "game_object",
        "scenePath": SCENE_PATH,
        "avatarPath": AVATAR_PATH,
        "targetObjectPath": "Avatar/Wardrobe/OldHat",
        "newName": "NewHat",
    }


def parameter_request() -> dict:
    return {
        "operationKind": "parameter",
        "scenePath": SCENE_PATH,
        "avatarPath": AVATAR_PATH,
        "oldParameterName": "Wardrobe_OldHat",
        "newParameterName": "Wardrobe_NewHat",
    }


def wrapper(request: dict) -> dict:
    return {
        "projectPath": PROJECT_PATH,
        "toolName": TOOL_NAME,
        "arguments": deepcopy(request),
    }


@pytest.mark.parametrize(
    "rename_request",
    [pytest.param(object_request(), id="game-object"), pytest.param(parameter_request(), id="parameter")],
)
def test_outfit_naming_workflow_resolves_to_exact_atomic_wrapper(rename_request: dict) -> None:
    workflow = json.loads(OUTFIT_NAMING_WORKFLOW.read_text(encoding="utf-8"))
    step = workflow["steps"][0]
    request = step["request"]

    assert len(workflow["steps"]) == 1
    assert step["tool"] == "vrcforge_request_apply"
    assert step["writes"] is True
    assert request["targetTool"] == "vrcforge_unity_mcp_write"
    template = deepcopy(request["argumentsByOperation"][rename_request["operationKind"]])
    assert template["toolName"] == TOOL_NAME
    assert template["projectPath"] == "$projectPath"
    for key, value in template["arguments"].items():
        if key == "operationKind":
            assert value == rename_request[key]
        else:
            assert value == f"${key}"

    resolved = deepcopy(template)
    resolved["projectPath"] = PROJECT_PATH
    resolved["arguments"] = deepcopy(rename_request)
    assert resolved == build_wrapper_arguments({"projectPath": PROJECT_PATH, **rename_request})


def test_outfit_naming_wrapper_rejects_an_unregistered_nested_tool() -> None:
    workflow = json.loads(OUTFIT_NAMING_WORKFLOW.read_text(encoding="utf-8"))
    request = workflow["steps"][0]["request"]
    assert set(request["argumentsByOperation"]) == {"game_object", "parameter"}

    result = approved_writes.unity_mcp_write_sync(
        {
            "projectPath": PROJECT_PATH,
            "toolName": "vrc_unregistered_reference_rename",
            "arguments": object_request(),
        }
    )
    assert result["ok"] is False
    assert "static write allowlist" in result["error"]


def _base_fixtures(request: dict, *, include_extra_ref: bool = False) -> tuple[dict, dict, list[dict], list[dict]]:
    is_object = request["operationKind"] == "game_object"
    if is_object:
        operation = {
            "kind": "game_object",
            "before": "Avatar/Wardrobe/OldHat",
            "after": "Avatar/Wardrobe/NewHat",
        }
        target = {
            "kind": "game_object",
            "objectPath": "Avatar/Wardrobe/OldHat",
            "objectId": "GlobalObjectId_V1-2-100-0-0",
            "parentObjectId": "GlobalObjectId_V1-2-101-0-0",
            "previewInstances": {"previewSceneHandle": 11, "previewEditorSession": "92", "previewTargetId": -56},
            "newObjectPath": "Avatar/Wardrobe/NewHat",
        }
        references = [
            {
                "kind": "hierarchy_object",
                "assetPath": SCENE_PATH,
                "objectId": "GlobalObjectId_V1-2-100-0-0",
                "propertyPath": "m_Name",
                "before": "Avatar/Wardrobe/OldHat",
                "after": "Avatar/Wardrobe/NewHat",
            },
            {
                "kind": "animation_binding",
                "assetPath": "Assets/Avatar/FX/Outfits.anim",
                "objectId": "GlobalObjectId_V1-1-200-0-0",
                "propertyPath": "bindings[0].path",
                "before": "Avatar/Wardrobe/OldHat/Charm",
                "after": "Avatar/Wardrobe/NewHat/Charm",
            },
        ]
        if include_extra_ref:
            references.append(
                {
                    "kind": "animation_binding",
                    "assetPath": "Assets/Avatar/FX/Outfits.anim",
                    "objectId": "GlobalObjectId_V1-1-200-0-0",
                    "propertyPath": "bindings[1].path",
                    "before": "Avatar/Wardrobe/OldHat/Ribbon",
                    "after": "Avatar/Wardrobe/NewHat/Ribbon",
                }
            )
    else:
        operation = {
            "kind": "parameter",
            "before": "Wardrobe_OldHat",
            "after": "Wardrobe_NewHat",
        }
        target = {
            "kind": "parameter",
            "oldParameterName": "Wardrobe_OldHat",
            "newParameterName": "Wardrobe_NewHat",
            "definitionAssetGuid": "b" * 32,
        }
        references = [
            {
                "kind": "expression_parameter",
                "assetPath": "Assets/Avatar/Expressions/Parameters.asset",
                "objectId": "GlobalObjectId_V1-1-300-0-0",
                "propertyPath": "parameters.Array.data[0].name",
                "before": "Wardrobe_OldHat",
                "after": "Wardrobe_NewHat",
            },
            {
                "kind": "animator_condition",
                "assetPath": "Assets/Avatar/FX/Controller.controller",
                "objectId": "GlobalObjectId_V1-1-301-0-0",
                "propertyPath": "layers[0].conditions[0].parameter",
                "before": "Wardrobe_OldHat",
                "after": "Wardrobe_NewHat",
            },
        ]
        if include_extra_ref:
            references.append(
                {
                    "kind": "animator_condition",
                    "assetPath": "Assets/Avatar/FX/Controller.controller",
                    "objectId": "GlobalObjectId_V1-1-302-0-0",
                    "propertyPath": "layers[1].conditions[0].parameter",
                    "before": "Wardrobe_OldHat",
                    "after": "Wardrobe_NewHat",
                }
            )
    references.sort(key=lambda item: (item["assetPath"], item["objectId"], item["propertyPath"], item["kind"]))
    asset_paths = sorted({reference["assetPath"] for reference in references})
    assets = [
        {
            "assetPath": path,
            "assetGuid": f"{index + 1:032x}",
            "mutationCount": sum(1 for reference in references if reference["assetPath"] == path),
        }
        for index, path in enumerate(asset_paths)
    ]
    return operation, target, assets, references


def preview_payload(request: dict, *, dirty_scene: bool = False, unhandled_files: list[str] | None = None) -> dict:
    operation, target, assets, references = _base_fixtures(request)
    unhandled = list(unhandled_files or [])
    return {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "projectPath": PROJECT_PATH,
        "operation": operation,
        "scene": {
            "path": SCENE_PATH,
            "guid": "d" * 32,
            "handle": 23,
            "dirtyBefore": dirty_scene,
            "dirtyAfter": dirty_scene,
        },
        "avatar": {
            "path": AVATAR_PATH,
            "objectId": "GlobalObjectId_V1-2-90-0-0",
            "descriptorType": "VRC.SDK3.Avatars.Components.VRCAvatarDescriptor",
        },
        "target": target,
        "scan": {
            "objectCount": 42,
            "assetCount": len(assets),
            "knownReferenceCount": len(references),
            "unknownReferenceCount": len(unhandled),
            "unresolvedReferenceCount": 0,
            "unhandledFileCount": len(unhandled),
            "unhandledFiles": unhandled[:10],
        },
        "assets": assets,
        "references": references,
        "unhandledFileCount": len(unhandled),
        "unhandledFiles": unhandled[:10],
    }


def approved_apply_payload(
    request: dict,
    *,
    include_extra_ref: bool = False,
    unhandled_files: list[str] | None = None,
) -> tuple[dict, dict]:
    preview = preview_payload(request, unhandled_files=unhandled_files)
    approved_wrapper, _ = bind_authoritative_preview(wrapper(request), preview)
    operation, target, assets, references = _base_fixtures(request, include_extra_ref=include_extra_ref)
    unhandled = list(unhandled_files or [])
    reverse_target = deepcopy(target)
    if request["operationKind"] == "game_object":
        reverse_target.update(
            {
                "objectPath": target["newObjectPath"],
                "newObjectPath": target["objectPath"],
            }
        )
    else:
        reverse_target.update(
            {
                "oldParameterName": target["newParameterName"],
                "newParameterName": target["oldParameterName"],
            }
        )
    reverse_references = [
        {**reference, "before": reference["after"], "after": reference["before"]}
        for reference in references
    ]
    readback = {
        "operation": {
            "kind": operation["kind"],
            "before": operation["after"],
            "after": operation["before"],
        },
        "scene": deepcopy(preview["scene"]),
        "avatar": deepcopy(preview["avatar"]),
        "target": reverse_target,
        "scan": {
            "objectCount": 42,
            "assetCount": len(assets),
            "knownReferenceCount": len(reverse_references),
            "unknownReferenceCount": len(unhandled),
            "unresolvedReferenceCount": 0,
            "unhandledFileCount": len(unhandled),
            "unhandledFiles": unhandled[:10],
        },
        "assets": assets,
        "references": reverse_references,
        "unhandledFileCount": len(unhandled),
        "unhandledFiles": unhandled[:10],
    }
    result = {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "preview": False,
        "verified": True,
        "changed": True,
        "saved": True,
        "mutationCount": len(references),
        "projectPath": approved_wrapper["projectPath"],
        "operation": operation,
        "scene": deepcopy(preview["scene"]),
        "avatar": deepcopy(preview["avatar"]),
        "target": target,
        "assets": assets,
        "references": references,
        "unhandledFileCount": len(unhandled),
        "unhandledFiles": unhandled[:10],
        "readback": readback,
        "readbackExact": True,
        "checkpointRestoreRequired": False,
    }
    return approved_wrapper, result


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_request_schema_is_fixed_and_preview_discards_caller_preconditions(rename_case: dict) -> None:
    assert normalize_request(rename_case) == rename_case
    poisoned = {
        **rename_case,
        "preview": False,
        "saveScene": True,
        "expectedSceneGuid": "0" * 32,
        "expectedProjectPath": "D:/OtherProject",
    }

    preview = build_preview_arguments(poisoned)

    assert preview == {**rename_case, "preview": True, "saveScene": False}
    assert not any(key.startswith("expected") for key in preview)


@pytest.mark.parametrize(
    ("request_factory", "field", "value"),
    [
        (object_request, "methodName", "RenameAnything"),
        (object_request, "oldParameterName", "cross_kind"),
        (parameter_request, "targetObjectPath", "Avatar/Hat"),
        (parameter_request, "propertyPath", "arbitrary.property"),
        (parameter_request, "scanRoot", "Assets"),
    ],
)
def test_unknown_or_cross_kind_request_fields_fail_closed(request_factory, field: str, value: object) -> None:
    request = request_factory()
    request[field] = value

    with pytest.raises(AtomicReferenceRenameError, match="unsupported fields"):
        normalize_request(request)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda request: request.update(targetObjectPath="Avatar"),
        lambda request: request.update(targetObjectPath="Other/Hat"),
        lambda request: request.update(newName="../Hat"),
        lambda request: request.update(newName="OldHat"),
        lambda request: request.update(scenePath="Packages/Scene.unity"),
    ],
)
def test_object_request_rejects_ambiguous_or_out_of_scope_values(mutator) -> None:
    request = object_request()
    mutator(request)

    with pytest.raises(AtomicReferenceRenameError):
        normalize_request(request)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda request: request.update(oldParameterName="has spaces"),
        lambda request: request.update(newParameterName="a/b"),
        lambda request: request.update(newParameterName="Wardrobe_OldHat"),
        lambda request: request.update(operationKind="serialized_string"),
    ],
)
def test_parameter_request_rejects_unbounded_or_ambiguous_values(mutator) -> None:
    request = parameter_request()
    mutator(request)

    with pytest.raises(AtomicReferenceRenameError):
        normalize_request(request)


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_flat_inputs_are_normalized_into_supervised_wrapper(rename_case: dict) -> None:
    wrapped = build_wrapper_arguments(
        {
            "projectPath": PROJECT_PATH,
            **rename_case,
            "maliciousExtra": {"approved": True},
        }
    )

    assert wrapped == {
        "projectPath": PROJECT_PATH,
        "toolName": TOOL_NAME,
        "arguments": rename_case,
    }


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_authoritative_preview_binds_target_without_digest_preconditions_and_keeps_unhandled(
    rename_case: dict,
) -> None:
    unhandled = [f"Assets/Notes/note_{index}.txt" for index in range(12)]
    payload = preview_payload(rename_case, dirty_scene=True, unhandled_files=unhandled)

    canonical, approval = bind_authoritative_preview(wrapper(rename_case), payload)

    arguments = canonical["arguments"]
    if rename_case["operationKind"] == "game_object":
        assert arguments["previewInstances"] == payload["target"]["previewInstances"]
        assert arguments["previewTargetObjectId"] == payload["target"]["objectId"]
    else:
        assert arguments["previewDefinitionAssetGuid"] == payload["target"]["definitionAssetGuid"]
    assert arguments["preview"] is False
    assert arguments["saveScene"] is True
    assert arguments["expectedProjectPath"] == str(Path(PROJECT_PATH).resolve(strict=False))
    assert arguments["expectedSceneGuid"] == "d" * 32
    assert arguments["expectedAvatarObjectId"] == "GlobalObjectId_V1-2-90-0-0"
    assert not any("Digest" in key or "Identity" in key for key in arguments)
    assert approval["schema"] == APPROVAL_PREVIEW_SCHEMA
    assert approval["mutationCount"] == 2
    assert approval["referenceCount"] == 2
    assert approval["unhandledFileCount"] == 12
    assert approval["unhandledFiles"] == unhandled[:10]
    assert approval["rollbackRequired"] is True


@pytest.mark.parametrize("request_data,field,key", [
    (object_request(), "previewTargetObjectId", "objectId"),
    (parameter_request(), "previewDefinitionAssetGuid", "definitionAssetGuid"),
])
def test_checkpoint_uses_original_rename_target(tmp_path, monkeypatch, request_data, field, key):
    from backend.host import composition
    from external_tool_result_contract import build_external_tool_error

    (tmp_path / "Assets").mkdir()
    preview = preview_payload(request_data)
    preview["projectPath"] = str(tmp_path)
    calls = []
    def core(_wrapper, _tool, args):
        calls.append(dict(args))
        if len(calls) == 1:
            return preview
        return {"isError": True, "structuredContent": {"code": "target_changed", "success": False,
                "message": "Target changed", "data": {"status": "not_executed", "reason": "target_changed",
                                                      "mutationStarted": False}}}
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", core)
    prepared, _ = write_previews.prepare_atomic_reference_rename_request(
        {**request_data, "projectPath": str(tmp_path), field: "untrusted"}, None)
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, prepared)
    assert len(calls) == 1 and field not in calls[0]
    if request_data["operationKind"] == "game_object":
        assert prepared["arguments"]["previewInstances"] == preview["target"]["previewInstances"]
    assert prepared["arguments"][field] == preview["target"][key]
    assert result["ok"] is True and result["mode"] == "approved_checkpoint_scope"


def test_checkpoint_accepts_reopened_scene_and_keeps_original_rename_binding(tmp_path, monkeypatch):
    from backend.host import composition

    (tmp_path / "Assets").mkdir()
    payload = preview_payload(object_request())
    payload["projectPath"] = str(tmp_path)
    original = deepcopy(payload["target"]["previewInstances"])
    def core(_wrapper, _tool, args):
        if "previewTargetObjectId" in args:
            assert args["previewInstances"] == original
            payload["scene"]["handle"] += 1
            payload["target"]["previewInstances"] = {**original, "previewSceneHandle": payload["scene"]["handle"],
                                                      "previewTargetId": -999}
        return payload
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", core)
    prepared, _ = write_previews.prepare_atomic_reference_rename_request(
        {**object_request(), "projectPath": str(tmp_path)}, None)
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, prepared)
    assert result["ok"] is True
    assert prepared["arguments"]["previewInstances"] == original


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_authoritative_preview_rejects_unknown_top_level_fields(rename_case: dict) -> None:
    payload = preview_payload(rename_case)
    payload["maliciousExtra"] = {"approved": True}

    with pytest.raises(AtomicReferenceRenameError, match="result shape"):
        bind_authoritative_preview(wrapper(rename_case), payload)


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_authoritative_preview_discards_unknown_wrapper_fields(rename_case: dict) -> None:
    wrapped = {**wrapper(rename_case), "maliciousExtra": {"approved": True}}

    canonical, _ = bind_authoritative_preview(wrapped, preview_payload(rename_case))

    assert set(canonical) == {"projectPath", "toolName", "arguments"}


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
@pytest.mark.parametrize(
    "mutator",
    [
        lambda payload: payload.update(changed=True),
        lambda payload: payload.update(mutationCount=1),
        lambda payload: payload["scan"].update(assetCount=99),
        lambda payload: payload["scan"].update(knownReferenceCount=99),
    ],
)
def test_preview_mutation_or_count_drift_fails_closed(rename_case: dict, mutator) -> None:
    payload = preview_payload(rename_case)
    mutator(payload)

    with pytest.raises(AtomicReferenceRenameError):
        bind_authoritative_preview(wrapper(rename_case), payload)


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_apply_result_verifies_reverse_readback_without_yaml_byte_prediction(rename_case: dict) -> None:
    approved_wrapper, payload = approved_apply_payload(
        rename_case,
        unhandled_files=["Assets/Docs/README.txt"],
    )

    result = validate_apply_result(approved_wrapper, payload)

    assert result["verified"] is True
    assert result["saved"] is True
    assert result["changed"] is True
    assert result["readbackExact"] is True
    assert result["checkpointRestoreRequired"] is False
    assert result["unhandledFileCount"] == 1
    assert result["unhandledFiles"] == ["Assets/Docs/README.txt"]


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
def test_apply_accepts_newly_discovered_reference_added_after_preview(rename_case: dict) -> None:
    approved_wrapper, payload = approved_apply_payload(rename_case, include_extra_ref=True)

    result = validate_authoritative_apply_result(approved_wrapper["arguments"], payload)

    assert len(result["references"]) == 3
    assert result["mutationCount"] == 3


def test_authoritative_apply_adapter_rejects_missing_project_binding() -> None:
    approved_wrapper, payload = approved_apply_payload(parameter_request())
    arguments = deepcopy(approved_wrapper["arguments"])
    arguments.pop("expectedProjectPath")

    with pytest.raises(AtomicReferenceRenameError, match="projectPath"):
        validate_authoritative_apply_result(arguments, payload)


def test_authoritative_apply_adapter_rejects_forged_receipt() -> None:
    approved_wrapper, payload = approved_apply_payload(object_request())
    payload["readbackExact"] = False

    with pytest.raises(AtomicReferenceRenameError, match="readbackExact"):
        validate_authoritative_apply_result(approved_wrapper["arguments"], payload)


@pytest.mark.parametrize("rename_case", [object_request(), parameter_request()])
@pytest.mark.parametrize(
    "mutator",
    [
        pytest.param(lambda payload: payload.update(verified=False), id="verified"),
        pytest.param(lambda payload: payload.update(saved=False), id="saved"),
        pytest.param(lambda payload: payload.update(changed=False), id="changed"),
        pytest.param(lambda payload: payload.update(readbackExact=False), id="readback-exact"),
        pytest.param(lambda payload: payload.update(checkpointRestoreRequired=True), id="checkpoint-restore"),
        pytest.param(lambda payload: payload.update(projectPath="D:/OtherUnityProject"), id="project-path"),
        pytest.param(lambda payload: payload.update(mutationCount=payload["mutationCount"] + 1), id="mutation-count"),
        pytest.param(lambda payload: payload["scene"].update(guid="f" * 32), id="scene-guid"),
        pytest.param(
            lambda payload: payload["readback"]["references"][0].update(before="wrong"),
            id="readback-value-mismatch",
        ),
        pytest.param(lambda payload: payload.update(unexpected=True), id="unexpected-field"),
    ],
)
def test_apply_result_field_replacement_fails_closed(rename_case: dict, mutator) -> None:
    approved_wrapper, payload = approved_apply_payload(rename_case)
    mutator(payload)

    with pytest.raises(AtomicReferenceRenameError):
        validate_apply_result(approved_wrapper, payload)


@pytest.mark.parametrize("restored", [True, False])
def test_apply_result_never_accepts_a_failure_or_restore_receipt(restored: bool) -> None:
    approved_wrapper, _ = approved_apply_payload(object_request())
    failure = {
        "schema": RESULT_SCHEMA,
        "mutationStarted": True,
        "restored": restored,
        "cleanupVerified": restored,
        "cleanupRequired": not restored,
        "checkpointRestoreRequired": not restored,
        "status": "rolled_back" if restored else "partial",
    }

    with pytest.raises(AtomicReferenceRenameError, match="shape"):
        validate_apply_result(approved_wrapper, failure)


def test_object_descendant_binding_is_prefix_migrated_but_unrelated_path_is_rejected() -> None:
    request = object_request()
    payload = preview_payload(request)
    descendant = next(item for item in payload["references"] if item["kind"] == "animation_binding")
    assert descendant["before"].endswith("OldHat/Charm")

    canonical, _ = bind_authoritative_preview(wrapper(request), payload)
    assert canonical["arguments"]["expectedSceneGuid"] == "d" * 32

    descendant["before"] = "Avatar/Wardrobe/OtherHat/Charm"
    descendant["after"] = "Avatar/Wardrobe/NewHat/Charm"
    with pytest.raises(AtomicReferenceRenameError, match="reference values drifted"):
        bind_authoritative_preview(wrapper(request), payload)


def test_duplicate_or_unsorted_assets_and_references_fail_closed() -> None:
    request = parameter_request()
    payload = preview_payload(request)
    payload["references"] = list(reversed(payload["references"]))
    with pytest.raises(AtomicReferenceRenameError, match="must be sorted"):
        bind_authoritative_preview(wrapper(request), payload)

    payload = preview_payload(request)
    payload["assets"].append(deepcopy(payload["assets"][0]))
    payload["scan"]["assetCount"] += 1
    with pytest.raises(AtomicReferenceRenameError, match="contains duplicates"):
        bind_authoritative_preview(wrapper(request), payload)


@pytest.mark.parametrize(
    ("rename_case", "invalid_kind"),
    [
        (object_request(), "expression_parameter"),
        (parameter_request(), "animation_binding"),
    ],
)
def test_reference_kinds_must_match_the_operation(rename_case: dict, invalid_kind: str) -> None:
    payload = preview_payload(rename_case)
    payload["references"][0]["kind"] = invalid_kind

    with pytest.raises(AtomicReferenceRenameError, match="does not match the operation"):
        bind_authoritative_preview(wrapper(rename_case), payload)


def test_asset_inventory_must_cover_each_reference_exactly() -> None:
    request = parameter_request()
    payload = preview_payload(request)
    payload["assets"][0]["mutationCount"] = 2
    payload["assets"][1]["mutationCount"] = 0

    with pytest.raises(AtomicReferenceRenameError, match="asset mutationCount"):
        bind_authoritative_preview(wrapper(request), payload)

    payload = preview_payload(request)
    payload["assets"][0]["assetPath"] = "Assets/Avatar/Expressions/Other.asset"

    with pytest.raises(AtomicReferenceRenameError, match="asset coverage drifted"):
        bind_authoritative_preview(wrapper(request), payload)


def test_negative_nonzero_unity_scene_handle_is_preserved() -> None:
    request = parameter_request()
    payload = preview_payload(request)
    payload["scene"]["handle"] = -1322

    canonical, approval = bind_authoritative_preview(wrapper(request), payload)

    assert canonical["arguments"]["expectedSceneGuid"] == "d" * 32
    assert approval["scene"]["handle"] == -1322


def test_caller_secret_and_forged_plan_fields_never_cross_preview_boundary() -> None:
    request = parameter_request()
    poisoned = {
        **request,
        "expectedSceneGuid": "0" * 32,
        "preview": False,
        "saveScene": True,
    }

    preview = build_preview_arguments(poisoned)

    assert set(preview) == set(request) | {"preview", "saveScene"}
    assert preview["preview"] is True
    assert preview["saveScene"] is False


def test_no_expected_digest_or_identity_fields_or_full_project_scan_gates() -> None:
    root = Path(__file__).parents[1]
    cs_source = (root / "Assets" / "VRCForge" / "Editor" / "AtomicReferenceRenameTool.cs").read_text(encoding="utf-8")
    py_source = (root / "atomic_reference_rename.py").read_text(encoding="utf-8")

    for forbidden in (
        "expectedSceneFileDigest",
        "expectedSceneMetaDigest",
        "expectedAssemblySetDigest",
        "expectedAssetInventoryDigest",
        "expectedBeforeStateDigest",
        "expectedTargetStateDigest",
        "expectedPlanDigest",
        "expectedTargetIdentityDigest",
        "ComputeAssemblySetDigest",
        "BuildInventory",
        "RequireNoDirtyProjectAssets",
        "ComputeExpectedTargetFile",
    ):
        assert forbidden not in cs_source
        assert forbidden not in py_source

    assert '"unhandledFileCount"' in cs_source
    assert '"unhandledFiles"' in cs_source
    assert "unhandledFileCount" in py_source
    assert "unhandledFiles" in py_source


def test_unity_tool_uses_only_the_fixed_reference_matrix() -> None:
    source = (
        Path(__file__).parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "AtomicReferenceRenameTool.cs"
    ).read_text(encoding="utf-8")

    for reference_kind in (
        "hierarchy_object",
        "animation_binding",
        "avatar_mask_transform",
        "expression_parameter",
        "expression_menu_parameter",
        "animator_parameter",
        "animator_condition",
        "animator_state_parameter",
        "blend_tree_parameter",
        "state_behaviour_parameter",
        "contact_parameter",
        "physbone_parameter",
        "registered_component_parameter",
    ):
        assert f'"{reference_kind}"' in source
    assert '"content.globalParam"' in source
    assert '"content.driveGlobalParam"' in source
    assert '"content.globalParams"' in source
    assert "serializedPropertyPath" not in source
    assert 'ReadRequiredText(parameters, "typeName"' not in source
    assert "BindingFlags" not in source


def test_unity_tool_mutates_only_the_serialized_animator_parameter_name() -> None:
    source = (
        Path(__file__).parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "AtomicReferenceRenameTool.cs"
    ).read_text(encoding="utf-8")
    scan_start = source.index("private static void ScanAnimatorControllerParameters")
    scan_end = source.index("private static void ScanStateMachine", scan_start)
    scan = source[scan_start:scan_end]

    assert '"m_AnimatorParameters"' in scan
    assert '.FindPropertyRelative("m_Name")' in scan
    assert "serializedName.stringValue != parameter.name" in scan
    assert "AddSerializedStringReference(" in scan
    assert "controller.parameters = current" not in scan


def test_dashboard_fastapi_preview_request_approval_and_apply_are_one_bound_chain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workflow = json.loads(OUTFIT_NAMING_WORKFLOW.read_text(encoding="utf-8"))
    workflow_request = workflow["steps"][0]["request"]
    project = tmp_path / "UnityProject"
    for root in ("Assets", "Packages", "ProjectSettings"):
        (project / root).mkdir(parents=True, exist_ok=True)
    project_path = str(project.resolve())
    request = object_request()
    params = {"projectPath": project_path, **request}
    preview = preview_payload(request)
    preview["projectPath"] = project_path
    canonical, approval_preview = bind_authoritative_preview(
        build_wrapper_arguments(params),
        preview,
    )
    _fixture_wrapper, apply = approved_apply_payload(request)
    apply["projectPath"] = project_path

    gateway = AgentGateway(
        tmp_path / "gateway" / "config.json",
        tmp_path / "gateway" / "audit",
    )
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}
    monkeypatch.setattr(
        composition.AGENT_GATEWAY.external_config, "ensure_config", gateway.external_config.ensure_config,
    )
    requests = composition.EXTERNAL_AGENT_REQUESTS
    monkeypatch.setattr(requests, "calls", gateway.tool_calls)
    monkeypatch.setattr(requests, "guard_project_scope", gateway.external_project_scope.bind)
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(composition.APPROVAL_DECISIONS, "transactions", gateway.approval_transactions)
    monkeypatch.setattr(composition.APPROVAL_DECISIONS, "continuations", gateway.continuations)
    monkeypatch.setattr(composition.APPROVAL_DECISIONS, "goals", gateway.goal)
    monkeypatch.setattr(composition.APPROVAL_DECISIONS, "runs", gateway.runtime_runs)
    composition.register_agent_gateway_tools()
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    headers = {"Authorization": f"Bearer {config.token}"}
    preview_result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": preview},
    )
    apply_result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": apply},
    )

    def invoke_with_bound_execution(_settings, tool_name, arguments, **_kwargs):
        plan = current_approved_unity_execution()
        if plan is None:
            return preview_result
        claim = plan.claim(tool_name, arguments, project_path)
        claim.complete()
        return apply_result

    with (
        patch.object(approved_writes, "load_dashboard_settings") as settings,
        patch.object(asset_previews, "load_dashboard_settings", new=settings),
        patch.object(
            approved_writes, "invoke_unity_mcp",
            side_effect=invoke_with_bound_execution,
        ) as invoke,
        patch.object(asset_previews, "invoke_unity_mcp", new=invoke),
    ):
        client = TestClient(composition.app)
        try:
            preview_response = client.post(
                "/api/agent/tool/vrcforge_preview_atomic_reference_rename",
                headers=headers,
                json={"agent_name": "atomic-contract", "params": params},
            )
            assert preview_response.status_code == 200
            assert preview_response.json()["result"]["preview"] == approval_preview

            request_response = client.post(
                "/api/agent/tool/vrcforge_request_apply",
                headers=headers,
                json={
                    "agent_name": "atomic-contract",
                    "params": {
                        "target_tool": workflow_request["targetTool"],
                        "arguments": build_wrapper_arguments(params),
                        "preview": {"spoofed": True},
                        "reason": "Verify one complete reference migration.",
                    },
                },
            )
            assert request_response.status_code == 200
            pending = request_response.json()["result"]
            assert pending["status"] == "pending"
            assert pending["approval"]["requiresExplicitApproval"] is True
            assert pending["approval"]["autoApprovalBlocked"] is True
            assert "spoofed" not in pending["approval"]["preview"]
            stored = gateway._approvals[pending["approval"]["id"]]
            assert stored["arguments"] == canonical

            approval_id = pending["approval"]["id"]
            apply_response = client.post(
                f"/api/app/agent/approvals/{approval_id}/approve",
                json={"expectedProjectRoot": project_path, "globalOnly": False},
            )
            assert apply_response.status_code == 200
            payload = apply_response.json()
            execution = payload["execution"]
            assert execution["status"] == "done"
            assert gateway._approvals[approval_id]["status"] == "applied"
            assert execution["result"]["ok"] is True
            assert execution["detailRef"] == {"approvalId": approval_id}
            detail = client.post("/api/app/agent/tool-detail", json=execution["detailRef"])
            assert detail.status_code == 200, detail.text
            assert detail.json()["step"]["result"]["ok"] is True
        finally:
            client.close()

    assert [call.args[1] for call in invoke.call_args_list] == [TOOL_NAME] * 3
    preview_calls = [call for call in invoke.call_args_list if call.args[2].get("preview") is True]
    assert len(preview_calls) == 2
    assert all(call.kwargs.get("execution_context") == {"lane": "app_preview"} for call in preview_calls)
    assert not any(
        key.startswith("expected")
        for key in invoke.call_args_list[-2].args[2]
    )
    assert invoke.call_args_list[-1].args[2]["expectedSceneGuid"] == canonical["arguments"]["expectedSceneGuid"]
    assert invoke.call_args_list[-1].args[2]["expectedAvatarObjectId"] == canonical["arguments"]["expectedAvatarObjectId"]


def test_dashboard_write_handler_rejects_a_forged_atomic_apply_receipt() -> None:
    approved_wrapper, payload = approved_apply_payload(parameter_request())
    payload["readback"]["references"][0]["after"] = "TamperedParam"
    forged_result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": payload},
    )

    with (
        patch("backend.unity.approved_writes.load_dashboard_settings"),
        patch("backend.unity.approved_writes.invoke_unity_mcp", return_value=forged_result),
    ):
        result = approved_writes.unity_mcp_write_sync(approved_wrapper)

    assert result == {
        "ok": False,
        "toolName": TOOL_NAME,
        "error": "Atomic reference rename apply returned an invalid verification receipt.",
    }
