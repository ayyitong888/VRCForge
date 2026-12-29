from __future__ import annotations

import os
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[1]
EDITOR = "Assets/VRCForge/Editor/"


def editor_source(relative, revision=None):
    path = EDITOR + relative
    if revision:
        return subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=ROOT, text=True, encoding="utf-8")
    return (ROOT / path).read_text(encoding="utf-8-sig")


def _extract_method(source: str, marker: str, start: int = 0) -> str:
    begin = source.index(marker, start)
    # Both writer entry points can be simple expression-bodied delegates.
    if source[source.index(")", begin) + 1:].lstrip().startswith("=>"):
        return source[begin:source.index(";", begin) + 1]
    brace = source.index("{", begin)
    depth = 0
    end = brace
    while end < len(source):
        if source[end] == "{":
            depth += 1
        elif source[end] == "}":
            depth -= 1
            if depth == 0:
                return source[begin : end + 1]
        end += 1
    raise AssertionError(f"unterminated method: {marker}")


def identity_sources(revision=None):
    component = editor_source("Generic/UnityComponentCrud.cs", revision)
    authoring = editor_source("Avatar/UnityAvatarAuthoringCrud.cs", revision)
    diagnostics = editor_source("DiagnosticViews.cs", revision)
    return f'''
static partial class ComponentCrudCore {{
    {_extract_method(component, "internal static string NormalizePath(")}
    {_extract_method(component, "internal static string GetHierarchyPath(")}
}}
static class DiagnosticViews {{
    {_extract_method(diagnostics, "internal static GameObject Resolve(")}
    {_extract_method(diagnostics, "internal static T ResolveDescriptor<")}
}}
static partial class AvatarAuthoringCrudCore {{
    {_extract_method(authoring, "internal static VRCAvatarDescriptor ResolveAvatarDescriptor")}
}}
'''


# Native discovery and scene traversal only. All matching is done by production methods.
SCENE = r'''
using System;
using System.Collections.Generic;
using System.Linq;
using UnityEngine;
using UnityEditor;
using VRC.SDK3.Avatars.Components;
using static Hierarchy;

namespace UnityEngine {
    public class Object { public bool persistent; }
    public class Scene {
        public bool IsValid() => true;
        public bool isLoaded = true;
        public string path = "Scene";
        public string name => path;
        public List<GameObject> roots = new List<GameObject>();
        public GameObject[] GetRootGameObjects() => roots.ToArray();
    }
    public class GameObject : Object { public Scene scene; public Transform transform; public string name => transform.name; }
    public class Transform : Object, System.Collections.IEnumerable {
        public string name;
        public Transform parent;
        public GameObject gameObject;
        public List<Transform> children = new List<Transform>();
        public System.Collections.IEnumerator GetEnumerator() => children.GetEnumerator();
    }
    public class Component : Object {
        public Transform transform;
        public GameObject gameObject => transform.gameObject;
        public string name => transform.name;
    }
    public static class Resources {
        public static List<VRCAvatarDescriptor> Items = new List<VRCAvatarDescriptor>();
        public static T[] FindObjectsOfTypeAll<T>() => Items.OfType<T>().ToArray();
        public static Object[] FindObjectsOfTypeAll(Type t) => Items.Where(t.IsInstanceOfType).ToArray();
    }
}
namespace UnityEditor { public static class EditorUtility { public static bool IsPersistent(UnityEngine.Object o) => o.persistent; } }
namespace VRC.SDK3.Avatars.Components { public partial class VRCAvatarDescriptor : Component {} }
static class Hierarchy {
    public static Transform Add(string name, Transform parent = null) {
        var scene = parent == null ? new Scene() : parent.gameObject.scene;
        var t = new Transform {name=name, parent=parent};
        t.gameObject = new GameObject {scene=scene, transform=t};
        if (parent == null) scene.roots.Add(t.gameObject); else parent.children.Add(t);
        return t;
    }
    public static VRCAvatarDescriptor Avatar(string path) {
        Transform t = null;
        foreach (var segment in path.Split('/')) t = Add(segment, t);
        return new VRCAvatarDescriptor {transform=t};
    }
    public static void Reject(Func<object> resolve) {
        try { resolve(); }
        catch (InvalidOperationException) { return; }
        throw new Exception("Inexact or ambiguous selector was accepted");
    }
}
'''


SELECTION_CASES = r'''
static class Selection {
    public static void Check(Func<string, Component> resolve) {
        var cases = new[] {
            ("empty-ambiguous", "", new[] { "Root/A", "Other/B" }, false),
            ("same-leaf-ambiguous", "Avatar", new[] { "One/Avatar", "Two/Avatar" }, false),
            ("duplicate-exact-path", "Root/Avatar", new[] { "Root/Avatar", "Root/Avatar" }, false),
            ("empty-unique", "", new[] { "Root/Avatar" }, true),
            ("full-path-unique", "Root/Avatar", new[] { "Other/Avatar", "Root/Avatar" }, true),
            ("wrong-case", "Root/avatar", new[] { "Root/Avatar" }, false),
            ("leaf-only", "Avatar", new[] { "Root/Avatar" }, false),
        };
        foreach (var item in cases) {
            Resources.Items = item.Item3.Select(Avatar).ToList();
            if (!item.Item4) Reject(() => resolve(item.Item2));
            else if (resolve(item.Item2) != Resources.Items.Last()) throw new Exception(item.Item1);
        }
    }
}
'''


def test_both_parameter_writer_resolvers_cover_ambiguity_and_unique_selection(tmp_path: Path) -> None:
    from test_constraint_conversion_scope_runtime import run

    ref = os.environ.get("VRCFORGE_PARAMETER_WRITER_GIT_REF")
    product = editor_source("Avatar/AvatarParameterWriter.cs", ref)
    marker = "private static VRCAvatarDescriptor ResolveAvatarDescriptor"
    first = _extract_method(product, marker)
    second = _extract_method(product, marker, product.index(marker) + 1)
    run(tmp_path, SCENE + identity_sources(ref) + SELECTION_CASES + f'''
class Probe {{
    {first.replace("ResolveAvatarDescriptor", "ResolveAvatarDescriptorApply", 1)}
    {second.replace("ResolveAvatarDescriptor", "ResolveAvatarDescriptorRollback", 1)}
    static void Main() {{
        Selection.Check(ResolveAvatarDescriptorApply);
        Selection.Check(ResolveAvatarDescriptorRollback);
    }}
}}
''')
