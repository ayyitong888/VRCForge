"""Bind one Unity asset move and its exact file checkpoint footprint."""

from __future__ import annotations

import os
import hashlib
from pathlib import Path, PurePosixPath
import re
import stat
from typing import Any

from checkpoint_asset_footprint import MAX_PATHS, validate_asset_footprint


TOOL_NAME = "vrc_move_asset"
GATEWAY_TOOL = "vrcforge_move_asset"
RESULT_SCHEMA = "vrcforge.asset_move.v1"
_GUID = re.compile(r"[0-9a-fA-F]{32}")
MOVE_INPUT_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["projectPath", "sourceAssetPath", "destinationAssetPath"],
    "properties": {
        "projectPath": {"type": "string", "minLength": 1},
        "sourceAssetPath": {"type": "string", "pattern": "^Assets/.+", "description": "Exact existing Unity asset or folder."},
        "destinationAssetPath": {"type": "string", "pattern": "^Assets/.+", "description": "Exact unused target path whose parent already exists."},
        "expectedGuid": {"type": "string", "pattern": "^[0-9a-fA-F]{32}$", "description": "Optional known source GUID. VRCForge binds the verified GUID for apply."},
    },
}


class AssetMoveError(ValueError):
    pass


def _asset_path(value: Any) -> str:
    if (not isinstance(value, str) or not value.startswith("Assets/") or value.lower().endswith(".meta")
            or "\\" in value or ":" in value or PurePosixPath(value).as_posix() != value
            or any(part in {".", ".."} or part.endswith((".", " ")) for part in value.split("/"))):
        raise AssetMoveError("Move paths must be exact project-relative paths under Assets/.")
    return value


def build_preview_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    source = _asset_path(arguments.get("sourceAssetPath"))
    destination = _asset_path(arguments.get("destinationAssetPath"))
    if destination.casefold() == source.casefold() or destination.casefold().startswith(source.casefold() + "/"):
        raise AssetMoveError("The destination cannot be the source or its descendant.")
    result: dict[str, Any] = {"sourceAssetPath": source, "destinationAssetPath": destination, "preview": True}
    expected = arguments.get("expectedGuid")
    if expected:
        if not isinstance(expected, str) or not _GUID.fullmatch(expected):
            raise AssetMoveError("expectedGuid must be an exact Unity GUID.")
        result["expectedGuid"] = expected.lower()
    return result


def build_wrapper_arguments(params: dict[str, Any]) -> dict[str, Any]:
    arguments = build_preview_arguments(params)
    outer = {key: value for key, value in params.items()
             if key not in {"sourceAssetPath", "destinationAssetPath", "expectedGuid", "preview", "toolName", "tool_name"}}
    return {**outer, "toolName": TOOL_NAME, "arguments": arguments}


def _verify_identity(arguments: dict[str, Any], result: Any) -> dict[str, Any]:
    if (not isinstance(result, dict) or result.get("schema") != RESULT_SCHEMA or result.get("verified") is not True
            or any(result.get(name) != arguments.get(name) for name in ("sourceAssetPath", "destinationAssetPath"))
            or type(result.get("isFolder")) is not bool
            or not isinstance(result.get("guid"), str) or not _GUID.fullmatch(result["guid"])):
        raise AssetMoveError("Unity did not verify this exact asset move and its GUID.")
    if arguments.get("expectedGuid") and result["guid"].lower() != arguments["expectedGuid"].lower():
        raise AssetMoveError("The moving asset GUID differs from the authorized source.")
    return result


def bind_preview(wrapper: dict[str, Any], result: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    arguments = build_preview_arguments(wrapper["arguments"])
    result = _verify_identity(arguments, result)
    if result.get("preview") is not True or result.get("mutationStarted") is not False:
        raise AssetMoveError("Unity did not return a read-only move preview.")
    approved = {**arguments, "expectedGuid": result["guid"].lower(), "preview": False,
                "expectedProjectPath": wrapper["projectPath"]}
    return {**wrapper, "arguments": approved, "assetMoveFolder": result["isFolder"]}, {
        **result, "projectPath": wrapper["projectPath"],
    }


def validate_apply(arguments: dict[str, Any], result: Any) -> dict[str, Any]:
    result = _verify_identity(arguments, result)
    if result.get("preview") is not False or result.get("commitState") != "committed" or result.get("committed") is not True:
        raise AssetMoveError("Unity did not verify the committed move.")
    return result


def _check_path(project: Path, relative: str) -> Path:
    """Reject linked move roots, metadata and descendants, including dangling links."""
    path = project
    for component in PurePosixPath(relative).parts:
        path /= component
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise AssetMoveError(f"A move checkpoint cannot cover a link: {relative}")
    return project.joinpath(*PurePosixPath(relative).parts)


def _inventory(project: Path, name: str, *, folder: bool) -> tuple[list[str], list[str]]:
    root = _check_path(project, name)
    meta = _check_path(project, name + ".meta")
    if not meta.is_file() or not (root.is_dir() if folder else root.is_file()):
        raise AssetMoveError("The asset and its metadata must exist with the type verified by Unity.")
    if not folder:
        return [name, name + ".meta"], []

    files, directories = [name + ".meta"], [name]
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                rel = path.relative_to(project).as_posix()
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise AssetMoveError(f"A move checkpoint cannot cover a link: {rel}")
                if stat.S_ISDIR(info.st_mode):
                    directories.append(rel)
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode):
                    files.append(rel)
                else:
                    raise AssetMoveError(f"A move checkpoint cannot cover a special file: {rel}")
                if 2 * (len(files) + len(directories)) > MAX_PATHS:
                    raise AssetMoveError("The asset move exceeds the exact checkpoint path limit.")
    return sorted(files), sorted(directories)


def prepare_asset_move_checkpoint(project: Path, wrapper: dict[str, Any], *, prepare) -> dict[str, Any]:
    try:
        arguments = build_preview_arguments(wrapper["arguments"])
        source, destination = arguments["sourceAssetPath"], arguments["destinationAssetPath"]
        folder = wrapper.get("assetMoveFolder")
        if (Path(wrapper["projectPath"]).resolve() != project or type(folder) is not bool
                or not arguments.get("expectedGuid") or wrapper["arguments"].get("preview") is not False):
            raise AssetMoveError("The approved asset move preflight is missing or belongs to another project.")
        target = _check_path(project, destination)
        if not target.parent.is_dir() or os.path.lexists(target) or os.path.lexists(_check_path(project, destination + ".meta")):
            raise AssetMoveError("The move destination or its metadata appeared, or its parent is unavailable.")
        files, directories = _inventory(project, source, folder=folder)
        original_meta = _check_path(project, source + ".meta")
        with original_meta.open(encoding="utf-8-sig") as stream:
            guid = next((line.partition(":")[2].strip() for line in stream if line.startswith("guid:")), "")
        if guid.lower() != arguments["expectedGuid"]:
            raise AssetMoveError("The move source GUID changed since preview.")
        footprint = {
            "schema": "vrcforge.asset_checkpoint_footprint.v1",
            "archiveFiles": files,
            "archiveAbsentFiles": [destination + name[len(source):] for name in files],
            "archiveAbsentDirectories": [destination + name[len(source):] for name in directories],
            "assetMove": {"source": source, "destination": destination, "sourceDirectories": directories},
        }
        validate_asset_footprint(project, {**footprint, "assetFootprint": footprint}, preparing=True)
    except (KeyError, TypeError, ValueError, RuntimeError, OSError) as exc:
        return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved", "error": str(exc),
                "mutationStarted": False, "saved": False}
    result = prepare(project, checkpoint_files=[*files, *footprint["archiveAbsentFiles"]])
    if result.get("ok") is not True:
        return result
    return {**result, "assetFootprint": footprint, "archiveScopeReason": "verified_asset_move_source_and_destination"}


def verify_move_checkpoint_after_state(project: Path, record: dict[str, Any]) -> list[Path]:
    """Protect both sides from overwriting or stripping metadata from later edits."""
    footprint = record["assetFootprint"]
    move = footprint["assetMove"]
    source, destination = _asset_path(move["source"]), _asset_path(move["destination"])
    source_directories = move["sourceDirectories"]
    if (not isinstance(source_directories, list)
            or [destination + name[len(source):] for name in source_directories] != footprint["archiveAbsentDirectories"]
            or any(_asset_path(name) != source and not name.startswith(source + "/") for name in source_directories)):
        raise AssetMoveError("The move checkpoint directory manifest is invalid.")
    source_path = _check_path(project, source)
    if (not source_path.parent.is_dir() or os.path.lexists(source_path)
            or os.path.lexists(_check_path(project, source + ".meta"))):
        raise AssetMoveError("The original asset path or metadata changed after the move.")
    files, directories = _inventory(project, destination, folder=bool(source_directories))
    if set(files) != set(footprint["archiveAbsentFiles"]) or set(directories) != set(footprint["archiveAbsentDirectories"]):
        raise AssetMoveError("The destination tree changed after the move; preserving its current files.")
    return sorted((project.joinpath(*PurePosixPath(name).parts) for name in source_directories),
                  key=lambda path: len(path.parts))


def expected_move_destination_state(record: dict[str, Any], archive, members: dict) -> dict[str, str]:
    """A result lost after MoveAsset can only be undone if the exact archived bytes moved."""
    footprint = record["assetFootprint"]
    source = footprint["assetMove"]["source"]
    destination = footprint["assetMove"]["destination"]
    expected = {}
    for name, member in members.items():
        if name not in {source, source + ".meta"} and not name.startswith(source + "/"):
            raise AssetMoveError("The move checkpoint contains an unrelated original file.")
        digest = hashlib.sha256()
        with archive.open(member) as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        expected[destination + name[len(source):]] = digest.hexdigest()
    if set(expected) != set(footprint["archiveAbsentFiles"]):
        raise AssetMoveError("The move checkpoint does not match both exact file trees.")
    return expected
