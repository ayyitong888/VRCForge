"""Resolve the public Avatar selector shared by Unity tools."""

from collections.abc import Mapping


AVATAR_PATH = "avatarPath"
AVATAR_ARGUMENTS = (AVATAR_PATH, "avatar_path", "avatar")


def observed_avatar_identity(row: Mapping) -> dict:
    """Only identities actually reported by Unity, with original spelling and scope."""
    return {key: row[key] for key in (
        "avatarPath", "sceneName", "scenePath", "globalObjectId", "instanceId",
    ) if key in row}


def check_observed_avatar(requested: str | None, result: Mapping) -> None:
    actual = result.get("avatarPath") or result.get("avatar_path")
    if requested and isinstance(actual, str) and actual and requested.strip().strip("/") != actual.strip("/"):
        candidate = {**observed_avatar_identity(result), "avatarPath": actual}
        raise RuntimeError(
            f"Requested avatar path {requested!r} differs from the reported candidate {candidate}. "
            "The target is unresolved. Clarify the exact scene and full path before using it."
        )


def avatar_path_argument(arguments: Mapping) -> str:
    for key in AVATAR_ARGUMENTS:
        if isinstance(value := arguments.get(key), str) and (path := value.strip().strip("/")):
            return path
    return ""


def consistent_avatar_path_argument(arguments: Mapping) -> str:
    if any(not isinstance(value, str) for key in AVATAR_ARGUMENTS if (value := arguments.get(key)) is not None):
        raise ValueError("Avatar selectors must be strings.")
    paths = {value.strip().strip("/") for key in AVATAR_ARGUMENTS
             if isinstance(value := arguments.get(key), str) and value.strip().strip("/")}
    if len(paths) > 1:
        raise ValueError("Conflicting avatar_path, avatarPath or avatar values. All selectors must identify the same Avatar.")
    return next(iter(paths), "")
