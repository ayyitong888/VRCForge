"""Compile the production backup Avatar selector with scene discovery seams."""
import os

from test_constraint_conversion_scope_runtime import run
from test_curve_fx_authoring_runtime_contract import method
from test_parameter_writer_runtime import SCENE, editor_source, identity_sources


def test_backup_avatar_selector_requires_unique_match(tmp_path):
    ref = os.environ.get("VRCFORGE_BACKUP_AVATAR_GIT_REF")
    raw = editor_source("ConsoleTools.cs", ref)
    bodies = "\n".join(method(raw, s) for s in (
        "private static Transform ResolveAvatarRoot", "private static bool IsSceneObject", "private static Type FindType",
    ))
    run(tmp_path, SCENE + identity_sources(ref) + "class Probe {" + bodies + r'''
    static void Main() {
        var first = Avatar("A/Avatar");
        Resources.Items.Add(first);
        Resources.Items.Add(Avatar("B/Avatar"));
        Reject(() => ResolveAvatarRoot("Avatar"));
        Reject(() => ResolveAvatarRoot("a/avatar"));
        if (ResolveAvatarRoot("A/Avatar") != first.transform) throw new Exception("Incorrect exact selector");

        first = Avatar("SceneRoot/Container/Avatar");
        Resources.Items = new List<VRCAvatarDescriptor> { first };
        Reject(() => ResolveAvatarRoot("Container/Avatar"));
        Resources.Items.Add(Avatar("OtherRoot/Container/Avatar"));
        Reject(() => ResolveAvatarRoot("Container/Avatar"));
        var second = Avatar("SceneRoot/Container/Avatar");
        Resources.Items.Add(second);
        Reject(() => ResolveAvatarRoot("SceneRoot/Container/Avatar"));
        second.persistent = true;
        if (ResolveAvatarRoot("SceneRoot/Container/Avatar") != first.transform) throw new Exception("Persistent candidate");
        second.persistent = false;
        second.gameObject.scene.isLoaded = false;
        if (ResolveAvatarRoot("SceneRoot/Container/Avatar") != first.transform) throw new Exception("Unloaded candidate");
        Reject(() => ResolveAvatarRoot("Missing"));
    }
}
''')
