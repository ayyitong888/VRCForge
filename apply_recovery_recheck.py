"""Read-only observations and explicit evidence for Unity write recovery."""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from pathlib import PurePosixPath
from typing import Any

_GUID = re.compile(r"[0-9a-f]{32}\Z")
_HASH = re.compile(r"[0-9a-f]{64}\Z")
_SCENE_SAVE_TOOLS = {"vrc_scene_save", "vrc_save_new_scene", "vrc_save_current_scene"}
_SCENE_SAVE_SCHEMAS = {"vrcforge.scene_asset_save.v1", "vrcforge.current_scene_save.v1", "vrcforge.scene_save.v1"}


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _guid(value: object) -> str:
    return value if isinstance(value, str) and _GUID.fullmatch(value) else ""


def _asset_path(value: object) -> str:
    if not isinstance(value, str) or "\\" in value or not value.startswith(("Assets/", "Packages/")):
        return ""
    parts = value.split("/")
    return value if all(part not in {"", ".", ".."} for part in parts) else ""


def _scene_save_tool(target_tool: str, arguments: Mapping[str, Any]) -> bool:
    tool = str(arguments.get("toolName") or arguments.get("tool_name") or target_tool).replace("vrcforge_", "vrc_", 1)
    return tool in _SCENE_SAVE_TOOLS


def _scene_path(value: object) -> str:
    path = _asset_path(value)
    return path if path.startswith("Assets/") and PurePosixPath(path).suffix.casefold() == ".unity" else ""


def scene_save_target_path(target_tool: str, arguments: Mapping[str, Any]) -> str:
    if not _scene_save_tool(target_tool, arguments):
        return ""
    if arguments.get("action") == "save_as":
        return _scene_path(arguments.get("destinationScenePath"))
    return _scene_path(arguments.get("scenePath") or arguments.get("scene_path"))


def scene_save_asset_guids(target_tool: str, arguments: Mapping[str, Any]) -> list[str] | None:
    if not _scene_save_tool(target_tool, arguments):
        return None
    values = arguments.get("targetAssetGuids")
    if not isinstance(values, list) or any(not _guid(value) for value in values):
        return None
    return list(dict.fromkeys(values))


def scene_save_receipt(value: object) -> dict[str, str] | None:
    receipt = _mapping(value)
    if receipt.get("schema") not in _SCENE_SAVE_SCHEMAS:
        return None
    readback = _mapping(receipt.get("readback"))
    scene_saved = receipt.get("sceneSaved")
    if scene_saved is False or (scene_saved is not True and receipt.get("saved") is not True
                                and not (receipt.get("commitState") == "committed" and readback.get("guid"))):
        return None
    path = _scene_path(readback.get("path") or receipt.get("scenePath"))
    guid = _guid(receipt.get("sceneGuid") or readback.get("guid"))
    if not path or not guid:
        return None
    result = {"path": path, "guid": guid}
    for key, candidates in {
        "fileIdentity": (receipt.get("sceneFileIdentity"), receipt.get("sceneFileIdentityAfter"), readback.get("fileIdentity")),
        "metaIdentity": (receipt.get("sceneMetaIdentity"), receipt.get("sceneMetaIdentityAfter"), readback.get("metaIdentity")),
        "sha256": (receipt.get("sceneFileDigestAfter"), readback.get("fileDigest")),
        "metaSha256": (receipt.get("sceneMetaDigestAfter"), readback.get("metaDigest")),
    }.items():
        value = next((item for item in candidates if isinstance(item, str) and _HASH.fullmatch(item)), "")
        if value:
            result[key] = value
    return result


def is_scene_save_recovery(recovery: Mapping[str, Any]) -> bool:
    hint = _mapping(recovery.get("readbackHint"))
    summary = _mapping(recovery.get("resultSummary"))
    return (
        _scene_save_tool(str(recovery.get("targetTool") or ""), hint)
        or "sceneSavePath" in hint or "sceneSaveAssetGuids" in hint
        or summary.get("schema") in _SCENE_SAVE_SCHEMAS
    )


def observe_scene_save_recovery(
    recovery: Mapping[str, Any], *, read_scene: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Observe the exact saved scene only. Current state cannot prove a prior write."""
    summary = _mapping(recovery.get("resultSummary"))
    receipt = _mapping(recovery.get("sceneSaveEvidence"))
    readback = _mapping(summary.get("readback"))
    hint = _mapping(recovery.get("readbackHint"))
    path = _scene_path(receipt.get("path") or readback.get("path") or readback.get("scenePath"))
    if not path:
        path = _scene_path(hint.get("sceneSavePath")) or scene_save_target_path(str(recovery.get("targetTool") or ""), hint)
    if not path:
        path = _scene_path(summary.get("scenePath"))
    if not path:
        return {"status": "unavailable", "reason": "The recovery has no recorded saved scene path."}
    expected_guid = _guid(receipt.get("guid") or summary.get("sceneGuid") or readback.get("guid") or readback.get("sceneGuid"))
    saved = (bool(receipt) or summary.get("saved") is True or summary.get("sceneSaved") is True
             or recovery.get("sceneSaved") is True or recovery.get("sceneVerified") is True)
    try:
        state = read_scene(path)
    except Exception:  # A disconnected or older Core cannot observe this scene.
        return {"status": "unavailable", "reason": "Unity could not read the recorded scene state."}
    if _scene_path(state.get("path")) != path or not isinstance(state.get("loaded"), bool):
        return {"status": "unavailable", "reason": "Unity did not return the recorded scene state."}
    observed = {key: state[key] for key in ("path", "guid", "loaded", "dirty", "diskReadable", "diskGuid", "diskMissing") if key in state}
    if state.get("diskMissing") is True:
        return {
            "status": "failed" if saved else "unverified",
            "reason": ("The previously saved scene or its metadata is missing from disk." if saved
                       else "The scene or its metadata is absent, and the prior write outcome is unconfirmed."),
            "readback": observed,
        }
    if state.get("diskReadable") is not True:
        return {"status": "unavailable", "reason": "The recorded scene or its metadata could not be read from disk.", "readback": observed}
    disk_guid = _guid(state.get("diskGuid"))
    if saved and disk_guid and expected_guid and disk_guid != expected_guid:
        return {"status": "failed", "reason": "The recorded scene path now points to a different scene GUID.", "readback": observed}
    if not disk_guid or disk_guid != _guid(state.get("guid")):
        reason = "Unity and disk did not report the same scene identity."
    elif state["loaded"] is not True:
        reason = "The recorded scene is readable on disk and is not currently loaded in Unity."
    elif state.get("dirty") is True:
        reason = "The recorded scene is readable on disk and currently has unsaved edits in Unity."
    elif state.get("dirty") is not False:
        reason = "The recorded scene is readable on disk; its Unity dirty state could not be confirmed."
    else:
        reason = "The recorded scene is readable and clean in Unity; this does not verify the earlier save or its asset targets."
    return {"status": "unverified", "reason": reason, "readback": observed}


def _observe_asset(
    read_asset: Callable[[dict[str, Any]], dict[str, Any]], project: str,
    *, path: str = "", guid: str = "", expected: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {**({"path": path} if path else {}), **({"guid": guid} if guid else {}), "verified": False}
    try:
        asset = read_asset({"projectPath": project, "includeRecoveryEvidence": True,
                            **({"assetPath": path} if path else {"guid": guid})})
    except Exception as exc:  # Read other targets even if Unity cannot observe this one.
        return {**row, "unavailable": True, "reason": str(exc)[:1000] or "Unity readback was unavailable."}
    resolved_path = _asset_path(asset.get("assetPath"))
    resolved_guid = _guid(asset.get("guid"))
    disk = _mapping(asset.get("recoveryEvidence"))
    if asset.get("ok") is not True or not resolved_path or not resolved_guid:
        return {**row, "unavailable": True, "reason": "Unity did not return the exact asset identity."}
    if (path and path != resolved_path) or (guid and guid != resolved_guid):
        return {**row, "reason": "Unity returned a different asset identity."}
    row.update(path=resolved_path, guid=resolved_guid)
    for key in ("diskReadable", "dirty", "bytes", "diskGuid", "sha256", "metaSha256", "fileIdentity", "metaIdentity"):
        if key in disk:
            row[key] = disk[key]
    if (disk.get("diskReadable") is not True or disk.get("diskGuid") != resolved_guid
            or not all(isinstance(disk.get(key), str) and _HASH.fullmatch(disk[key]) for key in ("sha256", "metaSha256"))):
        return {**row, "reason": str(disk.get("error") or "Unity and disk identity could not both be confirmed.")[:1000]}
    if disk.get("dirty") is not False:
        return {**row, "reason": "Unity reports unsaved state or could not confirm that the asset is clean."}
    if expected and any(disk.get(key) != value for key, value in expected.items() if key not in {"path", "guid"}):
        return {**row, "reason": "The current file or its metadata differs from the recorded evidence."}
    row["verified"] = True
    return row


def probe_recovery_recheck(
    recovery: dict[str, Any],
    *,
    read_asset: Callable[[dict[str, Any]], dict[str, Any]],
    read_archive: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    project = str(recovery.get("projectRoot") or "")
    scene = _mapping(recovery.get("sceneSaveEvidence")) or scene_save_receipt(recovery.get("resultSummary"))
    if scene:
        targets = [_observe_asset(read_asset, project, path=scene["path"], guid=scene["guid"], expected=scene)]
        approved = _mapping(recovery.get("readbackHint")).get("sceneSaveAssetGuids")
        if not isinstance(approved, list) or any(not _guid(value) for value in approved):
            targets.extend(_observe_asset(read_asset, project, path=path)
                           for path in dict.fromkeys(map(_asset_path, recovery.get("unverifiedTargets") or [])) if path)
            return {"status": "unverified", "reason": "The original approved asset list is missing. These observations cannot verify every target.",
                    "evidence": {"basis": "scene_save_receipt", "targets": targets, "scopeComplete": False}}
        targets.extend(_observe_asset(read_asset, project, guid=guid) for guid in dict.fromkeys(approved) if guid != scene["guid"])
        covered = {row.get("path") for row in targets}
        expected_targets = dict.fromkeys([*(recovery.get("affectedTargets") or []), *(recovery.get("unverifiedTargets") or [])])
        missing = [path for path in expected_targets if path not in covered]
        return _result("scene_save_receipt", targets, missing)

    paths = [*(recovery.get("affectedTargets") or []), *(recovery.get("unverifiedTargets") or [])]
    assets = list(dict.fromkeys(map(_asset_path, paths)))
    if not assets or "" in assets or not recovery.get("checkpointId"):
        return {"status": "unverified", "reason": "No complete saved-asset scope or comparable write evidence was recorded."}
    archive = read_archive({"checkpointId": recovery["checkpointId"], "projectRoot": project})
    digests = _mapping(archive.get("archivedDigests"))
    if archive.get("ok") is not True or archive.get("checkpointId") != recovery["checkpointId"] or not digests:
        return {"status": "unverified", "reason": "The checkpoint does not contain a comparable baseline for every target."}
    scope = sorted({asset for asset in digests if _asset_path(asset) and not asset.endswith(".meta")})
    if (not set(assets).issubset(scope)
            or {member for asset in scope for member in (asset, asset + ".meta")} != set(digests)):
        return {"status": "unverified", "reason": "The checkpoint does not contain a comparable baseline for every target."}
    targets = [_observe_asset(read_asset, project, path=asset,
                              expected={"sha256": digests[asset], "metaSha256": digests[asset + ".meta"]})
               for asset in scope]
    result = _result("checkpoint_baseline", targets)
    result["evidence"]["checkpointId"] = recovery["checkpointId"]
    return result


def _result(basis: str, targets: list[dict[str, Any]], missing: list[str] | None = None) -> dict[str, Any]:
    failed = next((row for row in targets if not row["verified"]), None)
    evidence = {"basis": basis, "targets": targets, "scopeComplete": not missing}
    if failed and all(row.get("unavailable") is True for row in targets):
        return {"status": "unavailable", "reason": failed["reason"], "evidence": evidence}
    if missing:
        evidence["uncoveredTargets"] = missing
        return {"status": "unverified", "reason": "Readback did not cover every recorded target.", "evidence": evidence}
    if failed:
        return {"status": "unverified", "reason": failed["reason"], "evidence": evidence}
    reason = ("Every target matched the recorded checkpoint on disk and was clean in Unity."
              if basis == "checkpoint_baseline" else "The saved scene and all approved assets were read back from disk and verified in Unity.")
    return {"status": "verified", "reason": reason, "evidence": evidence}
