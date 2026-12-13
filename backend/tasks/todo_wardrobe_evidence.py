"""Selectors and observations shared by wardrobe reads and asset trials."""

from collections.abc import Mapping
from typing import Any

from backend.common.values import ensure_dict
from backend.tools.avatar_arguments import avatar_path_argument

FX_SCAN = "vrcforge_scan_fx_animator"
ANIMATION_BINDINGS = "vrcforge_scan_animation_bindings"
PARAMETER_READ = "vrcforge_gesture_manager_status"


def rows(result, *fields):
    for field in fields:
        values = result.get(field)
        if isinstance(values, (list, tuple)):
            yield from (row for row in values if isinstance(row, Mapping))


def receipt_avatar_path(receipt: Mapping[str, Any]) -> str:
    result, args = receipt["result"], receipt["arguments"]
    selected = result.get("selectedAvatar")
    return (avatar_path_argument(result) or
            (selected.strip().strip("/") if isinstance(selected, str) else avatar_path_argument(ensure_dict(selected)))
            or avatar_path_argument(args)
            or str(result.get("animatorRootPath") or args.get("animatorRootPath") or "").strip("/"))


def has_verified_capture(result):
    return result.get("readbackVerified") is True and any(
        isinstance(value, str) and value.strip()
        for row in (result, *rows(result, "captures"))
        for field in ("captureId", "captureEvidenceId", "imagePath", "imageUrl")
        if (value := row.get(field))
    )


def named_paths(source: Mapping, *fields: str) -> set[str]:
    return {value.strip("/") for key in fields if isinstance(value := source.get(key), str) and value.strip()}
