"""Validate Unity's approval evidence for imported asset dependencies."""

from __future__ import annotations

import re
from typing import Any


def normalize_asset_dependency_hashes(
    value: Any, error: type[ValueError] = ValueError,
) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise error("Unity preview is missing asset dependency versions.")
    for path, version in value.items():
        if (
            not isinstance(path, str)
            or not path
            or "\\" in path
            or ":" in path
            or any(part in {"", ".", ".."} for part in path.split("/"))
            or any(ord(character) < 32 for character in path)
            or not isinstance(version, str)
            or re.fullmatch(r"[0-9a-fA-F]{32}", version) is None
        ):
            raise error("Unity preview returned an invalid asset dependency version.")
    return {path: value[path].lower() for path in sorted(value)}
