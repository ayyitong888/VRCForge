import jsonschema
import pytest

from unity_tool_schema_projection import (
    canonical_unity_read_tool_input_schema,
    canonical_unity_write_tool_input_schema,
)


def test_interrupted_apply_recovery_public_schemas_expose_real_handler_fields():
    listed = canonical_unity_read_tool_input_schema("vrcforge_list_interrupted_apply_recoveries")
    jsonschema.validate({"projectRoot": "D:/Unity", "limit": 20, "includeResolved": True}, listed)
    jsonschema.validate({"project_root": "D:/Unity", "include_resolved": False}, listed)
    assert listed["properties"]["limit"]["maximum"] == 500

    preview = canonical_unity_read_tool_input_schema("vrcforge_preview_interrupted_apply_recovery")
    jsonschema.validate({"recoveryId": "recovery-1"}, preview)
    jsonschema.validate({"checkpoint_id": "checkpoint-1", "include_resolved": True}, preview)
    assert {"recoveryId", "recovery_id", "id", "checkpointId", "checkpoint_id"} <= set(preview["properties"])

    resolve = canonical_unity_read_tool_input_schema("vrcforge_resolve_interrupted_apply_recovery")
    jsonschema.validate({"recovery_id": "recovery-1", "preview": False, "reason": "handled"}, resolve)
    jsonschema.validate({"recoveryId": "recovery-1", "preview": False, "note": "handled"}, resolve)
    jsonschema.validate({"recoveryId": "recovery-1", "preview": True}, resolve)

    # resolve is registered through the supervised write route; exercise the
    # same canonical entry point used to project write-tool descriptors.
    write = canonical_unity_write_tool_input_schema("vrcforge_resolve_interrupted_apply_recovery")
    jsonschema.validate({"recoveryId": "recovery-1", "preview": False}, write)
    jsonschema.validate({"recoveryId": "recovery-1", "disposition": "confirmed_applied",
                         "evidenceActionIds": ["observation"]}, write)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"disposition": "done"}, write)
    assert write["properties"]["recoveryId"]["minLength"] == 1
    assert write["properties"]["preview"] == resolve["properties"]["preview"]


def test_checkpoint_restore_schema_declares_recovery_id_and_rejects_internal_prepare_marker():
    restore = canonical_unity_write_tool_input_schema("vrcforge_restore_checkpoint")
    jsonschema.validate(
        {"checkpointId": "checkpoint-1", "recoveryId": "recovery-1", "preview": False},
        restore,
    )
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(
            {
                "checkpointId": "checkpoint-1",
                "preview": False,
                "_restorePrepareForRecovery": {"ok": True},
            },
            restore,
        )
