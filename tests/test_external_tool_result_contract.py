from __future__ import annotations

from external_tool_result_contract import (
    build_external_tool_error,
    canonical_result_facts,
    external_write_failure_view,
)
from agent_tool_result_contract import normalize_agent_tool_result


def test_no_change_requires_an_observation_except_for_session_actions():
    from external_tool_result_contract import receipt_operation_status

    for extra, status in [({}, "pending"), ({"after": False}, "done"), ({"observed": []}, "done"),
                          ({"readbackVerified": True}, "pending"), ({"toolActivated": True}, "done"),
                          ({"persistent": False}, "done")]:
        assert receipt_operation_status({"ok": True, "changed": False, **extra}, write=True) == status


def test_known_write_facts_take_precedence_over_explicit_unknown():
    from external_tool_result_contract import receipt_operation_status

    for facts, status in [
        ({"committed": True, "readback": {"value": 0}}, "done"),
        ({"committed": True, "readback": {"error": "read failed"}}, "partial"),
        ({"commitState": "partial", "readback": {"value": 0}}, "partial"),
        ({"committed": True}, "pending"),
        ({"requestSent": True, "executionInterrupted": True}, "unknown"),
        ({"requestSent": False}, "not_executed"),
    ]:
        assert receipt_operation_status({"status": "unknown", **facts}, write=True) == status


def test_written_receipt_with_failed_readback_is_partial():
    from external_tool_result_contract import receipt_operation_status

    for key in ("readback", "readbackEvidence"):
        raw = {"ok": True, "changed": True, "committed": True, key: {"error": "read failed"}}
        assert receipt_operation_status(raw, write=True) == "partial"
        raw[key] = {"value": 0}
        assert receipt_operation_status(raw, write=True) == "done"


def test_read_receipts_only_use_the_four_read_states():
    from external_tool_result_contract import receipt_operation_status

    for raw, status in [
        ({"ok": True}, "ok"), ({"matches": []}, "empty"), ({"hasMore": True}, "truncated"),
        ({"ok": False}, "failed"), ({"status": "unrecognised_status"}, "failed"),
        ({"status": "awaiting_approval", "question": {"blocking": True}}, "failed"),
    ]:
        assert receipt_operation_status(raw, write=False) == status


class StructuredWrapperError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Wrapper could not complete the call.")
        self.external_error = build_external_tool_error(
            error=str(self),
            error_code="wrapper_unknown",
            failure_layer="unknown",
            operation_kind="write",
            mutation_started=None,
            committed=None,
        )


def test_source_rejection_facts_beat_unknown_wrapper_facts_without_losing_raw_result() -> None:
    raw = {
        "ok": False,
        "errorCode": "core_pre_route_rejected",
        "error": "Core rejected before tool routing.",
        "failureLayer": "unity_core_pre_route",
        "failurePhase": "before_tool_routing",
        "toolRoutingStarted": False,
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
    }

    error = build_external_tool_error(
        raw_result=raw,
        exception=StructuredWrapperError(),
        operation_kind="write",
        tool="vrcforge_fixture_write",
    )

    assert error["schema"] == "vrcforge.external_tool_error.v1"
    assert error["errorCode"] == "core_pre_route_rejected"
    assert error["error"] == "Core rejected before tool routing."
    assert error["failureLayer"] == "unity_core_pre_route"
    assert error["toolRoutingStarted"] is False
    assert error["mutationStarted"] is False
    assert error["committed"] is False
    assert error["status"] == "not_executed"
    assert error["rawResult"] == raw
    assert external_write_failure_view(error)["mutationStarted"] is False


def test_missing_post_route_write_facts_remain_unknown() -> None:
    error = build_external_tool_error(
        error="Transport outcome is unknown.",
        error_code="transport_outcome_unknown",
        failure_layer="unity_core_transport",
        failure_phase="tool_dispatch_or_response",
        operation_kind="write",
        tool="vrcforge_fixture_write",
        tool_routing_started=None,
        mutation_started=None,
        committed=None,
    )

    assert error["mutationStarted"] is None
    assert error["committed"] is None
    assert error["status"] == "unknown"
    assert "commitState" not in error and "commitStateKnown" not in error


def test_canonical_facts_preserve_dispatch_retry_and_exact_recovery_flags() -> None:
    facts = canonical_result_facts(
        [
            {
                "ok": False,
                "errorCode": "write_response_timeout",
                "error": "The write response timed out after dispatch.",
                "toolRoutingStarted": True,
                "mutationStarted": None,
                "committed": None,
                "commitState": "unknown",
                "retryable": True,
                "checkpointRecoveryRequired": True,
                "temporaryCleanupRequired": False,
            }
        ],
        success=False,
        status="failed",
    )

    assert facts["toolRoutingStarted"] is True
    assert facts["retryable"] is False
    assert facts["safeToRetry"] is False
    assert facts["checkpointRecoveryRequired"] is True
    assert facts["temporaryCleanupRequired"] is False


def test_external_retry_disposition_is_consistent_with_effect_evidence():
    cases = [
        ("unknown", True, True, False),
        ("partial", True, True, False),
        ("complete", True, True, False),
        ("not_started", True, False, False),
        ("not_started", True, True, True),
    ]
    for state, technical_retry, raw_safe, expected in cases:
        raw = {"ok": False, "error": {"code": "unity_retry_probe", "retryable": technical_retry},
               "retryable": technical_retry, "safeToRetry": raw_safe, "commitState": state,
               "mutationStarted": False if state == "not_started" else None, "committed": False if state == "not_started" else None}
        error = build_external_tool_error(raw_result=raw, operation_kind="write")
        view = external_write_failure_view(error)
        outcome = normalize_agent_tool_result({**raw, "errorDetails": error}, fallback_summary="Write failed.", write=True)
        for projection in (error, view, outcome):
            assert projection["safeToRetry"] is expected, state
            assert projection["retryable"] is expected, state
        assert outcome["error"]["retryable"] is expected, state


def test_mcp_write_projection_does_not_reapply_stale_outer_retryability(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    response = gateway._external_mcp_write_result("vrcforge_write_asset", {
        "status": "failed", "ok": False, "commitState": "unknown",
        "retryable": True, "safeToRetry": False,
        "errorDetails": {"retryable": True, "commitState": "unknown"},
        "writeFailure": {"retryable": True, "commitState": "unknown"},
        "error": {"code": "write_response_timeout", "retryable": True},
    })
    for projection in (response, response["outcome"], response["errorDetails"], response["writeFailure"]):
        assert projection["retryable"] is False
        assert projection["safeToRetry"] is False
    assert response["outcome"]["error"]["retryable"] is False
    assert response["error"]["retryable"] is False


def test_no_write_commit_facts_clear_stale_unknown_recovery_projection() -> None:
    raw = {
        "ok": False,
        "status": "failed",
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "recovery": {
            "required": True,
            "reason": "Commit state is unknown; preserve the current state.",
        },
    }

    facts = canonical_result_facts([raw], success=False, status="not_executed")

    assert facts["mutationStarted"] is False
    assert facts["committed"] is False
    assert "commitState" not in facts
    assert facts["recovery"] == {"required": False, "reason": "No mutation started."}

    error = build_external_tool_error(raw_result=raw, operation_kind="write")
    assert error["status"] == "not_executed"
    assert error["recovery"] == facts["recovery"]
    assert external_write_failure_view(error)["recovery"] == facts["recovery"]
    normalized = normalize_agent_tool_result(
        {**raw, "errorDetails": error},
        fallback_summary="Write failed.",
        write=True,
    )
    assert normalized["status"] == "not_executed"
    assert normalized["recovery"] == facts["recovery"]


def test_no_write_commit_facts_preserve_explicit_checkpoint_recovery() -> None:
    raw = {
        "ok": False,
        "status": "failed",
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "checkpointRecoveryRequired": True,
        "recovery": {"required": True, "reason": "Explicit recovery requirement."},
    }

    facts = canonical_result_facts([raw], success=False, status="not_executed")

    assert "commitState" not in facts
    assert facts["checkpointRecoveryRequired"] is True
    assert facts["recovery"] == raw["recovery"]


def test_unknown_commit_facts_remain_conservative() -> None:
    facts = canonical_result_facts(
        [
            {
                "ok": False,
                "status": "failed",
                "mutationStarted": None,
                "committed": None,
                "commitState": "unknown",
            }
        ],
        success=False,
        status="unknown",
    )

    assert "commitState" not in facts
    assert facts["recovery"]["required"] is True


def test_write_failure_view_only_exposes_known_retryability() -> None:
    unknown = build_external_tool_error(
        error="Unity was busy before the write started.",
        operation_kind="write",
        mutation_started=False,
        committed=False,
    )

    assert unknown["retryable"] is None
    assert "retryable" not in external_write_failure_view(unknown)

    for retryable in (False, True):
        known = build_external_tool_error(
            error="Known failure.",
            operation_kind="write",
            mutation_started=False,
            committed=False,
            retryable=retryable,
        )
        assert external_write_failure_view(known)["retryable"] is retryable


def test_exception_canonical_raw_result_is_preserved_once() -> None:
    class BoundaryError(RuntimeError):
        pass

    exc = BoundaryError("gateway rejected")
    exc.external_error = build_external_tool_error(
        error="gateway rejected",
        error_code="http_403",
        failure_layer="external_gateway_http",
        failure_phase="gateway_http_rejection",
        raw_result={"ok": False, "error": "Gateway disabled."},
        mutation_started=False,
        committed=False,
    )

    error = build_external_tool_error(
        error=str(exc),
        error_code="bridge_connection_error",
        failure_layer="external_stdio_http_transport",
        failure_phase="preflight_manifest_request",
        exception=exc,
        mutation_started=False,
        committed=False,
    )

    assert error["errorCode"] == "http_403"
    assert error["failureLayer"] == "external_gateway_http"
    assert error["rawResult"] == {"ok": False, "error": "Gateway disabled."}
    assert "rawResult" not in error["exception"]


def test_native_permission_error_has_stable_non_retryable_code() -> None:
    exc = PermissionError(
        r"path is outside every authorized root: C:\ungranted\diagnostic-logs"
    )

    error = build_external_tool_error(
        exception=exc,
        operation_kind="read",
        tool="list_directory",
        tool_routing_started=True,
        mutation_started=False,
        committed=False,
    )
    outcome = normalize_agent_tool_result(
        {
            "ok": False,
            "status": "failed",
            "error": str(exc),
            "errorDetails": error,
        },
        fallback_summary="List the directory.",
        write=False,
    )

    assert error["errorCode"] == "permission_denied"
    assert error["retryable"] is False
    assert str(error["error"]) == str(exc)
    assert outcome["error"]["code"] == "permission_denied"
    assert outcome["error"]["retryable"] is False
    assert str(outcome["failureCause"]["message"]) == str(exc)


def test_permission_error_keeps_an_explicit_error_code() -> None:
    exc = PermissionError("provider supplied a more specific denial")
    exc.error_code = "workspace_policy_denied"

    error = build_external_tool_error(exception=exc, operation_kind="read")

    assert error["errorCode"] == "workspace_policy_denied"
    assert error["retryable"] is False


def test_external_error_exposes_shared_cause_facts_without_dropping_raw_result() -> None:
    raw = {
        "ok": False,
        "errorCode": "upload_failed",
        "error": "Upload failed after readback.",
        "failureLayer": "vrchat_sdk_upload",
        "failurePhase": "upload",
        "observed": {"remoteId": "new"},
        "expected": {"visibility": "private"},
        "delta": {"visibility": ["public", "private"]},
        "evidence": [{"ref": "upload-job-1", "kind": "sdk_job"}],
        "causeChain": [{"code": "sdk_rejected"}],
        "nextAction": "Inspect the SDK error.",
        "recovery": {"manual": True},
    }
    error = build_external_tool_error(raw_result=raw, operation_kind="write")
    assert "success" not in error
    assert error["status"] == "unknown"
    assert error["failureLayer"] == "vrchat_sdk_upload"
    assert error["failurePhase"] == "upload"
    assert error["observed"] == raw["observed"]
    assert error["expected"] == raw["expected"]
    assert error["delta"] == raw["delta"]
    assert error["evidence"] == raw["evidence"]
    assert error["causeChain"] == raw["causeChain"]
    assert error["nextAction"] == raw["nextAction"]
    assert error["recovery"] == raw["recovery"]
    assert error["rawResult"] == raw
    write_failure = external_write_failure_view(error)
    assert "success" not in write_failure
    assert write_failure["status"] == "unknown"
    assert write_failure["failureCause"] == error["failureCause"]
    assert write_failure.get("rootCause") == error.get("rootCause")


def test_successful_gameobject_layer_is_not_misclassified_as_failure_layer() -> None:
    facts = canonical_result_facts(
        [
            {
                "ok": True,
                "name": "Avatar",
                "layer": 0,
                "layerName": "Default",
                "phase": "inspection_complete",
                "message": "The GameObject was inspected.",
            }
        ],
        success=True,
        status="ok",
    )

    assert facts == {}


def test_nested_details_keep_explicit_failure_cause_fields() -> None:
    facts = canonical_result_facts(
        [
            {
                "ok": False,
                "errorCode": "fixture_read_failed",
                "error": "The exact Unity read failed.",
                "details": {
                    "failureLayer": "unity_read",
                    "failurePhase": "descriptor_normalization",
                },
            }
        ],
        success=False,
        status="failed",
    )

    assert facts["failureLayer"] == "unity_read"
    assert facts["failurePhase"] == "descriptor_normalization"
    assert facts["failureCause"] == {
        "code": "fixture_read_failed",
        "message": "The exact Unity read failed.",
        "failureLayer": "unity_read",
        "failurePhase": "descriptor_normalization",
    }
    assert facts["rootCause"] == facts["failureCause"]


def test_component_rejection_recommended_action_reaches_both_contracts() -> None:
    # Actual Core shape after the adapter flattens RejectedBeforeMutation.data.
    raw = {
        "ok": False, "success": False,
        "code": "component_property_rejected_before_mutation",
        "error": "The supplied object reference does not match this serialized field.",
        "failureLayer": "unity_editor_tool", "failurePhase": "value_conversion",
        "mutationStarted": False, "committed": False, "commitState": "not_started",
        "details": {
            "componentType": "FixtureMaterialSetter",
            "serializedPropertyPath": "entries.Array.data[0].material",
            "recommendedAction": "Read the serialized field type, then supply a matching asset object reference.",
        },
    }
    expected = raw["details"]["recommendedAction"]
    internal = normalize_agent_tool_result(raw, fallback_summary="Write failed.", write=True)
    external = build_external_tool_error(raw_result=raw, operation_kind="write")
    assert internal["nextAction"] == external["nextAction"] == expected
    assert internal["error"]["nextActions"] == [expected]
    assert internal["mutationStarted"] is False
    assert external["rawResult"] == raw


def test_explicit_structured_next_action_is_not_replaced_by_recommended_text() -> None:
    action = {"tool": "vrcforge_get_property", "arguments": {"serializedPropertyPath": "entries.Array.size"}}
    raw = {
        "ok": False, "error": "Inspect the current collection before setting an element.",
        "code": "serialized_index_out_of_range",
        "nextAction": action,
        "details": {"recommendedAction": "Read the collection size."},
    }
    internal = normalize_agent_tool_result(raw, fallback_summary="Write failed.", write=True)
    external = build_external_tool_error(raw_result=raw, operation_kind="write")
    assert internal["nextAction"] == external["nextAction"] == action
    assert internal["error"]["nextActions"] == []
