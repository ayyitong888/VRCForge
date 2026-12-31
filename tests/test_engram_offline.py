"""Offline graphs are isolated read-only observations of saved Unity documents."""
import os
from threading import Event
import time

import pytest

from backend.engram import offline
from backend.engram.index import save, stored
from backend.engram.structural_graph import StructuralGraph


def unity(root):
    (root / "ProjectSettings").mkdir(parents=True)
    (root / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n")
    (root / "Assets").mkdir()
    return root


def asset(root, name, guid, text):
    path = root / "Assets" / name
    path.write_text("%YAML 1.1\n%TAG !u! tag:unity3d.com,2011:\n" + text, encoding="utf-8")
    path.with_name(name + ".meta").write_text(f"fileFormatVersion: 2\nguid: {guid}\n")
    return path


@pytest.fixture
def projects(tmp_path):
    roots = [unity(tmp_path / name) for name in ("A", "B")]
    graph = StructuralGraph(tmp_path / "graphs", authorized=lambda: roots)
    yield graph, *roots
    graph.close()


def wait(graph, job):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = graph.query({"mode": "status", "jobId": job["jobId"]})
        if result["status"] not in {"queued", "running"}:
            return result
        time.sleep(.01)
    pytest.fail("background indexing did not stop")


def index(graph, *roots):
    args = {"projectPath": str(roots[0])} if len(roots) == 1 else {"sourceProjects": list(map(str, roots))}
    result = wait(graph, graph.query({"mode": "index", **args}))
    assert result["status"] == "completed", result
    return result["results"]


def query(graph, root, **params):
    return graph.query({"sourceProjects": [str(root)], **params})["sources"][0]


CLIP = """--- !u!74 &7400000
AnimationClip:
  m_FloatCurves:
  - attribute: blendShape.Hat
    path: Head
    classID: 137
  m_EditorCurves:
  - attribute: blendShape.Hat
    path: Head
    classID: 137
"""
CTRL = """--- !u!91 &9100000
AnimatorController:
  m_AnimatorParameters:
  - m_Name: Hat
    m_Type: 4
--- !u!1102 &-10
AnimatorState:
  m_Motion: {fileID: 7400000, guid: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa, type: 2}
  m_Transitions:
  - {fileID: 11}
--- !u!1101 &11
AnimatorStateTransition:
  m_Conditions:
  - m_ConditionMode: 1
    m_ConditionEvent: Visible
    m_EventTreshold: 0
"""
SCENE = """--- !u!1 &1
GameObject:
  m_Name: Room
--- !u!4 &2
Transform:
  m_GameObject: {fileID: 1}
  m_Father: {fileID: 0}
--- !u!114 &3
MonoBehaviour:
  m_GameObject: {fileID: 1}
  _udonSharpBackingUdonBehaviour: {fileID: 4}
  enabledAtStart: 0
  lamp: {fileID: 5}
--- !u!114 &4
MonoBehaviour:
  m_GameObject: {fileID: 1}
  programSource: {fileID: 11400000, guid: dddddddddddddddddddddddddddddddd, type: 2}
  serializedProgramAsset: {fileID: 0}
--- !u!108 &5
Light:
  m_GameObject: {fileID: 1}
"""
PROGRAM = """--- !u!114 &11400000
MonoBehaviour:
  serializedUdonProgramAsset: {fileID: 0}
  sourceCsScript: {fileID: 0}
  serializationData:
    SerializationNodes:
    - Name: fieldDefinitions
      Data: Dictionary
    - Name: $v
      Entry: 7
      Data: 2|UdonSharp.Compiler.FieldDefinition, UdonSharp.Editor
    - Name: <Name>k__BackingField
      Entry: 1
      Data: privateLevel
"""


def test_cross_project_saved_hierarchy_curves_and_udon_are_exact_and_read_only(projects):
    graph, a, b = projects
    asset(a, "FX.controller", "f" * 32, CTRL)
    asset(a, "On.anim", "a" * 32, CLIP)
    asset(b, "Room.unity", "e" * 32, SCENE)
    asset(b, "Program.asset", "d" * 32, PROGRAM)
    before = {p: p.stat().st_mtime_ns for r in (a, b) for p in r.rglob("*")}
    one, = index(graph, a)
    assert one["parsed"] == 2 and one["partial"]
    reused, fresh = index(graph, a, b)
    assert reused["reused"] == fresh["parsed"] == 2
    assert graph.path_for(a) != graph.path_for(b)
    assert before == {p: p.stat().st_mtime_ns for r in (a, b) for p in r.rglob("*")}
    assert query(graph, a, mode="drivers_of", rendererPath="Head", property="blendShape.Hat")["total"] == 1
    assert query(graph, a, parameterName="Hat")["observed"]
    assert query(graph, a, parameterName="Visible")["observed"]
    assert query(graph, b, scenePath="Assets/Room.unity")["total"] == 5
    assert query(graph, b, gameObjectPath="Room")["total"] == 5
    for symbol in ("enabledAtStart", "privateLevel", "lamp"):
        result = graph.query({"sourceProjects": list(map(str, (a, b))), "symbol": symbol})["sources"]
        assert not result[0]["observed"] and result[1]["observed"]
        assert result[1]["partial"] and result[1]["stale"] and result[1]["freshness"]
    refs = query(graph, b, mode="impact_of", symbol="lamp")["items"]
    assert any(row[1] == "udon_var_ref" and row[2] == f"yaml:{'e'*32}:5" for row in refs)
    assert not query(graph, b, symbol="m_GameObject")["observed"]


def test_guid_moves_and_same_mtime_edits_refresh_only_affected_files(projects):
    graph, a, _ = projects
    ctrl = asset(a, "FX.controller", "f" * 32, CTRL)
    clip = asset(a, "On.anim", "a" * 32, CLIP)
    asset(a, "Other.anim", "b" * 32, CLIP)
    index(graph, a)
    old = "Assets/On.anim"
    def refs(term):
        return query(graph, a, mode="dependents_of", target=term)["items"]
    assert refs("a" * 32) == refs(old) and len(refs(old)) == 1
    assert refs(old)[0][3] == "m_Motion"
    for suffix in ("", ".meta"):
        clip.with_name(clip.name + suffix).rename(clip.with_name("Moved.anim" + suffix))
    changed, = index(graph, a)
    assert changed["reused"] >= 1
    assert not refs(old) and refs("Assets/Moved.anim") == refs("a" * 32)
    stat = ctrl.stat()
    ctrl.write_bytes(ctrl.read_bytes().replace(b"m_Name: Hat", b"m_Name: Cap"))
    os.utime(ctrl, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    changed, = index(graph, a)
    assert changed["parsed"] == 1 and changed["reused"] == 2
    assert not query(graph, a, parameterName="Hat")["observed"]
    assert query(graph, a, parameterName="Cap")["observed"]


def test_unreadable_file_cannot_keep_deleted_rows_or_clobber_unity(projects):
    graph, a, _ = projects
    clip = asset(a, "On.anim", "a" * 32, CLIP)
    cache = graph.project(a)
    live = dict(goid="GlobalObjectId_V1-3-" + "a" * 32 + "-7400000-0", path="Assets/On.anim",
                hash="native", type="AnimationClip", edges=[], assets=[], issues=[])
    with cache.db as db:
        save(db, live)
        db.execute("INSERT INTO files VALUES (?, 'unity', ?)", (live["path"], live["hash"]))
    index(graph, a)
    clip.unlink()
    asset(a, "Opaque.asset", "b" * 32, "").write_bytes(b"\x00\xff")
    report, = index(graph, a)
    assert "Assets/Opaque.asset" in report["unconfirmed"]
    assert not list(stored(cache.db, source="offline"))
    assert next(stored(cache.db, source="unity"))["hash"] == "native"
    assert cache.db.execute("SELECT stamp FROM files WHERE source='unity'").fetchone() == ("native",)


def test_duplicate_guids_do_not_choose_a_target_by_walk_order(projects):
    graph, a, _ = projects
    asset(a, "FX.controller", "f" * 32, CTRL)
    asset(a, "On.anim", "a" * 32, CLIP)
    index(graph, a)
    asset(a, "Duplicate.anim", "a" * 32, CLIP)
    result, = index(graph, a)
    assert set(result["unconfirmed"]) == {"Assets/On.anim", "Assets/Duplicate.anim"}
    assert not query(graph, a, mode="drivers_of", rendererPath="Head", property="blendShape.Hat")["items"]
    for name in ("Assets/On.anim", "Assets/Duplicate.anim"):
        assert not query(graph, a, mode="dependents_of", assetPath=name)["items"]


def test_stopped_batch_preserves_committed_assets_for_restart(projects, monkeypatch):
    graph, a, b = projects
    asset(a, "On.anim", "a" * 32, CLIP)
    asset(a, "Other.anim", "b" * 32, CLIP)
    asset(b, "Room.unity", "e" * 32, SCENE)
    seen, ready, release = [], Event(), Event()
    parse = offline._parse
    def pause(path, *args):
        seen.append(path)
        if len(seen) == 2:
            ready.set()
            assert release.wait(5)
        return parse(path, *args)
    monkeypatch.setattr(offline, "_parse", pause)
    job = graph.query({"mode": "index", "sourceProjects": [str(a), str(b)]})
    try:
        assert ready.wait(5)
        stopped = graph.query({"mode": "stop", "jobId": job["jobId"]})
        assert stopped["stopRequested"] and stopped["progress"]["parsed"] == 1
    finally:
        release.set()
    assert wait(graph, job)["status"] == "stopped"
    graph.close()
    reopened = StructuralGraph(graph.directory, authorized=lambda: [a, b])
    try:
        first, second = index(reopened, a, b)
        assert first["parsed"] == first["reused"] == second["parsed"] == 1
    finally:
        reopened.close()


def test_unity_confirmation_does_not_duplicate_the_saved_clip_driver(projects):
    graph, a, _ = projects
    asset(a, "On.anim", "a" * 32, CLIP)
    index(graph, a)
    args = dict(mode="drivers_of", rendererPath="Head", property="blendShape.Hat")
    assert query(graph, a, **args)["total"] == 1
    cache = graph.project(a)
    goid = f"GlobalObjectId_V1-3-{'a' * 32}-7400000-0"
    node = dict(goid=goid, path="Assets/On.anim", hash="native", type="UnityEngine.AnimationClip",
                edges=[["drives", None, "Head|UnityEngine.SkinnedMeshRenderer|blendShape.Hat", None, goid]],
                assets=[], issues=[])
    with cache.db as db:
        save(db, node)
        db.execute("INSERT INTO files VALUES (?, 'unity', ?)", (node["path"], node["hash"]))
    result = query(graph, a, **args)
    assert result["total"] == 1 and result["items"][0][0] == goid
    assert next(stored(cache.db, source="offline"))["path"] == node["path"]
    assert query(graph, a)["total"] == 1
    assert graph.overview(a)["assets"] == 1


@pytest.mark.parametrize("batch", [False, True])
def test_cache_inside_any_history_project_rejects_before_dispatch(projects, batch):
    _, a, b = projects
    graph = StructuralGraph(a / "Assets/Cache", authorized=lambda: [a, b])
    try:
        # Processing b first would otherwise create b's database inside a.
        target = {"sourceProjects": [str(b), str(a)]} if batch else {"projectPath": str(a)}
        result = graph.query({"mode": "index", **target})
        assert result["ok"] is False and result["error"] == "index_location_inside_read_only_project"
    finally:
        graph.close()
    assert not graph.directory.exists()


def test_unauthorized_targets_and_links_are_not_followed(projects, tmp_path):
    graph, a, b = projects
    asset(b, "Elsewhere.anim", "b" * 32, CLIP)
    assert graph.query({"mode": "index", "sourceProjects": [str(tmp_path / "unapproved")]})["ok"] is False
    try:
        (a / "Assets/Link").symlink_to(b / "Assets", target_is_directory=True)
    except OSError:
        pytest.skip("Creating a symlink is not available on this host")
    report, = index(graph, a)
    assert not report["parsed"] and not query(graph, a, target="Assets/Link/Elsewhere.anim")["observed"]


def test_stripped_prefab_descriptor_uses_only_its_own_saved_name_override(projects):
    graph, a, _ = projects
    asset(a, "Avatar.prefab", "e"*32, """--- !u!1001 &10
PrefabInstance:
  m_Modification:
    m_TransformParent: {fileID: 0}
    m_Modifications:
    - target: {fileID: 9, guid: dddddddddddddddddddddddddddddddd}
      propertyPath: m_Name
      value: Other
    - target: {fileID: 8, guid: dddddddddddddddddddddddddddddddd}
      propertyPath: m_Name
      value: Dressed
--- !u!1 &15 stripped
GameObject:
  m_CorrespondingSourceObject: {fileID: 8, guid: dddddddddddddddddddddddddddddddd}
  m_PrefabInstance: {fileID: 10}
--- !u!114 &16
MonoBehaviour:
  m_GameObject: {fileID: 15}
  expressionsMenu: {fileID: 0}
  expressionParameters: {fileID: 0}
  baseAnimationLayers: []
  specialAnimationLayers: []
""")
    index(graph, a)
    assert graph.overview(a)["roots"] == ["Dressed"]
    assert query(graph, a, avatarPath="Dressed")["observed"]
    assert not query(graph, a, avatarPath="Other")["observed"]

def test_disk_summary_pages_prioritize_conflicts_and_exclude_unopened_scenes_from_roots(projects):
    graph, a, _ = projects
    cache = graph.project(a)
    with cache.db as db:
        for item, kind, root, issues in (
            ("A", "UnityEditor.SceneAsset", "Assets/Menu.unity", []),
            ("B", "UnityEngine.GameObject", "Avatar", []),
            ("C", "UnityEditor.Animations.AnimatorController", None, [["mixed_write_defaults", "C"]]),
        ):
            save(db, dict(goid=item, path="Assets/" + item, type=kind, root=root, edges=[], assets=[], issues=issues))
    first = query(graph, a, limit=1)
    assert first["items"][0][0] == "C" and first["nextCursor"] == 1
    second = query(graph, a, cursor=first["nextCursor"])
    assert [row[0] for row in second["items"]] == ["A", "B"] and second["total"] == 3
    header = graph.overview(a)
    assert header["roots"] == ["Avatar"] and header["rootCount"] == 1
    assert header["assets"] == 3 and header["conflicts"] == 1 and header["partial"] and header["stale"]

def test_grant_revoked_during_parse_cancels_before_commit(projects, monkeypatch):
    graph, a, b = projects
    allowed = [a, b]
    graph.authorized = lambda: allowed
    asset(b, "On.anim", "a" * 32, CLIP)
    parse = offline._parse

    def revoke(*args):
        rows = list(parse(*args))
        allowed.remove(b)
        return rows

    monkeypatch.setattr(offline, "_parse", revoke)
    job = graph.query({"mode": "index", "sourceProjects": [str(b)]})
    graph.pool.shutdown(wait=True)
    assert graph.jobs[job["jobId"]][1]["status"] == "stopped"
    assert not list(stored(graph.project(b).db))
    assert graph.query({"mode": "status", "jobId": job["jobId"]})["error"] == "unknown_job"
