"""Approval fields shared by the tool catalogues and their preview/write pairing."""
from collections.abc import Mapping


def recovery_evidence_properties():
    return {
        "evidenceActionIds": {
            "type": "array", "items": {"type": "string", "minLength": 1},
            "description": "IDs of successful read actions in this session after the interruption. Together their results must cover every affected target.",
        },
        "disposition": {
            "type": "string", "enum": ["confirmed_applied", "confirmed_not_applied", "dismissed_without_verification"],
            "default": "dismissed_without_verification",
            "description": "Only host-verified evidence can settle the original write. A note alone dismisses the recovery.",
        },
    }


def checkpoint_choice_schema():
    return {
        "type": "object",
        "description": (
            "Session checkpoint switch: mode=skip disables checkpoints until the user explicitly re-enables them with mode=require. "
            "Change only on explicit user instruction and copy it into quote. Omit to retain the current session setting; new sessions default to checkpoints enabled."
        ),
        "required": ["mode", "quote"],
        "properties": {
            "mode": {"type": "string", "enum": ["skip", "require"]},
            "quote": {"type": "string", "minLength": 1},
        },
        "additionalProperties": False,
    }


def confirmation_schema():
    return {
        "type": "object",
        "description": (
            "The confirmation object returned by the first write call. After the user reviews "
            "the request in VRCForge, resend it to execute the stored prepared call."
        ),
        "properties": {
            "schema": {"type": "string"},
            "operationId": {"type": "string"},
            "targetTool": {"type": "string"},
            "decisionSurface": {"type": "string"},
        },
    }


def same_action_input_schema(preview, write):
    if preview == write:
        return True
    properties = write.get("properties")
    if not isinstance(properties, Mapping):
        return False
    # Ignore only optional controls added to the writer by the two projections.
    # A business field with the same name still describes the action.
    action = dict(properties)
    for name, schema in (("checkpointChoice", checkpoint_choice_schema), ("confirmation", confirmation_schema)):
        if (name in action and name not in (preview.get("properties") or {})
                and name not in (write.get("required") or ()) and action[name] == schema()):
            del action[name]
    return preview == {**write, "properties": action}
