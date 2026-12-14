from __future__ import annotations

from pathlib import Path

import pytest
from backend.host.gateway import AgentGateway
from approved_unity_execution import (
    create_approved_unity_execution_plan,
    current_approved_unity_execution,
)
from backend.approval.transactions import _requires_pre_write_checkpoint


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    return project


def _service(tmp_path: Path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    return gateway.approval_transactions


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize(("enabled", "scene_only"), [(True, False), (False, False), (True, True)])
def test_checkpoint_setting_is_read_at_dispatch_without_changing_approval(tmp_path, monkeypatch, lane, enabled, scene_only):
    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.approval_transactions
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.auto_checkpoints_enabled = not enabled
    gateway.external_config.save_config(config)
    events = []

    def checkpoint(_service, _approval, _arguments):
        events.append("checkpoint")
        return {"ok": True, "status": "ready", "id": "checkpoint", "projectRoot": str(project)}

    def write(arguments):
        plan = current_approved_unity_execution()
        plan.claim("vrc_write_fixture", arguments, project).complete()
        events.append("write")
        return {"ok": True, "committed": True, "readbackVerified": True, "readback": {"saved": True}}

    def prepare(_project, _arguments):
        events.append("owner")
        return {"ok": True, "checkpointStrategy": "unity_undo"}

    if not scene_only:
        monkeypatch.setattr(type(service), "_create_pre_write_checkpoint", checkpoint)
    tool = "vrcforge_test_project_write"
    service.register_write_handler(tool, "Test write", "low", write, requires_approved_execution_context=True,
                                   checkpoint_prepare_handler=prepare,
                                   approved_execution_plan_builder=lambda args: [("vrc_write_fixture", args)])
    args = {"projectRoot": str(project), "autoCheckpointsEnabled": not enabled}
    if lane == "internal":
        request = service.create_apply_request({"target_tool": tool, "arguments": args})
        approval_id = request["approval"]["id"]
        assert service.apply_approved({"approval_id": approval_id})["status"] == "awaiting_approval"
        service.approve(approval_id)
    else:
        prepared = service.prepare_external_mcp_write(tool, args)
    assert not events
    config.auto_checkpoints_enabled = enabled
    gateway.external_config.save_config(config)
    if lane == "internal":
        result = service.apply_approved({"approval_id": approval_id})
        receipt = result["approval"]
    else:
        result = service.execute_prepared_external_mcp_write(prepared)
        receipt = result
    assert result["status"] == "done"
    if scene_only:
        assert events == ["owner", "write"]
        assert receipt["checkpointSkipReason"] == "unity_undo"
        assert not receipt.get("checkpoint") and not receipt.get("checkpointId")
    else:
        assert events == (["checkpoint", "write"] if enabled else ["write"])
    if not enabled:
        assert receipt["checkpointSkipReason"] == "disabled_in_settings"
        assert receipt["rollbackAvailable"] is False
        assert not receipt.get("checkpoint") and "sourceQuote" not in receipt


def test_registered_undo_is_shared_with_the_generic_core_wrapper():
    from backend.approval.policy import automatic_checkpoint
    from backend.host import composition

    handlers = composition.AGENT_GATEWAY._write_handlers
    scene = handlers["vrcforge_set_gameobject_active"]
    wrapper = handlers["vrcforge_unity_mcp_write"]
    save = handlers["vrcforge_scene_save"]
    plan = {"calls": [{"toolName": "vrc_set_gameobject_active", "arguments": {"active": False}}]}
    saved_plan = {"calls": [{"toolName": "vrc_scene_save", "arguments": {}}]}
    for enabled in (True, False):
        for handler in (scene, wrapper):
            required, receipt = automatic_checkpoint(handler, {}, plan, handlers, enabled=enabled)
            assert not required and receipt["checkpointSkipReason"] == "unity_undo"
        for handler in (save, wrapper):
            required, _ = automatic_checkpoint(handler, {"unity_undo_tool": "vrc_scene_save"},
                                                saved_plan, handlers, enabled=enabled)
            assert required is enabled
    policy = composition.AGENT_GATEWAY.approval_transactions._write_handler_rollback_policy
    assert policy(scene)["kind"] == "unity_undo"
    assert not policy(scene)["preWriteCheckpointRequired"]
    assert policy(save)["preWriteCheckpointRequired"]
    assert not policy(save, False)["preWriteCheckpointRequired"]


def test_external_runtime_policy_skips_checkpoint_only_for_play_exit(tmp_path, monkeypatch) -> None:
    project = _project(tmp_path)
    service = _service(tmp_path)
    play_state = tmp_path / "play-state.txt"
    def handler(arguments: dict) -> dict:
        plan = current_approved_unity_execution()
        assert plan is not None
        plan.claim("vrc_runtime_policy_test", arguments, project).complete()
        play_state.write_text(str(arguments["isPlaying"]), encoding="utf-8")
        return {"ok": True, "committed": True, "readbackVerified": True,
                "readback": {"isPlaying": play_state.read_text(encoding="utf-8") == "True"}}

    service.register_write_handler(
        "vrcforge_runtime_policy_test",
        "runtime policy test",
        "low",
        handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_runtime_policy_test", dict(args))],
        checkpoint_prepare_handler=lambda _approval, _args: {"ok": True},
        pre_write_checkpoint_required=lambda args: args.get("isPlaying") is not False,
    )
    checkpoint_calls: list[dict] = []
    monkeypatch.setattr(
        type(service),
        "_create_pre_write_checkpoint",
        lambda _self, approval, _args: checkpoint_calls.append(dict(approval))
        or {"ok": True, "status": "ready", "id": "checkpoint", "projectRoot": str(project)},
    )
    exit_prepared = service.prepare_external_mcp_write(
        "vrcforge_runtime_policy_test",
        {"projectRoot": str(project), "isPlaying": False},
    )
    assert service.execute_prepared_external_mcp_write(exit_prepared)["status"] == "done"
    assert play_state.read_text(encoding="utf-8") == "False"
    assert checkpoint_calls == []

    enter_prepared = service.prepare_external_mcp_write(
        "vrcforge_runtime_policy_test",
        {"projectRoot": str(project), "isPlaying": True},
    )
    assert service.execute_prepared_external_mcp_write(enter_prepared)["status"] == "done"
    assert play_state.read_text(encoding="utf-8") == "True"
    assert len(checkpoint_calls) == 1


def test_internal_approved_runtime_policy_uses_same_predicate(tmp_path) -> None:
    project = _project(tmp_path)
    service = _service(tmp_path)
    service.register_write_handler(
        "vrcforge_internal_runtime_policy_test",
        "internal runtime policy test",
        "low",
        lambda _args: {"ok": True},
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_runtime_policy_test", dict(args))],
        pre_write_checkpoint_required=lambda args: args.get("isPlaying") is not False,
    )
    handler = service._ports.state.write_handlers["vrcforge_internal_runtime_policy_test"]
    assert _requires_pre_write_checkpoint(handler, {"isPlaying": False}) is False
    assert _requires_pre_write_checkpoint(handler, {"isPlaying": True}) is True
    handler.pre_write_checkpoint_required = lambda _args: "yes"
    assert _requires_pre_write_checkpoint(handler, {"isPlaying": False}) is True


def test_internal_approved_play_exit_runs_without_checkpoint_but_enter_does_not(tmp_path) -> None:
    project = _project(tmp_path)
    service = _service(tmp_path)
    calls: list[dict] = []

    def handler(arguments: dict) -> dict:
        plan = current_approved_unity_execution()
        assert plan is not None
        claim = plan.claim("vrc_runtime_policy_test", arguments, project)
        claim.complete()
        calls.append(arguments)
        return {"ok": True, "verified": True, "mutationStarted": True, "committed": True}

    service.register_write_handler(
        "vrcforge_internal_runtime_apply",
        "internal runtime apply",
        "low",
        handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_runtime_policy_test", dict(args))],
        pre_write_checkpoint_required=lambda args: args.get("isPlaying") is not False,
    )
    monkeypatch = pytest.MonkeyPatch()
    checkpoint_calls: list[dict] = []
    monkeypatch.setattr(
        type(service),
        "_create_pre_write_checkpoint",
        lambda _self, approval, _args: checkpoint_calls.append(dict(approval)) or None,
    )
    try:
        request = service.create_apply_request({"target_tool": "vrcforge_internal_runtime_apply", "arguments": {"projectRoot": str(project), "isPlaying": False}})
        service.approve(request["approval"]["id"])
        result = service.apply_approved({"approval_id": request["approval"]["id"]})
        assert result["status"] == "pending"
        assert checkpoint_calls == []
        request = service.create_apply_request({"target_tool": "vrcforge_internal_runtime_apply", "arguments": {"projectRoot": str(project), "isPlaying": True}})
        service.approve(request["approval"]["id"])
        result = service.apply_approved({"approval_id": request["approval"]["id"]})
        assert result["status"] == "not_executed"
        assert len(checkpoint_calls) == 1
        assert len(calls) == 1 and calls[0]["isPlaying"] is False
    finally:
        monkeypatch.undo()
    registered_handler = service._ports.state.write_handlers["vrcforge_internal_runtime_apply"]
    registered_handler.pre_write_checkpoint_required = lambda _args: (_ for _ in ()).throw(RuntimeError("bad policy"))
    assert _requires_pre_write_checkpoint(registered_handler, {"isPlaying": False}) is True


def test_internal_runtime_rejects_missing_project_and_plan_drift(tmp_path) -> None:
    project = _project(tmp_path)
    service = _service(tmp_path)
    calls: list[dict] = []

    def handler(arguments: dict) -> dict:
        plan = current_approved_unity_execution()
        assert plan is not None
        plan.claim("vrc_runtime_policy_test", arguments, project).complete()
        calls.append(arguments)
        state_path = tmp_path / "observed-mode.txt"
        state_path.write_text(str(arguments["isPlaying"]), encoding="utf-8")
        return {"ok": True, "committed": True, "readbackVerified": True,
                "readback": {"isPlaying": state_path.read_text(encoding="utf-8") == "True"}}

    service.register_write_handler(
        "vrcforge_internal_runtime_reject", "internal runtime reject", "low", handler,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_runtime_policy_test", dict(args))],
        pre_write_checkpoint_required=False,
    )
    missing = service.create_apply_request({"target_tool": "vrcforge_internal_runtime_reject", "arguments": {"isPlaying": False}})
    service.approve(missing["approval"]["id"])
    missing_result = service.apply_approved({"approval_id": missing["approval"]["id"]})
    assert missing_result["status"] == "not_executed"
    assert calls == []

    stored_run = service.create_apply_request({"target_tool": "vrcforge_internal_runtime_reject", "arguments": {"projectRoot": str(project), "isPlaying": False}})
    service.approve(stored_run["approval"]["id"])
    service._ports.state.write_handlers["vrcforge_internal_runtime_reject"].approved_execution_plan_builder = lambda args: [("different_tool", dict(args))]
    reused_result = service.apply_approved({"approval_id": stored_run["approval"]["id"]})
    assert reused_result["status"] == "done"
    assert len(calls) == 1
    assert calls[0]["isPlaying"] is False and Path(calls[0]["projectRoot"]) == project


def test_approved_context_checkpoint_required_defaults_true_and_is_strict_bool(tmp_path) -> None:
    base = {
        "lane": "approved_write",
        "approvalId": "approval",
        "targetTool": "runtime",
        "projectRoot": str(_project(tmp_path)),
    }
    with pytest.raises(ValueError, match="context is invalid"):
        create_approved_unity_execution_plan(base, [("tool", {})])
    accepted = {**base, "checkpointRequired": False}
    create_approved_unity_execution_plan(accepted, [("tool", {})])
    with pytest.raises(ValueError, match="context is invalid"):
        create_approved_unity_execution_plan({**accepted, "checkpointRequired": "false"}, [("tool", {})])
