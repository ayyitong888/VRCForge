"""Execute the production path resolver with loaded-scene seams, without Unity writes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import pytest
from test_curve_fx_authoring_runtime_contract import method
ROOT = Path(__file__).resolve().parents[1]
def test_component_target_identity(tmp_path):
    path = "Assets/VRCForge/Editor/Generic/UnityComponentCrud.cs"
    revision = os.environ.get("VRCFORGE_HIERARCHY_GIT_REF")
    source = subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=ROOT, text=True, encoding="utf-8") if revision else (ROOT / path).read_text(encoding="utf-8-sig")
    selected = "\n".join(method(source, signature) for signature in (
        "internal static GameObject ResolveGameObject(string pathOrName)",
        "internal static GameObject ResolveGameObject(string pathOrName,",
        "internal static string NormalizePath(",
        "internal sealed class GameObjectNotFoundException",
        "internal sealed class GameObjectAmbiguousException",
        "private static JArray BuildGameObjectCandidates(",
    ))
    gesture = (ROOT / "Assets/VRCForge/Editor/GestureManagerRuntimeTool.cs").read_text(encoding="utf-8-sig")
    gesture_normalize = method(gesture, "private static string NormalizePath(").replace("private static", "public static", 1)
    program = r'''
using System;using System.Linq;using System.Collections.Generic;
using Newtonsoft.Json.Linq;
class Transform {internal string path;}
class GameObject {internal string name;internal Transform transform;internal Scene scene;internal string id;internal bool persistent;}
class Component {internal GameObject gameObject;}
static class EditorUtility {internal static bool IsPersistent(GameObject go)=>go.persistent;}
struct Scene {
 internal string path;
 internal string name => path;
 internal bool isLoaded => !string.IsNullOrEmpty(path);
 internal bool IsValid()=>isLoaded;
}
static class SceneManager {
 internal static Scene[] scenes;
 internal static int sceneCount=>scenes.Length;
 internal static Scene GetSceneAt(int index)=>scenes[index];
}
struct GlobalObjectId {
 internal static Dictionary<string, object> registry=new Dictionary<string, object>();
 private string value;
 internal static bool TryParse(string id, out GlobalObjectId parsed) {
  parsed=new GlobalObjectId{value=id};
  return id.StartsWith("GlobalObjectId_");
 }
 internal static object GlobalObjectIdentifierToObjectSlow(GlobalObjectId id)=>registry.TryGetValue(id.value,out var value)?value:null;
 internal static GlobalObjectId GetGlobalObjectIdSlow(GameObject go)=>new GlobalObjectId{value=go.id};
 public override string ToString()=>value;
}
class GesturePath { GESTURE_NORMALIZE }
class Probe {
 static GameObject[] objects;
 static string GetHierarchyPath(Transform t)=>t.path;
 static IEnumerable<GameObject> EnumerateSceneGameObjects()=>objects;
 SELECTED
 static GameObject Go(string path)=>new GameObject{name=path.Split('/').Last(),transform=new Transform{path=path}};
 static int failures;
 static void Check(bool b,string label){Console.WriteLine((b?"PASS ":"FAIL ")+label);if(!b)failures++;}
 static bool Reject(string path){try{ResolveGameObject(path);return false;}catch(InvalidOperationException){return true;}}
 static int Main(){
  objects=new[]{Go("Correct/Target")};
  Check(Reject("Wrong/Target"),"missing exact hierarchy must not select unrelated leaf");
  Check(ReferenceEquals(ResolveGameObject("Target"),objects[0]),"unique leaf convenience retained");
  Check(ReferenceEquals(ResolveGameObject("Correct/Target"),objects[0]),"unique full path retained");
  objects=new[]{Go("Same/Target"),Go("Same/Target")};
  Check(Reject("Same/Target"),"duplicate exact paths rejected");
  objects=new[]{Go("A/Target"),Go("B/Target")};
  Check(Reject("Target"),"ambiguous leaf rejected");
  objects=new[]{Go("Avatar/Outfit/Part "),Go("Avatar/Outfit/Part")};
  Check(ReferenceEquals(ResolveGameObject("Avatar/Outfit/Part "),objects[0]),"trailing space selects exact object");
  Check(ReferenceEquals(ResolveGameObject("Avatar/Outfit/Part"),objects[1]),"unspaced sibling remains distinct");
  objects=new[]{Go(" Avatar/ Child ")};
  Check(ReferenceEquals(ResolveGameObject(" Avatar/ Child "),objects[0]),"leading and trailing name spaces retained");
  Check(Reject("Avatar/ Child"),"trimmed path must not alias spaced object");
  Check(GesturePath.NormalizePath(" Avatar/ Child ")==" Avatar/ Child " && GesturePath.NormalizePath("Avatar/Child ")!=GesturePath.NormalizePath("Avatar/Child"),"Gesture Manager preserves distinct exact paths");
  var first=new Scene{path="Assets/First.unity"};
  var second=new Scene{path="Assets/Second.unity"};
  SceneManager.scenes=new[]{first,second};
  objects=new[]{Go("Avatar/Target"),Go("Avatar/Target")};
  objects[0].scene=first;
  objects[0].id="GlobalObjectId_First";
  objects[1].scene=second;
  objects[1].id="GlobalObjectId_Second";
  GlobalObjectId.registry.Add(objects[1].id,objects[1]);
  GlobalObjectId.registry.Add("GlobalObjectId_Component",new Component{gameObject=objects[1]});
  Check(ReferenceEquals(ResolveGameObject("Avatar/Target","Assets/First.unity",""),objects[0]),"scene selector disambiguates loaded targets");
  Check(ReferenceEquals(ResolveGameObject("Avatar/Target","",objects[1].id),objects[1]),"global identity resolves exact target");
  Check(ReferenceEquals(ResolveGameObject("","","GlobalObjectId_Component"),objects[1]),"component identity resolves its owning object");
  try {
   ResolveGameObject("","","GlobalObjectId_Component",false);
   Check(false,"GameObject-only lookup must reject a component identity");
  } catch(GameObjectNotFoundException) {
   Check(true,"GameObject-only lookup must reject a component identity");
  }
  objects[1].persistent=true;
  try {
   ResolveGameObject("Avatar/Target","",objects[1].id);
   Check(false,"persistent assets cannot resolve as scene GameObjects");
  } catch(GameObjectNotFoundException) {
   Check(true,"persistent assets cannot resolve as scene GameObjects");
  }
  objects[1].persistent=false;
  try {
   ResolveGameObject("Avatar/Target",first.path,"GlobalObjectId_Deleted");
   Check(false,"missing identity never falls back to surviving path");
  } catch(GameObjectNotFoundException) {
   Check(true,"missing identity never falls back to surviving path");
  }
  try {
   ResolveGameObject("Avatar/Target","","");
   Check(false,"ambiguity includes both candidates");
  } catch(GameObjectAmbiguousException ex) {
   Check(ex.Candidates.Select(c=>(string)c["globalObjectId"]).SequenceEqual(objects.Select(go=>go.id)),
    "ambiguity includes both candidates");
  }
  return failures==0?0:1;
 }
}
'''.replace("SELECTED", selected).replace("GESTURE_NORMALIZE", gesture_normalize)
    base = Path(os.environ.get("DOTNET_ROOT", str(Path.home() / "AppData/Local/Microsoft/dotnet")))
    compilers = sorted((base / "sdk").glob("8.*/Roslyn/bincore/csc.dll"))
    refs = sorted((base / "packs/Microsoft.NETCore.App.Ref").glob("8.*/ref/net8.0"))
    dotnet = base / ("dotnet.exe" if os.name == "nt" else "dotnet")
    if not dotnet.is_file() or not compilers or not refs:
        pytest.skip("Local .NET 8 SDK/reference pack required")
    compiler = compilers[-1]
    newtonsoft = compiler.parents[2] / "Newtonsoft.Json.dll"
    cs = tmp_path / "Probe.cs"
    cs.write_text(program, encoding="utf-8")
    dll = tmp_path / "Probe.dll"
    command = [str(dotnet), str(compiler), "-nologo", "-target:exe", "-nostdlib+", "-langversion:8.0", f"-out:{dll}"]
    command += [f"-r:{p}" for p in refs[-1].glob("*.dll")]
    command += [f"-r:{newtonsoft}", str(cs)]
    compiled = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    shutil.copy2(newtonsoft, tmp_path / "Newtonsoft.Json.dll")
    (tmp_path / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {"tfm": "net8.0", "framework": {"name": "Microsoft.NETCore.App", "version": "8.0.0"}}}), encoding="utf-8")
    result = subprocess.run([str(dotnet), str(dll)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 17
