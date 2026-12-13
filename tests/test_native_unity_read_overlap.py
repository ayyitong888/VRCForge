"""Native dispatch with production project capabilities and isolated readers."""
import json
import threading
from dataclasses import replace

import pytest

from backend.host import composition
from backend.agent.responses import classify_queued_call
from profiled_tool_registry import UNITY_PROJECT_ACCESS
from tests.test_native_multi_call_admission import _receipt
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


@pytest.fixture(scope="module")
def project_tools():
    catalog = composition.create_runtime_planner_catalog().read_tools("execution")
    return {tool.runtime_name: tool for tool in catalog.visible_tools
            if tool.runtime_name in {"vrcforge_get_property", "vrcforge_get_gameobject", "vrcforge_get_scene_view_display"}}


def _gateway(tmp_path, project_tools, calls, handler):
    gateway, model, _ = setup_gateway(tmp_path, [_receipt(*calls), finish])
    catalog = gateway.turns.runtime_planner._catalog
    original = catalog._tool
    # The lightweight gateway normally drops the production alias, schema and capabilities.
    catalog._tool = lambda tool: project_tools[tool.name] if tool.name in project_tools else original(tool)
    for name, tool in project_tools.items():
        assert UNITY_PROJECT_ACCESS in tool.capabilities
        gateway.register_tool(name, tool.description, tool.category, handler, effect=tool.effect)
        gateway.runtime_sessions.load_internal_tool_block("native-session", tool.block)
    return gateway, model


def _read(index, root):
    params = {"projectPath": str(root), "gameObjectPath": f"Avatar/Part{index}"}
    if index % 2:
        return call(f"read-{index}", "unity_get_gameobject", params)
    return call(f"read-{index}", "unity_get_property", {
        **params, "componentType": "UnityEngine.Transform", "propertyPath": "localScale",
    })


def test_same_project_reads_overlap_in_ordered_groups_of_four(tmp_path, project_tools):
    started = threading.Barrier(4, timeout=2)
    waves = []
    lock = threading.Lock()

    def read(args):
        with lock:
            waves.append((args["projectPath"], args["gameObjectPath"]))
        started.wait()
        return {"ok": True, "gameObjectPath": args["gameObjectPath"]}

    calls = [_read(i, tmp_path) for i in range(16)]
    gateway, model = _gateway(tmp_path, project_tools, calls, read)
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    assert not started.broken
    assert len(model.requests) == 2
    assert len(waves) == 16
    for offset in range(0, 16, 4):
        assert set(waves[offset:offset+4]) == {(str(tmp_path), f"Avatar/Part{i}") for i in range(offset, offset+4)}
    results = [event["payload"] for event in result["timeline"] if event["kind"] == "tool_result"]
    assert [r["toolCallId"] for r in results] == [f"read-{i}" for i in range(16)]
    assert all(r["status"] == "ok" and r["modelReplyOrdinal"] == 1 for r in results)
    messages = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in messages] == [f"read-{i}" for i in range(16)]
    for i, m in enumerate(messages):
        assert f"Avatar/Part{i}" in json.loads(m["content"])["observations"][0]["observation"]


def test_wrong_project_and_invalid_property_never_reach_workers(tmp_path, project_tools):
    seen = []
    calls = [_read(0, tmp_path), _read(1, tmp_path / "other"),
             call("bad", "unity_get_property", {"gameObjectPath": "Avatar/MissingSelector"}),
             _read(3, tmp_path)]
    gateway, model = _gateway(tmp_path, project_tools, calls,
                              lambda args: seen.append(args["gameObjectPath"]) or {"ok": True})
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert seen == ["Avatar/Part0", "Avatar/Part3"]
    replies = {m["tool_call_id"]: m["content"] for m in model.requests[-1]["messages"] if m["role"] == "tool"}
    assert "tool_scope_mismatch" in replies["read-1"]
    assert "not_executed" in replies["bad"]


def test_next_group_refreshes_project_authority_and_keeps_started_results(tmp_path, project_tools):
    seen = []
    gateway, model = _gateway(tmp_path, project_tools, [_read(2*i, tmp_path) for i in range(5)],
                              lambda args: seen.append(args["gameObjectPath"]) or {"ok": True})
    catalog = gateway.turns.runtime_planner._catalog
    read_catalog = catalog.read

    def revoke_after_group(*args, **kwargs):
        snapshot = read_catalog(*args, **kwargs)
        if len(seen) < 4:
            return snapshot
        remaining = tuple(t for t in snapshot.visible_tools if t.runtime_name != "vrcforge_get_property")
        return replace(snapshot, visible_tools=remaining, routable_tools=remaining)

    catalog.read = revoke_after_group
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert sorted(seen) == [f"Avatar/Part{i}" for i in (0, 2, 4, 6)]
    messages = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert all(json.loads(m["content"])["observations"][0]["outcome"]["status"] == "ok" for m in messages[:4])
    assert messages[4]["tool_call_id"] == "read-8" and "tool_not_visible" in messages[4]["content"]


def test_scene_view_and_explicit_property_sample_are_not_independent_reads(project_tools):
    from tests.test_component_property_batch import request

    for name, arguments in (
        ("vrcforge_get_scene_view_display", {"projectPath": "Project"}),
        ("vrcforge_get_property", request(count=2)),
    ):
        tool = project_tools[name]
        proposal = {"function": {"name": tool.name, "arguments": json.dumps(arguments)}}
        assert classify_queued_call(proposal, [tool]) == ("project_read", None)


def test_stop_drains_started_project_reads_and_releases_the_group(tmp_path, project_tools):
    from tests.test_native_runtime_continuations import _binding

    started = threading.Barrier(4, timeout=3)

    def read(args):
        started.wait()
        if args["gameObjectPath"] == "Avatar/Part0":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return {"ok": True, "gameObjectPath": args["gameObjectPath"]}

    gateway, model = _gateway(tmp_path, project_tools, [_read(i, tmp_path) for i in range(5)], read)
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    assert result["plan"]["nextStep"] == "cancelled" and len(model.requests) == 1
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    receipts = {m["tool_call_id"]: m["content"] for m in snapshot["messages"] if m["role"] == "tool"}
    for i in range(4):
        assert f"Avatar/Part{i}" in receipts[f"read-{i}"]
    assert json.loads(receipts["read-4"])["status"] == "not_executed"
    assert gateway.turns.runtime_planner.catalog_view.snapshots is None
