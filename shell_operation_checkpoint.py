"""Disk evidence for one approved project Shell operation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import zipfile
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from agent_gateway import _path_is_link_like


SHELL_EXCLUDED_ROOTS = frozenset({".git", "Library", "Temp", "Logs", "obj"})
_EXCLUDED_KEYS = {name.casefold() for name in SHELL_EXCLUDED_ROOTS}
_MANIFEST = "manifest.json"
_DIRECTORIES = "directories.json"
_STEP_BEFORE = "step-before.json"
_HASH_RE = re.compile(r"[0-9a-f]{64}")
_is_reserved = getattr(os.path, "isreserved", lambda name: PureWindowsPath(name).is_reserved())


def shell_checkpoint_path(name: str, extra_excluded: str = "") -> bool:
    if not isinstance(name, str) or not name:
        return False
    parts = name.split("/")
    folded = name.casefold()
    return (
        parts[0].casefold() not in _EXCLUDED_KEYS
        and not (extra_excluded and (folded == extra_excluded.casefold() or folded.startswith(extra_excluded.casefold() + "/")))
        and all(part and part.casefold() != ".git" and not part.endswith((".", " ")) and not _is_reserved(part)
                and not any(ord(char) < 32 or char in '\\:<>"|?*' for char in part) for part in parts)
    )


def _entries(project: Path, extra_excluded: str):
    def read_error(exc: OSError):
        raise exc

    for directory, children, files in os.walk(project, followlinks=False, onerror=read_error):
        parent = Path(directory)
        children[:] = [name for name in children if shell_checkpoint_path((parent / name).relative_to(project).as_posix(), extra_excluded)
                       and not _path_is_link_like(parent / name)]
        for name in children:
            path = parent / name
            yield path.relative_to(project).as_posix(), path, True
        for name in files:
            path = parent / name
            relative = path.relative_to(project).as_posix()
            if shell_checkpoint_path(relative, extra_excluded) and not _path_is_link_like(path):
                yield relative, path, False


def _read_content(path: Path, out: BinaryIO | None = None) -> tuple[str, int]:
    before = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(before.st_mode) or _path_is_link_like(path):
        raise ValueError(f"Shell checkpoint path is not a regular file: {path.name}")
    digest = hashlib.sha256()
    count = 0
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            count += len(chunk)
            if out is not None:
                out.write(chunk)
    after = path.stat(follow_symlinks=False)
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
        after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
    ) or count != before.st_size:
        raise ValueError(f"File changed during checkpoint capture: {path.name}")
    return digest.hexdigest(), count


def write_shell_baseline(
    project: Path, archive_path: Path, extra_excluded: str,
    originals: Mapping[str, tuple[str, zipfile.ZipFile, zipfile.ZipInfo, str | None]] | None = None,
) -> tuple[int, int, dict[str, str]]:
    files = {}
    directories = []
    step_before = {}
    references = {}
    uncompressed = 0
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for name, path, is_directory in _entries(project, extra_excluded):
            if is_directory:
                directories.append(name)
                continue
            if originals is not None and name in originals:
                step_before[name] = _read_content(path)[0]
                continue
            with archive.open("before/" + name, "w", force_zip64=True) as destination:
                digest, size = _read_content(path, destination)
            files[name] = digest
            uncompressed += size
        for name, (checkpoint_id, source_archive, member, original) in (originals or {}).items():
            if not shell_checkpoint_path(name, extra_excluded):
                continue
            if original is None:
                digest = hashlib.sha256()
                with source_archive.open(member) as source:
                    while chunk := source.read(1024 * 1024):
                        digest.update(chunk)
                original = digest.hexdigest()
            if step_before.get(name) != original:
                step_before.setdefault(name, None)
            else:
                step_before.pop(name)
            files[name] = original
            references[name] = checkpoint_id
        archive.writestr(_MANIFEST, json.dumps(files, ensure_ascii=False, separators=(",", ":")))
        archive.writestr(_DIRECTORIES, json.dumps(directories, ensure_ascii=False, separators=(",", ":")))
        if step_before:
            archive.writestr(_STEP_BEFORE, json.dumps(step_before, ensure_ascii=False, separators=(",", ":")))
    return len(files), uncompressed, references


def read_shell_baseline(
    archive: zipfile.ZipFile, extra_excluded: str, references: Mapping[str, str] | None = None,
) -> dict[str, str]:
    files = json.loads(archive.read(_MANIFEST))
    if not isinstance(files, dict) or any(not shell_checkpoint_path(name, extra_excluded)
            or not isinstance(digest, str) or not _HASH_RE.fullmatch(digest) for name, digest in files.items()):
        raise ValueError("Shell checkpoint contains an invalid file manifest.")
    names = archive.namelist()
    references = references or {}
    if set(references) - files.keys():
        raise ValueError("Shell checkpoint references paths outside its baseline.")
    expected = {_MANIFEST, _DIRECTORIES, *("before/" + name for name in files if name not in references)}
    if _STEP_BEFORE in names:
        expected.add(_STEP_BEFORE)
    if len(names) != len(expected) or set(names) != expected:
        raise ValueError("Shell checkpoint manifest and archive contents differ.")
    return files


def _asset_group(name: str) -> str:
    if name.startswith("Assets/") and name.endswith(".meta"):
        return name[:-5]
    return name


def load_shell_baseline_state(
    archive: zipfile.ZipFile, extra_excluded: str, references: Mapping[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, str | None], set[str]]:
    before = read_shell_baseline(archive, extra_excluded, references)
    step_before = json.loads(archive.read(_STEP_BEFORE)) if _STEP_BEFORE in archive.NameToInfo else {}
    if not isinstance(step_before, dict) or any(
        name not in before or (digest is not None and (not isinstance(digest, str) or not _HASH_RE.fullmatch(digest)))
        for name, digest in step_before.items()
    ):
        raise ValueError("Shell checkpoint contains an invalid step baseline.")
    directories = json.loads(archive.read(_DIRECTORIES))
    if not isinstance(directories, list) or any(not shell_checkpoint_path(name, extra_excluded) for name in directories):
        raise ValueError("Shell checkpoint contains an invalid directory manifest.")
    return before, step_before, set(directories)


def shell_file_changes(
    project: Path, archive: zipfile.ZipFile, extra_excluded: str, references: Mapping[str, str] | None = None,
    *, baseline_state: tuple[dict[str, str], dict[str, str | None], set[str]] | None = None,
) -> tuple[dict, dict, dict]:
    before, step_before, before_directories = (
        baseline_state if baseline_state is not None
        else load_shell_baseline_state(archive, extra_excluded, references)
    )
    after_directories, after = set(), {}
    for name, path, is_directory in _entries(project, extra_excluded):
        if is_directory:
            after_directories.add(name)
        else:
            after[name] = _read_content(path)[0]
    names = set(before) | set(after)
    changed_directories = before_directories ^ after_directories
    immediate_groups = {
        _asset_group(name) for name in names
        if step_before.get(name, before.get(name)) != after.get(name)
    } | changed_directories
    immediate = {
        name: {"before": step_before.get(name, before.get(name)), "after": after.get(name)}
        for name in names if _asset_group(name) in immediate_groups
    }
    # Include unchanged Assets companions so later edits to either half protect
    # both the asset content and its Unity GUID during restore.
    return ({name: {"before": before.get(name), "after": after.get(name)}
             for name in sorted(immediate)},
            {name: name in before_directories for name in sorted(changed_directories)}, immediate)


def orphaned_shell_meta(changes: dict, directories: dict) -> list[str]:
    departed = {name for name, state in changes.items() if state["before"] and state["after"] is None}
    departed.update(name for name, existed in directories.items() if existed)
    return [name + ".meta" for name in sorted(departed) if name.startswith("Assets/")
            and not name.endswith(".meta") and (changes.get(name + ".meta") or {}).get("after")]


def shell_current_file(project: Path, name: str) -> tuple[Path, str | None]:
    target = project
    parts = name.split("/")
    for index, part in enumerate(parts):
        target /= part
        try:
            details = target.lstat()
        except FileNotFoundError:
            return project.joinpath(*parts), None
        if _path_is_link_like(target):
            raise ValueError("File or parent became a link.")
        final = index == len(parts) - 1
        if not final and not stat.S_ISDIR(details.st_mode):
            raise ValueError("A parent is no longer a directory.")
    return target, _read_content(target)[0]


def shell_directory_path(project: Path, name: str, extra_excluded: str) -> tuple[Path, bool]:
    if not shell_checkpoint_path(name, extra_excluded):
        raise ValueError("Shell checkpoint contains an invalid directory path.")
    target = project
    parts = name.split("/")
    for part in parts:
        target /= part
        try:
            details = target.lstat()
        except FileNotFoundError:
            return project.joinpath(*parts), False
        if not stat.S_ISDIR(details.st_mode) or _path_is_link_like(target):
            raise ValueError("Directory or parent is now a file or link.")
    return target, True


def plan_shell_restore(project: Path, changes: dict, extra_excluded: str) -> tuple[dict, dict, list[str], list[dict[str, str]]]:
    by_asset: dict[str, list[tuple[str, dict]]] = {}
    for name, row in changes.items():
        if (not shell_checkpoint_path(name, extra_excluded) or not isinstance(row, dict)
                or set(row) != {"before", "after"} or any(value is not None and (not isinstance(value, str)
                or not _HASH_RE.fullmatch(value)) for value in row.values())):
            raise ValueError("Shell checkpoint contains an invalid changed-file record.")
        by_asset.setdefault(os.path.normcase(_asset_group(name)), []).append((name, row))
    # An exact, uniquely moved .meta identifies both ends of the same asset.
    # Undoing only one end could duplicate the GUID if the other end drifted.
    removed_meta: dict[str, list[str]] = {}
    created_meta: dict[str, list[str]] = {}
    for name, row in changes.items():
        if not name.startswith("Assets/") or not name.endswith(".meta"):
            continue
        group = os.path.normcase(_asset_group(name))
        if row["before"] and row["after"] is None:
            removed_meta.setdefault(row["before"], []).append(group)
        if row["after"] and row["before"] is None:
            created_meta.setdefault(row["after"], []).append(group)
    for digest in removed_meta.keys() & created_meta.keys():
        sources, destinations = removed_meta[digest], created_meta[digest]
        if len(sources) == len(destinations) == 1 and sources[0] != destinations[0]:
            by_asset[sources[0]].extend(by_asset.pop(destinations[0]))
    actionable, expected_current, already, conflicts = {}, {}, [], []
    for rows in by_asset.values():
        chosen, observed, failed = {}, {}, {}
        if len({os.path.normcase(name) for name, _ in rows}) != len(rows):
            conflicts.extend({"path": name, "reason": "case_only_path_collision"} for name, _ in rows)
            continue
        for name, row in rows:
            try:
                target, current = shell_current_file(project, name)
                observed[name] = current
                if current == row["before"]:
                    if row["before"] != row["after"]:
                        already.append(name)
                elif current == row["after"]:
                    chosen[name] = (target, row["before"], current)
                else:
                    failed[name] = "current_content_changed"
            except (OSError, ValueError):
                failed[name] = "current_path_unavailable"
        if failed:
            conflicts.extend({"path": name, "reason": failed.get(name, "related_asset_changed")}
                             for name, row in rows if name in failed or name in chosen)
        elif chosen:
            actionable.update(chosen)
            expected_current.update(observed)
    return actionable, expected_current, already, conflicts
