"""Convert a validated applied-write receipt into a bounded memory record."""
from __future__ import annotations

import hashlib
from typing import Any


def validated_memory_evidence_for_applied_write(
    approval: dict[str, Any],
    arguments: dict[str, Any],
    result: Any,
) -> dict[str, Any] | None:
    """Project one allowlisted write readback into a prose-safe evidence row."""

    if str(approval.get("targetTool") or "") != "vrcforge_set_gameobject_active":
        return None
    if not isinstance(result, dict):
        return None
    requested_active = arguments.get("active", arguments.get("isActive"))
    if not isinstance(requested_active, bool):
        return None
    object_path = str(
        arguments.get("gameObjectPath")
        or arguments.get("game_object_path")
        or ""
    ).strip()
    normalized_object_path = "/".join(
        segment.strip()
        for segment in object_path.replace("\\", "/").split("/")
        if segment.strip()
    )
    if not normalized_object_path:
        return None
    if (
        result.get("ok") is False
        or result.get("action") != "set_gameobject_active"
        or result.get("preview") is not False
        or not isinstance(result.get("newActive"), bool)
        or result.get("newActive") is not requested_active
    ):
        return None
    project_root = str(arguments.get("projectRoot") or "").strip()
    approval_id = str(approval.get("id") or "").strip()
    completed_at = str(approval.get("appliedAt") or "").strip()
    if not project_root or not approval_id or not completed_at:
        return None
    object_ref = hashlib.sha256(
        normalized_object_path.encode("utf-8")
    ).hexdigest()[:16]
    summary = (
        f"Set scene object ref {object_ref} active state to enabled."
        if requested_active
        else f"Set scene object ref {object_ref} active state to disabled."
    )
    return {
        "schema": "vrcforge.memory_evidence.v1",
        "applied": True,
        "validated": True,
        "projectRoot": project_root,
        "summary": summary,
        "summaryDigest": hashlib.sha256(summary.encode("utf-8")).hexdigest(),
        "objectRef": object_ref,
        "sourceId": approval_id,
        "revision": completed_at,
        "completedAt": completed_at,
    }
