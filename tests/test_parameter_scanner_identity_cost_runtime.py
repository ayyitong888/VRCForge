"""Real parameter scanner resolver/read/cost functions; narrow native discovery and SDK DTO seams."""
from pathlib import Path
import os,subprocess
import pytest
from test_curve_fx_authoring_runtime_contract import method
from test_constraint_conversion_scope_runtime import run
ROOT=Path(__file__).resolve().parents[1]
@pytest.mark.parametrize('scenario',['identity','cost'])
def test_parameter_scanner_identity_and_synced_cost(tmp_path,scenario):
    path='Assets/VRCForge/Editor/Avatar/AvatarParameterScanner.cs';ref=os.environ.get('VRCFORGE_PARAMETER_SCANNER_GIT_REF')
    s=subprocess.check_output(['git','show',f'{ref}:{path}'],cwd=ROOT,text=True,encoding='utf-8') if ref else (ROOT/path).read_text(encoding='utf-8-sig')
    if scenario == 'identity':
        return check_avatar_identity(tmp_path, ref, s)
    markers=['private static List<ParameterItem> ReadParameters']
    bodies='\n'.join(method(s,m) for m in markers)
    start=s.index('                var totalCost =');cost=s[start:s.index('                var mergedParameterUsage',start)]
    run(tmp_path,r'''
using VRC.SDK3.Avatars.Components;using System;using System.Linq;using System.Collections;using System.Collections.Generic;using System.Globalization;using System.Text.Json;
class Scene{public bool isLoaded=true;public bool IsValid()=>true;}class GameObject{public Scene scene=new Scene();}class Transform{public string name;public Transform parent;}
class Component{public string name;public Transform transform;public GameObject gameObject=new GameObject();}
class Param{public string name,valueType;public bool saved,networkSynced;public float defaultValue;}class ParamAsset{public List<Param> parameters=new List<Param>();}
namespace VRC.SDK3.Avatars.Components{class VRCAvatarDescriptor:Component{public ParamAsset expressionParameters=new ParamAsset();}}
static class Resources{public static List<Component> items=new List<Component>();public static T[] FindObjectsOfTypeAll<T>()=>items.OfType<T>().ToArray();}static class EditorUtility{public static bool IsPersistent(object c)=>false;}
class Probe{BODIES
class ParameterItem{public string name,valueType;public bool saved,networkSynced;public float defaultValue;}
static void Main(){var a=new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor{name="Avatar",transform=new Transform{name="Avatar"}};var b=new VRC.SDK3.Avatars.Components.VRCAvatarDescriptor{name="Avatar",transform=new Transform{name="Avatar"}};a.expressionParameters.parameters.Add(new Param{name="WrongAvatarOnly",valueType="Bool",networkSynced=true});b.expressionParameters.parameters.Add(new Param{name="ExpectedAvatarOnly",valueType="Bool",networkSynced=true});
Resources.items.Clear();Resources.items.Add(b);b.expressionParameters.parameters.Clear();for(int i=0;i<40;i++)b.expressionParameters.parameters.Add(new Param{name="Local"+i,valueType="Float",networkSynced=false});b.expressionParameters.parameters.Add(new Param{name="SyncedBool",valueType="Bool",networkSynced=true});var parameters=ReadParameters(b);
COST
if(totalCost!=1)throw new Exception("unsynced parameters charged synced bits: "+totalCost);
Console.WriteLine(JsonSerializer.Serialize(new{avatarPath="Avatar",inspectionStage="ndmf_parameter_introspection",sourceDescriptorUsage=new{totalParameters=parameters.Count,totalBitUsage=totalCost,parameterNames=parameters.Select(p=>new{p.name,p.valueType,p.networkSynced,p.saved,p.defaultValue})},mergedParameterUsage=new{available=false},suggestions=new object[0]}));}}
'''.replace('BODIES',bodies).replace('COST',cost))


def check_avatar_identity(tmp_path, ref, scanner):
    def source(file):
        path = 'Assets/VRCForge/Editor/' + file
        if ref:
            return subprocess.check_output(['git', 'show', f'{ref}:{path}'], cwd=ROOT, text=True, encoding='utf-8')
        return (ROOT / path).read_text(encoding='utf-8-sig')

    diagnostics = source('DiagnosticViews.cs')
    crud = source('Generic/UnityComponentCrud.cs')
    authoring = source('Avatar/UnityAvatarAuthoringCrud.cs')
    # Exercise the actual selector against a small hierarchy with duplicate siblings.
    selector = method(scanner, 'private static VRCAvatarDescriptor ResolveAvatarDescriptor')
    for marker in ['private static bool IsSceneComponent', 'private static string NormalizePath', 'private static string GetTransformPath']:
        if marker in scanner:
            selector += method(scanner, marker)
    helpers = method(diagnostics, 'internal static GameObject Resolve(')
    if 'ResolveDescriptor<' in diagnostics:
        helpers += method(diagnostics, 'internal static T ResolveDescriptor<')
    run(tmp_path, r'''
using System; using System.Linq; using System.Collections; using System.Collections.Generic;
class Scene {
    public List<GameObject> roots = new List<GameObject>();
    public bool isLoaded = true;
    public bool IsValid() => true;
    public GameObject[] GetRootGameObjects() => roots.ToArray();
}
class GameObject { public Scene scene; public Transform transform; public string name => transform.name; }
class Transform : IEnumerable {
    public GameObject gameObject; public string name; public Transform parent;
    public List<Transform> children = new List<Transform>();
    public IEnumerator GetEnumerator() => children.GetEnumerator();
}
class Component { public string name => transform.name; public Transform transform; public GameObject gameObject => transform.gameObject; }
class VRCAvatarDescriptor : Component {}
static class Resources {
    public static List<Component> items = new List<Component>();
    public static T[] FindObjectsOfTypeAll<T>() => items.OfType<T>().ToArray();
}
static class EditorUtility { public static bool IsPersistent(object x) => false; }
class DiagnosticViews { DIAGNOSTICS }
class ComponentCrudCore { CRUD }
class AvatarAuthoringCrudCore { AUTHORING }
class Probe {
    SCANNER
    static Scene scene = new Scene();
    static VRCAvatarDescriptor Add(string name, Transform parent = null) {
        var t = new Transform {name=name, parent=parent};
        var go = new GameObject {transform=t, scene=scene};
        t.gameObject = go;
        if (parent == null) scene.roots.Add(go); else parent.children.Add(t);
        var a = new VRCAvatarDescriptor {transform=t};
        Resources.items.Add(a);
        return a;
    }
    static void Reject(Func<object> action) {
        try { action(); }
        catch (ArgumentException) { return; }
        catch (InvalidOperationException) { return; }
        throw new Exception("Accepted an ambiguous or inexact selector");
    }
    static void Main() {
        var a = Add("Avatar");
        if (ResolveAvatarDescriptor("") != a || ResolveAvatarDescriptor("Avatar") != a) throw new Exception("Unique root");
        Reject(() => ResolveAvatarDescriptor("avatar"));
        Reject(() => DiagnosticViews.Resolve(scene, "avatar"));
        Reject(() => ResolveAvatarDescriptor("/"));
        var b = Add("Nested", a.transform);
        Reject(() => ResolveAvatarDescriptor("Nested"));
        Reject(() => ResolveAvatarDescriptor(""));
        if (ResolveAvatarDescriptor("/Avatar/Nested/") != b ||
            DiagnosticViews.Resolve(scene, @"/Avatar\Nested/") != b.gameObject) throw new Exception("Nested path");
        var spaced = Add("Nested ", a.transform);
        var whitespace = Add("   ");
        if (ResolveAvatarDescriptor("Avatar/Nested ") != spaced ||
            ResolveAvatarDescriptor("Avatar/Nested") != b ||
            ResolveAvatarDescriptor("   ") != whitespace ||
            DiagnosticViews.Resolve(scene, "Avatar/Nested ") != spaced.gameObject ||
            DiagnosticViews.Resolve(scene, "Avatar/Nested") != b.gameObject)
            throw new Exception("Lost significant spaces in hierarchy");
        Add("Nested", a.transform);
        Reject(() => ResolveAvatarDescriptor("Avatar/Nested"));
        Reject(() => DiagnosticViews.Resolve(scene, "Avatar/Nested"));
    }
}
'''.replace('DIAGNOSTICS', helpers).replace('SCANNER', selector)
       .replace('CRUD', method(crud, 'internal static string NormalizePath') + method(crud, 'internal static string GetHierarchyPath'))
       .replace('AUTHORING', method(authoring, 'internal static VRCAvatarDescriptor ResolveAvatarDescriptor') +
                method(authoring, 'internal static string GetTransformPath')))
