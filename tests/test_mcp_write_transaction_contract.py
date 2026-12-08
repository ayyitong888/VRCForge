from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from backend.host.gateway import AgentGateway
from operation_context import current_operation_context
from tests.external_mcp_approval_support import review_external_proposal


ROOT = Path(__file__).parents[1]


def _gateway(tmp_path: Path) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    return gateway


def _unity_project(tmp_path: Path) -> Path:
    project = tmp_path / "UnityProject"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True)
    return project


def test_external_queue_accepts_and_keeps_129_undecided_calls(tmp_path):
    gateway = _gateway(tmp_path)
    tool = "vrcforge_contract_target_bound_write"
    confirmations = [gateway._propose_external_mcp_write({"targetTool": tool})["confirmation"] for _ in range(129)]
    for confirmation in (confirmations[0], confirmations[-1]):
        assert gateway.decide_external_mcp_confirmation(confirmation["operationId"], "reject")["ok"]
        assert gateway._confirm_external_mcp_write(tool, confirmation, agent_name="contract")["reason"] == "user_rejected"


def test_unclaimed_desktop_decisions_leave_room_for_new_proposals(tmp_path):
    gateway = _gateway(tmp_path)
    tool = "vrcforge_contract_target_bound_write"
    confirmations = []
    for index in range(129):
        proposal = gateway._propose_external_mcp_write({"targetTool": tool, "arguments": {}})
        confirmation = proposal["confirmation"]
        gateway.decide_external_mcp_confirmation(confirmation["operationId"], "reject")
        confirmations.append(confirmation)
    for confirmation in confirmations:
        result = gateway._confirm_external_mcp_write(tool, confirmation, agent_name="contract")
        assert result["reason"] == "user_rejected"
        again = gateway._confirm_external_mcp_write(tool, confirmation, agent_name="contract")
        assert again["reason"] == "invalid_confirmation"


def test_supervised_write_source_has_one_operation_id_across_transaction_boundaries() -> None:
    transaction = (ROOT / "backend/approval/transactions.py").read_text(encoding="utf-8")
    resources = (ROOT / "backend" / "external" / "resources.py").read_text(encoding="utf-8")
    operation = (ROOT / "operation_context.py").read_text(encoding="utf-8")

    assert '"operationId": operation_id' in transaction
    assert '"operationId": operation_id' in resources
    assert 'bind_operation_context(operation_id' in transaction
    assert 'value: dict[str, Any] = {"operationId": str(operation_id)}' in operation
    assert '"readbackState"' in transaction
    assert '"operationResource"' in operation


def test_required_checkpoint_failure_never_calls_core_handler(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    project = _unity_project(tmp_path)
    calls = 0

    def handler(_arguments: dict[str, object]) -> dict[str, object]:
        nonlocal calls
        calls += 1
        return {"ok": True}

    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {
        "ok": False,
        "blocking": True,
        "error": "checkpoint unavailable",
    }
    gateway.approval_transactions.register_write_handler(
        "vrcforge_contract_checkpoint_write", "Contract checkpoint write", "high", handler
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_contract_checkpoint_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    gateway.approval_transactions.approve(request["approval"]["id"])

    result = gateway.approval_transactions.apply_approved(
        {"approval_id": request["approval"]["id"]}
    )

    assert "ok" not in result
    assert result["status"] == "not_executed"
    assert calls == 0
    assert result["writeFailure"]["status"] == "not_executed"
    assert "commitState" not in result["writeFailure"]


def test_applied_mutation_with_failed_fresh_readback_is_not_success(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    project = _unity_project(tmp_path)
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _path: {"ok": True}

    def finalize(_arguments, _baseline, result):
        return {
            **result,
            "ok": False,
            "status": "failed",
            "mutationApplied": True,
            "readbackState": "failed",
            "error": "fresh readback failed",
        }

    gateway.approval_transactions.register_write_handler(
        "vrcforge_contract_readback_write",
        "Contract readback write",
        "high",
        lambda _args: {
            "ok": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "complete",
        },
        verification_profile="fresh_readback",
        verification_prepare_handler=lambda _args: {"before": "snapshot"},
        verification_finalize_handler=finalize,
    )
    request = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_contract_readback_write",
            "arguments": {"projectRoot": str(project)},
        }
    )
    gateway.approval_transactions.approve(request["approval"]["id"])

    result = gateway.approval_transactions.apply_approved(
        {"approval_id": request["approval"]["id"]}
    )

    assert "ok" not in result
    assert result["status"] == "partial"
    assert result["result"]["mutationApplied"] is True
    assert result["result"]["readbackState"] == "failed"


def test_external_proposal_confirmation_core_readback_and_receipt_share_operation_id(
    tmp_path: Path,
) -> None:
    gateway = _gateway(tmp_path)
    observed: dict[str, object] = {}

    def handler(arguments: dict[str, object]) -> dict[str, object]:
        observed.update(current_operation_context() or {})
        return {
            "schema": "vrcforge.contract.receipt.v1",
            "ok": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "commitState": "committed",
            "verified": True,
            "readback": {"arguments": arguments},
        }

    gateway.approval_transactions.register_write_handler(
        "vrcforge_contract_external_write", "Contract external write", "high", handler,
        pre_write_checkpoint_required=False,
    )
    gateway.external_catalog.register_external_mcp_unity_tool("vrcforge_contract_external_write", "avatar")

    proposal = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_contract_external_write", {"value": "same"}
    )
    assert "toolDefinitionDigest" not in proposal["confirmation"]
    assert "argumentsDigest" not in proposal["confirmation"]
    wrong_operation = {
        **proposal["confirmation"],
        "operationId": "mcpop_wrong",
    }
    rejected = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_contract_external_write",
        {"value": "same", "confirmation": wrong_operation},
    )
    assert rejected["status"] == "denied"
    assert rejected.get("reason") == "invalid_confirmation"
    assert rejected["mutationStarted"] is False
    assert observed == {}
    confirmation = review_external_proposal(gateway, proposal)
    result = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_contract_external_write",
        {"value": "same", "confirmation": confirmation},
    )

    operation_id = proposal["confirmation"]["operationId"]
    assert result["operationId"] == operation_id
    assert observed["operationId"] == operation_id
    assert result["result"]["schema"] == "vrcforge.contract.receipt.v1"
    assert result["status"] == "done"
    assert "readbackState" not in result
    assert result["mutationApplied"] is True
    assert result["outcome"]["operationId"] == operation_id


def test_nested_core_persisted_receipt_projects_same_success_facts_to_external_agent(
    tmp_path: Path,
) -> None:
    gateway = _gateway(tmp_path)

    gateway.approval_transactions.register_write_handler(
        "vrcforge_contract_nested_core_write",
        "Nested Core receipt contract",
        "high",
        lambda _args: {
            "ok": True,
            "result": {
                "payload": {
                    "data": {
                        "schema": "vrcforge.renderer_material_slot.v1",
                        "mutationStarted": True,
                        "applied": True,
                        "committed": True,
                        "sceneSaved": True,
                        "persistedReadback": True,
                        "scenePath": "Assets/2.unity",
                        "sceneGuid": "a" * 32,
                        "sceneFileDigest": "b" * 64,
                        "rendererComponentId": "c" * 64,
                        "slotIndex": 0,
                        "newMaterialAssetPath": "Assets/Expressions.mat",
                    }
                }
            },
        },
        pre_write_checkpoint_required=False,
    )
    gateway.external_catalog.register_external_mcp_unity_tool(
        "vrcforge_contract_nested_core_write", "materials"
    )

    proposal = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_contract_nested_core_write", {"value": "same"}
    )
    confirmation = review_external_proposal(gateway, proposal)
    result = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_contract_nested_core_write",
        {"value": "same", "confirmation": confirmation},
    )

    assert "ok" not in result
    assert result["status"] == "done"
    assert result["mutationStarted"] is True
    assert result["mutationApplied"] is True
    assert result["persistenceState"] == "persisted"
    assert "commitState" not in result and "readbackState" not in result
    assert result["outcome"]["status"] == "done"
    assert "commitState" not in result["outcome"]


@pytest.mark.parametrize(
    ("core_result", "expected_status", "persistence_state"),
    [
        (
            {"ok": True, "status": "completed", "pending": False, "sceneSaved": True,
             "committed": True, "commitState": "complete", "componentCountBefore": 0,
             "componentCountAfter": 1},
            "pending", "persisted",
        ),
        ({"ok": True}, "pending", "unknown"),
        ({"ok": True, "persistenceState": "persisted"}, "pending", "persisted"),
        (
            {"ok": True, "mutationStarted": False, "committed": False,
             "commitState": "not_started"},
            "not_executed", "not_started",
        ),
    ],
)
def test_external_recovery_uses_shared_completion_facts_without_generic_verified_gate(
    tmp_path: Path, monkeypatch, core_result, expected_status, persistence_state,
) -> None:
    gateway = _gateway(tmp_path)
    project = _unity_project(tmp_path)
    operation = gateway.approval_transactions
    monkeypatch.setattr(
        type(operation),
        "_create_pre_write_checkpoint",
        lambda _self, _approval, _arguments: {"ok": True, "id": "checkpoint-fixture", "projectRoot": str(project)},
    )
    tool = "vrcforge_contract_anonymous_terminal_write"
    operation.register_write_handler(
        tool, "Anonymous terminal write fixture", "high", lambda _args: deepcopy(core_result),
        external_mcp_capability="avatar",
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool, "avatar")

    proposal = gateway.external_tools.call_external_mcp_tool(tool, {"projectRoot": str(project)})
    result = gateway.external_tools.call_external_mcp_tool(tool, {
        "projectRoot": str(project),
        "confirmation": review_external_proposal(gateway, proposal),
    })

    assert "ok" not in result
    assert result["status"] == expected_status
    assert result["persistenceState"] == persistence_state
    assert "commitState" not in result and "readbackState" not in result
    assert result["recovery"]["status"] == result["status"]
    assert result["recovery"]["resolution"] == ("confirmed_no_write" if result["status"] == "not_executed" else "write_pending")
    assert result["outcome"]["status"] == expected_status
    assert "commitState" not in result["outcome"]


def test_explicit_failed_console_verification_still_rejects_external_recovery(tmp_path: Path, monkeypatch) -> None:
    gateway = _gateway(tmp_path)
    project = _unity_project(tmp_path)
    operation = gateway.approval_transactions
    monkeypatch.setattr(
        type(operation),
        "_create_pre_write_checkpoint",
        lambda _self, _approval, _arguments: {"ok": True, "id": "checkpoint-fixture", "projectRoot": str(project)},
    )
    tool = "vrcforge_contract_console_failure_write"
    operation.register_write_handler(
        tool,
        "Console failure fixture",
        "high",
        lambda _args: {"ok": True, "consoleVerification": {
            "status": "failed", "summary": "compile errors remain",
            "code": "unity_completion_verification_failed",
        }},
        external_mcp_capability="avatar",
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool, "avatar")
    proposal = gateway.external_tools.call_external_mcp_tool(tool, {"projectRoot": str(project)})
    result = gateway.external_tools.call_external_mcp_tool(tool, {
        "projectRoot": str(project),
        "confirmation": review_external_proposal(gateway, proposal),
    })

    assert "ok" not in result
    assert result["status"] in {"done", "pending", "unknown"}
    assert result["consoleVerification"]["status"] == "failed"
    assert "compile errors remain" in json.dumps(result["consoleVerification"])


def test_explicit_failed_readback_still_rejects_external_recovery(tmp_path: Path, monkeypatch) -> None:
    gateway = _gateway(tmp_path)
    project = _unity_project(tmp_path)
    operation = gateway.approval_transactions
    monkeypatch.setattr(
        type(operation),
        "_create_pre_write_checkpoint",
        lambda _self, _approval, _arguments: {"ok": True, "id": "checkpoint-fixture", "projectRoot": str(project)},
    )
    tool = "vrcforge_contract_readback_failure_write"
    operation.register_write_handler(
        tool,
        "Readback failure fixture",
        "high",
        lambda _args: {"ok": True, "commitState": "complete", "committed": True, "readbackState": "failed"},
        external_mcp_capability="avatar",
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool, "avatar")
    proposal = gateway.external_tools.call_external_mcp_tool(tool, {"projectRoot": str(project)})
    result = gateway.external_tools.call_external_mcp_tool(tool, {
        "projectRoot": str(project),
        "confirmation": review_external_proposal(gateway, proposal),
    })

    assert "ok" not in result
    assert result["status"] in {"unknown", "partial"}
    assert "readback" in json.dumps(result["errorDetails"]).lower()


@pytest.mark.parametrize("external", [False, True])
def test_legacy_saved_scene_receipt_reaches_both_agents_without_unknown_commit(tmp_path, external):
    gateway = _gateway(tmp_path)
    project = _unity_project(tmp_path)
    calls = []
    # Original active-toggle incident: Core saved and read back the change,
    # but its legacy payload has no schema or transaction aliases.
    core = {"ok": True, "action": "set_gameobject_active", "preview": False,
            "gameObjectPath": "Comparison/Hand", "oldActive": True, "newActive": False,
            "activeInHierarchy": False, "scenePath": "Assets/Avatar.unity",
            "sceneSaved": True, "persistedReadback": True}

    def handler(arguments):
        calls.append(arguments)
        return deepcopy(core)

    tool = "vrcforge_contract_legacy_scene_write"
    gateway.approval_transactions.register_write_handler(
        tool, "Legacy saved scene receipt", "high", handler,
        pre_write_checkpoint_required=False,
    )
    arguments = {"projectRoot": str(project)}
    if external:
        gateway.external_catalog.register_external_mcp_unity_tool(tool, "avatar")
        proposal = gateway.external_tools.call_external_mcp_tool(tool, arguments)
        result = gateway.external_tools.call_external_mcp_tool(tool, {
            **arguments, "confirmation": review_external_proposal(gateway, proposal),
        })
        assert result["mutationStarted"] is True
        assert result["mutationApplied"] is True
        assert result["persistenceState"] == "persisted"
        assert result["status"] in {"done", "pending"}
        assert "readbackState" not in result
    else:
        request = gateway.approval_transactions.create_apply_request({"target_tool": tool, "arguments": arguments})
        gateway.approval_transactions.approve(request["approval"]["id"])
        result = gateway.approval_transactions.apply_approved({"approval_id": request["approval"]["id"]})
    assert result["status"] in {"done", "pending"}
    assert "ok" not in result
    assert len(calls) == 1
    assert result["outcome"]["mutationStarted"] is True
    assert result["outcome"]["status"] in {"done", "pending"}
    assert "commitState" not in result["outcome"]
    assert result["outcome"].get("nextAction") != "Read back the exact target state before retrying the write."
    assert result["result"] == core


def test_confirmation_executes_stored_prepared_call_without_arguments_digest(tmp_path: Path) -> None:
    from tests.test_execution_target import _live_runtime_target

    gateway = _gateway(tmp_path)
    project = tmp_path / "UnityProject"
    project.mkdir()
    target = _live_runtime_target(project)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    tool = "vrcforge_contract_target_bound_write"
    executed = []
    gateway.approval_transactions.register_write_handler(
        tool, "Confirm the bound target.", "high",
        lambda arguments: executed.append(arguments) or {"ok": True, "changed": True},
        pre_write_checkpoint_required=False,
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool, "avatar")
    arguments = {"projectPath": str(project), "executionTarget": target, "value": "original"}

    proposal = gateway.external_tools.call_external_mcp_tool(tool, arguments)
    confirmation = review_external_proposal(gateway, proposal)
    assert "executionTargetDigest" not in confirmation
    assert "argumentsDigest" not in confirmation
    assert "toolDefinitionDigest" not in confirmation
    assert set(confirmation) == {"schema", "operationId", "targetTool", "decisionSurface"}

    invalid_target = {**confirmation, "targetTool": "vrcforge_other_tool"}
    denied = gateway.external_tools.call_external_mcp_tool(tool, {**arguments, "confirmation": invalid_target})
    assert denied["status"] == "denied"
    assert denied["reason"] == "invalid_confirmation"
    assert denied["mutationStarted"] is False
    assert executed == []

    # Resubmitting with changed top-level arguments must execute the stored prepared call's original arguments.
    applied = gateway.external_tools.call_external_mcp_tool(
        tool,
        {"projectPath": str(project), "value": "mutated-ignored", "confirmation": confirmation},
    )
    assert applied["status"] == "pending"
    assert len(executed) == 1
    assert executed[0]["value"] == "original"

    # Reusing the same confirmation operationId is denied with no second write.
    replayed = gateway.external_tools.call_external_mcp_tool(tool, {**arguments, "confirmation": confirmation})
    assert replayed["status"] == "denied"
    assert replayed["reason"] == "invalid_confirmation"
    assert len(executed) == 1


def test_multi_file_writes_are_one_modular_patch_set_with_one_receipt_registry(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path)
    valid = {
        "operationId": "mcpop_contract",
        "files": [
            {"root": str(tmp_path), "relativePath": "Assets/source.cs", "owner": "files", "responsibility": "source update", "mustNotExist": True},
            {"root": str(tmp_path), "relativePath": "Packages/manifest.json", "owner": "files", "responsibility": "package metadata", "expectedBeforeDigest": "sha256:before"},
        ],
    }
    normalized = gateway.approval_transactions.validate_patch_set(valid)
    assert normalized["operationId"] == "mcpop_contract"
    assert len(normalized["duplicateRegistry"]) == 2
    stored = gateway.approval_transactions.register_patch_set_receipt(valid, {"verified": True})
    assert gateway.approval_transactions.get_patch_set_receipt("mcpop_contract") == stored

    with pytest.raises(Exception, match="duplicate canonical paths"):
        gateway.approval_transactions.validate_patch_set({**valid, "files": [valid["files"][0], {**valid["files"][0], "relativePath": "./Assets/source.cs"}]})
    with pytest.raises(Exception, match="serialized assets"):
        gateway.approval_transactions.validate_patch_set({**valid, "files": [{**valid["files"][0], "relativePath": "Assets/avatar.prefab"}]})
