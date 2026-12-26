"""Tests for Commit 3 of 四 · 3: precision in-memory scene rollback (strategy='scene_precision')."""
from __future__ import annotations
from backend.unity import checkpoint_io

import copy
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import backend.approval.recovery
import dashboard_server as server
from backend.host.gateway import AgentGateway
from test_agent_checkpoint_recovery_service import _gateway
from test_material_checkpoint_safety_lane import _run_safety_probe, _safety_predicate_methods
from unity_blendshape_checkpoint import prepare_blendshape_checkpoint
from unity_component_checkpoint import prepare_component_property_checkpoint
from unity_scene_workflow_checkpoint import prepare_scene_workflow_checkpoint


ROOT = Path(__file__).resolve().parents[1]


def test_scene_precision_rollback_dispatches_once_without_replaying(tmp_path, monkeypatch):
    settings = SimpleNamespace(unity_mcp_timeout_seconds=15, unity_mcp_retries=3)
    monkeypatch.setattr(checkpoint_io, "load_dashboard_settings", lambda _: settings)
    monkeypatch.setattr(checkpoint_io, "_checkpoint_restore_editor_is_definitely_closed", lambda _: False)
    monkeypatch.setattr(checkpoint_io, "normalize_unity_checkpoint_result", lambda result, _: result)
    calls = []

    def invoke(settings, tool_name, request, **options):
        calls.append((settings.unity_mcp_retries, tool_name, request, options))
        return {"ok": True, "status": "rolled_back"}

    monkeypatch.setattr(checkpoint_io, "invoke_unity_mcp", invoke)
    result = checkpoint_io.rollback_unity_scene_precision_sync(tmp_path, {
        "id": "ckpt_scene", "sessionToken": "session", "sceneMutationJournalId": "smj_example",
    })
    assert result["status"] == "rolled_back"
    assert calls == [(1, "vrc_reload_after_checkpoint_restore", {
        "projectPath": str(tmp_path), "phase": "rollback_scene", "checkpointId": "ckpt_scene",
        "expectedSessionToken": "session", "journalEntryId": "smj_example",
    }, {"execution_context": {"lane": "app_safety_control"}, "preserve_tool_error": True})]


def _make_project(tmp_path: Path, *, with_scene: bool = True) -> Path:
    root = tmp_path / "project"
    for folder in ("Assets", "Packages", "ProjectSettings"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    if with_scene:
        (root / "Assets" / "Main.unity").write_bytes(b"original-scene-on-disk")
        (root / "Assets" / "Main.unity.meta").write_text("guid: " + "a" * 32 + "\n", encoding="utf-8")
    return root


def _scene_target(root: Path, *, scope: str = "object", untitled: bool = False) -> dict:
    scene = (
        {"guid": "untitled:7", "assetPath": "", "absolutePath": "", "revision": "1", "digest": "a" * 64}
        if untitled
        else {
            "guid": "a" * 32,
            "assetPath": "Assets/Main.unity",
            "absolutePath": str((root / "Assets" / "Main.unity").resolve()),
            "revision": "1",
            "digest": "a" * 64,
        }
    )
    target: dict = {
        "schema": "vrcforge.execution_target.v1",
        "scope": scope,
        "ambiguous": False,
        "resolutionCandidateCount": 1,
        "project": {"root": str(root.resolve()), "projectId": "proj-1"},
        "editor": {"unityPid": 42, "processStartTime": "1.25", "coreInstanceId": "core-live-1"},
        "scene": scene,
        "avatar": {"globalObjectId": "avatar-gid", "exactHierarchyPath": "Avatar"},
    }
    if scope in {"object", "component"}:
        target["object"] = {"globalObjectId": "object-gid", "exactHierarchyPath": "Avatar/Hat"}
    if scope == "component":
        target["component"] = {"globalObjectId": "comp-gid", "type": "UnityEngine.Light"}
    return target


def test_pure_scene_writes_create_scene_precision_checkpoint_with_no_zip_saved_or_untitled(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    app_dir = tmp_path / "app"

    for untitled in (False, True):
        target = _scene_target(root, scope="object", untitled=untitled)
        gw = _gateway(app_dir / ("u" if untitled else "s"))
        svc = gw.approval_transactions

        def prepare_scene(project_root, arguments):
            return prepare_scene_workflow_checkpoint(
                project_root,
                arguments,
                checkpoint_target="vrcforge_rename_gameobject",
                build_plan=lambda _tool, values: [(
                    "vrc_rename_gameobject",
                    {"gameObjectPath": values["gameObjectPath"], "newName": values["newName"], "preview": False},
                )],
                discover=lambda _q: {"ok": True, "targets": [copy.deepcopy(target)]},
                prepare=lambda _r, **_kw: {"ok": True},
            )

        svc.register_write_handler(
            "vrcforge_rename_gameobject",
            "Rename object",
            "medium",
            lambda _args: {
                "ok": True,
                "action": "rename_gameobject",
                "sceneMutationJournalId": "smj_rename_1",
                "coreInstanceId": "core-live-1",
                "scenePath": "" if untitled else "Assets/Main.unity",
                "sceneSaved": False,
                "saved": False,
                "persistenceState": "in_memory",
                "committed": True,
                "readbackVerified": True,
                "inMemoryReadback": True,
                "readback": {"gameObjectPath": "Avatar/HatRenamed"},
                "sceneSaveNotice": "改动在内存里，场景还没保存",
            },
            checkpoint_prepare_handler=prepare_scene,
        )
        created = svc.create_apply_request({
            "target_tool": "vrcforge_rename_gameobject",
            "arguments": {
                "projectPath": str(root),
                "executionTarget": target,
                "gameObjectPath": "Avatar/Hat",
                "newName": "Avatar/HatRenamed",
            },
        })
        approval_id = created["approval"]["id"]
        svc.approve(approval_id)
        applied = svc.apply_approved({"approval_id": approval_id})
        assert applied["status"] == "done", applied

        ckpt = applied["checkpoint"]
        assert ckpt["strategy"] == "scene_precision"
        assert ckpt["touchesDiskFiles"] is False
        assert ckpt["rollbackScope"] == "scene_in_memory"
        assert "archivePath" not in ckpt
        assert ckpt["status"] == "ready"
        assert ckpt["journalBound"] is True
        assert ckpt["sceneMutationJournalId"] == "smj_rename_1"
        assert ckpt["sceneMutationJournalIds"] == ["smj_rename_1"]
        assert ckpt["coreInstanceId"] == "core-live-1"
        assert ckpt["sessionToken"]
        assert "expiresAt" not in ckpt
        assert list((gw.checkpoint_recovery._ports.checkpoint_store_dir()).rglob("*.zip")) == []


def test_multi_step_add_outfit_binds_all_journal_ids_and_rollback_preserves_disk_and_user_edits(tmp_path):
    root = _make_project(tmp_path)
    gw = _gateway(tmp_path / "app")
    svc = gw.approval_transactions
    rec = gw.checkpoint_recovery
    target = _scene_target(root, scope="object")

    svc.register_write_handler(
        "vrcforge_add_outfit",
        "Add outfit multi-step",
        "high",
        lambda _args: {
            "ok": True,
            "steps": [
                {"tool": "vrc_instantiate_prefab", "sceneMutationJournalId": "smj_step_inst", "coreInstanceId": "core-live-1"},
                {"tool": "vrc_unpack_prefab", "sceneMutationJournalId": "smj_step_unpack", "coreInstanceId": "core-live-1"},
                {"tool": "vrc_setup_outfit", "sceneMutationJournalId": "smj_step_setup", "coreInstanceId": "core-live-1"},
            ],
            "sceneSaved": False,
            "sceneSaveNotice": "改动在内存里，场景还没保存",
        },
        checkpoint_prepare_handler=lambda p_root, _args: {
            "ok": True,
            "checkpointStrategy": "scene_precision",
            "scenePath": "Assets/Main.unity",
            "sceneGuid": "a" * 32,
            "coreInstanceId": "core-live-1",
            "archiveAssetPaths": ["Assets/Main.unity"],
        },
    )

    created = svc.create_apply_request({
        "target_tool": "vrcforge_add_outfit",
        "arguments": {"projectPath": str(root), "executionTarget": target},
    })
    aid = created["approval"]["id"]
    svc.approve(aid)
    applied = svc.apply_approved({"approval_id": aid})
    ckpt = applied["checkpoint"]
    assert ckpt["sceneMutationJournalIds"] == ["smj_step_inst", "smj_step_unpack", "smj_step_setup"]
    assert ckpt["sceneMutationJournalId"] == "smj_step_setup"

    # Preview must not touch git, zip, or Unity
    rec.checkpoint_restore_prepare_handler = lambda *_a, **_kw: pytest.fail("prepare_restore must NOT run for scene_precision")
    rec.checkpoint_restore_handler = lambda *_a, **_kw: pytest.fail("disk reload must NOT run for scene_precision")
    preview = rec.preview_restore_checkpoint({"checkpointId": ckpt["id"]})
    assert preview["ok"] is True
    assert preview["touchesDiskFiles"] is False
    assert preview["changedFiles"] == []
    assert preview["journalEntryIds"] == ["smj_step_inst", "smj_step_unpack", "smj_step_setup"]

    # Confirm required
    unconfirmed = rec.restore_checkpoint({"checkpointId": ckpt["id"]})
    assert unconfirmed["ok"] is False

    # Restore dispatches to scene_precision_rollback_handler, skips disk handlers, propagates skippedUserEdits, marks consumed
    seen = []

    def precision_rollback(project_root: Path, loaded_ckpt: dict):
        seen.append((
            project_root,
            loaded_ckpt["sceneMutationJournalIds"],
            loaded_ckpt["coreInstanceId"],
            loaded_ckpt.get("sessionToken"),
        ))
        return {
            "ok": True,
            "phase": "rollback_scene",
            "status": "rolled_back_with_skips",
            "revertedItems": [{"kind": "unpacked_prefab", "target": "Avatar/Dress"}],
            "revertedCount": 1,
            "skippedUserEdits": [{"kind": "component_property", "target": "Avatar/Dress.enabled", "reason": "field_modified_by_user"}],
            "skippedCount": 1,
            "partialRestore": False,
            "snapshotLost": False,
            "sceneSaved": False,
            "saved": False,
            "persistenceState": "in_memory",
            "sceneSaveNotice": "改动在内存里，场景还没保存",
        }

    rec.scene_precision_rollback_handler = precision_rollback
    restored = rec.restore_checkpoint({"checkpointId": ckpt["id"], "preview": False})
    assert restored["ok"] is True, restored
    assert seen == [(root.resolve(), ["smj_step_inst", "smj_step_unpack", "smj_step_setup"], "core-live-1", "core-live-1")]
    assert restored["status"] == "rolled_back_with_skips"
    assert restored["revertedCount"] == 1
    assert restored["skippedCount"] == 1
    assert len(restored["skippedUserEdits"]) == 1
    assert restored["sceneSaved"] is False
    assert restored["persistenceState"] == "in_memory"
    assert restored["sceneSaveNotice"] == "改动在内存里，场景还没保存"
    assert (root / "Assets" / "Main.unity").read_bytes() == b"original-scene-on-disk"

    # Second restore fails closed because one-time rollback point was consumed
    replay = rec.restore_checkpoint({"checkpointId": ckpt["id"], "preview": False})
    assert replay["ok"] is False
    assert replay["reasonCode"] == "scene_rollback_already_consumed"


def test_no_time_expiry_and_unity_restart_or_snapshot_lost_fails_closed_without_partial_restore(tmp_path):
    root = _make_project(tmp_path)
    gw = _gateway(tmp_path / "app")
    rec = gw.checkpoint_recovery

    # Old scene_precision checkpoint has no 15-minute expiresAt timeout and remains valid across time.
    aged_record = rec._create_scene_precision_checkpoint(
        root,
        {
            "schema": "vrcforge.checkpoint.v1",
            "id": "ckpt_aged_1",
            "createdAt": "2020-01-01T00:00:00Z",
            "targetTool": "vrcforge_set_property",
            "status": "ready",
            "scenePath": "Assets/Main.unity",
            "sceneGuid": "a" * 32,
            "coreInstanceId": "core-1",
            "sessionToken": "sess-aged-1",
            "sceneMutationJournalId": "smj_aged_1",
            "sceneMutationJournalIds": ["smj_aged_1"],
        },
    )
    assert "expiresAt" not in aged_record
    assert aged_record["sessionToken"] == "sess-aged-1"
    rec._append_checkpoint({**aged_record, "status": "ready", "journalBound": True})

    seen_tokens = []

    def aged_rollback(_root: Path, loaded_ckpt: dict):
        seen_tokens.append(loaded_ckpt.get("sessionToken"))
        return {
            "ok": True,
            "phase": "rollback_scene",
            "status": "rolled_back",
            "revertedItems": [{"kind": "component_property", "target": "Avatar/Hat.intensity"}],
            "revertedCount": 1,
            "skippedUserEdits": [],
            "skippedCount": 0,
            "partialRestore": False,
            "snapshotLost": False,
            "sceneSaved": False,
            "saved": False,
            "persistenceState": "in_memory",
            "sceneSaveNotice": "改动在内存里，场景还没保存",
        }

    rec.scene_precision_rollback_handler = aged_rollback
    aged_res = rec.restore_checkpoint({"checkpointId": "ckpt_aged_1", "preview": False})
    assert aged_res["ok"] is True, aged_res
    assert seen_tokens == ["sess-aged-1"]

    # Bound valid checkpoint, but Unity restarted (SessionState token changed) -> handler reports scene_snapshot_lost
    valid_record = rec._create_scene_precision_checkpoint(
        root,
        {
            "schema": "vrcforge.checkpoint.v1",
            "id": "ckpt_lost_1",
            "createdAt": "2026-11-23T00:00:00Z",
            "targetTool": "vrcforge_delete_gameobject",
            "status": "ready",
            "scenePath": "Assets/Main.unity",
            "sceneGuid": "a" * 32,
            "coreInstanceId": "core-old",
            "sessionToken": "sess-old",
            "sceneMutationJournalId": "smj_del_1",
            "sceneMutationJournalIds": ["smj_del_1"],
        },
    )
    rec._append_checkpoint({**valid_record, "status": "ready", "journalBound": True})

    rec.scene_precision_rollback_handler = lambda _root, _ckpt: {
        "ok": False,
        "phase": "rollback_scene",
        "status": "not_executed",
        "reason": "快照已丢失",
        "errorCode": "scene_snapshot_lost",
        "error": "not_executed / 快照已丢失：Unity 已重启，内存快照已丢失，未执行回滚。",
        "snapshotLost": True,
        "partialRestore": False,
        "mutationStarted": False,
        "sceneSaved": False,
    }
    lost_res = rec.restore_checkpoint({"checkpointId": "ckpt_lost_1", "preview": False})
    assert lost_res["ok"] is False
    assert lost_res["status"] == "not_executed"
    assert lost_res["reason"] == "快照已丢失"
    assert lost_res["errorCode"] == "scene_snapshot_lost"
    assert lost_res["snapshotLost"] is True
    assert lost_res["partialRestore"] is False
    assert "快照已丢失" in lost_res["error"]


def test_rollback_scene_safety_control_predicate_accepts_valid_and_rejects_invalid(tmp_path):
    source = (ROOT / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs").read_text(encoding="utf-8")
    methods, checkpoint_class = _safety_predicate_methods(source)
    program = (
        "using System; using System.Linq; using System.Collections.Generic; using Newtonsoft.Json.Linq;\n"
        + checkpoint_class
        + "\nclass Probe {\n"
        + methods
        + """
static void Check(bool value, string name){ if(!value) throw new Exception(name); }
static int Main(){
    var okSingle = new JObject {
        ["projectPath"] = "P:/Proj",
        ["phase"] = "rollback_scene",
        ["journalEntryId"] = "smj_abc",
        ["expectedCoreInstanceId"] = "core-1",
        ["checkpointId"] = "ckpt_1"
    };
    Check(Accepts("RestoreCheckpoint", okSingle), "valid single rejected");

    var okList = new JObject {
        ["projectPath"] = "P:/Proj",
        ["phase"] = "rollback_scene",
        ["journalEntryIds"] = new JArray("smj_1", "smj_2")
    };
    Check(Accepts("RestoreCheckpoint", okList), "valid list rejected");

    var missingIds = new JObject { ["projectPath"] = "P:/Proj", ["phase"] = "rollback_scene" };
    Check(!Accepts("RestoreCheckpoint", missingIds), "missing journal ids allowed");

    var emptyList = new JObject { ["projectPath"] = "P:/Proj", ["phase"] = "rollback_scene", ["journalEntryIds"] = new JArray() };
    Check(!Accepts("RestoreCheckpoint", emptyList), "empty list allowed");

    var extraKey = new JObject { ["projectPath"] = "P:/Proj", ["phase"] = "rollback_scene", ["journalEntryId"] = "smj_1", ["extensionMetadata"] = true };
    Check(Accepts("RestoreCheckpoint", extraKey), "unrelated metadata rejected the rollback");

    Console.WriteLine("PASS rollback_scene safety gate");
    return 0;
}}"""
    )
    assert "PASS rollback_scene safety gate" in _run_safety_probe(tmp_path, program)


def test_mixed_and_project_scope_tools_still_use_archive_strategy(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    (root / "Assets" / "Menu.asset").write_text("menu", encoding="utf-8")
    (root / "Assets" / "Menu.asset.meta").write_text("guid: " + "b" * 32 + "\n", encoding="utf-8")
    target = _scene_target(root, scope="component")
    gw = _gateway(tmp_path / "app")
    svc = gw.approval_transactions

    # Project-scoped property (MonoBehaviour/ModularAvatar setter callbacks) keeps archive ZIP, NOT scene_precision
    comp_preflight = prepare_component_property_checkpoint(
        root,
        {
            "executionTarget": target,
            "gameObjectPath": "Avatar/Hat",
            "componentType": "UnityEngine.Light",
            "componentIndex": 0,
            "propertyPath": "intensity",
            "value": 2.0,
        },
        build_plan=lambda _t, _a: [("vrc_set_property", {"gameObjectPath": "Avatar/Hat", "componentType": "UnityEngine.Light", "componentIndex": 0, "propertyPath": "intensity", "value": 2.0})],
        inspect_owner=lambda _req: {
            "ok": True,
            "checkpointScope": {
                "schema": "vrcforge.component_property_checkpoint.v1",
                "ownerKind": "scene",
                "archiveScope": "project",
                "scenePath": "Assets/Main.unity",
                "sceneGuid": "a" * 32,
                "objectGlobalObjectId": "object-gid",
                "componentGlobalObjectId": "comp-gid",
                "componentType": "UnityEngine.Light",
                "componentIndex": 0,
                "propertyPath": "intensity",
                "archiveAssetPaths": ["Assets/Main.unity"],
            },
        },
        prepare=lambda _r: {"ok": True},
    )
    assert "checkpointStrategy" not in comp_preflight

    # Blendshape checkpoint signals scene_precision
    renderer_target = copy.deepcopy(target)
    renderer_target["component"]["type"] = "UnityEngine.SkinnedMeshRenderer"
    blend_preflight = prepare_blendshape_checkpoint(
        root,
        {"projectPath": str(root), "executionTarget": renderer_target, "avatarPath": "Avatar", "adjustments": [{"rendererPath": "Avatar/Hat", "blendshapeName": "Smile", "targetWeight": 50}]},
        build_plan=lambda _v: [("vrc_apply_blendshapes", {"avatarPath": "Avatar", "adjustments": [{"rendererPath": "Avatar/Hat", "blendshapeName": "Smile", "targetWeight": 50}], "saveAssets": False})],
        resolve_reference=lambda ref, **_kw: ref,
        discover=lambda _q: {"ok": True, "targets": [copy.deepcopy(renderer_target)], "totalCandidateCount": 1, "candidateSetHash": "h", "complete": True, "hasMore": False},
        inspect_owner=lambda _req: {
            "ok": True,
            "checkpointScope": {
                "schema": "vrcforge.component_property_checkpoint.v1",
                "ownerKind": "scene",
                "scenePath": "Assets/Main.unity",
                "sceneGuid": "a" * 32,
                "objectGlobalObjectId": "object-gid",
                "componentGlobalObjectId": "comp-gid",
                "componentType": "UnityEngine.SkinnedMeshRenderer",
                "componentIndex": 0,
                "propertyPath": "enabled",
                "archiveAssetPaths": ["Assets/Main.unity"],
            },
        },
        prepare=lambda _r, **_kw: {"ok": True},
        required_scope="component",
    )
    assert blend_preflight["checkpointStrategy"] == "scene_precision"


def test_consecutive_blendshape_and_transform_writes_preserve_unrelated_dirty_scene(tmp_path):
    root = _make_project(tmp_path)
    dirty_scene = root / "Assets" / "Other.unity"
    dirty_scene.write_bytes(b"original on-disk snapshot")
    gateway = _gateway(tmp_path / "app")
    service = gateway.approval_transactions
    service.checkpoint_scene_persist_handler = lambda *_: pytest.fail("unrelated dirty scenes must stay in memory")
    journal = []
    avatar = _scene_target(root, scope="avatar")
    renderer = _scene_target(root, scope="component")
    renderer["component"]["type"] = "UnityEngine.SkinnedMeshRenderer"
    transform = _scene_target(root, scope="component")
    transform["component"]["type"] = "UnityEngine.Transform"

    def discover(query):
        if query["scope"] == "avatar":
            other = {**avatar, "avatar": {"globalObjectId": "other-gid", "exactHierarchyPath": "Other"}}
            return {"ok": True, "targets": [avatar, other], "ambiguous": True, "resolutionCandidateCount": 2}
        return {"ok": True, "targets": [renderer], "complete": True, "hasMore": False,
                "totalCandidateCount": 1, "candidateSetHash": "renderers"}

    def inspect(target, property_path):
        return {"ok": True, "checkpointScope": {
            "schema": "vrcforge.component_property_checkpoint.v1", "ownerKind": "scene", "archiveScope": "scene",
            "scenePath": "Assets/Main.unity", "sceneGuid": "a" * 32, "archiveAssetPaths": ["Assets/Main.unity"],
            "objectGlobalObjectId": "object-gid", "componentGlobalObjectId": "comp-gid",
            "componentType": target["component"]["type"], "componentIndex": 0, "propertyPath": property_path,
        }}

    def prepare(project, *, checkpoint_files):
        assert project == root and checkpoint_files == ["Assets/Main.unity"]
        return {"ok": True, "coreInstanceId": "core-live-1"}

    def blendshape(project, arguments):
        return prepare_blendshape_checkpoint(
            project, arguments, build_plan=lambda args: [("vrc_apply_blendshapes", args)],
            resolve_reference=lambda target, **_: target, discover=discover,
            inspect_owner=lambda _: inspect(renderer, "enabled"), prepare=prepare, required_scope="avatar",
        )

    def property_checkpoint(project, arguments):
        return prepare_component_property_checkpoint(
            project, arguments, build_plan=lambda _, args: [("vrc_set_property", args)],
            inspect_owner=lambda _: inspect(transform, "localScale"), prepare=prepare,
        )

    def edit(arguments):
        entry = f"smj_scene_{len(journal)}"
        journal.append((entry, arguments.get("value") or arguments["adjustments"][0]["targetWeight"]))
        return {"ok": True, "sceneMutationJournalId": entry, "coreInstanceId": "core-live-1",
                "scenePath": "Assets/Main.unity", "committed": True, "sceneSaved": False,
                "persistenceState": "in_memory", "readbackVerified": True, "inMemoryReadback": True}

    service.register_write_handler("vrcforge_apply_blendshapes", "Blendshape", "medium", edit, checkpoint_prepare_handler=blendshape)
    service.register_write_handler("vrcforge_set_property", "Transform", "medium", edit, checkpoint_prepare_handler=property_checkpoint)
    for target in (None, avatar):
        for tool, arguments in (
            ("vrcforge_apply_blendshapes", {"avatarPath": "Avatar", "adjustments": [
                {"rendererPath": "Avatar/Hat", "blendshapeName": "JawWide", "targetWeight": 30}],
                **({"executionTarget": target} if target else {})}),
            ("vrcforge_set_property", {"gameObjectPath": "Avatar/Hat", "componentType": "UnityEngine.Transform",
                "componentIndex": 0, "propertyPath": "localScale", "value": {"x": 1.5, "y": 1.5, "z": 1.5},
                **({"executionTarget": transform} if target else {})}),
        ):
            request = service.create_apply_request({"target_tool": tool, "arguments": {"projectRoot": str(root), **arguments}})
            approval_id = request["approval"]["id"]
            service.approve(approval_id)
            result = service.apply_approved({"approval_id": approval_id})
            assert result["status"] == "done", result
            assert result["result"]["sceneMutationJournalId"] == journal[-1][0]
            assert result["result"]["inMemoryReadback"] is True
            assert result["checkpoint"]["strategy"] == "scene_precision"
            assert result["checkpoint"]["journalBound"] is True
            assert result["checkpoint"]["sceneMutationJournalId"] == journal[-1][0]

    assert len(journal) == 4
    assert dirty_scene.read_bytes() == b"original on-disk snapshot"
    assert (root / "Assets" / "Main.unity").read_bytes() == b"original-scene-on-disk"
    assert not list(tmp_path.rglob("*.zip"))


def test_old_component_order_reports_partial_at_checkpoint_exit(tmp_path):
    service = _gateway(tmp_path / "app").checkpoint_recovery
    root = _make_project(tmp_path)
    core = {"ok": True, "status": "partial", "partialRestore": True, "revertedCount": 1,
            "what": "组件及字段已恢复。", "why": "旧删除日志未记录原组件位置，顺序无法验证。",
            "next": {"action": "follow_instruction", "instruction": "请读回当前组件顺序。"}}
    service.scene_precision_rollback_handler = lambda *_: core
    result = service._restore_scene_precision_checkpoint(
        {"id": "component-order", "projectRoot": str(root), "strategy": "scene_precision",
         "sceneMutationJournalId": "old-entry"})
    assert result["status"] == "partial" and result["partialRestore"] is True
    assert result["why"] == core["why"] and result["next"] == core["next"]


def test_partial_core_restore_retains_actual_commit_state(tmp_path):
    root = _make_project(tmp_path)
    recovery = _gateway(tmp_path / "app").checkpoint_recovery
    checkpoint = recovery._create_scene_precision_checkpoint(root, {
        "schema": "vrcforge.checkpoint.v1", "id": "ckpt_partial", "status": "ready",
        "createdAt": "2026-11-25T00:00:00Z", "targetTool": "vrcforge_delete_component", "scenePath": "Assets/Main.unity",
        "sceneGuid": "a" * 32, "coreInstanceId": "core", "sessionToken": "scene",
        "sceneMutationJournalId": "old", "sceneMutationJournalIds": ["old"]})
    recovery._append_checkpoint({**checkpoint, "status": "ready", "journalBound": True})
    recovery.scene_precision_rollback_handler = lambda *_: {
        "ok": True, "status": "partial", "partialRestore": True, "revertedCount": 1,
        "what": "Component restored", "why": "Original order unavailable",
        "next": {"instruction": "Inspect component order"}}
    receipt = recovery.restore_checkpoint({"checkpointId": checkpoint["id"], "preview": False})
    assert receipt["partialRestore"] and receipt["commitState"] == "partial"
    assert receipt["what"] == "Component restored" and receipt["why"] == "Original order unavailable"
    assert receipt["next"]["instruction"] == "Inspect component order"


def test_generic_payload_structured_content_and_component_feature_bind_existing_scene_precision(tmp_path):
    root = _make_project(tmp_path)
    gw = _gateway(tmp_path / "app")
    svc = gw.approval_transactions
    target = _scene_target(root, scope="object")

    def prepare_scene(_root, _args):
        return {
            "ok": True,
            "checkpointStrategy": "scene_precision",
            "scenePath": "Assets/Main.unity",
            "sceneGuid": "a" * 32,
            "coreInstanceId": "core-live-1",
        }

    # Exact shape emitted by unity_mcp_write_sync when strict_result is False (including vrcforge_create_component_feature)
    svc.register_write_handler(
        "vrcforge_create_component_feature",
        "Create VRCFury feature",
        "medium",
        lambda _args: {
            "ok": True,
            "toolName": "vrc_create_component_feature",
            "readbackVerified": True,
            "inMemoryReadback": True,
            "committed": True,
            "readback": {"featureKind": "toggle"},
            "result": {
                "exitCode": 0,
                "stdout": "",
                "stderr": "",
                "payload": {
                    "structuredContent": {
                        "success": True,
                        "data": {
                            "sceneMutationJournalId": "smj_feature_payload_1",
                            "coreInstanceId": "core-live-1",
                            "scenePath": "Assets/Main.unity",
                            "changed": True,
                            "committed": True,
                            "verified": True,
                            "readbackVerified": True,
                            "inMemoryReadback": True,
                            "readback": {"featureKind": "toggle"},
                        },
                    }
                },
            },
        },
        checkpoint_prepare_handler=prepare_scene,
    )
    req = svc.create_apply_request({
        "target_tool": "vrcforge_create_component_feature",
        "arguments": {"projectPath": str(root), "executionTarget": target},
    })
    aid = req["approval"]["id"]
    svc.approve(aid)
    applied = svc.apply_approved({"approval_id": aid})
    assert applied["status"] == "done", applied
    ckpt = applied["checkpoint"]
    assert ckpt["strategy"] == "scene_precision"
    assert ckpt["status"] == "ready"
    assert ckpt["journalBound"] is True
    assert ckpt["sceneMutationJournalId"] == "smj_feature_payload_1"
    assert ckpt["sceneMutationJournalIds"] == ["smj_feature_payload_1"]
    # Existing scene_precision must be updated in place (same ID, never a second checkpoint ID).
    unique_ids = {row["id"] for row in gw.checkpoint_recovery._read_checkpoint_entries(limit=None)}
    assert unique_ids == {ckpt["id"]}


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("auto_disk_enabled", [True, False])
def test_unity_undo_typed_and_wrapper_record_ready_scene_precision_checkpoint(tmp_path, lane, auto_disk_enabled):
    from approved_unity_execution import current_approved_unity_execution

    root = _make_project(tmp_path)
    gw = _gateway(tmp_path / "app")
    cfg = gw.external_config.ensure_config()
    cfg.enabled = True
    cfg.auto_checkpoints_enabled = auto_disk_enabled
    gw.external_config.save_config(cfg)
    svc = gw.approval_transactions
    rec = gw.checkpoint_recovery

    # Register typed blendshape tool (also in ADJUSTMENT_CHECKPOINT_TARGETS!) + generic wrapper.
    def blend_write(arguments):
        plan = current_approved_unity_execution()
        if plan is not None:
            core_args = arguments.get("arguments") if isinstance(arguments.get("arguments"), dict) else arguments
            plan.claim("vrc_apply_blendshapes", core_args, root).complete()
        return {
            "ok": True,
            "toolName": "vrc_apply_blendshapes",
            "result": {
                "exitCode": 0,
                "stdout": "",
                "stderr": "",
                "payload": {
                    "structuredContent": {
                        "success": True,
                        "data": {
                            "sceneMutationJournalId": "smj_blend_undo_1",
                            "coreInstanceId": "core-undo-1",
                            "scenePath": "Assets/Main.unity",
                            "changed": True,
                            "committed": True,
                            "verified": True,
                            "sceneSaved": False,
                            "readbackVerified": True,
                            "inMemoryReadback": True,
                            "readback": {"applied": 1},
                        },
                    }
                },
            },
        }

    svc.register_write_handler(
        "vrcforge_apply_blendshapes",
        "Apply blendshapes",
        "medium",
        blend_write,
        unity_undo_tool="vrc_apply_blendshapes",
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_apply_blendshapes", args)],
        external_mcp_capability="blendshapes",
    )
    svc.register_write_handler(
        "vrcforge_unity_mcp_write",
        "Generic wrapper",
        "medium",
        blend_write,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [(args["toolName"], args.get("arguments") or {})],
        external_mcp_capability="unity_write",
    )

    for tool, args in (
        ("vrcforge_apply_blendshapes", {"projectPath": str(root), "avatarPath": "Avatar"}),
        ("vrcforge_unity_mcp_write", {"projectPath": str(root), "toolName": "vrc_apply_blendshapes", "arguments": {}}),
    ):
        if lane == "internal":
            created = svc.create_apply_request({"target_tool": tool, "arguments": args})
            aid = created["approval"]["id"]
            svc.approve(aid)
            applied = svc.apply_approved({"approval_id": aid})
            assert applied["status"] == "done", applied
            ckpt = applied["checkpoint"]
            assert applied["approval"].get("checkpointSkipped") is None
            assert applied["approval"]["preWriteCheckpointSkipped"] is True
            assert applied["approval"]["rollbackAvailable"] is True
            assert applied["approval"]["rollbackScope"] == "scene_in_memory"
            assert applied["outcome"]["checkpointId"] == ckpt["id"]
        else:
            prepared = svc.prepare_external_mcp_write(tool, args)
            applied = svc.execute_prepared_external_mcp_write(prepared)
            assert applied["status"] == "done", applied
            ckpt = applied["checkpoint"]
            assert applied.get("checkpointSkipped") is None
            assert applied["preWriteCheckpointSkipped"] is True
            assert applied["rollbackAvailable"] is True
            assert applied["rollbackScope"] == "scene_in_memory"
            assert applied["outcome"]["checkpointId"] == ckpt["id"]

        assert ckpt["strategy"] == "scene_precision"
        assert ckpt["rollbackScope"] == "scene_in_memory"
        assert ckpt["touchesDiskFiles"] is False
        assert ckpt["journalBound"] is True
        assert ckpt["status"] == "ready"
        assert ckpt["sceneMutationJournalId"] == "smj_blend_undo_1"
        assert ckpt["sceneMutationJournalIds"] == ["smj_blend_undo_1"]
        assert ckpt["sessionToken"] == "core-undo-1"
        assert ckpt["scenePath"] == "Assets/Main.unity"
        assert "restoreMode" not in ckpt
        assert "archivePath" not in ckpt
        assert "noOp" not in ckpt
        assert ckpt["targetTool"] == tool

    # No ZIPs, no apply-recovery rows, and NO adjustment checkpoint items created for scene_precision.
    assert list(rec._ports.checkpoint_store_dir().rglob("*.zip")) == []
    assert not rec.apply_recovery_log_path.exists()
    assert rec.list_adjustment_checkpoints()["count"] == 0


def test_unity_undo_skips_point_on_preview_noop_pending_user_skip_and_handles_partial_and_record_failure(tmp_path, monkeypatch):
    root = _make_project(tmp_path)
    gw = _gateway(tmp_path / "app")
    cfg = gw.external_config.ensure_config()
    cfg.enabled = True
    gw.external_config.save_config(cfg)
    svc = gw.approval_transactions
    rec = gw.checkpoint_recovery

    mode = {"case": "no_id"}

    def write_handler(_args):
        if mode["case"] == "no_id":
            return {"ok": True, "changed": False, "mutationStarted": False, "committed": False, "readbackVerified": True}
        if mode["case"] == "pending":
            return {"ok": True, "status": "pending", "pending": True, "jobId": "job-1", "sceneMutationJournalId": "smj_pending"}
        if mode["case"] == "partial_fail":
            return {
                "ok": False,
                "status": "partial",
                "error": "step 2 failed",
                "steps": [
                    {"ok": True, "sceneMutationJournalId": "smj_exec_1", "coreInstanceId": "core-1"},
                    {"ok": False, "status": "not_executed", "mutationStarted": False, "sceneMutationJournalId": "smj_never"},
                ],
            }
        return {"ok": True, "sceneMutationJournalId": "smj_ok_1", "coreInstanceId": "core-1", "committed": True, "readbackVerified": True}

    svc.register_write_handler(
        "vrcforge_rename_gameobject",
        "Rename object",
        "medium",
        write_handler,
        unity_undo_tool="vrc_rename_gameobject",
        external_mcp_capability="scene_rename",
    )

    # 1. No journal ID / no-op -> must NOT create a checkpoint or noOp placeholder
    for case in ("no_id", "pending"):
        mode["case"] = case
        req = svc.create_apply_request({"target_tool": "vrcforge_rename_gameobject", "arguments": {"projectPath": str(root)}})
        svc.approve(req["approval"]["id"])
        res = svc.apply_approved({"approval_id": req["approval"]["id"]})
        assert "checkpoint" not in res
    assert rec._read_checkpoint_entries(limit=None) == []

    # 2. User explicit skip on external MCP -> must NOT create a checkpoint
    mode["case"] = "ok"
    prepared = svc.prepare_external_mcp_write(
        "vrcforge_rename_gameobject",
        {"projectPath": str(root), "checkpointChoice": {"mode": "skip", "quote": "这次不用检查点"}},
        external_session_id="ext-1",
    )
    skipped = svc.execute_prepared_external_mcp_write(prepared, external_session_id="ext-1")
    assert skipped["status"] == "done"
    assert "checkpoint" not in skipped
    assert skipped["rollbackAvailable"] is False
    assert rec._read_checkpoint_entries(limit=None) == []

    # 3. Partial completion binds only executed step without turning failure into success
    mode["case"] = "partial_fail"
    req = svc.create_apply_request({"target_tool": "vrcforge_rename_gameobject", "arguments": {"projectPath": str(root)}})
    svc.approve(req["approval"]["id"])
    failed = svc.apply_approved({"approval_id": req["approval"]["id"]})
    assert failed["status"] != "done"
    assert failed["checkpoint"]["sceneMutationJournalIds"] == ["smj_exec_1"]

    # 4. Checkpoint persistence failure preserves real write result, emits audit & warning, never retries write
    mode["case"] = "ok"
    write_calls = []
    orig_write = svc._ports.state.write_handlers["vrcforge_rename_gameobject"].handler

    def counted_write(a):
        write_calls.append(a)
        return orig_write(a)

    svc._ports.state.write_handlers["vrcforge_rename_gameobject"] = replace(
        svc._ports.state.write_handlers["vrcforge_rename_gameobject"], handler=counted_write,
    )
    monkeypatch.setattr(type(rec), "_append_checkpoint", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")))
    req = svc.create_apply_request({"target_tool": "vrcforge_rename_gameobject", "arguments": {"projectPath": str(root)}})
    svc.approve(req["approval"]["id"])
    res = svc.apply_approved({"approval_id": req["approval"]["id"]})
    assert res["status"] == "done"
    assert len(write_calls) == 1
    assert res["checkpointRecordFailed"] is True
    assert res["rollbackAvailable"] is False
    assert "disk full" in res["checkpointRecordError"]
    audit_events = [json.loads(line) for line in gw.audit.path.read_text(encoding="utf-8").splitlines()]
    assert any(row.get("event") == "scene_precision_checkpoint_record_failed" for row in audit_events)


def test_scene_undo_zero_reverted_with_skips_consumes_once_and_fails_closed_without_restored_true(tmp_path):
    root = _make_project(tmp_path)
    gw = _gateway(tmp_path / "app")
    rec = gw.checkpoint_recovery
    ckpt = rec._create_scene_precision_checkpoint(root, {
        "schema": "vrcforge.checkpoint.v1",
        "id": "ckpt_all_skipped",
        "createdAt": "2026-12-26T00:00:00Z",
        "targetTool": "vrcforge_rename_gameobject",
        "status": "ready",
        "journalBound": True,
        "scenePath": "Assets/Main.unity",
        "sceneGuid": "a" * 32,
        "coreInstanceId": "core-1",
        "sessionToken": "sess-1",
        "sceneMutationJournalId": "smj_skip_all",
        "sceneMutationJournalIds": ["smj_skip_all"],
    })
    assert ckpt["status"] == "ready"
    log_lines_before = len(rec.checkpoint_log_path.read_text(encoding="utf-8").splitlines())
    assert log_lines_before == 1

    # Simulate Core's exact SceneMutationJournal.cs:1105-1145 return when all items were skipped (ok=true, consumed in Unity)
    rec.scene_precision_rollback_handler = lambda _r, _c: {
        "ok": True,
        "phase": "rollback_scene",
        "status": "rolled_back_with_skips",
        "revertedItems": [],
        "revertedCount": 0,
        "skippedUserEdits": [{"kind": "object_name", "target": "Avatar/Hat", "reason": "field_modified_by_user"}],
        "skippedCount": 1,
        "partialRestore": False,
        "snapshotLost": False,
        "mutationStarted": False,
        "sceneSaved": False,
        "saved": False,
        "persistenceState": "in_memory",
        "sceneSaveNotice": "改动在内存里，场景还没保存",
    }
    first = rec.restore_checkpoint({"checkpointId": ckpt["id"], "preview": False})
    assert first["ok"] is False
    assert first["restored"] is False
    assert first["mutationStarted"] is False
    assert first["errorCode"] == "scene_undo_changed_nothing"
    assert first["snapshotLost"] is False
    assert first["retryable"] is False
    assert first["consumed"] is True
    assert first["revertedCount"] == 0
    assert first["skippedCount"] == 1
    assert "field_modified_by_user" in first["why"]
    # Consumed persisted exactly once in checkpoints.jsonl
    log_lines_after = len(rec.checkpoint_log_path.read_text(encoding="utf-8").splitlines())
    assert log_lines_after == 2
    assert rec._load_checkpoint(ckpt["id"])["status"] == "consumed"

    # Second restore fails closed as already consumed without re-invoking Unity
    rec.scene_precision_rollback_handler = lambda *_a: pytest.fail("consumed checkpoint must not call Unity again")
    second = rec.restore_checkpoint({"checkpointId": ckpt["id"], "preview": False})
    assert second["ok"] is False
    assert second["errorCode"] == "scene_rollback_already_consumed"

