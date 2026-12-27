"""Shared command parsing and filesystem boundary helpers for agent services."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator
from pathlib import Path


def tokenize_command(command: str) -> list[str]:
    try:
        return shlex.split(command, posix=False)
    except ValueError:
        return []


def strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def looks_like_absolute_path(value: str) -> bool:
    return bool(re.match(r"^(?:[a-zA-Z]:[\\/]|\\\\)", value))


def normalize_filesystem_path(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    try:
        return Path(text).resolve().as_posix().lower()
    except (OSError, RuntimeError):
        return text.rstrip("/").lower()


def is_path_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def shell_targets(words: list[str]) -> Iterator[str]:
    for word in words:
        if word.startswith("-"):
            option, _, value = word.partition(":")
            if option.casefold() not in {"-path", "-literalpath", "-destination", "-filepath", "-newname"}:
                continue
            word = value
        elif word.casefold() in {"/s", "/q", "/f", "/a", "/p"}:
            continue
        if word:
            yield word.strip(",")


def literal_shell_path(raw: str, cwd: Path, environment: dict[str, str], *, pattern: bool = False) -> Path | None:
    value = raw.strip()
    if value.startswith("'") and "$" in value:
        return None
    value = strip_quotes(value).strip(",")
    for name, replacement in environment.items():
        value = re.sub(rf"\$env:{re.escape(name)}\b|\$\{{env:{re.escape(name)}\}}",
                       lambda _: replacement, value, flags=re.IGNORECASE)
    if not value or any(character in value for character in ("$%`,\x00" if pattern else "$%`*?,\x00")):
        return None
    try:
        return cwd / Path(value.replace("\\", os.sep)).expanduser()
    except (OSError, RuntimeError, ValueError):
        return None


def shell_target_overlaps(path: Path, protected_paths: tuple[Path, ...], *, removing: bool) -> bool:
    try:
        path = path.resolve()
        wildcard = "*" in str(path) or "?" in str(path)
        for protected in protected_paths:
            protected = protected.resolve()
            if path.is_relative_to(protected) or (removing and protected.is_relative_to(path)):
                return True
            if wildcard and (protected.match(path) or (removing and any(p.match(path) for p in protected.parents))):
                return True
    except (OSError, RuntimeError, ValueError):
        return False
    return False
