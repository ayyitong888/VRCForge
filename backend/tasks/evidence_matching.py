"""Receipt selector containment matching with numeric and Windows path equivalence."""
from __future__ import annotations

from collections.abc import Mapping
import ntpath
import re
from typing import Any

_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_UNC_PATH_RE = re.compile(r"^(?:\\\\|//)[^\\/\r\n\0]+")
_UNITY_PROJECT_PREFIXES = (
    "assets/", "assets\\", "packages/", "packages\\", "projectsettings/", "projectsettings\\",
)


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_windows_filesystem_path(value: str) -> bool:
    if not value or any(ch in value for ch in "\r\n\0"):
        return False
    return bool(_DRIVE_PATH_RE.match(value) or _UNC_PATH_RE.match(value))


def _same_windows_path(actual: str, expected: str) -> bool:
    if any(ch in actual for ch in "\r\n\0") or any(ch in expected for ch in "\r\n\0"):
        return False
    if _is_windows_filesystem_path(actual) and _is_windows_filesystem_path(expected):
        return ntpath.normcase(ntpath.normpath(actual)) == ntpath.normcase(ntpath.normpath(expected))
    if "\\" in actual or "\\" in expected:
        if (actual.casefold().startswith(_UNITY_PROJECT_PREFIXES)
                and expected.casefold().startswith(_UNITY_PROJECT_PREFIXES)):
            return ntpath.normcase(ntpath.normpath(actual)) == ntpath.normcase(ntpath.normpath(expected))
        return ntpath.normpath(actual).replace("\\", "/") == ntpath.normpath(expected).replace("\\", "/")
    return False


def contains(actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict):
        return isinstance(actual, Mapping) and all(
            key in actual and contains(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return isinstance(actual, list) and len(actual) == len(expected) and all(
            contains(left, right) for left, right in zip(actual, expected)
        )
    if _is_real_number(actual) and _is_real_number(expected):
        return actual == expected
    if isinstance(actual, str) and isinstance(expected, str):
        return actual == expected or _same_windows_path(actual, expected)
    return type(actual) is type(expected) and actual == expected
