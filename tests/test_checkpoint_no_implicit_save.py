from backend.unity import checkpoint_io
from copy import copy
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host import composition as server
from backend.host.gateway import AgentGateway
from backend.approval.checkpoints import checkpoint_failure_result
from backend.approval.transactions import _write_failure_facts
from backend.common.values import McpResult
from backend.unity.approved_writes import normalize_unity_checkpoint_result


@pytest.mark.parametrize("playing", [False, True])
def test_play_checkpoint_rejection_survives_gateway_wrapper(tmp_path, playing):
    observed = {"isPlayMode": playing, "isPlayingOrWillChangePlaymode": True, "saved": False}
    wire = McpResult(1, "", "", {"isError": True, "structuredContent": {
        "success": False, "code": "checkpoint_play_mode", "error": "Retry in Edit Mode.",
        "data": {**observed, "blocking": True, "mutationStarted": False, "committed": False,
                 "commitState": "not_started", "safeToRetry": True, "retryable": True},
    }})
    prepared = normalize_unity_checkpoint_result(wire, tmp_path)
    checkpoint = {"ok": False, "unityPrepare": prepared}
    result = checkpoint_failure_result(checkpoint)
    failure = _write_failure_facts(
        result, failure_layer="checkpoint", verification_baseline={}, checkpoint=checkpoint,
        recovery={}, no_write_conflict=False, exception=AgentGatewayError(result["error"]),
    )
    assert failure["errorCode"] == failure["rootCause"]["code"] == "checkpoint_play_mode"
    assert failure["observed"] == observed
    assert failure["status"] == "not_executed"
    assert failure["toolRoutingStarted"] is failure["mutationStarted"] is failure["committed"] is False
    assert failure["retryable"] is failure["safeToRetry"] is True


PLAY_TOOLS = (
    (
        "vrcforge_gesture_manager_enter_play_mode",
        {"avatarPath": "Avatar"},
    ),
    (
        "vrcforge_set_play_mode",
        {"isPlaying": True},
    ),
)


def _gateway(tmp_path: Path) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    gateway.external_config.save_config(config)
    return gateway


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "Project"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    return project


def test_checkpoint_prepare_refuses_dirty_editor_state_without_saving() -> None:
    source = (
        Path(__file__).parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "CheckpointRecoveryTool.cs"
    ).read_text(encoding="utf-8")
    block = source[
        source.index("public static class CheckpointPrepareTool") :
        source.index("public static class CheckpointReloadTool")
    ]

    assert "EditorSceneManager.SaveScene" not in block
    assert "AssetDatabase.SaveAssets" not in block
    assert '? "dirty_editor_state" : ""' in block
    assert "snapshotIncludesUnsavedState = false" in block
    assert "saved = false" in block
    assert "mutationStarted = false" in block


@pytest.mark.parametrize(
    "core_info",
    ({}, {"checkpointPrepareSavesDirtyAssets": True}, {"checkpointPrepareSavesDirtyAssets": None}),
)
def test_checkpoint_prepare_blocks_core_without_explicit_non_saving_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, core_info: dict
) -> None:
    project = _project(tmp_path)
    calls: list[tuple] = []

    class Client:
        def __init__(self, root, *, timeout_seconds):
            calls.append(("client", Path(root), timeout_seconds))

        def core_info(self):
            calls.append(("core_info",))
            return core_info

    monkeypatch.setattr(checkpoint_io, "UnityMcpCoreClient", Client)
    monkeypatch.setattr(
        checkpoint_io,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30),
    )
    monkeypatch.setattr(
        checkpoint_io,
        "invoke_unity_mcp",
        lambda *_args, **_kwargs: pytest.fail("incompatible Core reached checkpoint tool"),
    )

    result = checkpoint_io.prepare_unity_checkpoint_sync(project, checkpoint_files=["Assets/Avatar.asset"])

    assert result["ok"] is False
    assert result["blocking"] is True
    assert result["code"] == "checkpoint_core_upgrade_required"
    assert result["mutationStarted"] is False
    assert result["saved"] is False
    assert calls == [("client", project, 3.0), ("core_info",)]


def test_checkpoint_prepare_allows_explicit_non_saving_core_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    calls: list[tuple] = []

    class Client:
        def __init__(self, root, *, timeout_seconds):
            calls.append(("client", Path(root), timeout_seconds))

        def core_info(self):
            calls.append(("core_info",))
            return {"checkpointPrepareSavesDirtyAssets": False}

    monkeypatch.setattr(checkpoint_io, "UnityMcpCoreClient", Client)
    monkeypatch.setattr(
        checkpoint_io,
        "load_dashboard_settings",
        lambda _request: SimpleNamespace(unity_mcp_timeout_seconds=30),
    )
    monkeypatch.setattr(checkpoint_io, "build_agent_connection_request", lambda request: request)

    def invoke(_settings, tool, arguments, **kwargs):
        calls.append(("invoke", tool, arguments, kwargs))
        return {"ok": True, "sentinel": "raw"}

    monkeypatch.setattr(checkpoint_io, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(
        checkpoint_io,
        "normalize_unity_checkpoint_result",
        lambda result, root: {"ok": True, "raw": result, "projectRoot": str(root)},
    )

    result = checkpoint_io.prepare_unity_checkpoint_sync(project, ["Assets/Avatar.asset"], checkpoint_files=["Assets/Avatar.asset"])

    assert result["ok"] is True
    assert result["raw"]["sentinel"] == "raw"
    assert calls[:2] == [("client", project, 3.0), ("core_info",)]
    assert calls[2][0:2] == ("invoke", "vrc_prepare_checkpoint")
    assert calls[2][2] == {
        "projectPath": str(project),
        "checkpointAssetPaths": ["Assets/Avatar.asset"],
        "checkpointFiles": ["Assets/Avatar.asset"],
    }


@pytest.mark.parametrize(("name", "arguments"), PLAY_TOOLS)
def test_production_play_registration_prepare_execute_never_checkpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict
) -> None:
    gateway = _gateway(tmp_path)
    project = _project(tmp_path)
    gateway._write_handlers[name] = copy(server.AGENT_GATEWAY._write_handlers[name])
    gateway._write_handlers[name].verification_finalize_handler = None
    service = gateway.approval_transactions
    checkpoint_calls: list[object] = []
    transport_calls: list[tuple] = []

    monkeypatch.setattr(
        type(service),
        "_create_pre_write_checkpoint",
        lambda *_args: checkpoint_calls.append(_args) or pytest.fail("checkpoint invoked"),
    )

    def transport(*args, **kwargs):
        transport_calls.append((args, kwargs))
        return {
            "ok": True,
            "status": "done",
            "completionKnown": True,
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "committed",
            "verified": True,
            "readback": {"verified": True},
        }

    monkeypatch.setattr(type(service), "_call_external_mcp_write_handler", transport)
    prepared = service.prepare_external_mcp_write(
        name, {"projectPath": str(project), **arguments}
    )
    result = service.execute_prepared_external_mcp_write(prepared)

    assert result["status"] == "done", result
    assert checkpoint_calls == []
    assert len(transport_calls) == 1
    assert not result.get("checkpoint")


@pytest.mark.parametrize(("name", "arguments"), PLAY_TOOLS)
def test_production_play_registration_denies_disconnected_external_write_before_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, arguments: dict
) -> None:
    gateway = _gateway(tmp_path)
    project = _project(tmp_path)
    gateway._write_handlers[name] = copy(server.AGENT_GATEWAY._write_handlers[name])
    config = gateway.external_config.ensure_config()
    config.enabled = False
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions

    monkeypatch.setattr(
        type(service),
        "_create_pre_write_checkpoint",
        lambda *_args: pytest.fail("unauthorized request reached checkpoint creation"),
    )
    monkeypatch.setattr(
        type(service),
        "_call_external_mcp_write_handler",
        lambda *_args, **_kwargs: pytest.fail("unauthorized request reached execution"),
    )

    with pytest.raises(AgentGatewayError, match="Gateway is disabled"):
        gateway.external_tools.call_external_mcp_tool(
            name, {"projectPath": str(project), **arguments}
        )


def test_production_safe_backup_copies_sources_without_pre_save(tmp_path, monkeypatch):
    test_production_play_registration_prepare_execute_never_checkpoints(
        tmp_path, monkeypatch, "vrcforge_create_safe_backup",
        {"assetPaths": ["Assets"], "includeOpenScenes": True, "refreshAssets": False},
    )


def test_production_safe_backup_still_requires_authorization(tmp_path, monkeypatch):
    test_production_play_registration_denies_disconnected_external_write_before_checkpoint(
        tmp_path, monkeypatch, "vrcforge_create_safe_backup",
        {"assetPaths": ["Assets"], "includeOpenScenes": True, "refreshAssets": False},
    )


@pytest.mark.parametrize("defer_at_dispatch", [False, True])
@pytest.mark.parametrize("name", ["vrcforge_scene_save", "vrcforge_start_lightmap_bake"])
def test_full_permission_save_respects_current_task_deferral(tmp_path, defer_at_dispatch, name):
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    project = _project(tmp_path)
    args = {"projectPath": str(project), "scenePath": "Assets/Preview.unity"}
    if name == "vrcforge_scene_save":
        args["action"] = "save"
    gateway, _, _ = setup_gateway(tmp_path, [call("save", name, args)])
    _set_mode(gateway, "roslyn_full_auto")
    saved = []

    def save(arguments):
        saved.append(arguments["scenePath"])
        return {"ok": True, "committed": True, "sceneSaved": True}

    gateway.register_tool(name, "When to use: save. When NOT to use: inspect.", "write/fixture", save, write=True)
    service = gateway.approval_transactions
    service.register_write_handler(name, "Save the scene", "high", save)
    service.checkpoint_prepare_handler = lambda _project: {"ok": True}

    def defer():
        gateway.progress_writes.create({
            "sessionId": "native-session", "projectRoot": str(project), "title": "Inspect preview", "deferSceneSave": True,
        })

    if defer_at_dispatch:
        def started(stage, _event):
            if stage == "approval_started":
                defer()
        service.apply_lifecycle_observer = started
    else:
        defer()

    response = run(gateway, project, message="Save this scene")
    assert saved == []
    if defer_at_dispatch:
        assert response["write"]["status"] == "not_executed"
        assert "deferred before dispatch" in response["write"]["error"]
        return
    assert response["write"]["status"] == "awaiting_approval"
    approval = response["write"]["approvalId"]
    service.approve(approval, expected_project_root=str(project))
    assert service.apply_approved({"approvalId": approval})["result"]["sceneSaved"]
    assert saved == [args["scenePath"]]
    assert gateway.progress.scene_save_deferred("native-session", str(project))


def test_full_permission_dispatches_the_agents_write_without_rechecking_chat_intent(tmp_path):
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    project = _project(tmp_path)
    name = "vrcforge_scene_save"
    args = {"action": "save", "scenePath": "Assets/Preview.unity", "projectPath": str(project)}
    proposal = call("save", name, args)
    gateway, _, _ = setup_gateway(tmp_path, [proposal, {"role": "assistant", "content": "Done."}])
    _set_mode(gateway, "roslyn_full_auto")
    service = gateway.approval_transactions
    saved = []

    def save(values):
        saved.append(values["scenePath"])
        return {"ok": True, "committed": True, "sceneSaved": True, "persistedReadback": True}

    gateway.register_tool(name, "When to use: save. When NOT to use: inspect.", "write/fixture", save, write=True)
    service.register_write_handler(name, "Save a scene", "high", save)
    service.checkpoint_prepare_handler = lambda _project: {"ok": True}
    service.auto_approval_reviewer = lambda _: pytest.fail("Full Permission requested an independent review")

    result = run(gateway, project, message="Why is the scene different?")
    assert result["write"]["status"] == "done"
    [approval] = service.list_approvals()
    assert approval["status"] == "applied" and approval["checkpoint"]["ok"]
    assert service.apply_approved({"approvalId": approval["id"]})["result"]["sceneSaved"]
    assert saved == [args["scenePath"]]
