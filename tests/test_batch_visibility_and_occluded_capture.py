from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.common.values import McpResult
from backend.compaction.scene_receipt_facts import current_receipt_facts, visibility_notice
from backend.host import composition
from backend.skills.catalog import parse_skill_markdown
from backend.unity import backup as unity_backup
from backend.unity import capture as unity_capture
from backend.unity import checkpoint_footprint, checkpoint_io, editor as unity_editor, outfits as unity_outfits, results, scene as unity_scene
from tests.test_camera_target_evidence import source_derived_evidence
from tests.test_native_context_compaction import base_native_request_tokens
from tests.test_scene_workflow_checkpoint_scope import _target
from tests.test_todo_dual_gates_and_epoch import AVATAR
from unity_execution_plans_scene import build_scene_execution_plan
from unity_scene_workflow_checkpoint import prepare_scene_workflow_checkpoint
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS

ROOT = Path(__file__).resolve().parents[1]


def test_batch_visibility_and_hide_renderer_schemas_reach_internal_and_external_agents() -> None:
    external = {
        tool["name"]: tool
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])
    }
    internal = {
        tool["name"]: tool
        for tool in composition.AGENT_GATEWAY.registry_projection.build_tool_registry()["tools"]
    }
    for name in (
        "vrcforge_set_gameobject_active",
        "vrcforge_toggle_scene_object",
        "vrcforge_capture_screenshot",
        "vrcforge_capture_multi_screenshot",
    ):
        assert name in external and name in internal

    active_schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_set_gameobject_active"]
    assert "items" in active_schema["properties"]
    assert "editModePreview" in active_schema["properties"]
    assert "oneOf" in active_schema

    toggle_schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_toggle_scene_object"]
    assert "items" in toggle_schema["properties"]
    assert "editModePreview" in toggle_schema["properties"]

    for capture_tool in ("vrcforge_capture_screenshot", "vrcforge_capture_multi_screenshot"):
        props = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[capture_tool]["properties"]
        assert "hideRendererPaths" in props
        assert props["hideRendererPaths"]["maxItems"] == 32


def test_batch_visibility_handlers_plans_and_checkpoints(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "project"
    (root / "Assets").mkdir(parents=True)
    (root / "Assets/Main.unity").write_text("scene", encoding="utf-8")
    (root / "Assets/Main.unity.meta").write_text("guid: " + "a" * 32, encoding="utf-8")

    batch_args = {
        "projectPath": str(root),
        "editModePreview": True,
        "items": [
            {"gameObjectPath": "Avatar/City", "active": False},
            {"gameObjectPath": "Avatar/Urban", "active": True},
        ],
    }
    calls = build_scene_execution_plan("vrcforge_set_gameobject_active", batch_args)
    assert calls == [(
        "vrc_set_gameobject_active",
        {
            "items": [
                {"active": False, "gameObjectPath": "Avatar/City"},
                {"active": True, "gameObjectPath": "Avatar/Urban"},
            ],
            "preview": False,
            "editModePreview": True,
        },
    )]

    toggle_args = {
        "projectPath": str(root),
        "items": [
            {"objectPath": "Avatar/City", "active": False},
            {"objectPath": "Avatar/Urban", "active": True},
        ],
    }
    toggle_calls = build_scene_execution_plan("vrcforge_toggle_scene_object", toggle_args)
    assert toggle_calls == [(
        "vrc_toggle_scene_object",
        {
            "items": [
                {"objectPath": "Avatar/City", "active": False},
                {"objectPath": "Avatar/Urban", "active": True},
            ],
            "editModePreview": True,
            "saveAssets": False,
        },
    )]

    # Reject mixed single + batch inputs.
    bad = unity_scene.set_gameobject_active_sync({**batch_args, "active": False})
    assert bad["ok"] is False

    monkeypatch.setattr(unity_scene, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(
        unity_scene,
        "invoke_unity_mcp",
        lambda _s, tool, req, preserve_tool_error=False: McpResult(
            0, "", "", {"data": {"ok": True, "batch": True, "itemCount": len(req["items"])}}
        ),
    )
    monkeypatch.setattr(unity_scene, "emit_log", lambda *_: None)
    active_res = unity_scene.set_gameobject_active_sync(batch_args)
    assert active_res["ok"] is True and active_res["batch"] is True

    monkeypatch.setattr(unity_backup, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(
        unity_outfits,
        "toggle_scene_object_direct",
        lambda _s, request: {"batch": True, "itemCount": len(request["items"])},
    )
    monkeypatch.setattr(unity_backup.DASHBOARD_LOGS, "emit_log", lambda *_: None)
    toggle_res = unity_backup.toggle_scene_object_sync(toggle_args)
    assert toggle_res["ok"] is True and toggle_res["batch"] is True and toggle_res["editModePreview"] is True

    target = _target(root, "avatar")
    ckpt_res = prepare_scene_workflow_checkpoint(
        root,
        {**batch_args, "executionTarget": deepcopy(target)},
        checkpoint_target="vrcforge_set_gameobject_active",
        build_plan=build_scene_execution_plan,
        discover=lambda _q: {"ok": True, "targets": [deepcopy(target)]},
        prepare=lambda _p, checkpoint_files=None: {"ok": True, "checkpointFiles": checkpoint_files},
    )
    assert ckpt_res["ok"] is True and ckpt_res["archiveAssetPaths"] == ["Assets/Main.unity"]

    outside = {
        **batch_args,
        "executionTarget": deepcopy(target),
        "items": [{"gameObjectPath": "OtherAvatar/City", "active": False}],
    }
    rejected = prepare_scene_workflow_checkpoint(
        root,
        outside,
        checkpoint_target="vrcforge_set_gameobject_active",
        build_plan=build_scene_execution_plan,
        discover=lambda _q: {"ok": True, "targets": [deepcopy(target)]},
        prepare=lambda *_a, **_k: {"ok": True},
    )
    assert rejected["ok"] is False

    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda _q: {"ok": True, "targets": [deepcopy(target)]})
    monkeypatch.setattr(checkpoint_io, "_resolve_scene_precision_session_token", lambda *_a: "tok")
    toggle_ckpt = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        root, {**toggle_args, "executionTarget": deepcopy(target), "_checkpointTargetTool": "vrcforge_toggle_scene_object"}
    )
    assert toggle_ckpt["ok"] is True and toggle_ckpt["archiveAssetPaths"] == ["Assets/Main.unity"]


def test_batch_visibility_receipt_facts_fold_all_items() -> None:
    scene = "Assets/Main.unity"
    guid = "8b" * 16
    step = {
        "actionId": "batch-1",
        "receiptId": "batch-1",
        "tool": "vrcforge_toggle_scene_object",
        "kind": "write",
        "status": "done",
        "arguments": {
            "projectPath": "D:/Fixture",
            "items": [
                {"objectPath": "Avatar/City", "active": False},
                {"objectPath": "Avatar/Urban", "active": True},
            ],
        },
        "outcome": {"status": "done", "committed": True},
        "result": {
            "ok": True,
            "batch": True,
            "sceneSaved": False,
            "readbackVerified": True,
            "scenePath": scene,
            "sceneGuid": guid,
            "items": [
                {"objectPath": "Avatar/City", "oldActive": True, "newActive": False, "active": False},
                {"objectPath": "Avatar/Urban", "oldActive": False, "newActive": True, "active": True},
            ],
            "readback": {"persisted": False, "inMemory": True, "verified": True, "batch": True},
        },
    }
    notice = visibility_notice(step)
    assert notice is not None and "Avatar/City" in notice and "Avatar/Urban" in notice
    facts = current_receipt_facts([], [], [step])
    assert {(f["target"], f["value"], f.get("sceneSaved")) for f in facts} == {
        ("Avatar/City", False, False),
        ("Avatar/Urban", True, False),
    }


def test_capture_hide_renderer_paths_freezes_plan_and_enforces_restoration_readback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(results, "DASHBOARD_ARTIFACTS_DIR", tmp_path)
    monkeypatch.setattr(unity_capture, "load_dashboard_settings", lambda _r: SimpleNamespace(unity_project_path=tmp_path))

    args = {
        "avatarPath": AVATAR,
        "angle": "front",
        "focusRegion": "chest",
        "hideRendererPaths": [f"{AVATAR}/Outfit/Jacket"],
    }
    prepared, preview = unity_capture.prepare_capture_screenshot_request(args, None)
    call = preview["calls"][0]
    assert call["hideRendererPaths"] == [f"{AVATAR}/Outfit/Jacket"]

    with pytest.raises(ValueError, match="focusRendererPath"):
        unity_capture.prepare_capture_screenshot_request(
            {**args, "focusRendererPath": f"{AVATAR}/Outfit/Jacket"},
            None,
        )

    camera = {**source_derived_evidence(), "targetPath": AVATAR, "targetSceneValid": True, "targetSceneName": "Scene"}
    core_payload = {
        "framingKind": "region_closeup",
        "focusRegion": "chest",
        "cameraEvidence": camera,
    }

    def core(_settings, _name, arguments, *, preserve_tool_error):
        output = Path(arguments["outputPath"])
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"test capture")
        return McpResult(0, "", "", {"data": {"imagePath": str(output), **core_payload}})

    monkeypatch.setattr(unity_capture, "invoke_unity_mcp", core)

    # Missing temporaryHiddenRenderers receipt must fail closed.
    with pytest.raises(RuntimeError, match="temporaryHiddenRenderers"):
        unity_capture.capture_avatar_screenshot_approved_sync(prepared)

    # Unrestored renderer must fail closed.
    core_payload["temporaryHiddenRenderers"] = {
        "requestedPaths": [f"{AVATAR}/Outfit/Jacket"],
        "gameObjectsKeptActive": True,
        "componentsUntouched": True,
        "sceneDirtyChanged": False,
        "allRestored": False,
        "renderers": [{
            "rendererPath": f"{AVATAR}/Outfit/Jacket",
            "beforeEnabled": True,
            "duringCaptureEnabled": False,
            "afterEnabled": False,
            "activeSelfUnchanged": True,
            "restored": False,
        }],
    }
    with pytest.raises(RuntimeError, match="complete restoration"):
        unity_capture.capture_avatar_screenshot_approved_sync(prepared)

    # Valid restored receipt passes and surfaces temporaryHiddenRenderers.
    core_payload["temporaryHiddenRenderers"]["allRestored"] = True
    core_payload["temporaryHiddenRenderers"]["renderers"][0]["afterEnabled"] = True
    core_payload["temporaryHiddenRenderers"]["renderers"][0]["restored"] = True
    response = unity_capture.capture_avatar_screenshot_approved_sync(prepared)
    assert response["readbackVerified"] is True
    assert response["temporaryHiddenRenderers"]["allRestored"] is True


def test_wardrobe_skill_guides_gm_steps_batch_preview_and_hide_renderers() -> None:
    skill_dir = ROOT / "artifacts" / "skills" / "vrcforge-avatar-wardrobe"
    skill = parse_skill_markdown(skill_dir / "SKILL.md")
    reference = "references/workflow.md"
    assert reference in skill["supportFiles"] and reference in skill["body"]
    guide = (skill_dir / reference).read_text(encoding="utf-8")
    for tool, option in (
        ("vrcforge_start_runtime_observation", "parameterSteps"),
        ("vrcforge_toggle_scene_object", "editModePreview=true"),
        ("vrcforge_capture_multi_screenshot", "hideRendererPaths"),
    ):
        assert any(tool in line and option in line for line in guide.splitlines())


def test_base_native_request_token_budget_unchanged_under_8000() -> None:
    tokens = base_native_request_tokens()
    assert tokens <= 8000, f"Base native request tokens {tokens} exceeded 8000"
