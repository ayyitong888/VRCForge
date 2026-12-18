"""Disk evidence for one approved project Shell operation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import time
import zipfile
from base64 import b64decode, b64encode
from bisect import bisect_left
from collections.abc import Callable, Mapping
from pathlib import Path, PureWindowsPath
from typing import Any, BinaryIO

from backend.approval.checkpoint_timing import (
    SHELL_STAT_BEFORE, collect_shell_after_state, ms, read_and_hash_file_timed, read_shell_stat_before,
)
from backend.skills.catalog import _path_is_link_like
from atomic_file_replace import replace_with_retry


SHELL_EXCLUDED_ROOTS = frozenset({".git", "Library", "Temp", "Logs", "obj"})
_EXCLUDED_KEYS = {name.casefold() for name in SHELL_EXCLUDED_ROOTS}
_MANIFEST = "manifest.json"
_DIRECTORIES = "directories.json"
_STEP_BEFORE = "step-before.json"
GIT_INDEX_MEMBER = "git-index-before"
_INTENT_TO_ADD = b" intent-to-add"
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


def _file_stat_key(path: Path) -> tuple[int, int, int, int]:
    info = path.stat(follow_symlinks=False)
    if not stat.S_ISREG(info.st_mode) or _path_is_link_like(path):
        raise ValueError(f"Shell checkpoint path is not a regular file: {path.name}")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def _read_content_with_stat(path: Path, out: BinaryIO | None = None) -> tuple[str, int, tuple[int, int, int, int]]:
    return read_and_hash_file_timed(path, _file_stat_key, out)[:3]


def _read_content(path: Path, out: BinaryIO | None = None) -> tuple[str, int]:
    digest, count, _ = _read_content_with_stat(path, out)
    return digest, count


_DEFAULT_READ_CONTENT = _read_content


def write_shell_baseline(
    project: Path, archive_path: Path, extra_excluded: str,
    originals: Mapping[str, tuple[str, zipfile.ZipFile, zipfile.ZipInfo, str | None]] | None = None,
    *, git_index: bytes | None = None, timings: dict[str, Any] | None = None,
) -> tuple[int, int, dict[str, str]]:
    files, directories, step_before, stat_before, references = {}, [], {}, {}, {}
    uncompressed = 0
    walk_s = read_s = hash_s = compress_s = 0.0
    t_zip = time.perf_counter()
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        t_loop = time.perf_counter()
        for name, path, is_directory in _entries(project, extra_excluded):
            if is_directory:
                directories.append(name)
                continue
            if originals is not None and name in originals:
                digest, _, stat_key, w_s, r_s, h_s, _ = read_and_hash_file_timed(path, _file_stat_key)
                walk_s, read_s, hash_s = walk_s + w_s, read_s + r_s, hash_s + h_s
                step_before[name] = digest
                stat_before[name] = list(stat_key)
                continue
            t_open = time.perf_counter()
            with archive.open("before/" + name, "w", force_zip64=True) as destination:
                compress_s += time.perf_counter() - t_open
                digest, size, stat_key, w_s, r_s, h_s, c_s = read_and_hash_file_timed(path, _file_stat_key, destination)
                t_close = time.perf_counter()
            compress_s += (time.perf_counter() - t_close) + c_s
            walk_s, read_s, hash_s = walk_s + w_s, read_s + r_s, hash_s + h_s
            files[name] = digest
            stat_before[name] = list(stat_key)
            uncompressed += size
        walk_s += max(0.0, (time.perf_counter() - t_loop) - (walk_s + read_s + hash_s + compress_s))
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
        archive.writestr(SHELL_STAT_BEFORE, json.dumps(stat_before, ensure_ascii=False, separators=(",", ":")))
        if step_before:
            archive.writestr(_STEP_BEFORE, json.dumps(step_before, ensure_ascii=False, separators=(",", ":")))
        if git_index is not None:
            archive.writestr(GIT_INDEX_MEMBER, git_index)
    compress_s += max(0.0, (time.perf_counter() - t_zip) - (walk_s + read_s + hash_s + compress_s))
    if timings is not None:
        timings.update({"walkMs": ms(walk_s), "readMs": ms(read_s), "hashMs": ms(hash_s), "compressMs": ms(compress_s)})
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
    if SHELL_STAT_BEFORE in names:
        expected.add(SHELL_STAT_BEFORE)
    if GIT_INDEX_MEMBER in names:
        expected.add(GIT_INDEX_MEMBER)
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
    timings: dict[str, Any] | None = None,
) -> tuple[dict, dict, dict]:
    before, step_before, before_directories = (
        baseline_state if baseline_state is not None
        else load_shell_baseline_state(archive, extra_excluded, references)
    )
    stat_before = read_shell_stat_before(archive, before)
    after_directories, after = collect_shell_after_state(
        _entries(project, extra_excluded),
        before,
        step_before,
        stat_before,
        stat_key_fn=_file_stat_key,
        read_content_fn=_read_content,
        is_default_reader=_read_content is _DEFAULT_READ_CONTENT,
        timings=timings,
    )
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


def plan_shell_restore(
    project: Path, changes: dict, extra_excluded: str, baseline: dict[str, str], step: dict[str, str | None],
    stats: dict[str, tuple[int, int, int, int]],
) -> tuple[dict, dict, list[str], list[dict[str, str]]]:
    by_asset: dict[str, list[tuple[str, dict]]] = {}
    for name, row in changes.items():
        if (not shell_checkpoint_path(name, extra_excluded) or not isinstance(row, dict)
                or set(row) != {"before", "after"} or any(value is not None and (not isinstance(value, str)
                or not _HASH_RE.fullmatch(value)) for value in row.values())):
            raise ValueError("Shell checkpoint contains an invalid changed-file record.")
        by_asset.setdefault(os.path.normcase(_asset_group(name)), []).append((name, row))
    # Stat equality at settle is a performance hint. Compare every archived
    # file by content at restore, without claiming files created afterwards.
    for name, digest in baseline.items():
        if name not in changes:
            by_asset.setdefault(os.path.normcase(_asset_group(name)), []).append(
                (name, {"before": digest, "after": step.get(name, digest)})
            )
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
                if name not in changes:
                    # In a shared transaction the step can start later than the
                    # original archive. Do not undo an untouched earlier step.
                    if current not in (row["before"], row["after"]):
                        chosen[name] = (target, row["before"], current)
                elif current == row["before"]:
                    if row["before"] != row["after"]:
                        already.append(name)
                elif current == row["after"] or (
                    # An unchanged companion can also hide a same-stat edit.
                    # A changed stat on that guard is a later edit: preserve it.
                    row["before"] == row["after"] and current is not None and stats.get(name) == _file_stat_key(target)
                ):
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


def _git_ref_signature(state: Mapping[str, Any]) -> tuple[str, str, dict[str, str]]:
    refs = state.get("refs") if isinstance(state.get("refs"), Mapping) else state.get("branches")
    return (
        str(state.get("headRef") or ""),
        str(state.get("headCommit") or ""),
        {str(key): str(value) for key, value in refs.items()} if isinstance(refs, Mapping) else {},
    )


def capture_git_ref_state(project: Path, run_git: Callable[..., dict[str, Any]]) -> dict[str, Any] | None:
    top = run_git(project, ["--no-optional-locks", "rev-parse", "--show-toplevel"])
    if not top.get("ok"):
        return None
    raw_root = str(top.get("stdout") or "").strip()
    if not raw_root:
        return None
    git_root = Path(raw_root).resolve()
    head_ref_res = run_git(git_root, ["--no-optional-locks", "symbolic-ref", "-q", "HEAD"])
    head_ref = str(head_ref_res.get("stdout") or "").strip() if head_ref_res.get("ok") else ""
    head_commit_res = run_git(git_root, ["--no-optional-locks", "rev-parse", "--verify", "-q", "HEAD"])
    head_commit = str(head_commit_res.get("stdout") or "").strip() if head_commit_res.get("ok") else ""
    refs_res = run_git(
        git_root,
        ["--no-optional-locks", "for-each-ref", "--format=%(refname)\t%(objectname)", "refs/heads", "refs/tags", "refs/stash"],
    )
    if not refs_res.get("ok"):
        raise RuntimeError(str(refs_res.get("error") or "Failed to read Git pointers."))
    refs: dict[str, str] = {}
    for line in str(refs_res.get("stdout") or "").splitlines():
        if not line.strip():
            continue
        ref_name, _, oid = line.partition("\t")
        if ref_name and oid:
            refs[ref_name] = oid
    stash_log = []
    if "refs/stash" in refs:
        stash_res = run_git(git_root, ["--no-optional-locks", "stash", "list", "--format=%H%x09%gs"])
        if not stash_res.get("ok"):
            raise RuntimeError(str(stash_res.get("error") or "Failed to read the Git stash list."))
        stash_log = [line for line in (stash_res.get("stdout") or "").split("\n") if line]
    return {
        "gitRoot": str(git_root),
        "headRef": head_ref,
        "headCommit": head_commit,
        "refs": dict(sorted(refs.items())),
        "stashLog": stash_log,
    }


def git_ref_states_differ(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    return _git_ref_signature(before) != _git_ref_signature(after) or (
        "stashLog" in before and "stashLog" in after and before["stashLog"] != after["stashLog"]
    )


def capture_git_index(git_root: Path, run_git: Callable[..., dict[str, Any]]) -> bytes:
    result = run_git(git_root, ["--no-optional-locks", "ls-files", "--stage", "-z"], binary=True)
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or "Failed to read Git index entries."))
    index = result["stdout"]
    if not index:
        return index
    # Git can report the same ITA path as modified or deleted depending on
    # visibility when the path already exists in HEAD.
    def cached_status(visibility: str) -> dict[bytes, bytes]:
        result = run_git(git_root, ["--no-optional-locks", "--no-lazy-fetch", "diff", "--cached",
                                    "--name-status", "--no-renames", "-z", visibility], binary=True)
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "Failed to read Git index status."))
        fields = result["stdout"].split(b"\0")[:-1]
        return dict(zip(fields[1::2], fields[::2], strict=True))

    visible = cached_status("--ita-visible-in-index")
    staged = cached_status("--ita-invisible-in-index")
    pending = {path for path in visible.keys() | staged.keys() if visible.get(path) != staged.get(path)}
    if not pending:
        return index
    records = []
    for record in index.split(b"\0"):
        if record:
            entry, tab, path = record.partition(b"\t")
            if path in pending:
                entry += _INTENT_TO_ADD
            records.append(entry + tab + path + b"\0")
    return b"".join(records)


def _git_index_entries(index: bytes) -> dict[bytes, tuple[bytes, ...]]:
    entries: dict[bytes, list[bytes]] = {}
    for record in index.split(b"\0"):
        if record:
            entry, _, path = record.partition(b"\t")
            entries.setdefault(path, []).append(entry)
    return {path: tuple(rows) for path, rows in entries.items()}


def git_index_changes(before: bytes, after: bytes) -> list[dict[str, Any]]:
    old, new = _git_index_entries(before), _git_index_entries(after)
    return [
        {"path": b64encode(path).decode("ascii"),
         "before": [row.decode("ascii") for row in old.get(path, ())],
         "after": [row.decode("ascii") for row in new.get(path, ())]}
        for path in sorted(old.keys() | new.keys()) if old.get(path) != new.get(path)
    ]


def _git_index_path_label(path: bytes) -> str:
    return path.decode("utf-8", errors="replace")


def _git_index_restore_plan(
    current: dict[bytes, tuple[bytes, ...]], changes: list[dict[str, Any]],
) -> tuple[dict[bytes, tuple[bytes, ...]], list[dict[str, str]]]:
    desired: dict[bytes, tuple[bytes, ...]] = {}
    conflicts: list[dict[str, str]] = []
    for change in changes:
        path = b64decode(change["path"], validate=True)
        before, after = (tuple(row.encode("ascii") for row in change[key]) for key in ("before", "after"))
        if current.get(path, ()) == before:
            continue
        if current.get(path, ()) != after:
            conflicts.append({"path": _git_index_path_label(path), "reason": "git_index_changed_after_operation"})
        elif any(row.endswith(_INTENT_TO_ADD) and not row.startswith(b"100644 ") for row in before):
            # Git's pathspec reset -N creates a regular non-executable intent.
            conflicts.append({"path": _git_index_path_label(path), "reason": "git_index_intent_mode_unavailable"})
        else:
            desired[path] = before

    # Git replaces an indexed directory's entries when adding a file at the
    # same path. Refuse that replacement for paths outside this restore.
    protected = current.keys() - desired.keys()
    ordered = sorted(protected)
    for path in [name for name, rows in desired.items() if rows]:
        directory = path + b"/"
        following = bisect_left(ordered, directory)
        ancestor_conflict = any(path[:i] in protected for i, byte in enumerate(path) if byte == ord("/"))
        if ancestor_conflict or (following < len(ordered) and ordered[following].startswith(directory)):
            desired.pop(path)
            conflicts.append({"path": _git_index_path_label(path), "reason": "git_index_changed_after_operation"})
    return desired, conflicts


def plan_git_index_restore(
    git_root: Path, changes: list[dict[str, Any]], run_git: Callable[..., dict[str, Any]],
) -> tuple[list[str], list[dict[str, str]]]:
    desired, conflicts = _git_index_restore_plan(_git_index_entries(capture_git_index(git_root, run_git)), changes)
    return [_git_index_path_label(path) for path in desired], conflicts


def restore_git_index(
    git_root: Path, changes: list[dict[str, Any]], run_git: Callable[..., dict[str, Any]],
) -> tuple[list[str], list[dict[str, str]]]:
    result = run_git(git_root, ["rev-parse", "--path-format=absolute", "--git-path", "index"])
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or "Failed to locate the Git index."))
    index = Path(result["stdout"].rstrip("\n")).resolve()
    lock_path = index.with_name(index.name + ".lock")
    try:
        lock = lock_path.open("xb")
    except FileExistsError:
        return [], [{"path": ".git/index", "reason": "git_index_locked"}]

    published = False
    try:
        # Git owns .git/index and uses this same lock. Build the candidate with
        # Git on a private copy while the current-state check and publish are exclusive.
        with lock:
            current = _git_index_entries(capture_git_index(git_root, run_git))
            desired, conflicts = _git_index_restore_plan(current, changes)
            if not desired:
                return [], conflicts
            objects = sorted({row.split()[1] for rows in desired.values() for row in rows if not row.startswith(b"160000 ")})
            if objects:
                checked = run_git(git_root, ["--no-lazy-fetch", "cat-file", "--batch-check=%(objecttype)"],
                                  binary=True, stdin=b"\n".join(objects) + b"\n")
                if not checked.get("ok"):
                    raise RuntimeError(str(checked.get("error") or "Failed to open the saved Git index entries."))
                unavailable = {oid for oid, kind in zip(objects, checked["stdout"].splitlines(), strict=True) if kind != b"blob"}
                if unavailable:
                    for path, rows in list(desired.items()):
                        if any(row.split()[1] in unavailable for row in rows):
                            desired.pop(path)
                            conflicts.append({"path": _git_index_path_label(path), "reason": "git_index_object_unavailable"})
            if not desired:
                return [], conflicts
            removals = [b"0 " + current[path][0].split()[1] + b"\t" + path + b"\0" for path in desired if path in current]
            additions = [row.removesuffix(_INTENT_TO_ADD) + b"\t" + path + b"\0"
                         for path, rows in desired.items() for row in rows]
            pending = [path + b"\0" for path, rows in desired.items() if any(row.endswith(_INTENT_TO_ADD) for row in rows)]
            with tempfile.TemporaryDirectory(prefix="vrcforge-index-", dir=index.parent) as directory:
                candidate = Path(directory) / "index"
                if index.exists():
                    shutil.copyfile(index, candidate)
                updated = run_git(git_root, ["--no-optional-locks", "-c", "core.splitIndex=false",
                                             "update-index", "-z", "--index-info"], binary=True,
                                  stdin=b"".join(removals + additions), index_file=candidate)
                if not updated.get("ok"):
                    raise RuntimeError(str(updated.get("error") or "Failed to restore Git index entries."))
                if pending:
                    # Against an empty tree, even paths present in HEAD become
                    # intent-to-add entries on the private index.
                    empty_tree = run_git(git_root, ["hash-object", "-t", "tree", "--stdin"], stdin=b"")
                    if not empty_tree.get("ok"):
                        raise RuntimeError(str(empty_tree.get("error") or "Failed to resolve the empty Git tree."))
                    marked = run_git(git_root, ["--literal-pathspecs", "-c", "core.splitIndex=false", "reset", "-N",
                                               empty_tree["stdout"].strip(), "--no-refresh", "--pathspec-from-file=-", "--pathspec-file-nul"],
                                     binary=True, stdin=b"".join(pending), index_file=candidate)
                    if not marked.get("ok"):
                        raise RuntimeError(str(marked.get("error") or "Failed to restore Git intent-to-add entries."))
                with candidate.open("rb") as source:
                    shutil.copyfileobj(source, lock)
                lock.flush()
                os.fsync(lock.fileno())
        replace_with_retry(lock_path, index)
        published = True
        return [_git_index_path_label(path) for path in desired], conflicts
    finally:
        if not published:
            lock_path.unlink(missing_ok=True)


def plan_git_ref_restore(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    run_git: Callable[..., dict[str, Any]],
) -> tuple[bool, bool, list[dict[str, str]]]:
    git_root = Path(str(before.get("gitRoot") or ""))
    current = capture_git_ref_state(git_root, run_git)
    if current is None or current["gitRoot"] != str(git_root):
        return False, False, [{"path": ".git", "reason": "git_repository_unavailable"}]
    if not git_ref_states_differ(current, before):
        return False, True, []
    if git_ref_states_differ(current, after):
        return False, False, [{"path": ".git", "reason": "git_refs_changed_after_operation"}]
    return True, False, []


def restore_git_ref_state(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    run_git: Callable[..., dict[str, Any]],
) -> tuple[list[str], bool, list[dict[str, str]]]:
    git_root = Path(str(before.get("gitRoot") or ""))
    current = capture_git_ref_state(git_root, run_git)
    if current is None or current["gitRoot"] != str(git_root):
        return [], False, [{"path": ".git", "reason": "git_repository_unavailable"}]
    if not git_ref_states_differ(current, before):
        return [], True, []
    if git_ref_states_differ(current, after):
        return [], False, [{"path": ".git", "reason": "git_refs_changed_after_operation"}]

    def _git_must(args: list[str]) -> None:
        outcome = run_git(git_root, args)
        if not outcome.get("ok"):
            raise RuntimeError(str(outcome.get("error") or f"git {' '.join(args)} failed"))

    before_head_ref, before_head_commit, before_refs = _git_ref_signature(before)
    current_head_ref, current_head_commit, current_refs = _git_ref_signature(current)
    restored: list[str] = []

    stash_before = before.get("stashLog")
    stash_current = current["stashLog"]
    if stash_before and stash_before != stash_current:
        # Keep existing entries until Git has recreated the saved stack.
        tip = current_refs.get("refs/stash")
        for entry in reversed(stash_before):
            oid, _, subject = entry.partition("\t")
            if oid == tip:
                _git_must(["reflog", "write", "refs/stash", oid, oid, subject])
            else:
                _git_must(["stash", "store", "-m", subject, oid])
            tip = oid
        for _ in stash_current:
            _git_must(["reflog", "delete", "--rewrite", f"refs/stash@{{{len(stash_before)}}}"])
        restored.append("refs/stash")

    to_delete = sorted(set(current_refs) - set(before_refs))
    if current_head_ref in to_delete and current_head_commit:
        _git_must(["update-ref", "--no-deref", "HEAD", current_head_commit])
    for ref in to_delete:
        _git_must(["update-ref", "-d", ref])
        restored.append(ref)
    for ref, oid in sorted(before_refs.items()):
        if ref not in restored and current_refs.get(ref) != oid:
            if ref == "refs/stash":
                _git_must(["update-ref", "--create-reflog", "-m", "restore shell checkpoint stash", ref, oid])
            else:
                _git_must(["update-ref", ref, oid])
            restored.append(ref)
    if before_head_ref:
        if current_head_ref != before_head_ref or current_head_ref in to_delete:
            _git_must(["symbolic-ref", "HEAD", before_head_ref])
            if "HEAD" not in restored:
                restored.append("HEAD")
    elif before_head_commit and (current_head_ref or current_head_commit != before_head_commit):
        _git_must(["update-ref", "--no-deref", "HEAD", before_head_commit])
        if "HEAD" not in restored:
            restored.append("HEAD")
    if current_head_commit != before_head_commit:
        if "HEAD" not in restored:
            restored.append("HEAD")
    return restored, False, []
