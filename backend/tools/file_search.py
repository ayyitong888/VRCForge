"""Ordered traversal and filtering of files below an already authorized directory."""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from backend.common.paths import is_link_or_junction


def iter_files(root: Path, max_depth: int) -> Iterator[Path]:
    def walk(directory: Path, depth: int) -> Iterator[Path]:
        children = sorted(directory.iterdir(), key=lambda item: (item.name.casefold(), item.name))
        for child in children:
            if is_link_or_junction(child):
                continue
            if child.name.casefold() == ".vrcforge":
                continue
            if child.is_file():
                yield child
            elif child.is_dir() and depth + 1 < max_depth:
                yield from walk(child, depth + 1)

    yield from walk(root, 0)


def matching_files(
    candidates: Iterable[Path],
    *,
    pattern: str | None,
    patterns: list[str] | None,
    modified_since: float | None,
) -> Iterator[dict[str, Any]]:
    globs = ([pattern] if pattern is not None else []) + (patterns or [])
    if not globs:
        globs = ["*"]
    for candidate in candidates:
        if not any(candidate.match(glob) for glob in globs):
            continue
        row = {"path": str(candidate), "name": candidate.name}
        if modified_since is not None:
            timestamp = candidate.stat().st_mtime
            if timestamp < modified_since:
                continue
            row["modifiedAt"] = timestamp
        yield row
