from __future__ import annotations
from backend.context import assembly as context_assembly
from backend.context import observations
from backend.unity import approved_writes

from contextlib import nullcontext

import pytest
from backend.common import values as backend_values
from tool_failure_guidance import IncompleteToolReceiptWarning

from agent_tool_result_contract import (
    completion_gate_plan,
    normalize_agent_tool_result,
)
from agent_task_loop import _bounded_outcome
from external_tool_result_contract import build_external_tool_error
from backend.context.observations import RUNTIME_PLANNER_CAUSAL_OBSERVATION_MAX_CHARS


@pytest.mark.parametrize("failure", [False, True])
def test_unity_write_journal_warning_survives_app_and_external_receipts(monkeypatch, failure):
    import dashboard_server
    from test_parameter_bit_packing import apply_payload, bind_authoritative_preview, preview_payload, wrapper

    args, _ = bind_authoritative_preview(wrapper(), preview_payload())
    notice = "Some previous write receipts could not be restored."
    result = {"success": True, "journalWarnings": [notice], "data": apply_payload(args["arguments"])}
    if failure:
        result.update(success=False, code="test_write_failed", error="test write did not run",
                      data={"mutationStarted": False, "commitState": "not_started"})
    monkeypatch.setattr(approved_writes, "load_dashboard_settings", lambda *_: None)
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", lambda *_args, **_kwargs: backend_values.McpResult(
        exit_code=int(failure), stdout="", stderr="",
        payload={"structuredContent": result, "isError": failure},
    ))
    receipt = approved_writes.unity_mcp_write_sync(args)
    assert receipt["ok"] is not failure, receipt
    status = "not_executed" if failure else "pending"
    for surface in ("internal", "external"):
        outcome = normalize_agent_tool_result(receipt, fallback_summary="write", write=True, surface=surface)
        assert outcome["status"] == status, outcome
        assert outcome["data"]["journalWarnings"] == [notice]


def test_legacy_component_restore_carries_partial_and_order_guidance():
    from external_tool_result_contract import receipt_operation_status

    core = {"ok": True, "status": "partial", "phase": "rollback_scene",
            "partialRestore": True, "mutationStarted": True, "revertedCount": 1,
            "what": "组件及字段已恢复。", "why": "旧删除日志未记录原组件位置，顺序无法验证。",
            "next": {"action": "follow_instruction", "instruction": "请读回当前组件顺序。"}}
    wrapper = {"ok": True, "status": "partial", "strategy": "scene_precision",
               "partialRestore": False, "unitySceneRollback": core}
    for value in (core, wrapper):
        normalized = normalize_agent_tool_result(value, write=True, fallback_summary="rollback")
        assert receipt_operation_status(value, write=True) == normalized["status"] == "partial"
        assert normalized["why"] == core["why"]
        assert normalized["next"] == core["next"]
    failed = {**core, "ok": False, "status": "rollback_failed"}
    assert receipt_operation_status(failed, write=True) == "rollback_failed"


def test_no_change_exposes_the_observed_value_including_falsy_values():
    for value in (False, 0, []):
        raw = {"ok": True, "changed": False, "after": value}
        result = normalize_agent_tool_result(raw, write=True, fallback_summary="Write property")
        assert result["status"] == "done"
        assert result["readbackEvidence"]["after"] == value
        assert type(result["readbackEvidence"]["after"]) is type(value)
    for extra in ({}, {"arguments": {"after": False}}, {"targetValue": 1}):
        result = normalize_agent_tool_result({"ok": True, "changed": False, **extra}, write=True,
                                             fallback_summary="Write property")
        assert result["status"] == "pending"
        assert "readbackEvidence" not in result


def test_normalized_registered_results_describe_values_and_page_extent():
    from tests.test_native_runtime_gateway import setup_gateway
    from tempfile import TemporaryDirectory
    from pathlib import Path

    with TemporaryDirectory() as directory:
        gateway, _, _ = setup_gateway(Path(directory), [])
        name = "vrcforge_read_text_file"
        page = {"hasMore": True, "returnedItems": 2, "offset": 3, "totalItems": 8,
                "nextRequest": {"tool": name, "arguments": {"offset": 5}}}
        for raw, status, facts in [
            ({"createCapable": False, "templates": []}, "ok", ["createCapable=false", "templates=0"]),
            ({"matches": []}, "empty", ["matches=0"]),
            (page, "truncated", ["offset=3", "returnedItems=2", "totalItems=8", "nextOffset=5"]),
        ]:
            gateway._tools[name].handler = lambda _, raw=raw: raw
            payload = gateway._runtime_skill_executor.execute(name, {}, "test")
            outcome = payload["outcome"]
            assert payload["summary"] == outcome["summary"]
            assert outcome["status"] == status
            assert all(fact in outcome["summary"] for fact in facts), outcome["summary"]
            if status == "truncated":
                assert outcome["nextRequest"] == page["nextRequest"]


def test_argument_rejection_preserves_no_change_and_specific_diagnosis():
    from external_tool_result_contract import tool_argument_recovery
    message = "Execution is already active. Choose a currently available action."
    raw = {**tool_argument_recovery([{"path": "action", "code": "already_in_execution"}]),
           "status": "failed", "error": {"type": "input", "summary": message, "retryable": True}}
    outcome = normalize_agent_tool_result(raw, fallback_summary=message, write=False)
    assert outcome["toolRoutingStarted"] is outcome["mutationStarted"] is outcome["committed"] is False
    assert outcome["recovery"]["required"] is False
    assert outcome["error"]["retryable"] is outcome["safeToRetry"] is True
    assert outcome["why"] == outcome["summary"] == message


def test_failure_preserves_browser_correction_and_prefers_reported_error():
    from types import SimpleNamespace
    from backend.desktop.browser import execute_browser_turn
    from backend.desktop.browser_service import BrowserService

    context = SimpleNamespace(session_id="session", turn_id="turn", client_turn_id="client", browser_parent_turn_id="")
    raw = execute_browser_turn(BrowserService(), context, {"operation": "open", "url": ""},
                               full_permission=False, cancel_requested=lambda **_: False)
    assert raw["status"] == "failed"
    assert normalize_agent_tool_result(raw, write=False)["summary"] == raw["summary"]
    partial = {"status": "partial", "summary": "Only one step completed.", "error": {"message": "Readback failed."}}
    assert normalize_agent_tool_result(partial, write=True)["summary"] == "Readback failed."
    failed = {"status": "failed", "summary": "Operation stopped.", "error": {"reason": "Unsupported input."}}
    assert normalize_agent_tool_result(failed, write=False)["summary"] == "Unsupported input."
    unknown = {"status": "unknown", "completionKnown": False, "summary": "Inspect the original write.",
               "error": {"code": "observation_error"}, "result": {"status": "failed", "errorCode": "readback_failed"}}
    assert normalize_agent_tool_result(unknown, write=True)["summary"] == unknown["summary"]


@pytest.mark.parametrize("total_field", ["textTotalChars", "totalChars"])
def test_text_page_summary_and_outcome_share_returned_progress(total_field):
    from operation_context import public_tool_receipt

    page = {"hasMore": True, "textOffset": 0, total_field: 239060, "previewTruncated": True,
            "nextRequest": {"tool": "read_tool_result", "arguments": {"textOffset": 10360}}}
    outcome = public_tool_receipt(page, write=False, tool="read_tool_result")["outcome"]
    assert outcome[total_field] == 239060
    assert outcome["nextTextOffset"] == 10360
    assert outcome["previewTruncated"] is True
    assert all(fact in outcome["summary"] for fact in
               (f"{total_field}=239060", "nextTextOffset=10360", "previewTruncated=true"))


def test_interrupted_envelope_preserves_completed_write_or_partial_step_facts():
    for facts, status in [
        ({"committed": True, "readback": {"value": 17}}, "done"),
        ({"committed": True}, "pending"),
        ({"commitState": "partial", "readback": {"value": 17}}, "partial"),
        ({"executionInterrupted": True, "requestSent": True}, "unknown"),
        ({"requestSent": False}, "not_executed"),
    ]:
        result = normalize_agent_tool_result({
            "status": "unknown", **facts, "what": "Write", "why": "Connection ended",
            "next": {"action": "follow_instruction", "instruction": "Read target first"},
        }, fallback_summary="Write", write=True)
        assert result["status"] == status
        if status == "done":
            assert result["readback"] == {"value": 17}


def test_write_with_readback_error_keeps_written_fact_and_failed_observation():
    for key in ("readback", "readbackEvidence"):
        for body, status in [({"error": "read failed"}, "partial"), ({"value": 0}, "done")]:
            raw = {"ok": True, "changed": True, "committed": True, "readbackVerified": True,
                   key: body, "what": "Wrote the property", "why": "Inspect the readback",
                   "next": {"action": "follow_instruction", "instruction": "Read the property again"}}
            result = normalize_agent_tool_result(raw, fallback_summary="Write property", write=True)
            assert result["status"] == status
            if status == "partial":
                assert result["committed"] is True
                assert result["readbackError"] == "read failed"
                assert {"kind": "readback", "state": "failed"} in result["verification"]["checks"]
                assert "readbackEvidence" not in result


def test_read_outputs_preserve_failure_guidance_in_each_surface():
    for surface in ("internal", "external"):
        for raw, status in [({"ok": True}, "ok"), ({"matches": []}, "empty"),
                            ({"ok": True, "status": "warnings_found"}, "ok"),
                            ({"truncated": True}, "truncated"), ({"ok": False}, "failed"),
                            ({"status": "unrecognised_status"}, "failed"), ({"status": "awaiting_approval"}, "failed")]:
            raw = {**raw, "what": "请求读取场景", "why": "需要选择目标", "next": {"action": "follow_instruction", "instruction": "选择要读的场景"}}
            with pytest.warns(IncompleteToolReceiptWarning) if raw.get("status") == "unrecognised_status" else nullcontext():
                result = normalize_agent_tool_result(raw, fallback_summary="读取场景", write=False, surface=surface)
            assert result["status"] == status
            if status == "failed":
                assert result["why"] == raw["why"]
                assert result["next"]["instruction"] == raw["next"]["instruction"]


def test_internal_and_external_outcomes_project_the_same_cause_facts() -> None:
    raw = {
        "ok": False,
        "status": "failed",
        "errorCode": "readback_mismatch",
        "error": "The observed value differs from the approved value.",
        "failureLayer": "unity_tool_handler",
        "failurePhase": "readback",
        "failureCause": {"code": "readback_mismatch", "message": "Value differs."},
        "rootCause": "source asset drift",
        "observed": {"value": 1},
        "expected": {"value": 0},
        "delta": {"value": 1},
        "evidence": [{"ref": "readback-1", "kind": "unity_readback"}],
        "causeChain": [{"code": "source_asset_changed"}],
        "nextAction": "Re-run preview.",
        "recovery": {"required": True},
    }
    internal = normalize_agent_tool_result(raw, fallback_summary="Readback failed.", write=True)
    external = build_external_tool_error(raw_result=raw, operation_kind="write")
    shared = (
        "success", "status", "failureLayer", "failurePhase", "failureCause", "rootCause",
        "observed", "expected", "delta", "evidence", "causeChain", "nextAction", "recovery",
    )
    assert {key: internal.get(key) for key in shared} == {key: external.get(key) for key in shared}


def test_internal_and_external_outcomes_share_commit_persistence_and_readback_facts() -> None:
    raw = {
        "ok": True,
        "status": "completed",
        "pending": False,
        "sceneSaved": True,
        "committed": True,
        "commitState": "complete",
        "componentCountBefore": 0,
        "componentCountAfter": 1,
    }
    from external_tool_result_contract import DELETED_STATUS_FIELDS

    internal = normalize_agent_tool_result(raw, fallback_summary="Write completed.", write=True)
    external = build_external_tool_error(raw_result=raw, operation_kind="write")
    state_fields = ("status", "persistenceState", "committed")

    assert {key: internal.get(key) for key in state_fields} == {
        "status": "pending",
        "persistenceState": "persisted",
        "committed": True,
    }
    assert internal["persistenceState"] == external["persistenceState"]
    assert internal["committed"] == external["committed"]
    assert not (set(internal) & DELETED_STATUS_FIELDS)
    assert not (set(external) & DELETED_STATUS_FIELDS)


def test_unknown_commit_keeps_its_state_and_preserves_explicit_persistence() -> None:
    raw = {
        "ok": True,
        "commitState": "unknown",
        "committed": True,
        "persistenceState": "persisted",
    }
    outcome = normalize_agent_tool_result(raw, fallback_summary="Write completed.", write=True)

    assert "commitState" not in outcome and "readbackState" not in outcome
    assert outcome["status"] in {"pending", "unknown"}
    assert outcome["persistenceState"] == "persisted"


def test_gateway_retry_projection_keeps_an_already_verified_install_complete() -> None:
    raw = {
        "ok": True,
        "status": "done",
        "readback": {"packageId": "vrchat.blackstartx.gesture-manager", "version": "3.9.9"},
        "readbackVerified": True,
    }
    gateway_result = {
        "status": "done",
        "requestId": "call_fixture",
        "tool": "vrcforge_package_install_request",
        "result": raw,
        "outcome": {
            "schema": "vrcforge.tool_result.v1",
            "status": "done",
            "committed": True,
            "persistenceState": "persisted",
        },
    }
    approved_result = {
        "status": "done",
        "approvalId": "approval_fixture",
        "result": raw,
        "outcome": gateway_result["outcome"],
    }
    for wrapped_result in (gateway_result, approved_result):
        outcome = normalize_agent_tool_result(wrapped_result, fallback_summary="Install package", write=True)
        assert outcome["status"] == "done"
        assert outcome["persistenceState"] == "persisted"
        assert "commitState" not in outcome and "readbackState" not in outcome
        assert "nextAction" not in outcome


def test_verified_readback_requires_independent_readback_evidence() -> None:
    raw = {
        "ok": True,
        "committed": True,
        "commitState": "committed",
        "saved": True,
        "verified": True,
    }
    outcome = normalize_agent_tool_result(raw, fallback_summary="Write completed.", write=True)
    assert outcome["status"] == "pending"
    assert outcome["persistenceState"] == "persisted"
    assert "readbackEvidence" not in outcome

    verified = normalize_agent_tool_result(
        {**raw, "readback": {"target": "observed"}},
        fallback_summary="Write completed.",
        write=True,
    )
    assert verified["status"] == "done"
    assert verified["readback"] == {"target": "observed"}


def test_non_write_operation_requires_a_top_level_readback_receipt() -> None:
    for raw, expected_status, expected_verif in (
        ({"ok": True, "readbackVerified": True}, "ok", "passed"),
        ({"ok": True, "data": {"readbackVerified": True}}, "ok", "not_required"),
        ({"ok": False, "readbackVerified": True}, "failed", "passed"),
    ):
        result = normalize_agent_tool_result(raw, fallback_summary="Conversation creation", write=False)
        assert result["status"] == expected_status
        assert result["verification"]["state"] == expected_verif
        assert "readbackState" not in result


def test_shared_completion_facts_normalize_no_change_without_claiming_readback() -> None:
    outcome = normalize_agent_tool_result(
        {"ok": True, "committed": True, "commitState": "no_change", "saved": True},
        fallback_summary="Write completed.",
        write=True,
    )

    assert outcome["status"] == "pending"
    assert "readbackEvidence" not in outcome
    assert outcome["changed"] is False
    assert outcome["persistenceState"] == "persisted"
    assert "commitState" not in outcome and "readbackState" not in outcome


def test_completed_setup_with_save_scene_false_is_not_reported_as_persisted() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": True,
            "status": "completed",
            "committed": True,
            "commitState": "complete",
            "sceneSaved": False,
        },
        fallback_summary="Setup Outfit",
        write=True,
    )

    assert outcome["status"] == "pending"
    assert outcome["persistenceState"] == "handler_reported"


def test_explicit_verification_failures_use_shared_failed_status() -> None:
    for raw in (
        {"ok": True, "readbackState": "failed"},
        {"ok": True, "persistenceState": "failed"},
    ):
        outcome = normalize_agent_tool_result(raw, fallback_summary="Write completed.", write=True)
        assert outcome["status"] == "partial"
    # Console verification alone does not fail the tool result anymore.
    console = normalize_agent_tool_result(
        {"ok": True, "readbackVerified": True, "consoleVerification": {"status": "failed", "summary": "compile errors remain"}},
        fallback_summary="Write completed.",
        write=True,
    )
    assert console["status"] == "done"


def test_nested_tool_failure_cannot_be_wrapped_as_success() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": True,
            "result": {
                "ok": False,
                "status": "failed",
                "code": "unity_read_failed",
                "error": "Unity readback failed.",
            },
        },
        fallback_summary="Read the Unity state.",
        write=False,
    )

    assert outcome["schema"] == "vrcforge.tool_result.v1"
    assert outcome["status"] == "failed"
    assert outcome["summary"] == "Unity readback failed."
    assert outcome["error"] == {
        "type": "tool",
        "code": "unity_read_failed",
        "likelyCauses": [],
        "nextActions": [],
        "retryable": False,
    }
    assert outcome["verification"] == {"state": "not_required", "checks": []}


def test_internal_outcome_preserves_canonical_failure_facts_for_planner_diagnostics() -> None:
    source_error = {
        "schema": "vrcforge.external_tool_error.v1",
        "errorCode": "unity_core_contract_invalid",
        "error": "Core descriptor is invalid.",
        "failureLayer": "unity_core_pre_route",
        "failurePhase": "core_handshake",
        "toolRoutingStarted": False,
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "retryable": False,
        "checkpointRecoveryRequired": False,
        "temporaryCleanupRequired": False,
        "rawResult": {"causeCode": "unity_core_contract_invalid", "private": "bounded-not-promoted-to-summary"},
    }

    outcome = normalize_agent_tool_result(
        {"ok": False, "status": "failed", "errorDetails": source_error},
        fallback_summary="Read Unity state.",
        write=False,
    )

    assert outcome["status"] == "failed"
    assert outcome["summary"] == "Core descriptor is invalid."
    assert outcome["error"]["code"] == "unity_core_contract_invalid"
    assert outcome["diagnostics"]["schema"] == "vrcforge.internal_tool_diagnostics.v1"
    assert outcome["diagnostics"]["sourceError"]["failureLayer"] == "unity_core_pre_route"
    assert outcome["diagnostics"]["sourceError"]["mutationStarted"] is False
    assert "commitState" not in outcome["diagnostics"]["sourceError"]
    assert outcome["diagnostics"]["sourceError"]["rawResult"]["causeCode"] == "unity_core_contract_invalid"


def test_structured_tool_error_preserves_only_bounded_correction_fields() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": False,
            "status": "failed",
            "error": {
                "type": "unity_core",
                "code": "unity_core_not_ready",
                "message": "The selected Unity project has not started its Core bridge.",
                "likelyCauses": ["Unity is compiling", "The wrong project is selected"],
                "nextActions": ["Wait for compilation", "Select the open Unity project"],
                "retryable": True,
                "rawDump": "must-not-be-projected",
            },
        },
        fallback_summary="Read Unity state.",
        write=False,
    )

    assert outcome["status"] == "failed"
    assert outcome["summary"] == "The selected Unity project has not started its Core bridge."
    assert outcome["error"] == {
        "type": "unity_core",
        "code": "unity_core_not_ready",
        "likelyCauses": ["Unity is compiling", "The wrong project is selected"],
        "nextActions": ["Wait for compilation", "Select the open Unity project"],
        "retryable": True,
    }
    assert "rawDump" not in str(outcome)


def test_visual_provider_error_preserves_bounded_route_and_image_disposition() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": False,
            "status": "needs_user_action",
            "summary": (
                "DeepSeek · deepseek-chat (source=main, errorType=provider_rejected): "
                "HTTP 400 images are not supported. Original images were discarded."
            ),
            "error": {
                "type": "provider_rejected",
                "code": "provider_rejected",
                "summary": "HTTP 400 images are not supported",
                "retryable": False,
                "provider": "deepseek",
                "providerLabel": "DeepSeek",
                "model": "deepseek-chat",
                "source": "main",
                "retainImages": False,
                "disposition": "discarded",
                "rawResponse": "must-not-be-projected",
            },
        },
        fallback_summary="Audit the managed images.",
        write=False,
    )

    assert outcome["status"] == "failed"
    assert "HTTP 400 images are not supported" in outcome["summary"]
    assert outcome["error"] == {
        "type": "provider_rejected",
        "code": "provider_rejected",
        "likelyCauses": [],
        "nextActions": [],
        "retryable": False,
        "provider": "deepseek",
        "providerLabel": "DeepSeek",
        "model": "deepseek-chat",
        "source": "main",
        "retainImages": False,
        "disposition": "discarded",
    }
    assert "rawResponse" not in str(outcome)


def test_unverified_write_requires_user_action_and_blocks_completion_claim() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": True,
            "summary": "Blendshape values were applied.",
            "readbackVerified": False,
            "visualProof": {
                "status": "unavailable",
                "reason": "No exact target screenshot was captured.",
            },
        },
        fallback_summary="Apply Blendshape values.",
        write=True,
    )

    assert outcome["status"] == "partial"
    assert outcome["verification"]["state"] == "needs_user_action"
    assert outcome["verification"]["checks"] == [
        {"kind": "readback", "state": "failed"},
        {"kind": "visual", "state": "unavailable"},
    ]

    gated = completion_gate_plan(
        {
            "summary": "The task is complete.",
            "reply": "完成了。",
            "nextStep": "done",
            "continueLoop": True,
            "completionClaim": {"satisfied": True},
        },
        outcome,
    )
    assert gated is not None
    assert gated["nextStep"] == "tool_failed"
    assert gated["businessStatus"]["message"] == outcome["summary"]
    assert gated["summary"] == "The task is complete."
    assert gated["reply"] == "完成了。"


def test_completion_gate_preserves_explicit_honest_failure_reply() -> None:
    gated = completion_gate_plan(
        {
            "summary": "done",
            "reply": "已读取日志，但仍有一步失败，不能确认整体完成。",
            "nextStep": "done",
            "completionClaim": {"satisfied": False},
        },
        {"status": "failed", "summary": "原始读取动作失败。"},
    )
    assert gated is not None
    assert gated["nextStep"] == "tool_failed"
    assert gated["reply"].startswith("已读取日志")
    assert gated["completionGate"]["modelFailureReplyPreserved"] is True


def test_completion_gate_keeps_model_words_beside_conflicting_tool_state() -> None:
    gated = completion_gate_plan(
        {"reply": "看起来完成了。", "completionClaim": {"satisfied": True}},
        {"status": "failed", "summary": "读取失败。"},
    )
    assert gated is not None
    assert gated["reply"] == "看起来完成了。"
    assert "summary" not in gated
    assert gated["businessStatus"] == {"code": "tool_failed", "message": "读取失败。"}
    assert "modelFailureReplyPreserved" not in gated["completionGate"]


def test_verified_write_and_read_only_results_keep_distinct_settlement_facts() -> None:
    verified = normalize_agent_tool_result(
        {"ok": True, "summary": "Applied and verified.", "readbackVerified": True},
        fallback_summary="Apply the change.",
        write=True,
    )
    assert verified["status"] == "done"
    assert verified["verification"]["state"] == "passed"
    assert "commitState" not in verified
    assert verified["persistenceState"] == "unknown"
    assert "readbackState" not in verified

    read_only = normalize_agent_tool_result(
        "plain result",
        fallback_summary="Read the state.",
        write=False,
    )
    assert read_only["status"] == "ok"
    assert read_only["verification"] == {"state": "not_required", "checks": []}
    assert completion_gate_plan({"nextStep": "done"}, read_only) is None


def test_explicit_execution_status_separates_report_generation_from_domain_gate() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": False,
            "status": "blocked",
            "toolExecutionStatus": "completed",
            "schema": "vrcforge.build_test_readiness.v1",
            "summary": "The report was generated and found blocking project issues.",
        },
        fallback_summary="Generate the read-only readiness report.",
        write=False,
    )

    assert outcome["status"] == "ok"
    assert outcome["summary"] == "The report was generated and found blocking project issues."
    assert outcome["verification"] == {"state": "not_required", "checks": []}


def test_deferred_visual_proof_only_blocks_when_visual_verification_is_required() -> None:
    deferred = {
        "ok": True,
        "summary": "Applied and read back exactly.",
        "readbackVerified": True,
        "visualProof": {"status": "unavailable"},
    }

    optional = normalize_agent_tool_result(
        deferred,
        fallback_summary="Apply the change.",
        write=True,
    )
    required = normalize_agent_tool_result(
        {**deferred, "verification": {"required": ["visual"]}},
        fallback_summary="Apply the change.",
        write=True,
    )

    assert optional["status"] == "done"
    assert optional["verification"]["checks"] == [
        {"kind": "readback", "state": "passed"},
        {"kind": "visual", "state": "unavailable"},
    ]
    assert required["status"] == "awaiting_approval"


def test_failed_outcome_keeps_model_completion_text_and_data_is_bounded() -> None:
    outcome = normalize_agent_tool_result(
        {
            "ok": False,
            "error": "read failed",
            "what": "The state read failed.", "why": "The source was unavailable.",
            "next": {"action": "follow_instruction", "instruction": "Inspect the source connection."},
            "data": {
                "large": "x" * 1000,
                "nested": {"one": {"two": {"three": {"secret": "not copied"}}}},
            },
        },
        fallback_summary="Read the state.",
        write=False,
    )

    gated = completion_gate_plan(
        {"reply": "完成了。", "summary": "done", "nextStep": "done",
         "completionClaim": {"satisfied": True}},
        outcome,
    )

    assert len(outcome["data"]["large"]) == 600
    assert "not copied" not in str(outcome["data"])
    assert gated is not None
    assert gated["nextStep"] == "tool_failed"
    assert gated["reply"] == "完成了。"
    assert gated["summary"] == "done"
    assert gated["businessStatus"]["message"] == "read failed"


def test_top_level_pending_approval_requires_action_without_misreading_nested_progress() -> None:
    pending = normalize_agent_tool_result(
        {"ok": True, "status": "pending", "approval": {"id": "approval-1"}},
        fallback_summary="Request project change.",
        write=True,
    )
    nested_progress = normalize_agent_tool_result(
        {"ok": True, "result": {"status": "pending", "progress": 0.5}},
        fallback_summary="Read progress.",
        write=False,
    )

    assert pending["status"] == "awaiting_approval"
    assert completion_gate_plan({"nextStep": "done"}, pending)["nextStep"] == "needs_user_action"
    assert nested_progress["status"] == "ok"


def test_unknown_commit_facts_are_shared_and_forbid_blind_retry() -> None:
    raw = {
        "ok": False,
        "status": "failed",
        "errorCode": "write_response_timeout",
        "error": "The write response timed out after dispatch.",
        "failureLayer": "unity_core_transport",
        "failurePhase": "write_response",
        "mutationStarted": None,
        "committed": None,
        "commitState": "unknown",
        "commitStateKnown": False,
    }

    internal = normalize_agent_tool_result(
        raw,
        fallback_summary="Write failed.",
        write=True,
    )
    external = build_external_tool_error(raw_result=raw, operation_kind="write")
    shared = (
        "status",
        "errorCode",
        "failureLayer",
        "failurePhase",
        "mutationStarted",
        "committed",
        "safeToRetry",
        "nextAction",
        "recovery",
    )

    assert {key: internal.get(key) for key in shared} == {
        key: external.get(key) for key in shared
    }
    assert internal["status"] == "unknown"
    assert "commitState" not in internal and "commitStateKnown" not in internal
    assert "commitState" not in external and "commitStateKnown" not in external
    assert internal["safeToRetry"] is False
    assert "Read back the exact target state" in internal["nextAction"]
    assert internal["recovery"]["required"] is True
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information,
        None,
        {
            "tool": "vrcforge_fixture_write",
            "status": internal["status"],
            "result": raw,
            "outcome": internal,
        },
    )
    assert '"commitState":"unknown"' in observation
    assert '"commitStateKnown":false' in observation
    assert '"safeToRetry":false' in observation
    assert "Read back the exact target state before retrying the write." in observation


def test_nested_precise_error_beats_generic_wrapper_and_wrapper_remains_traceable() -> None:
    raw = {
        "ok": False,
        "status": "failed",
        "error": "Wrapper could not complete the call.",
        "errorCode": "external_tool_rejected",
        "failureLayer": "unknown",
        "failurePhase": "wrapper",
        "errorDetails": {
            "schema": "vrcforge.external_tool_error.v1",
            "success": False,
            "status": "failed",
            "error": "Core rejected before tool routing.",
            "errorCode": "core_pre_route_rejected",
            "failureLayer": "unity_core_pre_route",
            "failurePhase": "before_tool_routing",
            "mutationStarted": False,
            "committed": False,
            "commitState": "not_started",
            "commitStateKnown": True,
        },
    }

    internal = normalize_agent_tool_result(
        raw,
        fallback_summary="Write failed.",
        write=True,
    )
    external = build_external_tool_error(raw_result=raw, operation_kind="write")

    assert internal["errorCode"] == "core_pre_route_rejected"
    assert internal["error"]["code"] == "core_pre_route_rejected"
    assert internal["summary"] == "Core rejected before tool routing."
    assert internal["failureLayer"] == "unity_core_pre_route"
    assert internal["failurePhase"] == "before_tool_routing"
    assert external["errorCode"] == internal["errorCode"]
    assert external["failureLayer"] == internal["failureLayer"]
    assert external["failurePhase"] == internal["failurePhase"]
    assert {
        "kind": "wrapper",
        "code": "external_tool_rejected",
        "message": "Wrapper could not complete the call.",
        "failureLayer": "unknown",
        "failurePhase": "wrapper",
    } in internal["causeChain"]
    assert internal["causeChain"] == external["causeChain"]


def test_internal_planner_observation_keeps_domain_cause_and_commit_facts() -> None:
    raw = {
        "ok": True,
        "status": "completed",
        "ready": False,
        "blockingReasons": ["Unity Play Mode must be stopped before upload."],
        "failureLayer": "vrchat_sdk_upload_readiness",
        "failurePhase": "inspect",
        "failureCause": {
            "code": "avatar_upload_readiness_blocked",
            "password": "planner-password-sentinel",
            "control_token": "planner-control-token-sentinel",
            "controltoken": "planner-controltoken-sentinel",
            "client_secret": "planner-client-secret-sentinel",
        },
        "rootCause": {"blockingReasons": ["Unity Play Mode must be stopped before upload."]},
        "observed": {"ready": False, "playModeStopped": False},
        "expected": {"ready": True, "playModeStopped": True},
        "delta": {"playModeMustStop": True},
        "evidence": [{"ref": "avatar-upload-readiness:test", "kind": "readiness"}],
        "causeChain": [{"cause": "Play Mode is active."}],
        "nextAction": ["Stop Play Mode, then rerun readiness."],
        "recovery": {"required": False},
        "mutationStarted": False,
        "committed": False,
    }
    outcome = normalize_agent_tool_result(
        raw,
        fallback_summary="Inspect avatar upload readiness.",
        write=False,
    )
    bounded = _bounded_outcome(outcome)
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information,
        None,
        {
            "tool": "vrcforge_avatar_upload_readiness",
            "status": outcome["status"],
            "result": raw,
            "outcome": outcome,
        },
    )

    for key in (
        "status",
        "ready",
        "blockingReasons",
        "failureLayer",
        "failurePhase",
        "failureCause",
        "rootCause",
        "observed",
        "expected",
        "delta",
        "evidence",
        "causeChain",
        "nextAction",
        "recovery",
        "mutationStarted",
        "committed",
    ):
        assert bounded[key] == outcome[key]
    assert '"status":"ok"' in observation
    assert '"success":' not in observation
    assert '"ready":false' in observation
    assert '"blockingReasons":["Unity Play Mode must be stopped before upload."]' in observation
    assert '"observed":{"ready":false,"playModeStopped":false}' in observation
    assert '"expected":{"ready":true,"playModeStopped":true}' in observation
    assert '"delta":{"playModeMustStop":true}' in observation
    assert '"causeChain":[{"cause":"Play Mode is active."}]' in observation
    assert '"nextAction":["Stop Play Mode, then rerun readiness."]' in observation
    assert '"recovery":{"required":false}' in observation
    assert '"commitState":' not in observation
    assert '"commitStateKnown":' not in observation
    # Credential values pass through to the model face (a454051); the export
    # boundary scrubs them.
    from backend.common.redaction import _redact_dashboard_text
    for sentinel in (
        "planner-password-sentinel",
        "planner-control-token-sentinel",
        "planner-controltoken-sentinel",
        "planner-client-secret-sentinel",
    ):
        assert sentinel in observation
        assert sentinel not in _redact_dashboard_text(observation)
    assert '"code":"avatar_upload_readiness_blocked"' in observation
    assert len(observation) <= RUNTIME_PLANNER_CAUSAL_OBSERVATION_MAX_CHARS


def test_real_human_request_stays_in_independent_waiting_status():
    gate = completion_gate_plan(
        {"reply": "Cannot finish the whole task.", "nextStep": "done", "completionClaim": {"satisfied": False}},
        {"status": "needs_user_action", "summary": "Which outfit should I use?"},
    )
    assert gate["businessStatus"] == {"code": "verification_required", "message": "Which outfit should I use?"}
    assert gate["reply"] == "Cannot finish the whole task."
    assert gate["nextStep"] == "needs_user_action"
    assert gate["completionGate"]["modelFailureReplyPreserved"] is True


def test_root_correction_actions_are_available_in_standard_error_projection() -> None:
    raw = {
        "ok": False, "code": "scene_precondition", "error": "The scene has unsaved changes.",
        "nextActions": ["Save the selected scene.", "Retry the same operation."],
        "diagnostics": {"phase": "scene_precondition"},
    }
    outcome = normalize_agent_tool_result(raw, fallback_summary="Write failed.", write=True)
    assert outcome["nextAction"] == raw["nextActions"]
    assert outcome["error"]["nextActions"] == raw["nextActions"]
    assert outcome["diagnostics"] == raw["diagnostics"]


def test_same_factual_receipt_survives_model_public_and_history_boundaries():
    from agent_handoff_sources import _tool_states
    from operation_context import public_tool_receipt

    for phase, expected_status, expected_graph in (
        ("partial", "partial", "partial"),
        ("cancelled", "unknown", "unknown"),
        ("interrupted", "unknown", "unknown"),
        ("rolled_back", "rolled_back", "interrupted"),
        ("unknown", "unknown", "unknown"),
    ):
        raw = {"ok": True, "status": phase, "executionId": "original-execution",
               "jobId": "original-job", "nextAction": {"tool": "inspect_result"},
               "completionKnown": phase != "unknown"}
        for envelope in (raw, {"ok": True, "status": "executed", "result": raw}):
            internal = normalize_agent_tool_result(envelope, write=True, fallback_summary="Finished.")
            public = public_tool_receipt(envelope, write=True, tool="check")
            bounded = _bounded_outcome(internal)
            assert internal["status"] == expected_status
            assert public["status"] == public["outcome"]["status"] == expected_status
            assert "operationStatus" not in internal and "operationStatus" not in public
            assert "targetEffectVerified" not in bounded and "success" not in bounded
            assert bounded["jobId"] == raw["jobId"] and bounded["executionId"] == raw["executionId"]
            assert bounded["nextAction"] == raw["nextAction"]
            assert bounded["completionKnown"] == raw["completionKnown"]
            graph_state, _ = _tool_states({"state": "done", "operationKind": "write", "outcomeStatus": internal["status"]})
            assert graph_state == expected_graph


def test_acknowledgement_and_failed_write_keep_the_extent_of_the_effect():
    from operation_context import public_tool_receipt

    ack = public_tool_receipt({"ok": True}, write=True, tool="change")
    assert ack["status"] == "pending" and "operationStatus" not in ack
    assert ack["readbackTarget"] == "change"
    assert "change" in ack["next"]["instruction"]
    assert "targetEffectVerified" not in ack["outcome"]
    assert public_tool_receipt({}, write=True, tool="change")["status"] == "unknown"
    failed = public_tool_receipt({"ok": False, "status": "failed", "commitState": "partial",
                                  "executionId": "write-id", "error": "Second write failed."},
                                 write=True, tool="change")
    assert failed["status"] == failed["outcome"]["status"] == "partial"
    assert "commitState" not in failed["outcome"] and "operationStatus" not in failed
    assert failed["outcome"]["summary"] == "Second write failed."


def test_failed_check_and_unconfirmed_operation_retain_separate_causes():
    from operation_context import public_tool_receipt

    receipt = {
        "ok": False, "status": "unknown", "completionKnown": False, "job_id": "refresh-id",
        "readbackState": "failed", "readbackVerified": False,
        "error": {"code": "package_resolution_unverified", "message": "Package registration is unverified."},
    }
    for raw in (receipt, {"ok": True, "status": "executed", "result": receipt}):
        native = normalize_agent_tool_result(raw, fallback_summary="refresh", write=True)
        public = public_tool_receipt(raw, write=True, tool="refresh")["outcome"]
        for outcome in (native, public, _bounded_outcome(native)):
            assert outcome["status"] == "unknown"
            assert "operationStatus" not in outcome and "targetEffectVerified" not in outcome
            assert outcome["error"]["code"] == "package_resolution_unverified"
            assert outcome["verification"] == {"state": "needs_user_action", "checks": [{"kind": "readback", "state": "failed"}]}
            assert outcome["jobId"] == "refresh-id"


def test_paged_read_retains_cursor_and_request_across_result_carriers():
    from operation_context import public_tool_receipt

    page = {"textOffset": 0, "nextTextOffset": 2000, "totalChars": 5111, "hasMore": True,
            "nextRequest": {"textOffset": 2000}, "truncated": True}
    for raw in (page, {"ok": True, "result": page}):
        outcome = public_tool_receipt(raw, write=False, tool="read")["outcome"]
        bounded = _bounded_outcome(outcome)
        assert bounded["status"] == "truncated" and "readbackState" not in bounded
        assert {key: bounded[key] for key in page} == page
    diagnostic = public_tool_receipt({"ok": False, "status": "failed", "errorDetails": page,
        "what": "The page request failed.", "why": "The page was unavailable.",
        "next": {"action": "follow_instruction", "instruction": "Inspect the retained source receipt."}},
        write=False, tool="read")
    assert "hasMore" not in diagnostic["outcome"]


def test_public_receipts_and_stdio_bridge_summarize_raw_success_facts(monkeypatch, tmp_path):
    from operation_context import public_tool_receipt
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge

    raw = {"ok": True, "createCapable": True, "templates": [{"name": "avatar"}]}
    name = "vrcforge_project_lifecycle_status"
    bridge = VRCForgeBridge(base_url="http://127.0.0.1:0", config_path=tmp_path / "gateway.json",
                            timeout_seconds=0.1, start_runtime=False)
    monkeypatch.setattr(bridge, "require_token", lambda: "fixture-token")
    monkeypatch.setattr(bridge, "_mcp_request", lambda *args, **kwargs: {"structuredContent": raw})
    for payload in (public_tool_receipt(raw, write=False, tool=name), bridge.call_tool(name, {})):
        assert "createCapable=true" in payload["outcome"]["summary"]
        assert "templates=1" in payload["outcome"]["summary"]


def test_success_exposes_verbatim_references_from_structured_results_on_both_surfaces() -> None:
    from operation_context import public_tool_receipt

    source = {
        "ok": True,
        "summary": "Found two assets. Extra commentary.\nPrivate detail",
        "results": [
            {"assetPath": "Assets/Two  spaces/Face.asset", "assetGuid": "a" * 32, "fileID": 42},
            {"assetPath": "Assets/second.asset", "assetGuid": "b" * 32, "fileID": 516},
        ],
        "arguments": {"assetPath": "Assets/unexecuted.asset"},
        "executionTargetHandle": "outside-success-contract",
        "stdout": [{"assetPath": "Assets/from-opaque-output.asset"}],
    }
    expected = {"results": source["results"]}
    internal = normalize_agent_tool_result(source, fallback_summary="Read assets", write=False)
    external = public_tool_receipt(source, write=False, tool="read_assets")
    assert internal["summary"] == external["summary"] == "Found two assets."
    assert internal["references"] == external["references"] == expected


def test_successful_write_exposes_independent_readback_without_promoting_request_arguments() -> None:
    from operation_context import public_tool_receipt

    actual = {"assetPath": "Assets/target.asset", "assetGuid": "a" * 32, "value": 5}
    receipt = {
        "ok": True, "commitState": "committed", "committed": True, "saved": True, "verified": True,
        "readback": actual,
        "arguments": {"assetPath": "Assets/wrong.asset", "value": 9},
    }
    internal = normalize_agent_tool_result(receipt, fallback_summary="Saved the target.", write=True)
    external = public_tool_receipt(receipt, write=True, tool="write_asset")
    assert internal["readbackEvidence"] == external["readbackEvidence"] == {"readback": actual}
    assert internal["references"] == {"readback": {"assetPath": actual["assetPath"], "assetGuid": actual["assetGuid"]}}
    unverified = normalize_agent_tool_result({key: value for key, value in receipt.items() if key != "readback"},
                                              fallback_summary="Saved the target.", write=True)
    assert "readbackEvidence" not in unverified
    assert unverified["status"] == "pending"
    assert "targetEffectVerified" not in unverified


def test_explicit_synchronous_write_completion_survives_absent_readback() -> None:
    from operation_context import public_tool_receipt

    receipt = {"ok": True, "status": "done", "committed": True, "mutationApplied": True}
    internal = normalize_agent_tool_result(receipt, fallback_summary="Saved.", write=True)
    external = public_tool_receipt(receipt, write=True, tool="write_asset")
    assert internal["status"] == external["status"] == "done"
    assert internal["committed"] is external["committed"] is True
    assert "readbackEvidence" not in internal and "readbackEvidence" not in external
    assert "targetEffectVerified" not in internal


def test_success_reference_projection_preserves_exact_path_text_and_excludes_private_subtrees() -> None:
    value = {
        "ok": True,
        "assetGUID": "f" * 32,
        "privateData": {"assetPath": "Assets/private.asset"},
        "data": {"AssetIDs": ["one", "two"], "folder_path": "Assets/Exact  Folder"},
        "candidatePaths": ["Assets/A", "Assets/B"],
        "invalid": True,
    }
    receipt = normalize_agent_tool_result(value, fallback_summary="Read fixture", write=False)
    assert receipt["references"] == {
        "assetGUID": "f" * 32,
        "data": {"AssetIDs": ["one", "two"], "folder_path": "Assets/Exact  Folder"},
        "candidatePaths": ["Assets/A", "Assets/B"],
    }


def test_page_carriers_propagate_progress_without_interpreting_business_fields():
    from external_tool_result_contract import receipt_operation_status
    request = {"tool": "vrcforge_get_asset_info", "arguments": {"textOffset": 12}}
    for payload, status in [
        ({"properties": {"truncated": True}, "assets": [{"preview": {"hasMore": True}}]}, "ok"),
        ({"preview": {"downscaled": True, "hasMore": False}}, "truncated"),
        ({"text": {"hasMore": True, "nextRequest": request}}, "truncated"),
        ({"paging": {"hasMore": True, "nextRequest": request}}, "truncated"),
        ({"modelInformationRead": {"page": {"truncated": True, "nextRequest": request}}}, "truncated"),
    ]:
        outcome = normalize_agent_tool_result(payload, write=False, fallback_summary="read")
        assert receipt_operation_status(payload, write=False) == outcome["status"] == status
        if status == "truncated":
            assert outcome["truncated"] is True
        if "text" in payload:
            assert outcome["nextRequest"] == request and outcome["hasMore"] is True
        if "paging" in payload or "modelInformationRead" in payload:
            assert outcome["nextRequest"] == request
        if "preview" in payload:
            assert outcome["downscaled"] is True and outcome["hasMore"] is False


def test_nested_partial_read_status_in_both_contracts():
    from external_tool_result_contract import receipt_operation_status
    for flag, status in [(True, "truncated"), (False, "ok")]:
        payload = {"ok": True, "pages": [{"detail": {"truncated": flag}}]}
        assert receipt_operation_status(payload, write=False) == status
        assert normalize_agent_tool_result(payload, write=False, fallback_summary="read")["status"] == status
