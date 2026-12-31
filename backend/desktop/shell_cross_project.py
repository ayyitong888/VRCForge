"""Prove cross-project Shell copies without changing the approved command."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from pathlib import Path

COPY_COMMANDS = {"copy-item", "copy", "cp", "cpi"}


def _filesystem_path(value: str, cwd: Path) -> Path | None:
    # Reject wildcard syntax, providers, drive-relative paths and alternate streams.
    if not value or value != value.strip() or any(ch in value for ch in "*?[]$%`,\0"):
        return None
    path = Path(value)
    if (path.anchor and not path.is_absolute()) or value.startswith("~") or any(
        ":" in part or part.casefold() == ".git" or (part != ".." and part.endswith((" ", ".")))
        for part in path.parts if part != path.anchor
    ):
        return None
    lexical = Path(os.path.abspath(cwd / path))
    return lexical if lexical.resolve() == lexical else None


def _safe_merge(source: Path, target: Path, project: Path, find_project: Callable[[Path], Path | None]) -> bool:
    # Copy-Item merges existing directories and can overwrite through a child link.
    # Only descend where both trees overlap. New members are checked by the source-tree guard.
    pending = [(source, target)]
    while pending:
        src, dst = pending.pop()
        try:
            info = dst.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        if stat.S_ISDIR(info.st_mode):
            if find_project(dst) != project:
                return False
            pending.extend((src / child.name, child) for child in dst.iterdir() if (src / child.name).exists())
        elif info.st_nlink > 1:
            return False
    return True


def checkpoint_copy_segments(
    segments: list[list[str]], reads: list[bool], bindings: dict[str, list[str]] | None,
    cwd: Path, project: Path | None, find_project: Callable[[Path], Path | None],
) -> list[list[str]] | None:
    """Give the destructive-command guard exact operands, including for aliases and named-first forms."""
    if not bindings or project is None or not cwd.is_relative_to(project) or find_project(cwd) != project:
        return None
    checked = []
    for index, words in enumerate(segments):
        if reads[index]:
            # A location change would invalidate the base used for subsequent relative operands.
            if words[0].casefold() in {"set-location", "cd", "chdir", "sl"}:
                return None
            checked.append(words)
            continue
        paths = bindings.get(str(index))
        if not paths:
            return None
        try:
            source, destination = (_filesystem_path(value, cwd) for value in paths)
            if source is None or destination is None or destination == project or not destination.is_relative_to(project):
                return None
            target = destination / source.name if destination.is_dir() else destination
            if find_project(destination) != project or not _safe_merge(source, target, project, find_project):
                return None
        except (OSError, RuntimeError, ValueError):
            return None
        checked.append(["copy-item", "-LiteralPath", str(source), "-Destination", str(destination)])
    return checked
