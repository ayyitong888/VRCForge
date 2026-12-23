from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_restore_safe_backup_returns_bounded_transaction_with_fresh_file_receipts() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/PrefabTools.cs").read_text(
        encoding="utf-8"
    )
    copy_index = source.index("File.Copy(backupFilePath, targetPath, item.target_exists);")
    readback_index = source.index("item.after_sha256 = ComputeSha256(targetPath);", copy_index)
    assert copy_index < readback_index
    assert "catch (RestoreTransactionException ex)" in source
    assert "assets_touched = planned.Count" in source
    assert "items = transactionItems.Take(20).ToArray()" in source
    assert "handle = manifestPath" in source
    assert 'status = "succeeded"' in source
    assert 'status = "failed"' in source
    assert "rolled_back = item.rolled_back" in source


def test_create_safe_backup_returns_bounded_transaction_with_copied_file_readback() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/ConsoleTools.cs").read_text(
        encoding="utf-8"
    )
    copy = source.index("WriteOwnedBackupFile(backupFullPath, output =>")
    assert copy < source.index("observed.CopyTo(output)", copy) < source.index("if (item.sha256 != item.after_sha256)", copy)
    helper = source[source.index("private static void WriteOwnedBackupFile"):source.index("private static object BuildTransaction")]
    assert helper.index("write(stream)") < helper.index("stream.Flush()") < helper.index("stream.Position = 0") < helper.index("ComputeHash(stream)")
    assert "catch (SafeBackupTransactionException ex)" in source
    assert "assets_touched = transactionItems.Count" in source
    assert "items = transactionItems.Take(20).ToArray()" in source
    assert "handle = manifestPath" in source
    assert 'status = "succeeded"' in source
    assert 'status = "failed"' in source
    assert "rolled_back = false" in source


def test_ensure_expression_parameter_returns_transaction_from_persisted_readback() -> None:
    source = (
        ROOT / "Assets/VRCForge/Editor/Avatar/UnityAvatarAuthoringCrud.cs"
    ).read_text(encoding="utf-8")
    block = source[
        source.index("public static class EnsureExpressionParameterTool") :
        source.index("public static class EnsureExpressionMenuControlTool")
    ]
    assert "AssetDatabase.SaveAssets();" not in block
    save_index = block.index("ExpressionWritePersistence.SaveAndVerify(persistenceBefore, asset, descriptor, assetWasMissing, false, plan.checkpointAssetPaths)")
    readback_index = block.index("LoadAssetAtPath<VRCExpressionParameters>", save_index)
    assert save_index < readback_index
    assert "assets_touched = transactionItems.Count" in block
    assert "items = transactionItems.Take(20).ToArray()" in block
    assert "handle = transactionHandle" in block
    assert 'Status = "succeeded"' in block
    assert 'Status = "failed"' in block
    assert "RolledBack = false" in block


def test_ensure_animator_state_returns_transaction_from_controller_readback() -> None:
    source = (
        ROOT / "Assets/VRCForge/Editor/Avatar/UnityAvatarAuthoringCrud.cs"
    ).read_text(encoding="utf-8")
    block = source[source.index("public static class EnsureAnimatorStateTool") :]
    assert "AssetDatabase.SaveAssets();" not in block
    save_index = block.index("AssetDatabase.SaveAssetIfDirty(controller);")
    readback_index = block.index("LoadAssetAtPath<AnimatorController>", save_index)
    assert save_index < readback_index
    assert "assets_touched = transactionItems.Count" in block
    assert "items = transactionItems.Take(20).ToArray()" in block
    assert "handle = transactionHandle" in block
    assert "DescribeAnimatorState" in block
    assert 'Status = "succeeded"' in block
    assert 'Status = "failed"' in block


def test_ensure_expression_menu_control_returns_changed_asset_transaction() -> None:
    source = (
        ROOT / "Assets/VRCForge/Editor/Avatar/UnityAvatarAuthoringCrud.cs"
    ).read_text(encoding="utf-8")
    block = source[
        source.index("public static class EnsureExpressionMenuControlTool") :
        source.index("public static class EnsureAnimatorStateTool")
    ]
    assert "AssetDatabase.SaveAssets();" not in block
    save_index = block.index("ExpressionWritePersistence.SaveAndVerify(persistenceBefore, root, descriptor, rootWasMissing, true, checkpointAssetPaths, target)")
    readback_index = block.index("LoadAssetAtPath<VRCExpressionsMenu>", save_index)
    assert save_index < readback_index
    assert "CaptureMenuGraph(root)" in block
    assert "assets_touched = transactionItems.Count" in block
    assert "items = transactionItems.Take(20).ToArray()" in block
    assert "handle = transactionHandle" in block
    assert 'status = failure == null ? "succeeded" : "failed"' in block


def test_add_wardrobe_outfit_returns_bounded_multi_asset_transaction() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/WardrobeOutfitWriter.cs").read_text(
        encoding="utf-8"
    )
    assert "AssetDatabase.SaveAssets();" not in source
    save_index = source.index("saveScope.Save(fxController, addMenuToggle ? descriptor.expressionsMenu : null, clip);")
    controller_readback = source.index("LoadAssetAtPath<AnimatorController>", save_index)
    clip_readback = source.index("LoadAssetAtPath<AnimationClip>", save_index)
    scene_save = source.index("sceneSaveScope.Save();", save_index)
    assert save_index < scene_save < controller_readback
    assert scene_save < clip_readback
    save_helper = (ROOT / "Assets/VRCForge/Editor/Avatar/WardrobeManagerWriter.cs").read_text(encoding="utf-8")
    helper_start = save_helper.index("internal void Save(params UnityEngine.Object[] roots)")
    helper_end = save_helper.index("private static HashSet<string> Collect", helper_start)
    assert "paths.UnionWith(Collect(roots));" in save_helper[helper_start:helper_end]
    assert "AssetDatabase.SaveAssetIfDirty(new GUID(AssetDatabase.AssetPathToGUID(path)))" in save_helper[helper_start:helper_end]
    assert "assets_touched = transactionItems.Count" in source
    assert "items = transactionItems.Take(20).ToArray()" in source
    assert "handle = transactionHandle" in source
    assert 'Status = "succeeded"' in source
    assert 'Status = "failed"' in source
    assert "RolledBack = false" in source


def test_apply_clothing_fx_returns_bounded_multi_asset_transaction() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/ClothingFxAuthor.cs").read_text(
        encoding="utf-8"
    )
    save_index = source.index("saveScope.Save(authoredClips.Values")
    for read in ("ReadController", "ReadExpressionAssets", "ReadActiveCurves"):
        assert save_index < source.index("WardrobeToggleReadback." + read, save_index)
    assert "assets_touched = transactionItems.Count" in source
    assert "items = transactionItems.Take(20).ToArray()" in source
    assert "handle = assetDir" in source
    assert 'Status = "succeeded"' in source
    assert 'Status = "failed"' in source
    assert "RolledBack = false" in source


def test_prepare_checkpoint_reports_dirty_editor_state_without_saving() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(
        encoding="utf-8"
    )
    block = source[
        source.index("public static class CheckpointPrepareTool") :
        source.index("public static class CheckpointReloadTool")
    ]
    assert "Resources.FindObjectsOfTypeAll<UnityEngine.Object>()" in block
    assert "EditorSceneManager.SaveScene" not in block
    assert "AssetDatabase.SaveAssets" not in block
    assert '? "dirty_editor_state" : ""' in block
    assert "snapshotIncludesUnsavedState = false" in block
    assert "saved = false" in block
    assert "mutationStarted = false" in block


def test_checkpoint_reload_reports_bounded_scene_transaction_and_compensation() -> None:
    source = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(
        encoding="utf-8"
    )
    block = source[source.index("public static class CheckpointReloadTool") :]
    assert "ReadSceneAfter" in block
    assert "BuildSceneTransaction" in block
    assert "assets_touched = transactionItems.Count" in block
    assert "items = transactionItems.Take(20).ToArray()" in block
    assert "handle = transactionHandle" in block
    assert 'Status = "succeeded"' in block
    assert 'Status = "failed"' in block
    assert "RolledBack = true" in block
    assert "RolledBack = false" in block
