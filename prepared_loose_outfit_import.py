"""Approval-bound loose outfit file-copy primitive.

This module has no Unity or dashboard dependency.  It captures the exact
source manifest and exact absent project targets at approval time, then only
creates those files with ``xb`` at execution.  Failure cleanup is restricted
to outputs created by this call.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from prepared_file_imports import (
    capture_directory,
    capture_file_identity,
    capture_regular_file,
    cleanup_owned_import,
    copy_approved_file_create_new,
    verify_directory,
)


DEFAULT_MAX_FILES = 5_000
DEFAULT_MAX_TOTAL_BYTES = 512 * 1024 * 1024


def loose_outfit_target_folder(value: str) -> PurePosixPath:
    folder = PurePosixPath(value.replace("\\", "/").strip().removeprefix("/"))
    if folder.is_absolute() or len(folder.parts) < 2 or folder.parts[0] != "Assets" or ".." in folder.parts:
        raise ValueError("Loose outfit targetFolder must name a folder under Assets/.")
    return folder


def _walk_regular_files(root: Path, _seen_dirs: set[tuple[int, int]] | None = None) -> Iterable[Path]:
    """Walk source files, following directory symlinks/junctions with cycle protection."""
    capture_directory(root, label="Loose outfit source root")
    if _seen_dirs is None:
        root_stat = os.stat(root)
        _seen_dirs = {(root_stat.st_dev, root_stat.st_ino)}
    with os.scandir(root) as entries:
        for entry in sorted(entries, key=lambda item: item.name.lower()):
            path = Path(entry.path)
            if entry.is_dir(follow_symlinks=True):
                capture_directory(path, label="Loose outfit source directory")
                dir_stat = os.stat(path)
                key = (dir_stat.st_dev, dir_stat.st_ino)
                if key in _seen_dirs:
                    continue
                _seen_dirs.add(key)
                yield from _walk_regular_files(path, _seen_dirs)
            elif entry.is_file(follow_symlinks=True):
                yield path
            else:
                raise ValueError(f"Loose outfit source contains a non-regular entry: {path}")


def loose_outfit_files(root: Path) -> list[tuple[Path, str]]:
    return sorted(
        ((path, path.relative_to(root).as_posix()) for path in _walk_regular_files(root)),
        key=lambda item: item[1].lower(),
    )


def loose_outfit_file_receipt(
    copied: list[str], not_imported: list[dict[str, str]],
) -> dict[str, Any]:
    unity_actions = {".cs": "compile", ".dll": "load"}
    code = [
        {"assetPath": path, "unityAction": unity_actions[Path(path).suffix.casefold()]}
        for path in copied
        if Path(path).suffix.casefold() in unity_actions
    ]
    return {
        "copiedFiles": copied,
        "copiedFileCount": len(copied),
        "notImportedFiles": not_imported,
        "unityCodeFiles": code,
        "unityCodeNote": (
            "Unity compiles C# scripts and loads compatible DLLs according to their importer settings." if code else ""
        ),
    }


def prepare_loose_outfit_import(
    *,
    source_root: Path,
    project_root: Path,
    target_folder: str,
    single_file: bool = False,
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
) -> dict[str, Any]:
    source = Path(os.path.abspath(source_root.expanduser()))
    project = Path(os.path.abspath(project_root.expanduser()))
    if max_files < 1 or max_total_bytes < 1:
        raise ValueError("Loose outfit import limits must be positive.")
    normalized_folder = loose_outfit_target_folder(target_folder)
    source_identity = capture_directory(source.parent if single_file else source, label="Loose outfit source root")
    project_identity = capture_directory(project, label="Unity project")
    assets_identity = capture_directory(project / "Assets", label="Unity Assets")
    selected = [(source, source.name)] if single_file else loose_outfit_files(source)
    if not selected:
        raise ValueError("Loose outfit import source folder has no files.")
    if len(selected) > max_files:
        raise ValueError("Loose outfit import exceeds the file-count limit.")
    total_size = 0
    files: list[dict[str, Any]] = []
    seen_targets: set[str] = set()
    from prepared_file_imports import prepare_project_asset_target  # narrow dependency at plan time
    for path, relative in selected:
        if single_file:
            identity, digest = capture_regular_file(path, label="Loose outfit source")
        else:
            identity = capture_file_identity(path, label="Loose outfit source")
        total_size += int(identity["size"])
        if total_size > max_total_bytes:
            raise ValueError("Loose outfit import exceeds the total-size limit.")
        target_relative = (normalized_folder / PurePosixPath(relative)).as_posix()
        if target_relative.lower() in seen_targets:
            raise ValueError("Loose outfit import has duplicate target paths.")
        seen_targets.add(target_relative.lower())
        target = prepare_project_asset_target(project, normalized_folder.as_posix(), relative)
        item = {"relativePath": relative, "sourceIdentity": identity, "target": target}
        if single_file:
            item["sourceSha256"] = digest
        files.append(item)
    return {
        "schema": "vrcforge.prepared-loose-outfit-import.v1",
        "sourceRoot": source_identity,
        "project": project_identity,
        "assets": assets_identity,
        "targetFolder": normalized_folder.as_posix(),
        "maxFiles": max_files,
        "maxTotalBytes": max_total_bytes,
        "totalSize": total_size,
        "files": files,
    }


def execute_loose_outfit_import(plan: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(plan, dict) or plan.get("schema") != "vrcforge.prepared-loose-outfit-import.v1":
        raise ValueError("Prepared loose outfit import plan is invalid.")
    files = plan.get("files")
    if not isinstance(files, list) or not files or len(files) > int(plan.get("maxFiles") or 0):
        raise ValueError("Prepared loose outfit import file manifest is invalid.")
    created: list[tuple[Path, dict[str, Any]]] = []
    copied: list[str] = []
    owned_parent_relatives: set[str] = set()
    owned_parent_identities: dict[str, dict[str, Any]] = {}
    current_path = ""
    unavailable_sources: set[str] = set()
    added_sources: list[str] = []
    try:
        source_root = verify_directory(plan.get("sourceRoot") or {}, label="Loose outfit source root")
        project = verify_directory(plan.get("project") or {}, label="Unity project")
        verify_directory(plan.get("assets") or {}, label="Unity Assets")
        planned = [item["relativePath"] for item in files]
        live = planned if "sourceSha256" in files[0] else [
            relative for _path, relative in loose_outfit_files(source_root)
        ]
        if live != planned:
            planned_paths = set(planned)
            unavailable_sources = planned_paths.difference(live)
            added_sources = [path for path in live if path not in planned_paths]
            raise ValueError("Loose outfit import source manifest changed after approval.")
        for item in files:
            target_plan = item["target"]
            current_path = target_plan["targetRelativePath"]
            if "sourceSha256" in item:
                source, content = item["sourceIdentity"], item["sourceSha256"]
            else:
                source, content = capture_regular_file(source_root / item["relativePath"], label="Loose outfit source")
            target, _, ownership = copy_approved_file_create_new(
                source_identity=source,
                source_sha256=content,
                project_identity=target_plan["project"],
                assets_identity=target_plan["assets"],
                parent_identities=[
                    *target_plan["parentIdentities"],
                    *owned_parent_identities.values(),
                ],
                absent_parent_relative_paths=[
                    relative
                    for relative in target_plan["absentParentRelativePaths"]
                    if relative not in owned_parent_relatives
                ],
                target_relative_path=current_path,
            )
            created.append((target, ownership))
            for directory_identity in ownership.get("createdDirectories") or []:
                directory = Path(str(directory_identity.get("path") or ""))
                relative_directory = directory.relative_to(project).as_posix()
                owned_parent_relatives.add(relative_directory)
                owned_parent_identities[relative_directory] = directory_identity
            copied.append(current_path)
        # Later Unity validation can fail without undoing these completed copies.
        return {
            "ok": True, **loose_outfit_file_receipt(copied, []),
            "mutationStarted": True, "mutationApplied": True, "committed": True,
            "commitState": "complete", "commitStateKnown": True, "readbackVerified": True,
        }
    except Exception as exc:
        cleanup_errors: dict[str, str] = {}
        for target, ownership in reversed(created):
            error = cleanup_owned_import(target, ownership)
            if error:
                cleanup_errors[target.relative_to(project).as_posix()] = error
        if not isinstance(exc, (ValueError, OSError, RuntimeError)):
            raise
        error = str(exc)
        copied_set = set(copied)
        not_imported = []
        for item in files:
            path = item["target"]["targetRelativePath"]
            if path in cleanup_errors:
                reason = f"Copied, but cleanup did not confirm what remains: {cleanup_errors[path]}"
            elif path in copied_set:
                reason = "Copy was rolled back after the import stopped."
            elif item["relativePath"] in unavailable_sources:
                reason = "Source file is missing from the approved folder."
            elif path == current_path or not current_path:
                reason = error
            else:
                reason = f"Copy was not attempted after {current_path} failed."
            not_imported.append({"assetPath": path, "reason": reason})
        not_imported.extend({
            "assetPath": f"{plan['targetFolder']}/{path}",
            "reason": "Source file appeared after approval and was not approved for import.",
        } for path in added_sources)
        recovery_required = bool(cleanup_errors) or isinstance(exc, RuntimeError)
        return {
            "ok": False, "status": "partial", "commitState": "partial",
            **({"mutationStarted": True} if created else {}),
            "committed": None if recovery_required else False,
            "checkpointRecoveryRequired": recovery_required,
            "error": error,
            **loose_outfit_file_receipt([], not_imported),
        }
