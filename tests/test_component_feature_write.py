from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
from test_curve_fx_authoring_runtime_contract import method

from component_feature_write import (
    APPROVAL_PREVIEW_SCHEMA,
    EXPECTED_COMPATIBILITY,
    RESULT_SCHEMA,
    TOOL_NAME,
    ComponentFeatureWriteError,
    bind_authoritative_preview,
    build_preview_arguments,
    build_wrapper_arguments,
    normalize_request,
)


PROJECT_PATH = "D:/DisposableUnityProject"
SCENE_PATH = "Assets/VRCForge/Generated/ComponentFeatureProbe.unity"


def toggle_request() -> dict:
    return {
        "scenePath": SCENE_PATH,
        "gameObjectPath": "Avatar/FeatureHost",
        "featureKind": "toggle",
        "menuPath": "Wardrobe/Hat",
        "targetObjectPaths": ["Avatar/Hat", "Avatar/Hat/Charm"],
        "slider": False,
        "defaultOn": True,
        "saved": True,
        "globalParameter": "Wardrobe_Hat",
    }


def armature_request() -> dict:
    return {
        "scenePath": SCENE_PATH,
        "gameObjectPath": "Avatar/ArmatureFeatureHost",
        "featureKind": "armature_link",
        "linkFromPath": "Avatar/PropRoot",
        "linkTargets": [
            {"targetKind": "humanoid_bone", "target": "Chest", "offset": "SpineOffset"},
            {"targetKind": "game_object", "target": "Avatar/ChestTarget", "offset": "Socket"},
            {"targetKind": "relative_path", "target": "Armature/Hips/Spine", "offset": ""},
        ],
        "recursive": True,
        "align": False,
    }


def toggle_target() -> dict:
    return {
        "present": True,
        "featureKind": "toggle",
        "menuPath": "Wardrobe/Hat",
        "slider": False,
        "defaultOn": True,
        "saved": True,
        "globalParameter": "Wardrobe_Hat",
        "targets": [
            {"objectPath": "Avatar/Hat", "objectId": "GlobalObjectId_V1-2-100-0-0"},
            {"objectPath": "Avatar/Hat/Charm", "objectId": "GlobalObjectId_V1-2-101-0-0"},
        ],
    }


def armature_target() -> dict:
    return {
        "present": True,
        "featureKind": "armature_link",
        "linkFrom": {
            "objectPath": "Avatar/PropRoot",
            "objectId": "GlobalObjectId_V1-2-200-0-0",
        },
        "links": [
            {
                "targetKind": "humanoid_bone",
                "target": "Chest",
                "objectId": "",
                "offset": "SpineOffset",
            },
            {
                "targetKind": "game_object",
                "target": "Avatar/ChestTarget",
                "objectId": "GlobalObjectId_V1-2-201-0-0",
                "offset": "Socket",
            },
            {
                "targetKind": "relative_path",
                "target": "Armature/Hips/Spine",
                "objectId": "",
                "offset": "",
            },
        ],
        "recursive": True,
        "align": False,
    }


def wrapper(request: dict) -> dict:
    return {
        "projectPath": PROJECT_PATH,
        "toolName": TOOL_NAME,
        "arguments": deepcopy(request),
    }


def compatibility_evidence() -> dict:
    return deepcopy(EXPECTED_COMPATIBILITY)


def preview_payload(request: dict) -> dict:
    feature_kind = request["featureKind"]
    before = {"present": False, "featureKind": feature_kind}
    target = toggle_target() if feature_kind == "toggle" else armature_target()
    compatibility = compatibility_evidence()
    payload = {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "projectPath": PROJECT_PATH,
        "compatibility": compatibility,
        "scene": {
            "path": SCENE_PATH,
            "guid": "1" * 32,
            "handle": -1322,
            "dirtyBefore": False,
            "dirtyAfter": False,
        },
        "host": {
            "objectPath": request["gameObjectPath"],
            "objectId": "GlobalObjectId_V1-2-300-0-0",
            "componentType": "VF.Model.VRCFury",
            "componentIndex": 0,
            "existingFeatureCount": 0,
        },
        "before": before,
        "target": target,
        "wouldChange": True,
    }
    return payload


@pytest.mark.parametrize("arguments", [toggle_request(), armature_request()])
def test_normalize_request_accepts_only_fixed_product_schema(arguments: dict) -> None:
    assert normalize_request(arguments) == arguments


def test_text_bounds_match_editor_utf16_length() -> None:
    accepted = toggle_request()
    accepted["menuPath"] = "\U0001f600" * 1024
    assert normalize_request(accepted)["menuPath"] == accepted["menuPath"]

    rejected = toggle_request()
    rejected["menuPath"] = "\U0001f600" * 1025
    with pytest.raises(ComponentFeatureWriteError):
        normalize_request(rejected)


@pytest.mark.parametrize("arguments", [toggle_request(), armature_request()])
def test_preview_forces_zero_write_and_discards_caller_preconditions(arguments: dict) -> None:
    arguments = deepcopy(arguments)
    arguments.update(
        {
            "preview": False,
            "saveScene": True,
            "expectedComponentType": "arbitrary.type",
        }
    )

    preview = build_preview_arguments(arguments)

    assert preview["preview"] is True
    assert preview["saveScene"] is False
    assert not any(key.startswith("expected") for key in preview)


@pytest.mark.parametrize(
    ("request_factory", "field", "value"),
    [
        (toggle_request, "componentType", "arbitrary.type"),
        (toggle_request, "methodName", "CreateAnything"),
        (toggle_request, "propertyName", "content"),
        (armature_request, "menuPath", "Wrong/Feature"),
        (armature_request, "assemblyName", "unknown"),
    ],
)
def test_unknown_or_cross_kind_fields_fail_closed(request_factory, field: str, value: object) -> None:
    request = request_factory()
    request[field] = value

    with pytest.raises(ComponentFeatureWriteError, match="unsupported fields"):
        normalize_request(request)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda value: value.update({"targetObjectPaths": []}),
        lambda value: value.update({"targetObjectPaths": ["Avatar/Hat", "Avatar/Hat"]}),
        lambda value: value.update({"slider": 1}),
        lambda value: value.update({"menuPath": "Wardrobe/../Hat"}),
        lambda value: value.update({"globalParameter": "unsafe parameter"}),
    ],
)
def test_toggle_schema_rejects_ambiguous_or_unbounded_values(mutator) -> None:
    request = toggle_request()
    mutator(request)

    with pytest.raises(ComponentFeatureWriteError):
        normalize_request(request)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda value: value["linkTargets"][0].update({"targetKind": "type_name"}),
        lambda value: value["linkTargets"][0].update({"target": "LastBone"}),
        lambda value: value["linkTargets"][2].update({"offset": "Second/Path"}),
        lambda value: value["linkTargets"][0].update({"extra": "reflection"}),
        lambda value: value.update({"linkTargets": value["linkTargets"] * 3}),
    ],
)
def test_armature_schema_rejects_unknown_modes_layouts_and_bounds(mutator) -> None:
    request = armature_request()
    mutator(request)

    with pytest.raises(ComponentFeatureWriteError):
        normalize_request(request)


@pytest.mark.parametrize("arguments", [toggle_request(), armature_request()])
def test_authoritative_preview_binds_scene_component_and_compatibility(arguments: dict) -> None:
    payload = preview_payload(arguments)

    canonical, approval = bind_authoritative_preview(wrapper(arguments), payload)

    arguments = canonical["arguments"]
    assert arguments["preview"] is False
    assert arguments["saveScene"] is False
    assert arguments["expectedSceneGuid"] == "1" * 32
    assert arguments["expectedSceneHandle"] == -1322
    assert arguments["expectedHostObjectId"] == "GlobalObjectId_V1-2-300-0-0"
    assert arguments["expectedComponentType"] == "VF.Model.VRCFury"
    assert arguments["expectedComponentIndex"] == 0
    assert approval["schema"] == APPROVAL_PREVIEW_SCHEMA
    assert approval["change"]["createNew"] is True
    assert approval["mutationCount"] == 1
    assert approval["rollbackRequired"] is True


@pytest.mark.parametrize("key, value", [
    ("apiAssemblySignatureState", "signed"),
    ("runtimeAssemblyName", "AnotherRuntime"),
])
def test_unrelated_assembly_identity_is_rejected(key, value) -> None:
    request = toggle_request()
    payload = preview_payload(request)
    payload["compatibility"][key] = value
    with pytest.raises(ComponentFeatureWriteError, match="unsupported"):
        bind_authoritative_preview(wrapper(request), payload)


def test_package_version_is_displayed_without_pinning_release() -> None:
    request = toggle_request()
    payload = preview_payload(request)
    payload["compatibility"]["packageVersion"] = "1.2000.0"
    _, approval = bind_authoritative_preview(wrapper(request), payload)
    assert approval["target"]["compatibility"]["packageVersion"] == "1.2000.0"


@pytest.mark.parametrize(
    "mutator",
    [
        lambda payload: payload.update({"changed": True}),
        lambda payload: payload.update({"saved": True}),
        lambda payload: payload.update({"mutationCount": 1}),
        lambda payload: payload["scene"].update({"path": "Assets/Another.unity"}),
        lambda payload: payload["host"].update({"existingFeatureCount": 1}),
        lambda payload: payload["host"].update({"componentType": "arbitrary.type"}),
        lambda payload: payload.update({"wouldChange": False}),
    ],
)
def test_preview_write_duplicate_or_substitution_fails_closed(mutator) -> None:
    request = toggle_request()
    payload = preview_payload(request)
    mutator(payload)

    with pytest.raises(ComponentFeatureWriteError):
        bind_authoritative_preview(wrapper(request), payload)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda payload: payload.update({"unexpected": True}),
        lambda payload: payload["scene"].update({"handle": 0}),
        lambda payload: payload["host"].update({"objectId": "not-a-global-object-id"}),
        lambda payload: payload["target"]["targets"][0].update(
            {"objectId": "not-a-global-object-id"}
        ),
    ],
)
def test_preview_shape_and_stable_object_id_contract_fail_closed(mutator) -> None:
    request = toggle_request()
    payload = preview_payload(request)
    mutator(payload)

    with pytest.raises(ComponentFeatureWriteError):
        bind_authoritative_preview(wrapper(request), payload)


def test_approval_validates_target_order_directly() -> None:
    request = toggle_request()
    payload = preview_payload(request)
    payload["target"]["targets"].reverse()
    with pytest.raises(ComponentFeatureWriteError):
        bind_authoritative_preview(wrapper(request), payload)


def test_wrapper_does_not_expose_reflection_controls() -> None:
    raw = toggle_request()
    raw["projectPath"] = PROJECT_PATH

    built = build_wrapper_arguments(raw)

    assert built["toolName"] == TOOL_NAME
    assert built["projectPath"] == PROJECT_PATH
    assert built["arguments"] == toggle_request()
    assert not any(
        key in built["arguments"]
        for key in ("typeName", "methodName", "propertyName", "assemblyName")
    )


def test_csharp_domain_is_fixed_schema_public_api_only() -> None:
    paths = (
        "Assets/VRCForge/Editor/ComponentFeatureWriteCore.cs",
        "Assets/VRCForge/Editor/ComponentFeatureWriterTool.cs",
    )
    if not all(Path(path).exists() for path in paths):
        pytest.skip("C# component feature domain is not written yet")
    source = "\n".join(Path(path).read_text(encoding="utf-8") for path in paths)
    for fragment in (
        'toolId: "vrc_create_component_feature"',
        '"CreateToggle"',
        '"CreateArmatureLink"',
        "BindingFlags.Public",
        "TypedStructuredListCore.ReadManagedReference",
        "StructuredManagedReferenceSchema",
        'allowed.Add("expectedProjectPath")',
        "Undo.RegisterCreatedObjectUndo",
        "snapshot.ToPayload(snapshot.Scene)",
        "EditorSceneManager.MarkSceneDirty",
        "SceneObjectCopyCore.SceneNotSavedNotice",
        "CreateNew",
        "checkpointRestoreRequired",
    ):
        assert fragment in source
    assert "EditorSceneManager.SaveScene" not in source
    for forbidden in (
        "GetMethod(methodName",
        "GetType(typeName",
        "SetValue(component",
        "ArmatureLinkService",
        "methodName = args",
        "propertyName = args",
    ):
        assert forbidden not in source

    assert "SceneObjectCopyCore.ResolveSavedScene(" in source
    assert "package.version != ExpectedPackageVersion" not in source
    assert "ComputePackageTreeEvidence" not in source
    assert "ValidatePublicApiSurface" in source

    apply = method(Path(paths[1]).read_text(encoding="utf-8"), "private static object Apply(")
    before_mutation = apply[:apply.index("Undo.IncrementCurrentGroup();")]
    for redundant in (
        "ResolveSavedScene(",
        "GetRootComponents(",
        "SceneEvidenceMatches(",
        "StableGlobalObjectId(",
    ):
        assert redundant not in before_mutation


def test_disposable_fixture_declares_all_negative_and_restore_controls() -> None:
    path = Path(
        "tests/fixtures/primitive_basis/component_feature_write/ComponentFeatureFixtureProbe.cs"
    )
    if not path.exists():
        pytest.skip("Disposable component feature fixture is not written yet")
    source = path.read_text(encoding="utf-8")
    for fragment in (
        "VerifyMissingPackageFailsClosed",
        "ApplyAfterUnrelatedPackageDocumentationChange",
        "VerifyMethodSignatureDriftFailsClosed",
        "VerifyDuplicateFeatureFailsClosed",
        "VerifyStaleExpectedBeforeFailsClosed",
        "VerifyUnknownFieldFailsClosed",
        "VerifyPreviewZeroWrite",
        "VerifyPartialFailureRestore",
        "RunToggleLifecycle",
        "RunArmatureLinkLifecycle",
        "Undo.PerformUndo",
        "VRCFORGE_COMPONENT_FEATURE_PROBE_OK",
    ):
        assert fragment in source
