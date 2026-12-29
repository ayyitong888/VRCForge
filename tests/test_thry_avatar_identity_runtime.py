"""Run the Thry selector with real descriptor and GameObject path resolution."""
import json

import pytest

from test_constraint_conversion_scope_runtime import run
from test_curve_fx_authoring_runtime_contract import method
from test_parameter_writer_runtime import SCENE, editor_source, identity_sources


@pytest.mark.parametrize("paths, selector, expected", [
    pytest.param(["Root/Avatar", "Root/Avatar"], "Root/Avatar", None, id="exact_ambiguous"),
    pytest.param(["Root/Avatar", "Other/Avatar"], "", None, id="empty_ambiguous"),
    pytest.param(["Root/Avatar", "Other/Avatar"], "Avatar", None, id="name_ambiguous"),
    pytest.param(["Root/Avatar"], "avatar", None, id="unique_name"),
    pytest.param(["Root/Avatar"], "Avatar", None, id="unique_leaf"),
    pytest.param(["Root/Avatar"], "root/Avatar", None, id="wrong_case"),
    pytest.param(["Root/Avatar"], "", 0, id="unique_empty"),
    pytest.param(["Other/Avatar", "Root/Avatar"], "Root/Avatar", 1, id="unique_path"),
    pytest.param(["Avatar"], "Avatar", 0, id="unique_root"),
    pytest.param(["Avatar", "   "], "   ", 1, id="whitespace_root"),
])
def test_thry_requires_unique_avatar_identity(tmp_path, paths, selector, expected):
    thry = editor_source("Avatar/AvatarPerformanceTool.cs").split("public static class ThryAvatarPerformanceTool", 1)[1]
    body = method(thry, "private static GameObject ResolveAvatarObject")
    component = editor_source("Generic/UnityComponentCrud.cs")
    lookup = "\n".join(method(component, signature) for signature in (
        "internal static GameObject ResolveGameObject(string pathOrName)",
        "internal static GameObject ResolveGameObject(string pathOrName,",
        "internal sealed class GameObjectNotFoundException",
        "internal sealed class GameObjectAmbiguousException",
        "private static JArray BuildGameObjectCandidates(",
    ))
    # Only the loaded object list and Unity ID/diagnostic APIs are doubled.
    code = SCENE + identity_sources() + r"""
class JArray : List<object> {}
class JObject : Dictionary<string, object> {}
static class SceneManager {
    public static int sceneCount => 0;
    public static Scene GetSceneAt(int index) => throw new NotSupportedException();
}
struct GlobalObjectId {
    public static bool TryParse(string text, out GlobalObjectId value) => throw new NotSupportedException();
    public static object GlobalObjectIdentifierToObjectSlow(GlobalObjectId id) => throw new NotSupportedException();
    public static GlobalObjectId GetGlobalObjectIdSlow(GameObject go) => new GlobalObjectId();
}
static partial class ComponentCrudCore {
    static IEnumerable<GameObject> EnumerateSceneGameObjects() => Resources.Items.Select(d => d.gameObject);
""" + lookup + "}" + "class Probe {" + body + """
    static void Main() {
        Resources.Items = new[] { PATHS }.Select(Avatar).ToList();
        string path = SELECTOR;
        CHECK
    }
}
"""
    check = ("Reject(() => ResolveAvatarObject(path));" if expected is None else
             f'if (ResolveAvatarObject(path) != Resources.Items[{expected}].gameObject) throw new Exception("Wrong avatar");')
    run(tmp_path, code.replace("PATHS", ", ".join(map(json.dumps, paths)))
                      .replace("SELECTOR", json.dumps(selector)).replace("CHECK", check))
