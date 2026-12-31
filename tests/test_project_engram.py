import json

import pytest

from backend import engram
from backend.engram.structural_graph import StructuralGraph
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from tests.test_native_context_compaction import Compactor, fixture


TARGET = "GlobalObjectId_V1-3-0123456789abcdef0123456789abcdef-12-0"
SHADER = TARGET.replace("-12-", "-13-")


def asset():
    return dict(id="121", goid=TARGET, scene=False, type="UnityEngine.Material", path="Assets/M.mat",
                watch=[], assets=[], hash="adb-version", issues=[], dirty=0,
                edges=[["reference", SHADER, "m_Shader", "221"]])


def frame(*rows, start=-1, session="one", scene=0, seq=None, instance="editor"):
    return {"session": session, "editorEpoch": 1, "sceneEpoch": scene, "instance": instance,
            "seq": max(start, 0) + len(rows) if seq is None else seq, "from": start, "changes": list(rows)}


@pytest.fixture
def graph(tmp_path, monkeypatch):
    graph = StructuralGraph(tmp_path / "engram")
    monkeypatch.setattr(engram, "active", graph)
    yield graph
    graph.close()


def test_saved_identity_replaces_live_node_and_invalidates_old_inbound_links(graph, tmp_path):
    unsaved = dict(asset(), goid=None, scene=True, watch=["121"])
    other = dict(asset(), goid=SHADER, id="222", edges=[["reference", "live:121", "item", "121"]])
    graph.receive(tmp_path, frame({"node": unsaved}, {"node": other}))
    old = graph.cursor(tmp_path)
    graph.receive(tmp_path, frame({"node": dict(unsaved, goid=TARGET)}, start=2))
    args = {"projectPath": tmp_path}
    assert [row[0] for row in graph.query({**args, "target": "121"})["items"]] == [TARGET]
    assert not graph.query({**args, "target": "live:121"})["observed"]
    assert not graph.query({**args, "target": SHADER, "mode": "drivers_of"})["items"]
    assert set(graph.query({**args, "mode": "diff_since", "previousResultId": old})["items"]) == {
        "live:121", TARGET, SHADER}


def test_reader_cursors_gap_reconnect_delayed_frames_play_and_overflow(graph, tmp_path):
    p = tmp_path
    args = {"projectPath": p}
    other = StructuralGraph(tmp_path / "second")
    first = frame({"node": dict(asset(), scene=True)})
    try:
        for reader in (graph, other):
            reader.receive(p, first)
        graph.receive(p, frame({"dirty": ["121"]}, start=1))
        assert other.query(args)["observed"] and not graph.query(args)["observed"]
        other.receive(p, frame({"dirty": ["121"]}, {"dirty": []}, start=1))
        assert not other.query(args)["observed"]
        graph.gap(p)
        graph.receive(p, frame({"node": asset()}, seq=3))
        assert graph.query(args)["observed"]
        graph.gap(p)
        graph.receive(p, frame(session="new", instance="second"))
        graph.receive(p, first)
        assert graph.cursor(p)["session"] == "new" and graph.query(args)["stale"]
        assert graph.query(args)["items"][0][0] == TARGET
        graph.receive(p, frame({"node": asset()}, session="new", instance="second", start=0))
        assert graph.query(args)["observed"]
        graph.receive(p, frame(session="new", instance="second", scene=1, seq=2))
        assert graph.query(args)["items"][0][0] == TARGET
        graph.receive(p, frame({"node": asset()}, session="new", instance="second", scene=1, start=2))
        prior = graph.cursor(p)
        graph.receive(p, frame(session="new", instance="second", scene=1, seq=999))
        assert graph.query({**args, "mode": "diff_since", "previousResultId": prior})["gap"]
    finally:
        other.close()


def test_disk_reuse_needs_current_clean_hash_and_inbound_direction(graph, tmp_path):
    node = asset()
    proof = {"asset": {k: node[k] for k in ("id", "goid", "hash")}}
    args = {"projectPath": tmp_path, "mode": "dependents_of"}
    graph.receive(tmp_path, frame({"node": node}, proof))
    assert graph.query({**args, "target": SHADER})["items"][0][0] == TARGET
    assert not graph.query({**args, "target": TARGET})["items"]
    graph.close()
    graph = StructuralGraph(tmp_path / "engram")
    assert graph.query(args)["stale"]
    graph.receive(tmp_path, frame(proof))
    assert graph.query(args)["revalidated"]
    assert not graph.query({"projectPath": tmp_path / "other"})["observed"]
    graph.receive(tmp_path, frame({"asset": dict(proof["asset"], hash="changed")}, start=1))
    assert not graph.query(args)["observed"]
    graph.clear(tmp_path)
    graph.receive(tmp_path, frame(proof))
    assert not graph.query(args)["observed"]
    graph.close()


def test_failure_is_resolved_only_by_same_operation_field_and_verified_value(graph, tmp_path):
    tool = "vrcforge_execute_transaction"
    args = {"steps": [{"op": "material", "args": {"target": TARGET, "values": {"_Color": [1, 0, 0, 1]}}}],
            "reason": "private conversation"}
    graph.receive(tmp_path, frame({"node": asset()}))

    def observe(field, **changes):
        result = dict(ok=True, objectId=TARGET, property=field, verified=True, readbackVerified=True,
                      committed=True, readback={field: [0, 1, 0, 1]})
        graph.outcome(tmp_path, tool, args, {**result, **changes})

    def facts():
        return graph.warnings(tmp_path, args, tool=tool)[0]["facts"][0]

    observe("_Color", ok=False, errorCode="property_mismatch")
    args["steps"][0]["args"]["values"] = {"_Glossiness": 0.25}
    observe("_Glossiness")
    assert not graph.warnings(tmp_path, args, tool=tool)
    args["steps"][0]["args"]["values"] = {"_Color": [0, 1, 0, 1]}
    assert facts()["unresolved"]
    observe("_Color", verified=False)
    observe("_Color", readback={})
    assert facts()["unresolved"]
    observe("_Color")
    assert facts()["verifiedFix"]["value"] == [0, 1, 0, 1]
    graph.close()
    assert b"private conversation" not in graph.path_for(tmp_path).read_bytes()
    graph = StructuralGraph(tmp_path / "engram")
    graph.receive(tmp_path, frame({"node": asset()}))
    assert facts()["verifiedFix"]["property"] == "_Color"
    graph.close()


@pytest.mark.parametrize("name", ["Smile", "Motion 1.A-[B]"])
def test_blend_correction_matches_renderer_and_shape_and_accepts_zero(graph, tmp_path, name):
    tool = "vrcforge_execute_transaction"
    owner = "UnityEngine.SkinnedMeshRenderer"
    node = dict(asset(), type=owner, scene=True, edges=[])
    other = TARGET.replace("-12-", "-14-")
    graph.receive(tmp_path, frame({"node": node}, {"node": dict(node, goid=other, id="122")}))

    def blend(target, name, weight):
        return {"steps": [{"op": "blend", "args": {"target": target, "name": name, "weight": weight}}]}

    first = blend({"globalObjectId": TARGET}, name, 40)
    field = dict(operation="blend", objectId=TARGET, type=owner, property=name)
    graph.outcome(tmp_path, tool, first, dict(ok=False, errorCode="property_mismatch",
                                            fieldObservations=[dict(field, readback={name: 70})]))
    assert graph.warnings(tmp_path, first, tool=tool)[0]["facts"][0]["unresolved"]
    assert not graph.warnings(tmp_path, blend(other, name, 0), tool=tool)
    assert not graph.warnings(tmp_path, blend(TARGET, "Blink", 0), tool=tool)
    graph.outcome(tmp_path, tool, blend(TARGET, name, 0),
                  dict(ok=True, committed=True, verified=True, readbackVerified=True,
                       fieldObservations=[dict(field, readback={name: 0})]))
    fact = graph.warnings(tmp_path, first, tool=tool)[0]["facts"][0]
    assert fact == {"errorCode": "property_mismatch", "property": name,
                    "operation": "blend", "historicalReadbackVerified": True}
    # The previous readback is still evidence in the local cache. A past
    # successful weight cannot tell the agent how the current outfit fits.
    saved, = graph.project(tmp_path).db.execute("SELECT fix FROM corrections").fetchone()
    assert json.loads(saved) == {"operation": "blend", "type": owner, "property": name, "value": 0}


@pytest.mark.parametrize("path,accepted", [
    ("m_Materials.Array.data[0]", True), ("x" * 128, True),
    ("", False), ("bad\nname", False), ("bad\u0085name", False), ("x" * 129, False),
])
def test_serialized_property_observations_preserve_paths(graph, tmp_path, path, accepted):
    tool = "vrcforge_execute_transaction"
    graph.receive(tmp_path, frame({"node": asset()}))
    args = {"steps": [{"op": "properties", "args": {"edits": [{"target": TARGET, "values": {path: 1}}]}}]}
    field = dict(objectId=TARGET, operation="properties", property=path, type="UnityEngine.Renderer")
    graph.outcome(tmp_path, tool, args, dict(ok=False, errorCode="property_mismatch", fieldObservations=[field]))
    warnings = graph.warnings(tmp_path, args, tool=tool)
    if accepted:
        assert warnings[0]["facts"][0]["property"] == path
    else:
        assert not warnings


def test_boundary_header_once_and_no_ordinary_read_injection(tmp_path, graph):
    project = tmp_path / "Project"
    project.mkdir()
    graph.receive(project, frame({"node": dict(asset(), issues=[["empty_material_slot", "0"]])}))
    name = "vrcforge_get_gameobject"
    gateway, model, _ = setup_gateway(tmp_path, [
        call("first", name, {"gameObjectPath": "Fixture"}),
        call("second", name, {"gameObjectPath": "Fixture"}), finish])
    gateway.register_tool(name, "When to use: read. When NOT to use: write.", "read/debug",
                          lambda args: {"globalObjectId": TARGET, "ok": True}, write=False)
    run(gateway, project)
    assert len(model.requests) == 3
    first = model.requests[0]
    heads = [m for m in first["messages"] if '"engram":' in str(m.get("content"))]
    assert len(heads) == 1 and len(heads[0]["content"].encode()) <= 400
    last = model.requests[-1]["messages"]
    assert last.count(heads[0]) == 1
    hits = [m for m in last if m["role"] == "tool" and "engramFacts" in m["content"]]
    assert not hits
    assert not graph.warnings(project, {"globalObjectId": "unobserved"}, tool="write")


def test_compaction_includes_one_current_overview_in_actual_request(graph, tmp_path):
    graph.receive(tmp_path, frame({"node": asset()}))
    _, planner, model, turn = fixture(Compactor())
    with planner.turn_scope.bind({"projectRoot": str(tmp_path)}):
        planner.plan_agent_turn("Continue checking", {"projectRoot": str(tmp_path)}, {}, native_turn=turn)
    assert turn.compaction_epoch() == 1
    assert sum('"engram":' in str(row.get("content")) for row in model.requests[-1]["messages"]) == 1
