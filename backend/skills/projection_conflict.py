"""Keep an edited projection's source version while installing package updates."""

from __future__ import annotations

import json
from typing import Any


def preserve_conflict_base_version(
    projection: Any,
    skill_name: str,
    package_id: str,
    fallback_version: str,
) -> str:
    state_path, raw = projection._capture_state({"skill_name": skill_name})
    if raw is None:
        raise projection._ports.make_conflict_error(
            f"Projected Skill ownership state is unavailable: {skill_name}"
        )
    try:
        state = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise projection._ports.make_conflict_error(
            f"Projected Skill ownership state is invalid: {skill_name}"
        ) from exc
    if (
        not isinstance(state, dict)
        or state.get("schema") != projection._ports.state_schema
        or state.get("packageId") != package_id
        or not isinstance(state.get("projectionDigest"), str)
        or not isinstance(state.get("enabled"), bool)
    ):
        raise projection._ports.make_conflict_error(
            f"Projected Skill ownership state belongs to another package: {skill_name}"
        )
    observed_version = str(state.get("packageVersion") or "")
    if observed_version:
        return observed_version
    projection._write_state(
        state_path.parent,
        bool(state["enabled"]),
        package_id,
        str(state["projectionDigest"]),
        fallback_version,
    )
    return fallback_version


def conflict_projection_result(
    error: Exception,
    *,
    base_version: str,
    previous: dict[str, Any],
    incoming_version: str,
    signer_fingerprint: str | None,
    official: bool,
    origin: str,
) -> dict[str, Any]:
    cause = error.__cause__
    same_official = bool(
        official and previous.get("signer_fingerprint") == signer_fingerprint
    )
    return {
        "ok": False,
        "status": "conflict",
        "error": str(error),
        "projectionPreserved": True,
        "conflictSources": [
            {
                "source": "previous_official" if same_official else "previous_package",
                "origin": previous.get("source"),
                "version": base_version or None,
            },
            {
                "source": "user_modified_projection",
                "version": None,
                "baseVersion": base_version or None,
                "projectionDigest": getattr(cause, "digest", None),
            },
            {
                "source": "new_official" if official else "new_package",
                "origin": origin,
                "version": incoming_version,
            },
        ],
    }


def bundled_update_conflict_result(
    error: Exception,
    *,
    projection: Any,
    package_id: str,
    manifest: dict[str, Any],
    previous: dict[str, Any],
    installed: Any,
    enabled: bool,
) -> dict[str, Any]:
    base_version = preserve_conflict_base_version(
        projection,
        str(manifest.get("skill_name") or manifest.get("skillName") or ""),
        package_id,
        str(previous.get("version") or ""),
    )
    official = bool((installed.preview.governance or {}).get("official"))
    return {
        "id": package_id,
        "status": "conflict",
        "packageInstalled": True,
        "version": manifest.get("version"),
        "baseVersion": base_version,
        "enabled": enabled,
        **conflict_projection_result(
            error,
            base_version=base_version,
            previous=previous,
            incoming_version=str(manifest.get("version") or ""),
            signer_fingerprint=installed.preview.signer_fingerprint,
            official=official,
            origin="application-package",
        ),
    }
