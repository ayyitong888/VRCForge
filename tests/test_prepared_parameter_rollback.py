from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.common import values as backend_values
from backend.host import composition
from backend.unity import animation
import backend.unity.parameters as parameters
import backend.unity.outfits as outfits
from agent_approval_policy import OWNED_ROLLBACK_ARGUMENT
from dashboard_api_models import ParameterApplyOptimizationRequest
from backend.host.gateway import AgentGateway
from agent_task_loop import TASK_LOOP_SCHEMA
from approved_unity_execution import current_approved_unity_execution
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    build_prepared_execution_plan,
    prepared_evidence,
)


def _snapshot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, payload: dict | None = None) -> Path:
    snapshot_root = tmp_path / "snapshots"
    snapshot_root.mkdir()
    path = snapshot_root / "rollback.json"
    path.write_bytes(json.dumps(payload or {
        "avatarPath": "Assets/A.prefab",
        "parameterNames": [{
            "name": "A",
            "valueType": "Bool",
            "defaultValue": 0.0,
            "saved": True,
            "networkSynced": True,
        }],
        "parameterCount": 1,
    }).encode("utf-8"))
    monkeypatch.setattr(parameters, "PARAMETER_SNAPSHOT_DIR", snapshot_root)
    return path


def _prepared(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[dict, Path]:
    path = _snapshot(monkeypatch, tmp_path)
    arguments, _ = parameters.prepare_rollback_parameter_optimization_request(
        {"snapshot_path": str(path)}, None
    )
    return arguments, path


def test_rollback_preparer_freezes_exact_call_and_raw_snapshot_evidence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    arguments, path = _prepared(monkeypatch, tmp_path)

    assert build_prepared_execution_plan(arguments) == [
        ("vrc_rollback_avatar_parameters", {"avatarPath": "Assets/A.prefab", "parameterNames": [{
            "name": "A",
            "valueType": "Bool",
            "defaultValue": 0.0,
            "saved": True,
            "networkSynced": True,
        }]})
    ]
    evidence = prepared_evidence(arguments)
    assert evidence["snapshotPath"] == str(path.resolve())
    assert evidence["snapshotSha256"] == hashlib.sha256(path.read_bytes()).hexdigest()


def test_rollback_executes_only_the_sealed_call(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    arguments, path = _prepared(monkeypatch, tmp_path)
    calls: list[tuple[str, dict]] = []
    monkeypatch.setattr(parameters, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(
        parameters,
        "invoke_unity_mcp",
        lambda _settings, tool, call_arguments: calls.append((tool, call_arguments))
        or backend_values.McpResult(0, "", "", {"data": {"restoredCount": 1}}),
    )

    result = parameters.rollback_parameter_optimization_sync(arguments)

    assert calls == [("vrc_rollback_avatar_parameters", {"avatarPath": "Assets/A.prefab", "parameterNames": [{
        "name": "A",
        "valueType": "Bool",
        "defaultValue": 0.0,
        "saved": True,
        "networkSynced": True,
    }]})]
    assert result["snapshotPath"] == str(path.resolve())
    assert result["restoredCount"] == 1


@pytest.mark.parametrize("mutation", ["tamper", "delete"])
def test_rollback_snapshot_drift_or_deletion_blocks_core(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mutation: str) -> None:
    arguments, path = _prepared(monkeypatch, tmp_path)
    if mutation == "tamper":
        path.write_text('{"avatarPath":"Assets/A.prefab","parameterNames":[]}', encoding="utf-8")
    else:
        path.unlink()
    monkeypatch.setattr(parameters, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(parameters, "invoke_unity_mcp", lambda *_args: (_ for _ in ()).throw(AssertionError("Core must not be called")))

    with pytest.raises(Exception, match="snapshot"):
        parameters.rollback_parameter_optimization_sync(arguments)


def test_rollback_preparer_rejects_non_object_parameter_rows(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _snapshot(
        monkeypatch,
        tmp_path,
        {"avatarPath": "Assets/A.prefab", "parameterNames": ["A"], "parameterCount": 1},
    )
    with pytest.raises(RuntimeError, match="not an object"):
        parameters.prepare_rollback_parameter_optimization_request(
            {"snapshot_path": str(path)}, None
        )


def test_rollback_preparer_rejects_caller_injected_internal_seal(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = _snapshot(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="reserved"):
        parameters.prepare_rollback_parameter_optimization_request(
            {"snapshot_path": str(path), PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: {}}, None
        )


def test_rollback_registration_uses_preparer_and_sealed_plan() -> None:
    handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_rollback_parameters"]  # noqa: SLF001
    assert handler.request_preparer is parameters.prepare_rollback_parameter_optimization_request
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is build_prepared_execution_plan


@pytest.mark.parametrize("state", ["unchanged", "intervening_edit", "unexpected_readback"])
def test_task_parameter_rollback_checks_the_exact_asset_and_all_live_parameters(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, state: str,
) -> None:
    arguments, _path = _prepared(monkeypatch, tmp_path)
    avatar = "Assets/A.prefab"
    asset_path = "Assets/Parameters.asset"
    asset = tmp_path / asset_path
    asset.parent.mkdir()
    asset.write_bytes(b"persisted optimization")
    guid = "1" * 32
    asset.with_suffix(".asset.meta").write_text(f"guid: {guid}\n", encoding="utf-8")
    arguments[OWNED_ROLLBACK_ARGUMENT] = {
        "projectRoot": str(tmp_path), "avatarPath": avatar, "assetPath": asset_path,
        "assetGuid": guid,
        "parameterName": "A", "changedParameterNames": ["A"],
        "afterRows": [dict(build_prepared_execution_plan(arguments)[0][1]["parameterNames"][0])],
    }
    rows = [dict(build_prepared_execution_plan(arguments)[0][1]["parameterNames"][0])]
    if state == "intervening_edit":
        rows[0]["defaultValue"] = 1.0
    else:
        # Simulate Unity YAML re-serialization changing file bytes while live parameters & GUID match.
        asset.write_bytes(b"reserialized by unity")
    monkeypatch.setattr(parameters, "load_dashboard_settings", lambda _request: SimpleNamespace())
    calls = []

    def invoke(_settings, tool, _arguments):
        calls.append(tool)
        data = ({"avatarPath": avatar, "sourceDescriptorUsage": {"parameterNames": rows}}
                if tool == "vrc_scan_avatar_parameters" else {
                    "ok": True, "assetPath": asset_path, "restoredCount": 1,
                    "after": [dict(rows[0], saved=False)] if state == "unexpected_readback" else rows,
                    "persistence": {"persisted": True},
                })
        return backend_values.McpResult(0, "", "", {"data": data})

    monkeypatch.setattr(parameters, "invoke_unity_mcp", invoke)

    result = parameters.rollback_parameter_optimization_sync(arguments)

    if state == "intervening_edit":
        assert result["errorCode"] == "parameter_rollback_state_changed"
        assert result["mutationStarted"] is False
        assert calls == ["vrc_scan_avatar_parameters"]
    elif state == "unexpected_readback":
        assert result["errorCode"] == "parameter_rollback_readback_unverified"
        assert calls == ["vrc_scan_avatar_parameters", "vrc_rollback_avatar_parameters"]
    else:
        assert result["persistedReadback"] is True
        assert calls == ["vrc_scan_avatar_parameters", "vrc_rollback_avatar_parameters"]


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_real_parameter_rollback_requires_manual_grant_before_reusing_its_category(monkeypatch, tmp_path, mode):
    project = tmp_path / "UnityProject"
    avatar = "Robot"
    asset_path = "Assets/Parameters.asset"
    asset = project / asset_path
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"original parameters")
    (project / "Packages").mkdir()
    (project / "Packages/manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings").mkdir()
    (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1", encoding="utf-8")
    guid = "2" * 32
    asset.with_suffix(".asset.meta").write_text(f"guid: {guid}\n", encoding="utf-8")
    original = {"name": "Mood", "valueType": "Int", "defaultValue": 0.0, "saved": True, "networkSynced": True}
    optimized = dict(original, valueType="Bool")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    service.checkpoint_prepare_handler = lambda _project, **_kwargs: {"ok": True}
    # A stale app selection must not determine where the owned rollback takes its checkpoint.
    gateway.checkpoint_recovery.checkpoint_project_root_resolver = lambda: str(tmp_path / "OtherProject")
    for name in ("vrcforge_apply_parameter_optimization", "vrcforge_rollback_parameters"):
        handler = composition.AGENT_GATEWAY._write_handlers[name]
        service.register_write_handler(name, handler.description, handler.risk_level, handler.handler,
                                       request_preparer=handler.request_preparer,
                                       requires_approved_execution_context=handler.requires_approved_execution_context,
                                       approved_execution_plan_builder=handler.approved_execution_plan_builder)
    monkeypatch.setattr(parameters, "PARAMETER_SNAPSHOT_DIR", tmp_path / "snapshots")
    monkeypatch.setattr(parameters, "load_dashboard_settings", lambda _request: SimpleNamespace(unity_project_path=str(project)))
    monkeypatch.setattr(outfits, "scan_avatar_parameters_direct", lambda *_args, **_kwargs: {
        "avatarPath": avatar, "sourceDescriptorUsage": {"parameterNames": [original]},
    })

    monkeypatch.setattr(animation, "manage_expression_parameters_sync", lambda *_args, **_kwargs: {
        "ok": True, "preview": True, "plan": {"avatarPath": avatar, "assetPath": asset_path, "currentCount": 1},
    })

    def invoke(_settings, tool, arguments):
        if tool == "vrc_scan_avatar_parameters":
            payload = {"avatarPath": avatar, "sourceDescriptorUsage": {"parameterNames": [optimized]}}
        elif tool == "vrc_apply_parameter_optimization":
            current_approved_unity_execution().claim(tool, arguments, project).complete()
            asset.write_bytes(b"optimized parameters")
            payload = {"ok": True, "appliedCount": 1, "assetPath": asset_path, "before": [original],
                       "after": [optimized], "persistence": {"persisted": True, "assets": [{
                           "path": asset_path, "fileDigest": hashlib.sha256(asset.read_bytes()).hexdigest(), "assetGuid": guid,
                       }]}}
        else:
            assert tool == "vrc_rollback_avatar_parameters"
            current_approved_unity_execution().claim(tool, arguments, project).complete()
            asset.write_bytes(b"original parameters")
            payload = {"ok": True, "assetPath": asset_path, "after": [original], "persistence": {"persisted": True}}
        return backend_values.McpResult(0, "", "", {"data": payload})

    monkeypatch.setattr(parameters, "invoke_unity_mcp", invoke)
    seed = {"schema": TASK_LOOP_SCHEMA, "taskId": "parameters", "sessionId": "session", "turnId": "turn",
            "objective": "Adjust Mood", "projectRoot": str(project), "exposureLayer": "execution",
            "_interactiveApprovalRules": True}
    optimization = {"target_tool": "vrcforge_apply_parameter_optimization", "arguments": {
        "projectPath": str(project), "avatarPath": avatar, "dry_run": False,
        "suggestions": [{"name": "Mood", "currentType": "Int", "suggestedType": "Bool"}],
    }}

    def optimize(context):
        initial = service.create_apply_request(optimization, internal_runtime=True, task_context=context)
        approval_id = initial["approval"]["id"]
        assert service.approve(approval_id)["ok"] is True
        applied = service.apply_approved({"approval_id": approval_id})
        assert applied["status"] == "done", applied.get("errorDetails", applied.get("error"))
        return applied

    applied = optimize(seed)
    assert applied["result"]["parameterRollbackWitness"]["assetGuid"] == guid
    assert asset.read_bytes() == b"optimized parameters"
    request = {"target_tool": "vrcforge_rollback_parameters", "arguments": {"snapshot_path": applied["result"]["snapshotPath"]}}
    other_task = service.create_apply_request(request, internal_runtime=True, task_context=dict(seed, taskId="other"))
    assert other_task["status"] == "pending"
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    rollback = service.create_apply_request(request, internal_runtime=True, task_context=seed)
    if mode != "approval":
        assert rollback["autoApproved"] is True
        assert rollback["status"] == "done"
        assert asset.read_bytes() == b"original parameters"
        assert not gateway.external_config.ensure_config().project_category_allow_rules
        return
    assert rollback["status"] == "pending"
    assert rollback["approval"]["allowFutureEligible"] is True
    assert not config.project_category_allow_rules
    assert asset.read_bytes() == b"optimized parameters"
    approval_id = rollback["approval"]["id"]
    assert service.approve_with_project_category_rule(approval_id, expected_project_root=str(project))["ok"]
    assert service.apply_approved({"approval_id": approval_id})["status"] == "done"
    assert asset.read_bytes() == b"original parameters"
    new_task = dict(seed, taskId="second-edit", turnId="next-turn")
    next_write = optimize(new_task)
    second_request = {"target_tool": "vrcforge_rollback_parameters",
                      "arguments": {"snapshot_path": next_write["result"]["snapshotPath"]}}
    unattended = service.create_apply_request(second_request, internal_runtime=True,
        task_context=dict(new_task, _interactiveApprovalRules=False))
    assert unattended["status"] == "pending"
    assert not unattended["approval"].get("allowFutureEligible")
    unsafe_owner = service.create_apply_request(second_request, internal_runtime=True, task_context=seed)
    assert unsafe_owner["status"] == "pending"
    assert not unsafe_owner["approval"].get("allowFutureEligible")
    reused = service.create_apply_request(second_request, internal_runtime=True, task_context=new_task)
    assert reused["scopedRuleAutoApproved"] is True
    assert reused["status"] == "done"
    assert asset.read_bytes() == b"original parameters"


def test_task_parameter_rollback_supports_non_bool_target_value_type(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    original = {"name": "Scale", "valueType": "Float", "defaultValue": 0.0, "saved": True, "networkSynced": True}
    optimized = dict(original, valueType="Int")
    path = _snapshot(monkeypatch, tmp_path, {
        "avatarPath": "Assets/A.prefab", "parameterNames": [original], "parameterCount": 1,
    })
    asset_path = "Assets/Parameters.asset"
    asset = tmp_path / asset_path
    asset.parent.mkdir(parents=True)
    asset.write_bytes(b"persisted")
    guid = "3" * 32
    asset.with_suffix(".asset.meta").write_text(f"guid: {guid}\n", encoding="utf-8")
    monkeypatch.setattr(
        parameters,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_project_path=str(tmp_path)),
    )
    monkeypatch.setattr(outfits, "scan_avatar_parameters_direct", lambda *_args, **_kwargs: {
        "avatarPath": "Assets/A.prefab", "sourceDescriptorUsage": {"parameterNames": [original]},
    })

    def invoke(_settings, tool, _arguments):
        if tool == "vrc_apply_parameter_optimization":
            data = {"ok": True, "appliedCount": 1, "assetPath": asset_path, "before": [original],
                    "after": [optimized], "persistence": {"persisted": True, "assets": [{"path": asset_path, "assetGuid": guid}]}}
        elif tool == "vrc_scan_avatar_parameters":
            data = {"avatarPath": "Assets/A.prefab", "sourceDescriptorUsage": {"parameterNames": [optimized]}}
        else:
            assert tool == "vrc_rollback_avatar_parameters"
            data = {"ok": True, "assetPath": asset_path, "after": [original], "persistence": {"persisted": True}}
        return backend_values.McpResult(0, "", "", {"data": data})

    monkeypatch.setattr(parameters, "invoke_unity_mcp", invoke)
    applied = parameters.apply_parameter_optimization_sync(ParameterApplyOptimizationRequest(
        avatarPath="Assets/A.prefab",
        suggestions=[{"name": "Scale", "currentType": "Float", "suggestedType": "Int"}],
        dry_run=False,
    ))
    assert applied["parameterRollbackWitness"]["afterRows"] == [optimized]
    rollback_args, _ = parameters.prepare_rollback_parameter_optimization_request({"snapshot_path": str(path)}, None)
    rollback_args[OWNED_ROLLBACK_ARGUMENT] = applied["parameterRollbackWitness"]
    rolled_back = parameters.rollback_parameter_optimization_sync(rollback_args)
    assert rolled_back["persistedReadback"] is True
