"""Semantic version precedence shared by app and package updates."""

import re
from typing import NamedTuple


_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)


class SemVerPrecedence(NamedTuple):
    major: int
    minor: int
    patch: int
    stable: bool
    prerelease: tuple[tuple[int, int, str], ...]


def semver_precedence(value: str) -> SemVerPrecedence | None:
    match = _SEMVER_RE.fullmatch(value)
    if match is None:
        return None
    prerelease = match.group(4)
    prerelease_identifiers = prerelease.split(".") if prerelease else []
    if any(
        identifier.isdigit()
        and len(identifier) > 1
        and identifier.startswith("0")
        for identifier in prerelease_identifiers
    ):
        return None
    prerelease_key = tuple(
        (0, int(identifier), "") if identifier.isdigit() else (1, 0, identifier)
        for identifier in prerelease_identifiers
    )
    return SemVerPrecedence(
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3)),
        prerelease is None,
        prerelease_key,
    )
