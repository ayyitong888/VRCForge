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
_UNORDERED_STRING_SETS = {"angles", "blendshapeNames"}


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
            key in actual and (
                _contains_string_set(actual[key], value, casefold=key == "angles")
                if isinstance(value, list) and key in _UNORDERED_STRING_SETS
                else contains(actual[key], value)
            ) for key, value in expected.items()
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


def _contains_string_set(actual: Any, expected: list[Any], *, casefold: bool) -> bool:
    if (not isinstance(actual, list) or len(actual) != len(expected)
            or not all(isinstance(value, str) for value in actual + expected)):
        return False
    if casefold:
        actual, expected = ([value.strip().casefold() for value in values] for values in (actual, expected))
    return len(set(actual)) == len(actual) and len(set(expected)) == len(expected) and set(actual) == set(expected)


def explicit_counterevidence(actual: Any, expected: Any, *, action_target=None) -> bool:
    """Require the same selectors and a complete observation, then compare every assertion."""
    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping) or not expected.keys() <= actual.keys():
            return False
        identity = action_target(expected) if action_target else {}
        identity.update((key, value) for key, value in expected.items()
                        if key in _UNORDERED_STRING_SETS or key in {"id", "key", "name"}
                        or key.endswith(("Id", "Key", "Name")))
        if not contains(actual, identity):
            return False
        fields = ((actual[key], value) for key, value in expected.items() if key not in identity)
    elif isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            return False
        fields = zip(actual, expected)
    elif _is_real_number(expected):
        return _is_real_number(actual) and actual != expected
    elif isinstance(expected, str):
        return isinstance(actual, str) and bool(actual.strip()) and not contains(actual, expected)
    else:
        return isinstance(expected, bool) and actual is (not expected)

    changed = False
    for observed, value in fields:
        if contains(observed, value):
            continue
        if not explicit_counterevidence(observed, value, action_target=action_target):
            return False
        changed = True
    return changed
