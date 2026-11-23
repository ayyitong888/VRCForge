"""Execute ConstraintSourceTool in-memory scene dirtying and Undo flushing; not live Unity proof."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_constraint_save_flushes_deferred_undo(tmp_path):
    source = (ROOT / "Assets/VRCForge/Editor/ConstraintSourceTool.cs").read_text(encoding="utf-8")
    assert "EditorSceneManager.SaveScene" not in source
    assert "Undo.FlushUndoRecordObjects();" in source
    assert "EditorSceneManager.MarkSceneDirty(snapshot.Scene.Scene);" in source
    assert "Undo.RevertAllDownToGroup(undoGroup);" in source
    assert "SceneObjectCopyCore.SceneNotSavedNotice" in source

    start = source.index("EditorUtility.SetDirty(snapshot.Component);", source.index("private static object Apply("))
    section = source[start:source.index("var readback = CaptureSnapshot(", start)]
    code = r'''
using System;
class Scene { public bool dirty; }
class Saved { public Scene Scene = new Scene(); }
class Snapshot { public object Component = new object(); public Saved Scene = new Saved(); }
class EditorUtility { public static void SetDirty(object value) {} }
class Undo {
 public static bool pending, flushed;
 public static void FlushUndoRecordObjects() { flushed = true; pending = false; }
}
class EditorSceneManager {
 public static int SceneSaves;
 public static void MarkSceneDirty(Scene scene) { scene.dirty = true; }
 public static bool SaveScene(Scene scene) { SceneSaves++; return true; }
}
class Probe {
 public static Snapshot snapshot = new Snapshot();
 static void ApplyInMemory() {
''' + section + r'''
 }
 static int Main() {
  Undo.pending = true;
  ApplyInMemory();
  if(!Undo.flushed || !snapshot.Scene.Scene.dirty || EditorSceneManager.SceneSaves != 0)
   throw new Exception("expected flushed in-memory dirty scene without SaveScene");
  return 0;
 }
}
'''
    base = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "dotnet"
    compiler = sorted((base / "sdk").glob("*/Roslyn/bincore/csc.dll"))[-1]
    references = sorted((base / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/netcoreapp3.1"))[-1]
    dotnet = shutil.which("dotnet")
    probe = tmp_path / "Probe.cs"
    probe.write_text(code, encoding="utf-8")
    assembly = tmp_path / "Probe.dll"
    result = subprocess.run([dotnet, str(compiler), "-nologo", "-target:exe", "-nostdlib+",
        f"-out:{assembly}", *[f"-r:{p}" for p in references.glob("*.dll")], str(probe)],
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    (tmp_path / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {
        "tfm": "netcoreapp3.1", "framework": {"name": "Microsoft.NETCore.App", "version": "3.1.0"}}}), encoding="utf-8")
    result = subprocess.run([dotnet, str(assembly)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
