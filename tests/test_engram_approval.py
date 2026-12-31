"""Write previews keep advisory graph facts separate from approved execution inputs."""
from copy import deepcopy

import pytest

from backend import engram
from backend.engram.refresh import refresh
from backend.engram.structural_graph import StructuralGraph
from backend.host.gateway import AgentGateway
from tests.test_engram_refresh import Editor, GO, RENDERER, SKIN, node, sync


BOX = "UnityEngine.BoxCollider"
TOOL = "vrcforge_fixture_scene_edit"


def edit(target=GO, typ=SKIN, prop="m_Enabled", index=0):
    return {"globalObjectId": target, "componentType": typ, "componentIndex": index,
            "serializedPropertyPath": prop, "value": False}


@pytest.fixture
def graph(tmp_path, monkeypatch):
    root = tmp_path / "Project"
    root.mkdir()
    editor = Editor()
    for path in ("Assets/A.anim", "Assets/B.anim"):
        clip = editor.assets[path]
        clip["edges"].append(["drives", None, "Body|" + SKIN + "|m_Enabled", None, clip["goid"]])
    collider = GO.replace("-1-0", "-4-0")
    editor.scene[0]["edges"].append(["component", collider, BOX, "4s"])
    editor.scene.append(node(collider, "Alice/Body", BOX, [], True,
                             scenePath="Assets/Main.unity", gameObjectPath="Alice/Body"))
    editor.scene[1]["issues"] = [["empty_material_slot", RENDERER + ":1"]]
    store = StructuralGraph(tmp_path / "graph")
    monkeypatch.setattr(engram, "active", store)
    project = store.project(root)
    project.receive(sync(-1, 0))
    refresh(project, editor, lambda: False)
    yield root, project, editor
    store.close()


def test_warnings_bound_to_requested_component_property_and_material_index(graph):
    root, project, _ = graph
    assert project.warnings(edit(), TOOL)[0]["facts"][0][0] == "multiple_drivers"
    assert project.warnings(edit(typ="SkinnedMeshRenderer"), TOOL)
    assert not project.warnings(edit(typ=BOX), TOOL)
    assert not project.warnings(edit(index=1), TOOL)
    assert not project.warnings(edit(prop="unrelated"), TOOL)
    assert not engram.active.warnings(root.parent / "Other", edit(), tool=TOOL)

    def slot(index):
        return {"steps": [{"op": "properties", "args": {"edits": [
            {"target": RENDERER, "values": {f"m_Materials.Array.data[{index}]": None}}]}}]}

    assert project.warnings(slot(1), TOOL)[0]["facts"] == [["empty_material_slot", RENDERER + ":1"]]
    assert not project.warnings(slot(2), TOOL)
    assert not project.warnings(edit(RENDERER, prop="m_MaterialsBackup"), TOOL)


def test_unattributed_resync_suspends_warnings_until_successful_refresh(graph):
    _, project, editor = graph
    project.receive(sync(0, 1, {"paths": ["Assets/Other.mat"]}))
    assert project.warnings(edit(), TOOL)
    assert project.receive(sync(1, 2, {"resync": True}))
    assert not project.warnings(edit(), TOOL) and not project.signatures(edit())
    refresh(project, editor, lambda: False)
    assert project.warnings(edit(), TOOL) and project.signatures(edit())


@pytest.mark.parametrize("mode", ["approval", "auto"])
def test_advisory_preview_reaches_stored_approval_reviewer_and_external_confirmation(graph, tmp_path, mode):
    root, _, _ = graph
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled, config.execution_mode = True, mode
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    reviews = []
    service.auto_approval_reviewer = lambda record: reviews.append(record) or "manual"
    preview = {"scope": {"approved": "live-preview"}}
    original = deepcopy(preview)
    service.register_write_handler(
        TOOL, "Edit one field.", "low", lambda args: pytest.fail("Pending approval cannot execute."),
        request_preparer=lambda args, _: (args, preview), pre_write_checkpoint_required=False)
    gateway.external_catalog.register_external_mcp_unity_tool(TOOL, "avatar")
    args = {**edit(), "projectPath": str(root)}
    pending = service.create_apply_request({"targetTool": TOOL, "arguments": args}, internal_runtime=True)
    returned = pending["approval"]
    stored = service._ports.state.approvals[returned["id"]]
    prepared = service.prepare_external_mcp_write(TOOL, args)
    response = gateway._propose_external_mcp_write(prepared)
    assert returned["engramFacts"] == prepared["engramFacts"]
    if mode == "auto":
        assert len(reviews) == 2
    for record in (stored, returned, prepared, response, *reviews):
        assert record["preview"]["engramFacts"] == returned["engramFacts"]
        assert record["preview"]["scope"] == original["scope"]
        assert "engramFacts" not in record.get("arguments", {})
    assert preview == original
