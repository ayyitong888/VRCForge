"""Delta pulls, exact driver lookups and separation of persistent assets from live objects."""
import json

import pytest

from backend.engram.structural_graph import StructuralGraph
from backend.engram.refresh import refresh

ROOT = "GlobalObjectId_V1-2-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-"
ASSET = "GlobalObjectId_V1-3-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb-"
GO, RENDERER, ANIMATOR = (ROOT + str(i) + "-0" for i in (1, 2, 3))
CTRL, FIRST, SECOND = (ASSET + str(i) + "-0" for i in (1, 2, 3))
SKIN = "UnityEngine.SkinnedMeshRenderer"


def node(ident, path, kind, edges, scene=False, **fields):
    return dict(id=ident.split("-")[-2] + ("s" if scene else "a"), goid=ident, path=path,
                type=kind, hash=None if scene else "version1", scene=scene, dirty=0, issues=[],
                edges=edges, assets=[], watch=[], **fields)


def curve(clip, name):
    return ["drives", None, "Body|" + SKIN + "|blendShape." + name, None, clip]


class Editor:
    def __init__(self):
        self.assets = {
            "Assets/A.anim": node(FIRST, "Assets/A.anim", "UnityEngine.AnimationClip",
                                  [curve(FIRST, f"Hat{i}") for i in range(315)]),
            "Assets/B.anim": node(SECOND, "Assets/B.anim", "UnityEngine.AnimationClip", [curve(SECOND, "Hat0")]),
            "Assets/Fx.controller": node(CTRL, "Assets/Fx.controller", "UnityEditor.Animations.AnimatorController",
                [["clip", FIRST, "Assets/A.anim", "2a"], ["clip", SECOND, "Assets/B.anim", "3a"],
                 ["parameter", CTRL, "Hat", None, "Bool"]]),
        }
        self.assets["Assets/Fx.controller"]["assets"] = ["Assets/A.anim", "Assets/B.anim"]
        self.scene = [
            node(GO, "Alice/Body", "UnityEngine.GameObject", [["component", RENDERER, SKIN, "2s"]], True,
                 scenePath="Assets/Main.unity", gameObjectPath="Alice/Body"),
            node(RENDERER, "Alice/Body", SKIN, [], True, scenePath="Assets/Main.unity", gameObjectPath="Alice/Body"),
            node(ANIMATOR, "Alice", "UnityEngine.Animator", [["reference", CTRL, "m_Controller", "1a"]],
                 True, scenePath="Assets/Main.unity", gameObjectPath="Alice"),
        ]
        self.serialized = []

    def engram_page(self, args):
        phase = args["phase"]
        if phase == "start":
            return {"run": "snapshot"}
        assert args["run"] == "snapshot"
        if phase == "manifest":
            return {"entries": [{k: n[k] for k in ("goid", "path", "hash", "dirty")}
                                for n in self.assets.values()], "more": False}
        if phase == "assets":
            self.serialized.extend(args["paths"])
            payload = dict(files=[dict(path=p, hash=self.assets[p]["hash"], nodes=[self.assets[p]])
                                  for p in args["paths"]])
            self.pending = json.dumps(payload)
            return {"json": self.pending[:500], "offset": 500}
        if phase == "chunk":
            return {"json": self.pending[args["offset"]:]}
        if phase == "scene":
            return {"json": json.dumps(dict(nodes=self.scene, more=False, partial=False))}
        assert phase == "finish"
        return {"ok": True}


def sync(start, seq, *changes, epoch=1, session="editor"):
    return dict(session=session, editorEpoch=1, sceneEpoch=epoch, seq=seq, instance="one",
                changes=changes, **{"from": start})


@pytest.fixture
def loaded(tmp_path):
    graph = StructuralGraph(tmp_path / "stores")
    project = graph.project(tmp_path)
    project.receive(sync(-1, 0))
    editor = Editor()
    refresh(project, editor, lambda: False)
    yield project, editor
    graph.close()


def test_file_delta_and_scene_change_keep_315_edges_and_discard_live_handles(loaded):
    project, editor = loaded
    assert len(project.nodes[FIRST]["edges"]) == 315
    assert project.db.execute("SELECT json_array_length(data,'$.edges') FROM assets WHERE id=?", (FIRST,)).fetchone() == (315,)
    project.receive(sync(-1, 1, epoch=2))
    assert set(project.nodes) == {CTRL, FIRST, SECOND}
    assert not project.query({"target": "2a"})["observed"]
    project.receive(sync(1, 2, {"paths": ["Assets/A.anim"]}, epoch=2))
    editor.serialized.clear()
    assert refresh(project, editor, lambda: False)["reusedFiles"] == 3
    assert editor.serialized == [] and len(project.nodes[FIRST]["edges"]) == 315
    project.receive(sync(2, 3, {"paths": ["Assets/B.anim"]}, epoch=2))
    del editor.assets["Assets/B.anim"]
    assert refresh(project, editor, lambda: False)["removedFiles"] == 1
    assert not project.db.execute("SELECT 1 FROM assets WHERE id=?", (SECOND,)).fetchone()


def test_driver_postings_resolve_only_the_actual_live_renderer_and_gate_on_property(loaded):
    project, editor = loaded
    request = {"mode": "drivers_of", "rendererPath": "Alice/Body", "property": "blendShape.Hat0", "limit": 1}
    first = project.query(request)
    assert first["total"] == 2 and first["multiple_drivers"]["total"] == 1
    second = project.query({**request, "cursor": first["nextCursor"]})
    assert not second["truncated"] and first["items"] != second["items"]
    assert project.query({"parameterName": "Hat"})["items"][0][0] == CTRL
    assert not project.query({"symbol": "Hat"})["observed"]
    assert project.query({"symbol": "not-covered"})["partial"]

    def warning(target=RENDERER, name="Hat0", op="blend"):
        return project.warnings({"steps": [{"op": op, "args": {"target": target, "name": name, "weight": 5}}]},
                                "vrcforge_execute_transaction")

    assert warning()[0]["facts"][0][0] == "multiple_drivers" and warning(GO)
    assert not warning(ANIMATOR) and not warning(name="Hat1") and not warning(op="material")
    assert project.overview()["conflicts"] == 1
    project.receive(sync(0, 1, {"dirty": ["3s"]}))
    assert not warning()


def test_diff_covers_side_channel_changes_even_when_journal_seq_is_unchanged(loaded):
    project, editor = loaded
    old = project.query({"target": FIRST})["asOf"]
    editor.assets["Assets/A.anim"]["hash"] = "version2"
    editor.serialized.clear()
    refresh(project, editor, lambda: False)
    assert editor.serialized == ["Assets/A.anim"]
    changes = project.query({"mode": "diff_since", "previousResultId": old})
    assert changes["items"] == [FIRST]
    refresh(project, editor, lambda: False)
    assert project.query({"mode": "diff_since", "previousResultId": changes["asOf"]})["unchanged"]


def test_disk_pagination_and_conflict_ranking_do_not_cut_large_animations(loaded):
    project, editor = loaded
    args = {"mode": "drivers_of", "rendererPath": "Body", "limit": 70}
    page = project.query(args)
    assert page["items"][0][3].endswith("Hat0") and page["items"][1][3].endswith("Hat0")
    assert len(json.dumps(page)) > 1550
    items = list(page["items"])
    while page["truncated"]:
        page = project.query(dict(args, cursor=page["nextCursor"]))
        items.extend(page["items"])
    assert len(items) == len({tuple(r) for r in items}) == 316
    reader = StructuralGraph(project.path.parent, authorized=lambda: [project.root])
    try:
        result = reader.query(dict(args, sourceProjects=[project.root], property="blendShape.Hat314"))["sources"][0]
        assert result["stale"] and result["total"] == 1 and result["items"][0][0] == FIRST
    finally:
        reader.close()


def test_background_pulls_only_for_current_project_are_discoverable_and_stoppable(tmp_path):
    from threading import Event

    selected, other = tmp_path / "current", tmp_path / "other"
    started, release = Event(), Event()
    calls = []

    class BlockingEditor(Editor):
        def engram_page(self, args):
            if args["phase"] == "start":
                started.set()
                assert release.wait(5)
            return super().engram_page(args)

    def client(project):
        calls.append(project)
        return BlockingEditor()

    graph = StructuralGraph(tmp_path / "db", current=lambda: selected, authorized=lambda: [selected, other], client=client)
    try:
        graph.receive(other, sync(-1, 0))
        graph.receive(selected, sync(-1, 0))
        assert started.wait(5)
        job, = graph.query({"mode": "status"})["items"]
        assert job["projects"] == [graph.project(selected).root] and job["mode"] == "refresh"
        assert graph.query({"mode": "stop", "jobId": job["jobId"]})["stopRequested"]
        release.set()
        graph.pool.shutdown(wait=True)
        assert graph.query({"mode": "status", "jobId": job["jobId"]})["status"] == "stopped"
        assert calls == [graph.project(selected).root]
        assert not graph.query({"mode": "status"})["items"]
    finally:
        release.set()
        graph.close()

def test_empty_projection_reuses_hash_across_reopen_but_read_failure_retries(tmp_path):
    class EmptyEditor(Editor):
        def engram_page(self, args):
            if args["phase"] != "assets":
                return super().engram_page(args)
            self.serialized.extend(args["paths"])
            rows = [dict(path=p, hash=self.assets[p]["hash"], nodes=[], partial=True) for p in args["paths"]]
            for row in rows:
                if row["path"] == "Assets/Broken.asset":
                    row["error"] = "InvalidOperationException"
            return {"json": json.dumps({"files": rows})}

    editor = EmptyEditor()
    editor.scene = []
    editor.assets = {p: dict(n, path=p) for p, n in zip(("Assets/Tree.asset", "Assets/Broken.asset"),
                                                       editor.assets.values())}
    for attempt in range(2):
        graph = StructuralGraph(tmp_path / "store")
        try:
            editor.serialized.clear()
            result = refresh(graph.project(tmp_path), editor, lambda: False)
            assert result["partialPaths"] == sorted(editor.assets)
            assert editor.serialized == (["Assets/Broken.asset"] if attempt else list(editor.assets))
            if attempt:
                editor.assets["Assets/Tree.asset"]["hash"] = "new"
                assert refresh(graph.project(tmp_path), editor, lambda: False)["serializedFiles"] == 2
        finally:
            graph.close()

def test_parameter_names_cannot_alias_ephemeral_editor_handles_at_scene_boundaries(loaded):
    project, editor = loaded
    ctrl = editor.assets["Assets/Fx.controller"]
    ctrl["edges"].append(["parameter", CTRL, "2a", None, "Bool"])
    project.put(ctrl)
    assert project.query({"mode": "impact_of", "parameterName": "2a"})["total"] == 1
    project.detach()
    assert project.query({"target": "2a"})["observed"]
    assert CTRL in project.nodes
    # A newly allocated object can now have a formerly referenced handle.
    project.receive(sync(-1, 1, {"dirty": ["2a"]}, epoch=2))
    assert project.query({"parameterName": "2a"})["total"] == 1
    assert FIRST in project.nodes

def test_import_during_manifest_is_not_lost_by_deduplicating_running_refresh(tmp_path):
    root = tmp_path / "bound"

    class ImportingEditor(Editor):
        starts = 0

        def engram_page(self, args):
            if args["phase"] == "start":
                self.starts += 1
            if args["phase"] == "manifest" and self.starts == 1:
                graph.receive(root, sync(0, 1, {"paths": ["Assets/New.anim"]}))
                return {"error": "snapshot_changed"}
            return super().engram_page(args)

    editor = ImportingEditor()
    graph = StructuralGraph(tmp_path / "cache", authorized=lambda: [root], current=lambda: root, client=lambda p: editor)
    try:
        graph.receive(root, sync(-1, 0))
        graph.pool.shutdown(wait=True)
        assert editor.starts == 2
        assert graph.query({"parameterName": "Hat"})["observed"]
        assert not graph.query({"target": FIRST})["stale"]
    finally:
        graph.close()
