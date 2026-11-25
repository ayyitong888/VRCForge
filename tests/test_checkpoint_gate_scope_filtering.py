"""Pin the checkpoint editor-state gate to its declared file scope.

Source-level contract check (no Unity load), mirroring the production-method
assertions in test_prefab_unpack_dirty_scene_runtime.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
SOURCE = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(encoding="utf-8-sig")


def test_dirty_scenes_are_reported_and_only_scoped_assets_can_block():
    assert "var blockingDirtyScenePaths = Array.Empty<string>();" in SOURCE
    assert "dirtyAssetPaths.Where(path => fileScope == null || fileScope.Contains(path))" in SOURCE
    assert 'blockingDirtyAssetPaths.Length > 0 ? "dirty_editor_state"' in SOURCE
    assert "dirtyScenePaths, blockingDirtyScenePaths, dirtyAssetPaths, blockingDirtyAssetPaths" in SOURCE


def test_editor_state_rejection_identifies_the_blocker_and_next_action():
    assert 'var nextAction = code == "scene_outside_project_assets"' in SOURCE
    assert "Some dirty objects cannot be saved to their imported source." in SOURCE
    assert "Close or save the setup scene outside Assets" in SOURCE
    assert "scoped save tools" in SOURCE
    assert "blockingDirtyAssetObjects" in SOURCE
    assert re.search(r"nextAction, blocking = true", SOURCE)


def test_success_path_still_reports_all_dirty_scenes_as_diagnostics():
    assert re.search(
        r"VRCForgeToolResult\.Completed\(\"Inspected saved state[^\"]*\",\s*new\s*\{[^}]*dirtyScenePaths",
        SOURCE,
        re.DOTALL,
    )


def test_source_only_shader_dirty_is_benign_in_the_gate():
    # The gate classifies shader/compiled-source assets as benign: their disk
    # file is the only writable state a disk checkpoint captures, so a
    # re-import dirty flag (lilToon on 2022.3) must not deadlock full-project
    # checkpoints.
    assert "IsSourceOnlyAssetPath" in SOURCE
    for extension in ('".shader"', '".hlsl"', '".cginc"', '".compute"'):
        assert extension in SOURCE
    assert "benignDirtyAssetPaths" in SOURCE
    # Blocking decision excludes the benign set.
    assert re.search(
        r"blockingDirtyAssetPaths\s*=\s*blockingDirtyAssetPaths\s*\.Where\(path => !IsSourceOnlyAssetPath",
        SOURCE,
    ), "benign exclusion missing"
