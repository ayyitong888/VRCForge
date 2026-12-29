"""Execute the shared resolver reached by all three ensure tools and previews."""
import os

from test_constraint_conversion_scope_runtime import run
from test_parameter_writer_runtime import SCENE, SELECTION_CASES, identity_sources


def test_ensure_resolver_rejects_ambiguity_and_preserves_unique_selection(tmp_path):
    ref = os.environ.get("VRCFORGE_HIERARCHY_GIT_REF")
    run(tmp_path, SCENE + identity_sources(ref) + SELECTION_CASES + r'''
class Probe {
    static void Main() {
        Selection.Check(AvatarAuthoringCrudCore.ResolveAvatarDescriptor);
        var spaced = Avatar("Root/Avatar ");
        var plain = Avatar("Root/Avatar");
        Resources.Items = new List<VRCAvatarDescriptor> { spaced, plain };
        if (AvatarAuthoringCrudCore.ResolveAvatarDescriptor("Root/Avatar ") != spaced)
            throw new Exception("Trailing space selected the wrong avatar");
        if (AvatarAuthoringCrudCore.ResolveAvatarDescriptor("Root/Avatar") != plain)
            throw new Exception("Plain path selected the wrong avatar");
        Resources.Items.Remove(plain);
        Reject(() => AvatarAuthoringCrudCore.ResolveAvatarDescriptor("Root/Avatar"));
    }
}
''')
