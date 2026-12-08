from __future__ import annotations
from backend.unity import checkpoint_footprint, checkpoint_io

from backend.unity import editor as unity_editor
from pathlib import Path
import dashboard_server as server
from backend.host.gateway import AgentGateway


SCENE_PATH = "Assets/Avatars/FullRun.unity"


def _target(project: Path) -> dict:
    return {
        "schema": "vrcforge.execution_target.v1",
        "scope": "avatar",
        "ambiguous": False,
        "resolutionCandidateCount": 1,
        "project": {"root": str(project.resolve()), "projectId": "project-id"},
        "editor": {"unityPid": 10, "processStartTime": "start", "coreInstanceId": "core"},
        "scene": {"assetPath": SCENE_PATH, "guid": "scene-guid", "revision": "1", "digest": "scene-digest"},
        "avatar": {"globalObjectId": "avatar-global-id", "exactHierarchyPath": "Avatar"},
    }


def _arguments(project: Path, target: dict) -> dict:
    return {
        "projectPath": str(project.resolve()),
        "toolName": "vrc_write_avatar_descriptor",
        "executionTarget": target,
        "arguments": {"avatarPath": "Avatar", "lipSync": "VisemeBlendShape"},
    }


def _unity_project(tmp_path: Path) -> Path:
    project = tmp_path / "Project"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True)
    scene = project / SCENE_PATH
    scene.parent.mkdir(parents=True, exist_ok=True)
    scene.write_bytes(b"saved scene bytes")
    Path(str(scene) + ".meta").write_text("guid: scene-guid\n", encoding="utf-8")
    (project / "Assets" / "Other.shader").write_bytes(b"unrelated dirty asset")
    return project


def test_descriptor_archive_scope_reaches_core_and_approval_transaction(tmp_path, monkeypatch):
    project = _unity_project(tmp_path)
    target = _target(project)
    core_prepares = []
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda query: {"ok": True, "targets": [target]})

    def prepare_core(root, checkpoint_asset_paths=None, *, checkpoint_files=None):
        core_prepares.append((root, checkpoint_asset_paths, checkpoint_files))
        assert checkpoint_files == [SCENE_PATH]
        assert checkpoint_asset_paths is None
        return {"ok": True, "checkpointId": "synthetic-core-preflight"}

    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", prepare_core)
    gateway = AgentGateway(tmp_path / "gateway.json", tmp_path / "audit")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_write_avatar_descriptor", "Descriptor write", "high",
        lambda _args: {"ok": True},
        checkpoint_prepare_handler=checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync,
    )

    result = gateway.approval_transactions._create_pre_write_checkpoint(
        {"id": "approval-test", "targetTool": "vrcforge_write_avatar_descriptor"},
        _arguments(project, target),
    )

    assert result["ok"] is True, result
    assert core_prepares == [(project.resolve(), None, [SCENE_PATH])]
    assert result["strategy"] == "scene_precision"
    assert result["scenePath"] == SCENE_PATH
    assert "archivePath" not in result


def test_descriptor_checkpoint_rejects_stale_authoritative_scene_before_core_prepare(tmp_path, monkeypatch):
    project = _unity_project(tmp_path)
    target = _target(project)
    changed = {**target, "scene": {**target["scene"], "assetPath": "Assets/Other.unity"}}
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda query: {"ok": True, "targets": [changed]})
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("stale target must not checkpoint")))

    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        project, {**_arguments(project, target), "_checkpointTargetTool": "vrcforge_write_avatar_descriptor"}
    )

    assert result["ok"] is False
    assert result["code"] == "checkpoint_scope_unresolved"
    assert result["mutationStarted"] is False


def test_descriptor_checkpoint_reuses_scene_owner_after_unrelated_scene_save(tmp_path, monkeypatch):
    project = _unity_project(tmp_path)
    target = _target(project)
    target['scene'].pop('digest')
    target['scene'].pop('revision')
    changed = {**target, 'scene': {**target['scene'], 'digest': 'new saved contents', 'revision': '2'}}
    monkeypatch.setattr(unity_editor, 'list_execution_targets_sync', lambda query: {'ok': True, 'targets': [changed]})
    calls = []
    monkeypatch.setattr(checkpoint_io, 'prepare_unity_checkpoint_sync', lambda root, **kw: calls.append(kw) or {'ok': True})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
        project, {**_arguments(project, target), '_checkpointTargetTool': 'vrcforge_write_avatar_descriptor'}
    )
    assert result['ok'] is True, result
    assert result['archiveAssetPaths'] == [SCENE_PATH]
    assert calls == [{'checkpoint_files': [SCENE_PATH]}]


def _method_body(source: str, class_name: str, signature: str) -> str:
    class_start = source.index(f"class {class_name}")
    method_start = source.index(signature, class_start)
    open_brace = source.index("{", method_start)
    depth = 0
    for index in range(open_brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[open_brace:index + 1]
    raise AssertionError(f"Unclosed method body: {class_name}.{signature}")


def test_descriptor_persistence_saves_only_the_owning_scene():
    source_path = Path("Assets/VRCForge/Editor/Generic/UnityAvatarPrimitiveCrud.cs")
    source = source_path.read_text(encoding="utf-8")
    writer = _method_body(source, "WriteAvatarDescriptorTool", "public static object HandleCommand(JObject @params)")
    component_source = Path("Assets/VRCForge/Editor/Generic/UnityComponentCrud.cs").read_text(encoding="utf-8")
    scene_dirty = _method_body(component_source, "ComponentCrudCore", "internal static SavedSceneSnapshot MarkSceneDirtyAndResolve(")

    assert "AssetDatabase.SaveAssets(" not in writer
    assert "EditorSceneManager.SaveScene(" not in writer
    assert "ComponentCrudCore.ResolveSavedSceneFor(descriptor.gameObject)" in writer
    assert "ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene)" in writer
    assert "SceneMutationJournal.RecordComponentSerializedDiff(" in writer
    assert "EditorSceneManager.MarkSceneDirty(beforeScene.Scene)" in scene_dirty
    assert "EditorSceneManager.SaveScene(" not in scene_dirty
    assert "AssetDatabase.SaveAssets(" not in scene_dirty
