"""Resolve the public Avatar selector shared by Unity tools."""

from collections.abc import Mapping


AVATAR_PATH = "avatarPath"
AVATAR_ARGUMENTS = (AVATAR_PATH, "avatar_path", "avatar")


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
