"""Temporary renderer-hide validation and readback verification for supervised captures."""
from __future__ import annotations

from typing import Any, Mapping, Sequence

HIDE_RENDERER_PATHS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "minItems": 1,
    "maxItems": 32,
    "uniqueItems": True,
    "items": {"type": "string", "minLength": 1},
    "description": (
        "Optional exact scene hierarchy paths to Renderer GameObjects whose Renderer.enabled is "
        "temporarily set to false only during capture, keeping GameObjects and components active "
        "(e.g. Modular Avatar Shape Changer), and restored immediately after."
    ),
}


def normalize_hide_renderer_paths(values: Sequence[str] | None) -> list[str] | None:
    """Validate and normalize exact hierarchy paths for temporary renderer hiding."""
    if values is None:
        return None
    if isinstance(values, str) or not isinstance(values, Sequence) or not 1 <= len(values) <= 32:
        raise ValueError("hideRendererPaths must contain between 1 and 32 exact hierarchy paths.")
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            raise ValueError("hideRendererPaths entries must be strings.")
        cleaned = raw.strip().replace("\\", "/").strip("/")
        parts = cleaned.split("/") if cleaned else []
        if not cleaned or any(part in {"", ".", ".."} for part in parts):
            raise ValueError("hideRendererPaths entries must be valid exact hierarchy paths.")
        if cleaned in seen:
            raise ValueError(f"hideRendererPaths contains duplicate path: {cleaned}")
        seen.add(cleaned)
        normalized.append(cleaned)
    return normalized


def verify_temporary_hidden_renderers_readback(
    payload: Mapping[str, Any],
    expected_arguments: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Verify Core restored all temporarily hidden renderers without deactivating objects."""
    requested = expected_arguments.get("hideRendererPaths")
    if not requested:
        return None
    receipt = payload.get("temporaryHiddenRenderers")
    if not isinstance(receipt, Mapping):
        raise RuntimeError("Unity did not return temporaryHiddenRenderers restoration readback.")
    if (
        receipt.get("allRestored") is not True
        or receipt.get("gameObjectsKeptActive") is not True
        or receipt.get("componentsUntouched") is not True
    ):
        raise RuntimeError("Unity did not verify complete restoration of temporarily hidden renderers.")
    reported_paths = receipt.get("requestedPaths")
    if not isinstance(reported_paths, list) or list(reported_paths) != list(requested):
        raise RuntimeError("Unity returned temporaryHiddenRenderers for different paths than approved.")
    rows = receipt.get("renderers")
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("Unity temporaryHiddenRenderers receipt is missing per-renderer readback.")
    for row in rows:
        if not isinstance(row, Mapping):
            raise RuntimeError("Unity temporaryHiddenRenderers entry is invalid.")
        before_enabled = row.get("beforeEnabled")
        after_enabled = row.get("afterEnabled")
        if (
            row.get("restored") is not True
            or row.get("activeSelfUnchanged") is not True
            or row.get("duringCaptureEnabled") is not False
            or type(before_enabled) is not bool
            or type(after_enabled) is not bool
            or after_enabled is not before_enabled
        ):
            raise RuntimeError("Unity reported an unrestored or altered renderer in temporaryHiddenRenderers.")
    return dict(receipt)
