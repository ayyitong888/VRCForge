"""Scene references in a shared write group, including disk-only animation bindings."""
import pytest

from backend.unity import batch_scope, staged_writes
from tests.test_sequential_write_evidence import _plan
from tests.test_supervised_batch import SCENE, asset


def _object(scene, local):
    return f"GlobalObjectId_V1-2-{scene * 32}-{local}-0"


def _members(root, plan, target=None):
    args = {"projectPath": str(root)}
    if target:
        args["executionTarget"] = target
    binding = staged_writes.wardrobe(None, args, lambda *_: (args, {"plans": [plan]}), [])
    binding.update(id="bind", tool="reference", dependsOn=[])
    assert not binding["scene"] and SCENE not in binding["writes"]
    removal = {"id": "remove", "tool": "delete", "arguments": {}, "scene": SCENE, "preview": {},
               "removedObjects": [{"globalObjectId": _object("a", 10), "path": "Root/Part", "scene": SCENE}],
               "targets": ["Root/Part"], "outputs": {}, "reads": [], "writes": [], "directories": [], "dependsOn": []}
    return removal, binding


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("on,off", [("Part/Child", []), ("Other", ["Part"]), ("Other", ["Part/Child"])])
def test_disk_bindings_preserve_scope_from_scene_object_ids(tmp_path, reverse, on, off):
    plan = dict(_plan(_object("a", 11), scene=False), onObjects=[on], offObjects=off)
    members = _members(tmp_path, plan)
    with pytest.raises(ValueError, match="remove.*bind|bind.*remove"):
        batch_scope.build_scope(tmp_path, members[::-1] if reverse else members)


@pytest.mark.parametrize("identity,target", [
    (_object("a", 11), None),
    (_object("0", 11), None),
    (None, None),
    (_object("b", 11), {"scene": {"assetPath": SCENE, "guid": "a" * 32}}),
    (_object("a", 10), {"editor": {"coreInstanceId": "second"}}),
])
def test_reused_paths_and_unresolved_scene_ownership_are_reported(tmp_path, identity, target):
    plan = _plan(identity, scene=False)
    if identity is None:
        plan["objectGlobalObjectIds"] = []
    members = _members(tmp_path, plan, target)
    members[0]["arguments"]["executionTarget"] = {"editor": {"coreInstanceId": "first"}}
    with pytest.raises(ValueError, match="ambiguous.*Root/Part"):
        batch_scope.build_scope(tmp_path, members)


@pytest.mark.parametrize("scene,on,off", [("b", "Part", []), ("b", "Other", ["Part"]), ("a", "Part2", [])])
def test_unrelated_scene_or_sibling_does_not_expand_the_checkpoint(tmp_path, monkeypatch, scene, on, off):
    plan = dict(_plan(_object(scene, 11), scene=False), onObjects=[on], offObjects=off)
    for path in (SCENE, plan["fxControllerPath"], plan["menuPath"]):
        asset(tmp_path, path, "a" * 32)
    monkeypatch.setattr(batch_scope, "editor_baseline", lambda *_: {"coreInstanceId": "first"})
    scope = batch_scope.build_scope(tmp_path, _members(tmp_path, plan))
    assert scope["scene"] == SCENE and scope["diff"][1]["scene"] == ""
