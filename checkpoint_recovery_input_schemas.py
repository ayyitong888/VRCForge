"""Public input contracts for interrupted-apply recovery handlers."""
from __future__ import annotations

from typing import Any

from backend.tools.approval_fields import recovery_evidence_properties


MANUAL_PROJECT_CHECKPOINT_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["projectPath"],
    "properties": {
        "projectPath": {
            "type": "string",
            "minLength": 1,
            "description": "Exact absolute filesystem directory of the Unity project to snapshot across Assets, Packages, and ProjectSettings.",
        },
    },
}


INTERRUPTED_APPLY_LIST_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "projectRoot": {"type": "string", "description": "Optional absolute filesystem directory of the project used to filter recovery records."},
        "project_root": {"type": "string", "description": "Compatibility alias for projectRoot."},
        "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50},
        "includeResolved": {"type": "boolean", "default": False},
        "include_resolved": {"type": "boolean", "description": "Compatibility alias for includeResolved."},
    },
}

INTERRUPTED_APPLY_SELECTOR_PROPERTIES: dict[str, Any] = {
    "recoveryId": {"type": "string", "minLength": 1, "description": "Exact recovery record id returned by list_interrupted_apply_recoveries."},
    "recovery_id": {"type": "string", "minLength": 1, "description": "Compatibility alias for recoveryId."},
    "id": {"type": "string", "minLength": 1, "description": "Compatibility alias for recoveryId."},
    "checkpointId": {"type": "string", "minLength": 1, "description": "Exact checkpoint id associated with the recovery."},
    "checkpoint_id": {"type": "string", "minLength": 1, "description": "Compatibility alias for checkpointId."},
    "includeResolved": {"type": "boolean", "default": False},
    "include_resolved": {"type": "boolean", "description": "Compatibility alias for includeResolved."},
}

INTERRUPTED_APPLY_PREVIEW_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": dict(INTERRUPTED_APPLY_SELECTOR_PROPERTIES),
}

INTERRUPTED_APPLY_RESOLVE_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        **INTERRUPTED_APPLY_SELECTOR_PROPERTIES,
        "preview": {"type": "boolean"},
        **recovery_evidence_properties(),
        "note": {"type": "string", "maxLength": 2000, "description": "Recovery resolution note as plain text. Use actual line breaks for multiline notes."},
        "reason": {"type": "string", "maxLength": 2000, "description": "Compatibility alias for note. Use actual line breaks for multiline text."},
    },
}
