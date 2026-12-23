"""Verify SetupOutfitTool writes in memory with Undo grouping and no auto-save."""
from pathlib import Path
import re


def test_setup_save_finishes_undo_and_verifies_clean_disk_state():
    root = Path(__file__).resolve().parents[1]
    source = (root / "Assets/VRCForge/Editor/Avatar/SetupOutfitTool.cs").read_text(encoding="utf-8-sig")

    assert "SaveTargetScene" not in source
    assert "EditorSceneManager.SaveScene" not in source
    assert "Undo.RevertAllDownToGroup" not in source
    assert 'Undo.SetCurrentGroupName("VRCForge: Setup Outfit");' in source
    assert "Undo.IncrementCurrentGroup();" in source
    assert "Undo.CollapseUndoOperations(undoGroup);" in source
    assert 'payload["saved"] = false;' in source
    assert 'payload["sceneSaved"] = false;' in source
    assert 'payload["inMemoryReadback"] = true;' in source
    assert 'payload["readbackVerified"] = true;' in source
    assert 'payload["persistedReadback"] = false;' in source
    assert 'payload["persistenceState"] = "in_memory";' in source
    assert 'payload["sceneSaveNotice"] = SceneObjectCopyCore.SceneNotSavedNotice;' in source
    assert re.search(r"SceneObjectCopyCore\.SceneNotSavedNotice", source)
