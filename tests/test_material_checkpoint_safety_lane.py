"""Execute production safety predicate; not live Unity acceptance."""
import json
import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def _safety_predicate_methods(source):
    names = ["IsSafetyControlRequest", "HasNonEmptyString", "HasBooleanValue", "HasCanonicalControl"]
    methods = []
    for name in names:
        start = source.index("        private static bool " + name + "(")
        end = source.index("\n        }", start) + len("\n        }")
        methods.append(source[start:end])
    methods += [
        "sealed class VRCForgeToolDescriptor { public VRCForgeSafetyControl SafetyControl; }",
        "static bool Accepts(string mode, JObject args) => IsSafetyControlRequest(new VRCForgeToolDescriptor "
        "{ SafetyControl = Enum.Parse<VRCForgeSafetyControl>(mode) }, args);",
    ]
    checkpoint_source = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(encoding="utf-8")
    start = checkpoint_source.index("        internal static HashSet<string> ExactFileScope(")
    end = checkpoint_source.index("\n        }", start) + len("\n        }")
    return "\n".join(methods), "static class CheckpointPrepareTool {\n" + checkpoint_source[start:end] + "\n}\n"


def _run_safety_probe(tmp_path, program):
    base = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "dotnet"
    compiler = sorted((base / "sdk").glob("*/Roslyn/bincore/csc.dll"))[-1]
    refs = sorted((base / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/netcoreapp3.1"))[-1]
    newtonsoft = compiler.parents[2] / "Newtonsoft.Json.dll"
    cs = tmp_path / "Probe.cs"
    cs.write_text("using VRCForge.Core.MCP;\n" + program, encoding="utf-8")
    dll = tmp_path / "Probe.dll"
    cmd = [shutil.which("dotnet"), str(compiler), "-nologo", "-target:exe", "-nostdlib+", "-langversion:8.0", f"-out:{dll}", f"-r:{newtonsoft}"]
    cmd += [f"-r:{p}" for p in refs.glob("*.dll")] + [
        str(cs), str(ROOT / "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs")
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    shutil.copy2(newtonsoft, tmp_path / "Newtonsoft.Json.dll")
    (tmp_path / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions":{"tfm":"netcoreapp3.1","framework":{"name":"Microsoft.NETCore.App","version":"3.1.0"}}}), encoding="utf-8")
    result = subprocess.run([shutil.which("dotnet"), str(dll)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_material_checkpoint_validation_runs_before_reload_touches_scene_or_assets():
    source = (ROOT / "Assets/VRCForge/Editor/CheckpointRecoveryTool.cs").read_text(encoding="utf-8")
    start = source.index('var refreshAssets = @params?["refreshAssets"]')
    reload = source[start : source.index("assetBaselineVerified", start)]
    assert reload.index("CheckpointPrepareTool.ValidateAssetBaseline(") < reload.index("EditorSceneManager.")
    assert reload.index("CheckpointPrepareTool.ExactFileScope(") < reload.index("EditorSceneManager.")
    assert "CheckpointPrepareTool.RestoreAssetBaseline(assetBaseline)" in reload
    assert 'throw new InvalidOperationException("materialBaselineOnly must be a boolean.")' in source
