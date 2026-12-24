from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_apply_blendshapes_reports_readback_and_marks_only_touched_scenes_dirty() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/BlendshapeApplier.cs").read_text(
        encoding="utf-8"
    )

    write_index = source.index("renderer.SetBlendShapeWeight")
    dirty = source.index("EditorSceneManager.MarkSceneDirty(renderer.gameObject.scene);", write_index)
    readback_call = source.index("row.ReadBack(key.Item1, key.Item2);", dirty)
    journal = source.index("SceneMutationJournal.RecordBlendshapeWeights", readback_call)
    readback_impl = source.index("actualWeight = currentWeight = renderer.GetBlendShapeWeight(index);", journal)
    assert write_index < dirty < readback_call < journal < readback_impl
    assert "AssetDatabase.SaveAssets" not in source
    assert "EditorSceneManager.SaveOpenScenes" not in source
    assert "EditorSceneManager.SaveScene(" not in source
    assert "sceneSaved = false" in source and "persistedReadback = false" in source
    assert "before = rows.Select" in source
    assert "after = rows.Select" in source
    assert "pending = false" in source
    assert 'note = SceneObjectCopyCore.SceneNotSavedNotice' in source


def test_toggle_scene_object_delegates_and_reports_verified_in_memory_readback() -> None:
    wrapper = (ROOT / "Assets/VRCForge/Editor/AvatarControlScanner.cs").read_text(encoding="utf-8")
    wrapper = wrapper[wrapper.index("public static class SceneObjectToggler"):]
    core = (ROOT / "Assets/VRCForge/Editor/Generic/UnityGameObjectCrud.cs").read_text(encoding="utf-8")
    core = core[core.index("public static class SetGameObjectActiveTool"):]
    assert "SetGameObjectActiveTool.HandleCommand" in wrapper
    write = core.index("target.SetActive(active);")
    assert core.index("Undo.RecordObject(target,") < write < core.index("readback.activeSelf != active", write)
    assert "ReferenceEquals(readback, target)" in core
    assert "EditorSceneManager.SaveScene(" not in core and "AssetDatabase.SaveAssets" not in wrapper
    assert 'inMemory["before"] = inMemory["oldActive"]' in wrapper
    assert 'inMemory["after"] = inMemory["newActive"]' in wrapper
    assert 'inMemory["sceneSaved"] = false' in wrapper
    assert 'inMemory["readbackVerified"]' in wrapper and "SceneNotSavedNotice" in wrapper


def test_material_tuning_reports_adapter_memory_readback_without_changing_save_behavior() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/MaterialTuningApplier.cs").read_text(
        encoding="utf-8"
    )
    apply_index = source.index("adapter.TryApplyChange")
    readback_index = source.index("var material = saveAssets ? AssetDatabase.LoadAssetAtPath<Material>", apply_index)
    assert apply_index < readback_index
    assert source.count("AssetDatabase.SaveAssets();") == 0
    assert "AssetDatabase.SaveAssetIfDirty" in source
    assert "before = item.before" in source
    assert "after = actual" in source
    assert "pending = !saveAssets" in source
    assert 'note = saveAssets ? "已修改并落盘回读验证" : "已修改，尚未落盘"' in source


def test_add_modular_avatar_component_reports_memory_state_without_adding_saveassets() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/MAComponentWriter.cs").read_text(
        encoding="utf-8"
    )
    write_index = source.index("Undo.AddComponent(target, componentType)")
    readback_index = source.index("var after = DescribeComponents(target, componentType);", write_index)
    assert write_index < readback_index
    assert "AssetDatabase.SaveAssets();" not in source
    assert "var before = DescribeComponents(target, componentType);" in source
    assert "before," in source
    assert "after," in source
    assert "action must be 'add' or 'update'." in source
    assert "action=update requires an integer componentIndex." in source
    assert "expectedComponentGlobalObjectId" in source
    assert "GlobalObjectId.GetGlobalObjectIdSlow(existingComponent)" in source
    assert "action=update cannot be combined with allowDuplicate=true." in source
    assert "action=update requires at least one field or reference assignment." in source
    assert "pending = false" in source and "inMemoryReadback = true" in source
    assert "note = SceneObjectCopyCore.SceneNotSavedNotice" in source


def test_instantiate_prefab_verifies_in_memory_scene_state() -> None:
    source = (
        ROOT / "Assets/VRCForge/Editor/Generic/UnityAssetPrefabCrud.cs"
    ).read_text(encoding="utf-8")
    block = source[
        source.index("public static class InstantiatePrefabTool") :
        source.index("public static class UnpackPrefabTool")
    ]
    write_index = block.index("PrefabUtility.InstantiatePrefab")
    readback_index = block.index("var readbackInstance = ComponentCrudCore.ResolveGameObject(goPath);", write_index)
    assert write_index < readback_index
    assert "ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene)" in block
    assert "ResolveUniqueGameObject" in block
    assert "before = new" in block
    assert "after = new" in block
    assert "sceneSaved = false" in block
    assert "persistedReadback = false" in block
    assert "readbackVerified = true" in block
    assert "verified = true" in block
    assert "readback = new { persisted = false, inMemory = true, data = after }" in block
    assert 'schema = "vrcforge.instantiate_prefab_receipt.v1"' in block
    assert "pending = false" in block
    assert 'note = SceneObjectCopyCore.SceneNotSavedNotice' in block
    assert 'commitState = "committed"' in block


def test_instantiate_prefab_preview_is_explicitly_non_mutating() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/Generic/UnityAssetPrefabCrud.cs").read_text(encoding="utf-8")
    block = source[source.index("public static class InstantiatePrefabTool") : source.index("public static class UnpackPrefabTool")]
    preview = block[block.index("if (p.preview") : block.index("var instance = PrefabUtility.InstantiatePrefab")]
    assert 'mutationStarted = false' in preview
    assert 'committed = false' in preview
    assert 'commitState = "not_started"' in preview


def test_unpack_prefab_verifies_its_own_dirty_scene() -> None:
    source = (
        ROOT / "Assets/VRCForge/Editor/Generic/UnityAssetPrefabCrud.cs"
    ).read_text(encoding="utf-8")
    block = source[source.index("public static class UnpackPrefabTool") :]
    write_index = block.index("PrefabUtility.UnpackPrefabInstance")
    readback_index = block.index("var readbackObject = ComponentCrudCore.ResolveGameObject(goPath);", write_index)
    assert write_index < readback_index
    assert "AssetDatabase.SaveAssets();" not in block
    assert "before = new" in block
    assert "after = new" in block
    assert "pending = false" in block
    assert "ComponentCrudCore.MarkSceneDirtyAndResolve(beforeScene)" in block
    assert "SceneObjectCopyCore.ResolveUniqueGameObject" in block
    assert "persistedReadback = false" in block
    assert 'note = SceneObjectCopyCore.SceneNotSavedNotice' in block
