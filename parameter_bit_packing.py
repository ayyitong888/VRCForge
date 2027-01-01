from __future__ import annotations

import os
import re
from copy import deepcopy
from pathlib import Path, PurePosixPath
from typing import Any

from backend.unity.parameter_budget import MAX_PARAMETER_COST


RESULT_SCHEMA = "vrcforge.parameter_bit_packing.v2"
APPROVAL_SCHEMA = "vrcforge.parameter_bit_packing_approval.v1"
APPLY_RECEIPT_SCHEMA = "vrcforge.parameter_bit_packing_apply_receipt.v2"
TOOL_NAME = "vrc_build_parameter_bit_packed_clone"

BEHAVIOR_EVIDENCE_SCHEMA = "vrcforge.parameter_behavior_evidence.v1"
BEHAVIOR_PROOF_SCHEMA = "vrcforge.parameter_behavior_proof.v1"
CACHE_JOURNAL_SCHEMA = "vrcforge.parameter_cache_journal.v1"
AUXILIARY_JOURNAL_SCHEMA = "vrcforge.parameter_auxiliary_journal.v1"
OUTPUT_MANIFEST_SCHEMA = "vrcforge.parameter_output_manifest.v1"
PREFERENCE_SCHEMA = "vrcforge.parameter_preferences.v1"
CACHE_BACKUP_MAX_ENTRIES = 100000
CACHE_BACKUP_MAX_BYTES = 536870912
DESKTOP_BUILD_TARGET = "StandaloneWindows64"
PLATFORM_SCOPE = "current-target-only"

PACKAGE_ID = "com.vrcfury.vrcfury"
CALLBACK_TYPE = "VRC.SDKBase.Editor.BuildPipeline.VRCBuildPipelineCallbacks"
CALLBACK_SIGNATURE = "public static System.Boolean OnPreprocessAvatar(UnityEngine.GameObject)"
REGISTERED_HOOK_TYPE = "VF.Hooks.ParameterCompressorHook"

GENERATED_ROOT = "Packages/com.vrcfury.temp/Builds"
STAGING_ROOT = GENERATED_ROOT + "/VRCForge Input"
AUXILIARY_PACKAGE_ROOT = "Packages/nadena.dev.ndmf"
AUXILIARY_GENERATED_ROOT = AUXILIARY_PACKAGE_ROOT + "/__Generated"
OUTPUT_ROOT = "Assets/VRCForgeGenerated"
OUTPUT_KIND_ROOT = OUTPUT_ROOT + "/ParameterBitPacking"

REQUEST_ARGUMENT_KEYS = (
    "sourceScenePath",
    "sourceAvatarPath",
    "outputCloneName",
)

_PREVIEW_RESULT_KEYS = frozenset(
    {
        "schema", "ok", "preview", "verified", "changed", "saved",
        "callbacksInvoked", "mutationStarted", "mutationCount", "projectPath",
        "source", "capability", "preferences", "platformProof",
        "output",
    }
)
_PREVIEW_SOURCE_KEYS = frozenset(
    {
        "scenePath", "sceneGuid", "objectPath",
        "globalObjectId", "sourceStateDigest", "sourceAssetSetDigest",
        "sourceAssetCount", "parameterStateDigest",
        "behaviorEvidence", "sourceCostBits", "parameterCount", "safeCandidateNames",
        "excludedParameters", "sourceDirty",
        "referencedAssetsDirty",
    }
)
_PREVIEW_GENERATED_KEYS = frozenset(
    {
        "root", "treeDigestBefore", "contentDigestBefore", "entryCountBefore",
        "byteCountBefore", "backupMaxEntries", "backupMaxBytes", "journalSchema",
        "protectedTreeDigestBefore", "protectedEntryCountBefore",
        "rootIdentityDigestBefore", "rootIdentityCountBefore", "exists", "reparseFree",
    }
)
_PREVIEW_AUXILIARY_KEYS = frozenset(
    {
        "root", "packageRoot", "packageRootIdentityDigestBefore",
        "packageManifestDigestBefore", "packageManifestIdentityDigestBefore",
        "rootExistsBefore", "treeDigestBefore", "contentDigestBefore",
        "entryCountBefore", "byteCountBefore", "backupMaxEntries",
        "backupMaxBytes", "journalSchema", "reparseFree",
    }
)
_PREVIEW_OUTPUT_KEYS = frozenset(
    {
        "root", "kindRoot", "cloneName", "sceneName", "temporaryPrefabPath",
        "prefabPath",
        "targetExistsBefore", "cloneExists", "sceneCreated", "prefabExists",
    }
)
_PREVIEW_OUTPUT_DIAGNOSTICS = frozenset({"treeDigestBefore", "entryCountBefore", "rootExistsBefore"})

_APPLY_RESULT_KEYS = frozenset(
    {
        "schema", "ok", "preview", "verified", "changed", "saved",
        "callbacksInvoked", "mutationStarted", "restored", "cleanupRequired",
        "checkpointRestoreRequired", "operationState", "cleanupVerified",
        "sceneLoadedAfter", "temporaryObjectResidue", "projectPath",
        "capability", "preferences", "platformProof", "behaviorProof", "costBeforeBits",
        "costAfterBits", "compressedParameterNames", "approvedSafeCandidateNames",
        "excludedParameters", "sourceUnchanged", "sourceSceneDirtyAfter",
        "sourceStateDigestAfter", "sourceAssetSetDigestAfter", "source", "output",
        "managedOutput",
    }
)
_APPLY_SOURCE_KEYS = frozenset(
    {
        "scenePath", "sceneGuid", "objectPath",
        "globalObjectId", "sourceStateDigestBefore",
        "sourceStateDigestAfter", "sourceAssetSetDigestBefore", "sourceAssetSetDigestAfter",
        "sourceAssetCount", "parameterStateDigest", "parameterCount",
        "behaviorEvidence", "sourceUnchanged", "sceneDirtyAfter",
    }
)
_APPLY_OUTPUT_KEYS = frozenset(
    {
        "cloneName", "sceneName", "scenePath", "scenePersistent",
        "clonePortableAvatarDigest", "cloneEvidenceDigest", "cloneParameterStateDigest",
        "prefabPath", "prefabGuid",
        "prefabRootGlobalObjectId", "prefabPortableAvatarDigest",
        "prefabOrderedParameterDigest", "prefabMenuGraphDigest",
        "prefabAnimatorBehaviorDigest", "prefabEvidenceDigest",
        "prefabBehaviorProofDigest", "prefabParameterStateDigest", "prefabPersistent",
        "prefabExistsAfter", "sceneLoadedAfter", "temporaryObjectResidue",
    }
)
_APPLY_GENERATED_KEYS = frozenset(
    {
        "root", "stagingRoot", "stagingRemoved", "rootExistsBefore", "rootExistsAfter", "treeDigestBefore",
        "contentDigestBefore", "entryCountBefore", "byteCountBefore", "treeDigestAfter",
        "contentDigestAfter", "entryCountAfter", "byteCountAfter", "addedEntryCount",
        "modifiedEntryCount", "removedEntryCount", "targetResidue",
        "cacheRestored", "backupBounded", "backupMaxEntries", "backupMaxBytes",
        "journalSchema", "journalId", "journalClosed",
    }
)
_APPLY_AUXILIARY_KEYS = frozenset(
    {
        "root", "packageRoot", "packageRootIdentityDigestBefore",
        "packageRootIdentityDigestAfter", "packageManifestDigestBefore",
        "packageManifestDigestAfter", "packageManifestIdentityDigestBefore",
        "packageManifestIdentityDigestAfter", "rootExistsBefore", "rootExistsAfter",
        "treeDigestBefore", "treeDigestAfter", "contentDigestBefore",
        "contentDigestAfter", "entryCountBefore", "entryCountAfter",
        "byteCountBefore", "byteCountAfter", "observedRootExists",
        "observedTreeDigest", "observedContentDigest", "observedEntryCount",
        "observedByteCount", "ownedRootIdentityDigest", "createdByOperation",
        "restorationMode", "restoreVerified", "backupBounded", "backupMaxEntries",
        "backupMaxBytes", "journalSchema", "journalId", "journalClosed",
    }
)
_APPLY_MANAGED_OUTPUT_KEYS = frozenset(
    {
        "root", "kindRoot", "targetRoot", "stagedManifest", "finalManifest",
    }
)
_MANAGED_OUTPUT_DIAGNOSTICS = frozenset({
    "rootExistsBefore", "rootExistsAfter", "treeDigestBefore", "entryCountBefore", "treeDigestAfter", "entryCountAfter",
    "addedEntryCount", "targetSubtreeCount", "modifiedEntryCount", "removedEntryCount",
    "leaseBound", "stageSavedBeforeMove", "guidPreservingWholeTreeMove", "temporaryTreeRemoved", "prefabGuidPreserved",
})
_APPLY_PROTECTED_KEYS = frozenset(
    {
        "rootIdentityDigestBefore", "rootIdentityDigestAfter", "rootIdentityCountBefore",
        "rootIdentityCountAfter", "treeDigestBefore", "treeDigestAfter",
        "entryCountBefore", "entryCountAfter",
    }
)
_CAPABILITY_KEYS = frozenset({
    "packageId", "packageVersion", "callbackType", "callbackSignature", "registeredHookType", "registeredHookCount",
})
_BEHAVIOR_EVIDENCE_KEYS = frozenset(
    {
        "schema", "portableAvatarDigest", "orderedParameterDigest", "parameterCount",
        "menuGraphDigest", "menuRowCount", "animatorBehaviorDigest", "animatorRowCount",
        "receiptDigest",
    }
)
_BEHAVIOR_PROOF_KEYS = frozenset(
    {
        "schema", "status", "platformScope", "crossPlatformEquivalent",
        "sourceOrderedParameterDigest", "outputOrderedParameterDigest",
        "sourceParameterCount", "outputParameterCount", "sourceMenuGraphDigest",
        "outputMenuGraphDigest", "sourceMenuRowCount", "outputMenuRowCount",
        "sourceAnimatorBehaviorDigest", "outputAnimatorBehaviorDigest",
        "sourceAnimatorRowCount", "outputAnimatorRowCount", "preservedBehaviorDigest",
        "codecGraphDigest", "codecMappingDigest", "codecMappingCount",
        "excludedBeforeDigest", "excludedAfterDigest", "receiptDigest",
    }
)
_PREFERENCE_KEYS = frozenset(
    {
        "schema", "compressorPresent", "compressorValue", "compressorMode",
        "alignMobilePresent", "alignMobileValue", "readOnly", "buildTarget",
        "platformScope", "crossPlatformEquivalent", "localAppDataAccessed",
    }
)
_PLATFORM_PROOF_KEYS = frozenset(
    {"buildTarget", "scope", "crossPlatformEquivalent", "localAppDataAccessed"}
)
_ASSET_MANIFEST_KEYS = frozenset(
    {
        "schema", "rootPath", "prefabPath", "entryCount", "byteCount", "contentDigest",
        "handleEvidenceDigest", "guidMapDigest", "dependencyGuidDigest",
        "referenceClosureDigest", "noTemporaryReferences", "reparseFree", "singleLink",
        "handleHashed", "finalEnumerationVerified",
    }
)
_EXCLUDED_PARAMETER_KEYS = frozenset(
    {"name", "type", "networkSynced", "reasons", "stateDigest"}
)

_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_GUID = re.compile(r"^[0-9a-f]{32}$")
_OBJECT_NAME = re.compile(r'^[^<>:"/\\|?*\x00-\x1f]{1,80}$')
_PARAMETER_NAME = re.compile(r"^[^\x00-\x1f]{1,128}$")
_WINDOWS_ABSOLUTE = re.compile(r"^[A-Za-z]:[/\\]")
_WINDOWS_RESERVED_STEMS = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{index}" for index in range(1, 10)),
    *(f"lpt{index}" for index in range(1, 10)),
}
_ALLOWED_EXCLUSION_REASONS = {
    "float_or_int",
    "puppet",
    "osc_or_unmapped",
    "not_toggle_only",
    "not_network_synced",
}
_PARAMETER_TYPES = {"Bool", "Int", "Float"}


class ParameterBitPackingError(ValueError):
    pass


def build_wrapper_arguments(params: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(params, dict):
        raise ParameterBitPackingError("Parameter bit-packing parameters are required.")
    wrapper = deepcopy(params)
    nested = wrapper.get("arguments")
    if not isinstance(nested, dict):
        nested = wrapper.get("params")
    if not isinstance(nested, dict):
        nested = {key: wrapper[key] for key in REQUEST_ARGUMENT_KEYS if key in wrapper}
    project_path = wrapper.get("projectPath")
    if project_path is None:
        project_path = nested.get("projectPath")
    return {
        "projectPath": deepcopy(project_path),
        "toolName": TOOL_NAME,
        "arguments": {
            key: deepcopy(nested[key])
            for key in REQUEST_ARGUMENT_KEYS
            if key in nested
        },
    }


def build_preview_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    request = arguments if isinstance(arguments, dict) else {}
    preview = {
        key: deepcopy(request[key])
        for key in REQUEST_ARGUMENT_KEYS
        if key in request
    }
    preview["preview"] = True
    preview["runBuildCallbacks"] = False
    preview["saveScene"] = False
    return preview


def bind_authoritative_preview(
    wrapper_arguments: dict[str, Any],
    payload: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    if not isinstance(wrapper_arguments, dict):
        raise ParameterBitPackingError("Parameter bit-packing wrapper is required.")
    if wrapper_arguments.get("toolName", TOOL_NAME) != TOOL_NAME:
        raise ParameterBitPackingError("Parameter bit-packing tool name is invalid.")
    nested = wrapper_arguments.get("arguments")
    if not isinstance(nested, dict):
        nested = wrapper_arguments.get("params")
    if not isinstance(nested, dict):
        raise ParameterBitPackingError("Parameter bit-packing arguments are required.")

    project_path = _project_path(wrapper_arguments.get("projectPath"))
    requested_scene = _asset_path(nested.get("sourceScenePath"), suffix=".unity")
    requested_avatar = _scene_object_path(nested.get("sourceAvatarPath"))
    requested_clone = _object_name(nested.get("outputCloneName"))

    result = _exact_dict(payload, "preview result", _PREVIEW_RESULT_KEYS,
                         optional_keys={"generated", "auxiliaryGenerated", "budgetVerification"})
    for key, expected in (
        ("schema", RESULT_SCHEMA),
        ("ok", True),
        ("preview", True),
        ("verified", True),
        ("changed", False),
        ("saved", False),
        ("callbacksInvoked", False),
        ("mutationStarted", False),
    ):
        if result.get(key) != expected:
            raise ParameterBitPackingError(f"Parameter bit-packing preview {key} is invalid.")
    if _strict_int(result.get("mutationCount"), "mutationCount", 0, 0) != 0:
        raise ParameterBitPackingError("Parameter bit-packing preview reported a mutation.")
    actual_project = _project_path(result.get("projectPath"))
    if os.path.normcase(actual_project) != os.path.normcase(project_path):
        raise ParameterBitPackingError("Parameter bit-packing preview changed the selected project.")

    source = _source(result.get("source"))
    if source["scenePath"] != requested_scene or source["objectPath"] != requested_avatar:
        raise ParameterBitPackingError("Parameter bit-packing preview changed the source selector.")

    capability = _capability(result.get("capability"))
    generated = _diagnostics(result.get("generated"), _PREVIEW_GENERATED_KEYS)
    auxiliary = _diagnostics(result.get("auxiliaryGenerated"), _PREVIEW_AUXILIARY_KEYS)
    preferences = _preferences(result.get("preferences"))
    platform = _platform_proof(result.get("platformProof"))
    output = _output_preview(result.get("output"), requested_clone)
    if preferences["buildTarget"] != platform["buildTarget"]:
        raise ParameterBitPackingError("Parameter bit-packing preference target is inconsistent.")

    canonical = build_wrapper_arguments(wrapper_arguments)
    canonical["projectPath"] = project_path
    canonical_nested = canonical["arguments"]
    canonical_nested.clear()
    canonical_nested.update(
        {
            "sourceScenePath": requested_scene,
            "sourceAvatarPath": requested_avatar,
            "outputCloneName": requested_clone,
            "preview": False,
            "runBuildCallbacks": True,
            "saveScene": False,
            "expectedProjectPath": project_path,
            "expectedSourceSceneGuid": source["sceneGuid"],
            "expectedSourceGlobalObjectId": source["globalObjectId"],
            "expectedSourceAssetCount": source["sourceAssetCount"],
            "expectedSourceCostBits": source["sourceCostBits"],
            "expectedParameterCount": source["parameterCount"],
            "expectedSafeCandidateCount": len(source["safeCandidateNames"]),
            "expectedExcludedCount": len(source["excludedParameters"]),
            "expectedOutputSceneName": output["sceneName"],
            "expectedOutputPrefabPath": output["prefabPath"],
        }
    )

    approval = {
        "schema": APPROVAL_SCHEMA,
        "projectPath": project_path,
        "source": source,
        "capability": capability,
        "generated": generated,
        "auxiliaryGenerated": auxiliary,
        "preferences": preferences,
        "platformProof": platform,
        "output": output,
        "cost": {
            "beforeBits": source["sourceCostBits"],
            "maximumBits": MAX_PARAMETER_COST,
            "safeCandidateCount": len(source["safeCandidateNames"]),
            "excludedCount": len(source["excludedParameters"]),
        },
        "rollbackRequired": True,
        "sourceMustRemainUnchanged": True,
    }
    if source["sourceCostBits"] is None or "budgetVerification" in result:
        approval["budgetVerification"] = _budget_verification(result, source["sourceCostBits"])
    return canonical, approval


def validate_apply_result(
    approved_arguments: dict[str, Any],
    payload: Any,
) -> dict[str, Any]:
    args = _dict(approved_arguments, "approved arguments")
    result = _exact_dict(payload, "apply result", _APPLY_RESULT_KEYS, optional_keys={
        "savedAssets", "budgetVerification", "generated", "auxiliaryGenerated", "protectedProjectTree",
    })
    for key, expected in (
        ("schema", RESULT_SCHEMA),
        ("ok", True),
        ("preview", False),
        ("verified", True),
        ("changed", True),
        ("saved", True),
        ("callbacksInvoked", True),
        ("mutationStarted", True),
        ("restored", False),
        ("cleanupRequired", False),
        ("checkpointRestoreRequired", False),
        ("operationState", "verified"),
        ("cleanupVerified", True),
        ("sceneLoadedAfter", False),
        ("temporaryObjectResidue", False),
    ):
        if result.get(key) != expected:
            raise ParameterBitPackingError(f"Parameter bit-packing apply {key} is invalid.")

    actual_project = _project_path(result.get("projectPath"))
    expected_project = _project_path(args.get("expectedProjectPath"))
    if os.path.normcase(actual_project) != os.path.normcase(expected_project):
        raise ParameterBitPackingError("Parameter bit-packing apply changed the selected project.")

    capability = _capability(result.get("capability"))
    preferences = _preferences(result.get("preferences"))
    platform = _platform_proof(result.get("platformProof"))
    if preferences["buildTarget"] != platform["buildTarget"]:
        raise ParameterBitPackingError("Parameter bit-packing platform target is inconsistent.")

    before_bits = _merged_source_bits(result.get("costBeforeBits"), "costBeforeBits")
    approved_bits = _merged_source_bits(args.get("expectedSourceCostBits"), "expectedSourceCostBits")
    after_bits = _strict_int(result.get("costAfterBits"), "costAfterBits", 0, MAX_PARAMETER_COST)
    if before_bits is not None and approved_bits is not None and before_bits != approved_bits:
        raise ParameterBitPackingError("Parameter bit-packing source cost changed after approval.")
    if before_bits is not None and after_bits >= before_bits:
        raise ParameterBitPackingError("Parameter bit-packing did not reduce synchronized parameter cost.")

    compressed = _sorted_names(
        result.get("compressedParameterNames"),
        "compressedParameterNames",
        require_canonical=True,
    )
    safe = _sorted_names(
        result.get("approvedSafeCandidateNames"),
        "approvedSafeCandidateNames",
        require_canonical=True,
    )
    if not compressed or not set(compressed).issubset(set(safe)):
        raise ParameterBitPackingError("Parameter bit-packing compressed a non-approved parameter.")
    if len(safe) != _strict_int(args.get("expectedSafeCandidateCount"), "expectedSafeCandidateCount", 1, 2048):
        raise ParameterBitPackingError("Parameter bit-packing safe candidate set changed after approval.")

    excluded = _excluded(result.get("excludedParameters"), require_canonical=True)
    if len(excluded) != _strict_int(args.get("expectedExcludedCount"), "expectedExcludedCount", 0, 2048):
        raise ParameterBitPackingError("Parameter bit-packing exclusion count changed after approval.")

    source = _exact_dict(result.get("source"), "source receipt", _APPLY_SOURCE_KEYS)
    source_behavior = _behavior_evidence(source.get("behaviorEvidence"), "source behavior evidence")
    source_state_before = _hex(source.get("sourceStateDigestBefore"), "source.sourceStateDigestBefore")
    source_asset_set_before = _hex(source.get("sourceAssetSetDigestBefore"), "source.sourceAssetSetDigestBefore")
    _hex(source.get("parameterStateDigest"), "source.parameterStateDigest")
    source_expected = {
        "scenePath": _asset_path(args.get("sourceScenePath"), suffix=".unity"),
        "sceneGuid": _hex(args.get("expectedSourceSceneGuid"), "expectedSourceSceneGuid", _GUID),
        "objectPath": _scene_object_path(args.get("sourceAvatarPath")),
        "globalObjectId": _bounded_string(args.get("expectedSourceGlobalObjectId"), "expectedSourceGlobalObjectId", 8, 256),
        "sourceAssetCount": _strict_int(
            args.get("expectedSourceAssetCount"), "expectedSourceAssetCount", 3, 4096
        ),
        "parameterCount": _strict_int(args.get("expectedParameterCount"), "expectedParameterCount", 1, 2048),
    }
    for key, expected in source_expected.items():
        if source.get(key) != expected:
            raise ParameterBitPackingError(f"Parameter bit-packing source receipt {key} changed.")
    if source.get("sourceUnchanged") is not True or not isinstance(source.get("sceneDirtyAfter"), bool):
        raise ParameterBitPackingError("Parameter bit-packing source receipt is not clean.")
    if source_behavior["parameterCount"] != _strict_int(
        args.get("expectedParameterCount"), "expectedParameterCount", 1, 2048
    ):
        raise ParameterBitPackingError("Parameter bit-packing source behavior parameter count changed.")
    if result.get("sourceUnchanged") is not True or result.get("sourceSceneDirtyAfter") is not source["sceneDirtyAfter"]:
        raise ParameterBitPackingError("Parameter bit-packing changed the source avatar.")
    if _hex(result.get("sourceStateDigestAfter"), "sourceStateDigestAfter") != source_state_before:
        raise ParameterBitPackingError("Parameter bit-packing source state digest changed.")
    if _hex(result.get("sourceAssetSetDigestAfter"), "sourceAssetSetDigestAfter") != source_asset_set_before:
        raise ParameterBitPackingError("Parameter bit-packing source asset set changed.")
    if _hex(source.get("sourceStateDigestAfter"), "sourceStateDigestAfter") != source_state_before or _hex(
        source.get("sourceAssetSetDigestAfter"), "sourceAssetSetDigestAfter"
    ) != source_asset_set_before:
        raise ParameterBitPackingError("Parameter bit-packing source receipt changed after apply.")

    behavior_proof = _behavior_proof(result.get("behaviorProof"))
    if behavior_proof["codecMappingCount"] != len(compressed):
        raise ParameterBitPackingError("Parameter bit-packing codec mapping count is invalid.")
    if (
        behavior_proof["sourceOrderedParameterDigest"] != source_behavior["orderedParameterDigest"]
        or behavior_proof["sourceParameterCount"] != source_behavior["parameterCount"]
        or behavior_proof["sourceMenuGraphDigest"] != source_behavior["menuGraphDigest"]
        or behavior_proof["sourceMenuRowCount"] != source_behavior["menuRowCount"]
        or behavior_proof["sourceAnimatorBehaviorDigest"] != source_behavior["animatorBehaviorDigest"]
        or behavior_proof["sourceAnimatorRowCount"] != source_behavior["animatorRowCount"]
    ):
        raise ParameterBitPackingError("Parameter bit-packing behavior proof changed its source evidence.")

    output = _exact_dict(result.get("output"), "output", _APPLY_OUTPUT_KEYS)
    if output.get("cloneName") != _object_name(args.get("outputCloneName")):
        raise ParameterBitPackingError("Parameter bit-packing output clone changed.")
    if output.get("sceneName") != _bounded_string(args.get("expectedOutputSceneName"), "expectedOutputSceneName", 1, 128):
        raise ParameterBitPackingError("Parameter bit-packing output scene changed.")
    expected_prefab_path = _asset_path(
        args.get("expectedOutputPrefabPath"),
        suffix=".prefab",
        required_prefix=OUTPUT_KIND_ROOT + "/",
    )
    if output.get("scenePath") != "" or output.get("scenePersistent") is not False:
        raise ParameterBitPackingError("Parameter bit-packing output scene became persistent.")
    if output.get("prefabPath") != expected_prefab_path or output.get("prefabPersistent") is not True:
        raise ParameterBitPackingError("Parameter bit-packing did not persist the approved output prefab.")
    if output.get("prefabExistsAfter") is not True:
        raise ParameterBitPackingError("Parameter bit-packing output prefab is missing.")
    if output.get("sceneLoadedAfter") is not False or output.get("temporaryObjectResidue") is not False:
        raise ParameterBitPackingError("Parameter bit-packing left temporary output state loaded.")
    for key in (
        "clonePortableAvatarDigest",
        "cloneEvidenceDigest",
        "cloneParameterStateDigest",
        "prefabPortableAvatarDigest",
        "prefabOrderedParameterDigest",
        "prefabMenuGraphDigest",
        "prefabAnimatorBehaviorDigest",
        "prefabEvidenceDigest",
        "prefabBehaviorProofDigest",
        "prefabParameterStateDigest",
    ):
        _hex(output.get(key), key)
    _hex(output.get("prefabGuid"), "prefabGuid", _GUID)
    _bounded_string(output.get("prefabRootGlobalObjectId"), "prefabRootGlobalObjectId", 8, 256)
    if (
        output.get("prefabPortableAvatarDigest") != output.get("clonePortableAvatarDigest")
        or output.get("prefabEvidenceDigest") != output.get("cloneEvidenceDigest")
        or output.get("prefabParameterStateDigest") != output.get("cloneParameterStateDigest")
        or output.get("prefabBehaviorProofDigest") != behavior_proof["receiptDigest"]
        or output.get("prefabOrderedParameterDigest") != behavior_proof["outputOrderedParameterDigest"]
        or output.get("prefabMenuGraphDigest") != behavior_proof["outputMenuGraphDigest"]
        or output.get("prefabAnimatorBehaviorDigest") != behavior_proof["outputAnimatorBehaviorDigest"]
    ):
        raise ParameterBitPackingError("Parameter bit-packing persisted prefab state changed before readback.")

    managed = _exact_dict(
        result.get("managedOutput"),
        "managedOutput",
        _APPLY_MANAGED_OUTPUT_KEYS,
        optional_keys=_MANAGED_OUTPUT_DIAGNOSTICS,
    )
    expected_target_root = OUTPUT_KIND_ROOT + "/" + _object_name(args.get("outputCloneName"))
    if (
        managed.get("root") != OUTPUT_ROOT
        or managed.get("kindRoot") != OUTPUT_KIND_ROOT
        or managed.get("targetRoot") != expected_target_root
    ):
        raise ParameterBitPackingError("Parameter bit-packing managed output scope is invalid.")
    clone_name = _object_name(args.get("outputCloneName"))
    staged_root = f"{GENERATED_ROOT}/{clone_name}"
    staged_prefab = f"{staged_root}/{clone_name}.prefab"
    staged_manifest = _asset_manifest(
        managed.get("stagedManifest"),
        label="staged output manifest",
        expected_root=staged_root,
        expected_prefab=staged_prefab,
        expect_no_temporary_references=False,
    )
    final_manifest = _asset_manifest(
        managed.get("finalManifest"),
        label="final output manifest",
        expected_root=expected_target_root,
        expected_prefab=expected_prefab_path,
        expect_no_temporary_references=True,
    )
    for key in (
        "entryCount",
        "guidMapDigest",
        "dependencyGuidDigest",
    ):
        if staged_manifest[key] != final_manifest[key]:
            raise ParameterBitPackingError(f"Parameter bit-packing migration changed manifest {key}.")
    # The Unity transaction owns cache cleanup and recovery. Keep its
    # diagnostics available without revalidating unrelated trees after apply.
    validated = deepcopy(result)
    for key, fields in (
        ("generated", _APPLY_GENERATED_KEYS),
        ("auxiliaryGenerated", _APPLY_AUXILIARY_KEYS),
        ("protectedProjectTree", _APPLY_PROTECTED_KEYS),
    ):
        if key in result:
            validated[key] = _diagnostics(result[key], fields)
    if before_bits is None or "budgetVerification" in result:
        validated["budgetVerification"] = _budget_verification(result, before_bits)
    return validated


def _source(value: Any) -> dict[str, Any]:
    source = _exact_dict(value, "source", _PREVIEW_SOURCE_KEYS)
    result = {
        "scenePath": _asset_path(source.get("scenePath"), suffix=".unity"),
        "sceneGuid": _hex(source.get("sceneGuid"), "sceneGuid", _GUID),
        "objectPath": _scene_object_path(source.get("objectPath")),
        "globalObjectId": _bounded_string(source.get("globalObjectId"), "globalObjectId", 8, 256),
        "sourceStateDigest": _hex(source.get("sourceStateDigest"), "sourceStateDigest"),
        "sourceAssetSetDigest": _hex(source.get("sourceAssetSetDigest"), "sourceAssetSetDigest"),
        "sourceAssetCount": _strict_int(source.get("sourceAssetCount"), "sourceAssetCount", 3, 4096),
        "parameterStateDigest": _hex(source.get("parameterStateDigest"), "parameterStateDigest"),
        "behaviorEvidence": _behavior_evidence(source.get("behaviorEvidence"), "source behavior evidence"),
        "sourceCostBits": _merged_source_bits(source.get("sourceCostBits"), "sourceCostBits"),
        "parameterCount": _strict_int(source.get("parameterCount"), "parameterCount", 1, 2048),
        "safeCandidateNames": _sorted_names(source.get("safeCandidateNames"), "safeCandidateNames"),
        "excludedParameters": _excluded(source.get("excludedParameters")),
    }
    if not isinstance(source.get("sourceDirty"), bool) or not isinstance(source.get("referencedAssetsDirty"), bool):
        raise ParameterBitPackingError("Parameter bit-packing source dirty state is missing.")
    if not result["safeCandidateNames"]:
        raise ParameterBitPackingError("Parameter bit-packing requires safe boolean toggle candidates.")
    if result["behaviorEvidence"]["parameterCount"] != result["parameterCount"]:
        raise ParameterBitPackingError("Parameter bit-packing behavior evidence parameter count is invalid.")
    return result


def _capability(value: Any) -> dict[str, Any]:
    capability = _exact_dict(value, "capability", _CAPABILITY_KEYS)
    for key, value in (("packageId", PACKAGE_ID), ("callbackType", CALLBACK_TYPE),
                       ("callbackSignature", CALLBACK_SIGNATURE), ("registeredHookType", REGISTERED_HOOK_TYPE)):
        if type(capability[key]) is not type(value) or capability[key] != value:
            raise ParameterBitPackingError(f"Parameter bit-packing reports an incompatible {key}: {capability[key]}")
    return dict(capability)


def _diagnostics(value: Any, fields: frozenset[str]) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {key: deepcopy(item) for key, item in value.items() if key in fields}


def _merged_source_bits(value: Any, label: str) -> int | None:
    if value is None:
        return None
    return _strict_int(value, label, MAX_PARAMETER_COST + 1, 4096)


def _budget_verification(result: dict[str, Any], source_bits: int | None) -> dict[str, Any]:
    verified = source_bits is not None
    warning = None
    if not verified:
        status = result.get("budgetVerification")
        details = status.get("warning") if isinstance(status, dict) else None
        warning = {
            "code": "ndmf_merged_parameter_usage_unavailable",
            "message": "NDMF merged source cost could not be verified.",
        }
        if isinstance(details, dict) and isinstance(details.get("reason"), str):
            warning["reason"] = details["reason"]
    return {"verified": verified, "maximumBits": MAX_PARAMETER_COST, "warning": warning}


def _output_preview(value: Any, clone_name: str) -> dict[str, Any]:
    output = _exact_dict(value, "output", _PREVIEW_OUTPUT_KEYS, optional_keys=_PREVIEW_OUTPUT_DIAGNOSTICS)
    scene_name = _bounded_string(output.get("sceneName"), "sceneName", 1, 128)
    expected_scene = "VRCForge Parameter Build - " + clone_name
    expected_prefab = _output_prefab_path(clone_name)
    expected_temporary_prefab = f"{GENERATED_ROOT}/{clone_name}/{clone_name}.prefab"
    if (
        scene_name != expected_scene
        or output.get("cloneName") != clone_name
        or output.get("temporaryPrefabPath") != expected_temporary_prefab
        or output.get("prefabPath") != expected_prefab
        or output.get("root") != OUTPUT_ROOT
        or output.get("kindRoot") != OUTPUT_KIND_ROOT
    ):
        raise ParameterBitPackingError("Parameter bit-packing output target is invalid.")
    if (
        output.get("cloneExists") is not False
        or output.get("sceneCreated") is not False
        or output.get("prefabExists") is not False
        or output.get("targetExistsBefore") is not False
    ):
        raise ParameterBitPackingError("Parameter bit-packing preview created output state.")
    return {
        "root": OUTPUT_ROOT,
        "kindRoot": OUTPUT_KIND_ROOT,
        "cloneName": clone_name,
        "sceneName": scene_name,
        "temporaryPrefabPath": expected_temporary_prefab,
        "prefabPath": expected_prefab,
        **_diagnostics(output, _PREVIEW_OUTPUT_DIAGNOSTICS),
        "targetExistsBefore": False,
        "cloneExists": False,
        "sceneCreated": False,
        "prefabExists": False,
        "scenePersistent": False,
        "generatedRoot": GENERATED_ROOT,
    }


def _behavior_evidence(value: Any, label: str) -> dict[str, Any]:
    evidence = _exact_dict(value, label, _BEHAVIOR_EVIDENCE_KEYS)
    if evidence.get("schema") != BEHAVIOR_EVIDENCE_SCHEMA:
        raise ParameterBitPackingError(f"{label} schema is invalid.")
    result = {
        "schema": BEHAVIOR_EVIDENCE_SCHEMA,
        "portableAvatarDigest": _hex(evidence.get("portableAvatarDigest"), f"{label} portableAvatarDigest"),
        "orderedParameterDigest": _hex(evidence.get("orderedParameterDigest"), f"{label} orderedParameterDigest"),
        "parameterCount": _strict_int(evidence.get("parameterCount"), f"{label} parameterCount", 1, 4096),
        "menuGraphDigest": _hex(evidence.get("menuGraphDigest"), f"{label} menuGraphDigest"),
        "menuRowCount": _strict_int(evidence.get("menuRowCount"), f"{label} menuRowCount", 0, 100000),
        "animatorBehaviorDigest": _hex(
            evidence.get("animatorBehaviorDigest"), f"{label} animatorBehaviorDigest"
        ),
        "animatorRowCount": _strict_int(
            evidence.get("animatorRowCount"), f"{label} animatorRowCount", 0, 100000
        ),
        "receiptDigest": _hex(evidence.get("receiptDigest"), f"{label} receiptDigest"),
    }
    return result


def _behavior_proof(value: Any) -> dict[str, Any]:
    proof = _exact_dict(value, "behavior proof", _BEHAVIOR_PROOF_KEYS)
    if proof.get("schema") != BEHAVIOR_PROOF_SCHEMA:
        raise ParameterBitPackingError("Parameter bit-packing behavior proof schema is invalid.")
    if proof.get("status") != "verified" or proof.get("platformScope") != PLATFORM_SCOPE:
        raise ParameterBitPackingError("Parameter bit-packing behavior proof state is invalid.")
    if proof.get("crossPlatformEquivalent") is not False:
        raise ParameterBitPackingError("Parameter bit-packing behavior proof overclaims platform equivalence.")
    result = {
        "schema": BEHAVIOR_PROOF_SCHEMA,
        "status": "verified",
        "platformScope": PLATFORM_SCOPE,
        "crossPlatformEquivalent": False,
        "sourceOrderedParameterDigest": _hex(proof.get("sourceOrderedParameterDigest"), "sourceOrderedParameterDigest"),
        "outputOrderedParameterDigest": _hex(proof.get("outputOrderedParameterDigest"), "outputOrderedParameterDigest"),
        "sourceParameterCount": _strict_int(proof.get("sourceParameterCount"), "sourceParameterCount", 1, 4096),
        "outputParameterCount": _strict_int(proof.get("outputParameterCount"), "outputParameterCount", 1, 4096),
        "sourceMenuGraphDigest": _hex(proof.get("sourceMenuGraphDigest"), "sourceMenuGraphDigest"),
        "outputMenuGraphDigest": _hex(proof.get("outputMenuGraphDigest"), "outputMenuGraphDigest"),
        "sourceMenuRowCount": _strict_int(proof.get("sourceMenuRowCount"), "sourceMenuRowCount", 0, 100000),
        "outputMenuRowCount": _strict_int(proof.get("outputMenuRowCount"), "outputMenuRowCount", 0, 100000),
        "sourceAnimatorBehaviorDigest": _hex(
            proof.get("sourceAnimatorBehaviorDigest"), "sourceAnimatorBehaviorDigest"
        ),
        "outputAnimatorBehaviorDigest": _hex(
            proof.get("outputAnimatorBehaviorDigest"), "outputAnimatorBehaviorDigest"
        ),
        "sourceAnimatorRowCount": _strict_int(
            proof.get("sourceAnimatorRowCount"), "sourceAnimatorRowCount", 0, 100000
        ),
        "outputAnimatorRowCount": _strict_int(
            proof.get("outputAnimatorRowCount"), "outputAnimatorRowCount", 0, 100000
        ),
        "preservedBehaviorDigest": _hex(proof.get("preservedBehaviorDigest"), "preservedBehaviorDigest"),
        "codecGraphDigest": _hex(proof.get("codecGraphDigest"), "codecGraphDigest"),
        "codecMappingDigest": _hex(proof.get("codecMappingDigest"), "codecMappingDigest"),
        "codecMappingCount": _strict_int(proof.get("codecMappingCount"), "codecMappingCount", 1, 2048),
        "excludedBeforeDigest": _hex(proof.get("excludedBeforeDigest"), "excludedBeforeDigest"),
        "excludedAfterDigest": _hex(proof.get("excludedAfterDigest"), "excludedAfterDigest"),
        "receiptDigest": _hex(proof.get("receiptDigest"), "behavior proof receiptDigest"),
    }
    if result["excludedBeforeDigest"] != result["excludedAfterDigest"]:
        raise ParameterBitPackingError("Parameter bit-packing changed excluded behavior.")
    return result


def _preferences(value: Any) -> dict[str, Any]:
    preferences = _exact_dict(value, "preferences", _PREFERENCE_KEYS)
    if preferences.get("schema") != PREFERENCE_SCHEMA:
        raise ParameterBitPackingError("Parameter bit-packing preference schema is invalid.")
    compressor_present = preferences.get("compressorPresent")
    align_mobile_present = preferences.get("alignMobilePresent")
    align_mobile_value = preferences.get("alignMobileValue")
    if not isinstance(compressor_present, bool) or not isinstance(align_mobile_present, bool):
        raise ParameterBitPackingError("Parameter bit-packing preference presence is invalid.")
    if not isinstance(align_mobile_value, bool):
        raise ParameterBitPackingError("Parameter bit-packing mobile alignment preference is invalid.")
    compressor_value = _strict_int(preferences.get("compressorValue"), "compressorValue", 0, 0)
    expected_mode = "explicit-automatic" if compressor_present else "missing-default-automatic"
    if preferences.get("compressorMode") != expected_mode or preferences.get("readOnly") is not True:
        raise ParameterBitPackingError("Parameter bit-packing preference receipt is not read-only automatic mode.")
    if preferences.get("buildTarget") != DESKTOP_BUILD_TARGET:
        raise ParameterBitPackingError("Parameter bit-packing requires the current desktop build target.")
    if (
        preferences.get("platformScope") != PLATFORM_SCOPE
        or preferences.get("crossPlatformEquivalent") is not False
        or preferences.get("localAppDataAccessed") is not False
    ):
        raise ParameterBitPackingError("Parameter bit-packing preference scope is invalid.")
    return {
        "schema": PREFERENCE_SCHEMA,
        "compressorPresent": compressor_present,
        "compressorValue": compressor_value,
        "compressorMode": expected_mode,
        "alignMobilePresent": align_mobile_present,
        "alignMobileValue": align_mobile_value,
        "readOnly": True,
        "buildTarget": DESKTOP_BUILD_TARGET,
        "platformScope": PLATFORM_SCOPE,
        "crossPlatformEquivalent": False,
        "localAppDataAccessed": False,
    }


def _platform_proof(value: Any) -> dict[str, Any]:
    proof = _exact_dict(value, "platform proof", _PLATFORM_PROOF_KEYS)
    if (
        proof.get("buildTarget") != DESKTOP_BUILD_TARGET
        or proof.get("scope") != PLATFORM_SCOPE
        or proof.get("crossPlatformEquivalent") is not False
        or proof.get("localAppDataAccessed") is not False
    ):
        raise ParameterBitPackingError("Parameter bit-packing platform proof is invalid.")
    return {
        "buildTarget": DESKTOP_BUILD_TARGET,
        "scope": PLATFORM_SCOPE,
        "crossPlatformEquivalent": False,
        "localAppDataAccessed": False,
    }


def _asset_manifest(
    value: Any,
    *,
    label: str,
    expected_root: str,
    expected_prefab: str,
    expect_no_temporary_references: bool,
) -> dict[str, Any]:
    manifest = _exact_dict(value, label, _ASSET_MANIFEST_KEYS)
    if manifest.get("schema") != OUTPUT_MANIFEST_SCHEMA:
        raise ParameterBitPackingError(f"{label} schema is invalid.")
    if manifest.get("rootPath") != expected_root or manifest.get("prefabPath") != expected_prefab:
        raise ParameterBitPackingError(f"{label} target is invalid.")
    result = {
        "schema": OUTPUT_MANIFEST_SCHEMA,
        "rootPath": expected_root,
        "prefabPath": expected_prefab,
        "entryCount": _strict_int(manifest.get("entryCount"), f"{label} entryCount", 4, 100000),
        "byteCount": _strict_int(manifest.get("byteCount"), f"{label} byteCount", 1, 2**63 - 1),
        "contentDigest": _hex(manifest.get("contentDigest"), f"{label} contentDigest"),
        "handleEvidenceDigest": _hex(
            manifest.get("handleEvidenceDigest"), f"{label} handleEvidenceDigest"
        ),
        "guidMapDigest": _hex(manifest.get("guidMapDigest"), f"{label} guidMapDigest"),
        "dependencyGuidDigest": _hex(
            manifest.get("dependencyGuidDigest"), f"{label} dependencyGuidDigest"
        ),
        "referenceClosureDigest": _hex(
            manifest.get("referenceClosureDigest"), f"{label} referenceClosureDigest"
        ),
        "noTemporaryReferences": expect_no_temporary_references,
        "reparseFree": True,
        "singleLink": True,
        "handleHashed": True,
        "finalEnumerationVerified": True,
    }
    for key, expected in (
        ("noTemporaryReferences", expect_no_temporary_references),
        ("reparseFree", True),
        ("singleLink", True),
        ("handleHashed", True),
        ("finalEnumerationVerified", True),
    ):
        if manifest.get(key) is not expected:
            raise ParameterBitPackingError(f"{label} {key} is invalid.")
    return result


def _excluded(value: Any, *, require_canonical: bool = False) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        raise ParameterBitPackingError("excludedParameters must be a list.")
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in value:
        item = _exact_dict(raw, "excluded parameter", _EXCLUDED_PARAMETER_KEYS)
        name = _parameter_name(item.get("name"))
        if name in seen:
            raise ParameterBitPackingError("excludedParameters contains duplicate names.")
        seen.add(name)
        parameter_type = str(item.get("type") or "")
        if parameter_type not in _PARAMETER_TYPES:
            raise ParameterBitPackingError("Excluded parameter type is invalid.")
        synced = item.get("networkSynced")
        if not isinstance(synced, bool):
            raise ParameterBitPackingError("Excluded parameter networkSynced is invalid.")
        reasons_raw = item.get("reasons")
        if not isinstance(reasons_raw, list) or not reasons_raw:
            raise ParameterBitPackingError("Excluded parameter reasons are required.")
        raw_reasons = [str(reason) for reason in reasons_raw]
        reasons = sorted(set(raw_reasons))
        if len(reasons) != len(reasons_raw) or not set(reasons).issubset(_ALLOWED_EXCLUSION_REASONS):
            raise ParameterBitPackingError("Excluded parameter reasons are invalid.")
        if require_canonical and raw_reasons != reasons:
            raise ParameterBitPackingError("Excluded parameter reasons are not canonical.")
        result.append(
            {
                "name": name,
                "type": parameter_type,
                "networkSynced": synced,
                "reasons": reasons,
                "stateDigest": _hex(item.get("stateDigest"), "excluded stateDigest"),
            }
        )
    canonical = sorted(result, key=lambda item: item["name"])
    if require_canonical and result != canonical:
        raise ParameterBitPackingError("excludedParameters is not canonical.")
    result = canonical
    return result


def _sorted_names(
    value: Any,
    label: str,
    *,
    require_canonical: bool = False,
) -> list[str]:
    if not isinstance(value, list):
        raise ParameterBitPackingError(f"{label} must be a list.")
    raw_names = [_parameter_name(item) for item in value]
    names = sorted(raw_names)
    if len(names) != len(set(names)):
        raise ParameterBitPackingError(f"{label} contains duplicates.")
    if require_canonical and raw_names != names:
        raise ParameterBitPackingError(f"{label} is not canonical.")
    return names


def _dict(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ParameterBitPackingError(f"{label} must be an object.")
    return value


def _exact_dict(
    value: Any,
    label: str,
    expected_keys: frozenset[str],
    *,
    optional_keys: frozenset[str] | set[str] = frozenset(),
) -> dict[str, Any]:
    result = _dict(value, label)
    actual = set(result)
    if not expected_keys <= actual <= expected_keys | optional_keys:
        raise ParameterBitPackingError(f"{label} fields are invalid.")
    return result


def _project_path(value: Any) -> str:
    raw = _bounded_string(value, "projectPath", 3, 1024)
    if not _WINDOWS_ABSOLUTE.match(raw):
        raise ParameterBitPackingError("projectPath must be an absolute Windows path.")
    return str(Path(raw).resolve())


def _asset_path(value: Any, *, suffix: str, required_prefix: str = "Assets/") -> str:
    raw = _bounded_string(value, "asset path", 8, 512).replace("\\", "/")
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts or not raw.startswith(required_prefix) or not raw.endswith(suffix):
        raise ParameterBitPackingError("Asset path is outside the approved project root.")
    return path.as_posix()


def _scene_object_path(value: Any) -> str:
    raw = _bounded_string(value, "scene object path", 1, 512).replace("\\", "/")
    parts = raw.split("/")
    if any(not part or part in {".", ".."} or not _OBJECT_NAME.fullmatch(part) for part in parts):
        raise ParameterBitPackingError("Scene object path is invalid.")
    return "/".join(parts)


def _object_name(value: Any) -> str:
    raw = _bounded_string(value, "object name", 1, 80).strip()
    stem = raw.split(".", 1)[0].casefold()
    if (
        not _OBJECT_NAME.fullmatch(raw)
        or raw in {".", ".."}
        or raw.endswith((".", " "))
        or stem in _WINDOWS_RESERVED_STEMS
    ):
        raise ParameterBitPackingError("Object name is invalid.")
    return raw


def _output_prefab_path(clone_name: str) -> str:
    safe_name = _object_name(clone_name)
    return f"{OUTPUT_KIND_ROOT}/{safe_name}/{safe_name}.prefab"


def _parameter_name(value: Any) -> str:
    raw = _bounded_string(value, "parameter name", 1, 128)
    if not _PARAMETER_NAME.fullmatch(raw):
        raise ParameterBitPackingError("Parameter name is invalid.")
    return raw


def _bounded_string(value: Any, label: str, minimum: int, maximum: int) -> str:
    if not isinstance(value, str):
        raise ParameterBitPackingError(f"{label} must be text.")
    text = value.strip()
    if not minimum <= len(text) <= maximum:
        raise ParameterBitPackingError(f"{label} length is invalid.")
    return text


def _strict_int(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise ParameterBitPackingError(f"{label} is invalid.")
    return value


def _hex(value: Any, label: str, pattern: re.Pattern[str] = _DIGEST) -> str:
    if not isinstance(value, str):
        raise ParameterBitPackingError(f"{label} must be hexadecimal text.")
    lowered = value.strip().lower()
    if not pattern.fullmatch(lowered):
        raise ParameterBitPackingError(f"{label} is invalid.")
    return lowered
