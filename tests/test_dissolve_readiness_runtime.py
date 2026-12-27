"""Execute the production dissolve classifier against material state facts."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import pytest
from test_curve_fx_authoring_runtime_contract import method

ROOT = Path(__file__).resolve().parents[1]


def test_actual_dissolve_readiness_classifier(tmp_path):
    base = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "dotnet"
    compilers = sorted((base / "sdk").glob("*/Roslyn/bincore/csc.dll"))
    refs = sorted((base / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/netcoreapp3.1"))
    dotnet = shutil.which("dotnet")
    if not dotnet or not compilers or not refs:
        pytest.skip("Local .NET SDK/reference pack required")

    source = (ROOT / "Assets/VRCForge/Editor/ShaderMaterialScanner.cs").read_text(encoding="utf-8")
    selected = [
        method(source, "private static DissolveReadiness GetDissolveReadiness"),
        method(source, "internal static DissolveReadiness ClassifyDissolveReadiness"),
        method(source, "internal static string RenderMode"),
        method(source, "private static float? ReadBlendValue"),
    ]
    runner = r'''
    static int failures;
    static void Check(Material material, string mode, string status, string readiness){
      var actual=GetDissolveReadiness(material);
      var pass=actual.renderingMode==mode&&actual.featureStatus==status&&actual.readiness==readiness;
      Console.WriteLine((pass?"PASS ":"FAIL ")+actual.renderingMode+" "+actual.featureStatus+" "+actual.readiness);
      if(!pass) failures++;
    }
    public static int Main(){
      Check(new Material{Props=true, Keywords=new[]{"_ALPHATEST_ON"}, Queue=2000, Src=1, Dst=0}, "Cutout", "unverified", "needs_feature_verification");
      Check(new Material{Props=true, Keywords=new[]{"NO_DISSOLVE"}, Queue=2000, Src=5, Dst=10}, "Transparent", "unverified", "needs_feature_verification");
      Check(new Material{Props=true, Queue=2450, Src=1, Dst=0, Tag="TransparentCutout"}, "Cutout", "unverified", "needs_feature_verification");
      Check(new Material{Props=false, Queue=2450, Src=1, Dst=0, Tag="TransparentCutout"}, "Cutout", "dissolve_properties_missing", "needs_preparation");
      Check(new Material{Props=true, Queue=2000, Src=1, Dst=0, Tag="Opaque"}, "Opaque", "unverified", "needs_preparation");
      Check(new Material{Props=true, Queue=3000, HasBlend=false}, "Unknown", "unverified", "needs_feature_verification");
      return failures==0?0:1;
    }
    '''
    seam = r'''using System; using System.Linq; using System.Collections.Generic; using System.Globalization;
    enum BlendMode { Zero=0, One=1, SrcAlpha=5, OneMinusSrcAlpha=10 }
    enum RenderQueue { Transparent=3000, AlphaTest=2450 }
    class Material {
      public bool Props; public bool HasBlend=true; public string[] Keywords=new string[0]; public int Queue; public float Src; public float Dst; public string Tag;
      public bool HasProperty(string p)=>Props || p=="_SrcBlend" || p=="_DstBlend";
      public bool HasFloat(string p)=>HasBlend && (p=="_SrcBlend" || p=="_DstBlend");
      public float GetFloat(string p)=>p=="_SrcBlend"?Src:Dst;
      public bool IsKeywordEnabled(string p)=>Keywords.Contains(p);
      public string GetTag(string p,bool fallback)=>Tag;
      public string[] shaderKeywords=>Keywords; public int renderQueue=>Queue;
    }
    '''
    result_type = method(source, "public sealed class DissolveReadiness")
    program = seam + result_type + "public class Probe {" + "\n".join(selected) + runner + "}"
    cs = tmp_path / "Probe.cs"
    cs.write_text(program, encoding="utf-8")
    dll = tmp_path / "Probe.dll"
    command = [dotnet, str(compilers[-1]), "-nologo", "-target:exe", "-nostdlib+", "-langversion:8.0", f"-out:{dll}"]
    command += [f"-r:{p}" for p in refs[-1].glob("*.dll")] + [str(cs)]
    compiled = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    (tmp_path / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {"tfm": "netcoreapp3.1", "framework": {"name": "Microsoft.NETCore.App", "version": "3.1.0"}}}), encoding="utf-8")
    result = subprocess.run([dotnet, str(dll)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 6
