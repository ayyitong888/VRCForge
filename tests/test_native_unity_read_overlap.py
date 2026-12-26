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


def test_same_project_reads_overlap_in_ordered_groups_of_eight(tmp_path, project_tools):
    started = threading.Barrier(8, timeout=2)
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
    for offset in range(0, 16, 8):
        assert set(waves[offset:offset+8]) == {(str(tmp_path), f"Avatar/Part{i}") for i in range(offset, offset+8)}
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
    gateway, model = _gateway(tmp_path, project_tools, [_read(2*i, tmp_path) for i in range(9)],
                              lambda args: seen.append(args["gameObjectPath"]) or {"ok": True})
    catalog = gateway.turns.runtime_planner._catalog
    read_catalog = catalog.read

    def revoke_after_group(*args, **kwargs):
        snapshot = read_catalog(*args, **kwargs)
        if len(seen) < 8:
            return snapshot
        remaining = tuple(t for t in snapshot.visible_tools if t.runtime_name != "vrcforge_get_property")
        return replace(snapshot, visible_tools=remaining, routable_tools=remaining)

    catalog.read = revoke_after_group
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert sorted(seen) == sorted(f"Avatar/Part{i}" for i in range(0, 16, 2))
    messages = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert all(json.loads(m["content"])["observations"][0]["outcome"]["status"] == "ok" for m in messages[:8])
    assert messages[8]["tool_call_id"] == "read-16" and "tool_not_visible" in messages[8]["content"]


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

    started = threading.Barrier(8, timeout=3)

    def read(args):
        started.wait()
        if args["gameObjectPath"] == "Avatar/Part0":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return {"ok": True, "gameObjectPath": args["gameObjectPath"]}

    gateway, model = _gateway(tmp_path, project_tools, [_read(i, tmp_path) for i in range(9)], read)
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    assert result["plan"]["nextStep"] == "cancelled" and len(model.requests) == 1
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    receipts = {m["tool_call_id"]: m["content"] for m in snapshot["messages"] if m["role"] == "tool"}
    for i in range(8):
        assert f"Avatar/Part{i}" in receipts[f"read-{i}"]
    assert json.loads(receipts["read-8"])["status"] == "not_executed"
    assert gateway.turns.runtime_planner.catalog_view.snapshots is None


@pytest.mark.parametrize("lane", ["child", "scan", "history"])
def test_independent_reads_overlap_and_settle_their_own_results(tmp_path, lane):
    from contextlib import nullcontext
    from agent_tool_result_reader import TOOL_NAME

    catalog = composition.create_runtime_planner_catalog().read_tools("execution")
    name = {"child": "vrcforge_get_gameobject", "scan": "vrcforge_scan_materials", "history": TOOL_NAME}[lane]
    tool = next(t for t in catalog.visible_tools if t.runtime_name == name)
    def arguments(i):
        if lane == "history":
            return {"historyQuery": f"prior{i}"}
        key = "avatarPath" if lane == "scan" else "gameObjectPath"
        return {key: f"Avatar{i}", "projectPath": str(tmp_path)}

    calls = [call(f"read-{i}", tool.name, arguments(i)) for i in range(8)]
    gateway, model, _ = setup_gateway(tmp_path, [_receipt(*calls), finish])
    planner = gateway.turns.runtime_planner
    original = planner._catalog._tool
    planner._catalog._tool = lambda t: tool if t.name == name else original(t)
    reader = gateway._tools[TOOL_NAME].handler
    barrier = threading.Barrier(len(calls), timeout=5)

    def handler(params):
        barrier.wait()
        if lane == "history":
            return reader(params)
        if params.get("gameObjectPath") == "Avatar2":
            raise LookupError("missing object")
        return {"ok": True, "items": [params.get("gameObjectPath") or params.get("avatarPath")]}

    if lane == "history":
        gateway._tools[name].handler = handler
    else:
        gateway.register_tool(name, tool.description, tool.category, handler, effect=tool.effect)
    with planner.bind_role_instructions("Read only", allowed_tools=[name]) if lane == "child" else nullcontext():
        result = gateway.turns.run_turn(
            dict(message="Inspect.", sessionId="native-session", clientTurnId="native-turn",
                 projectRoot=str(tmp_path), maxAgenticTurns=2),
            agent_name="sub-agent" if lane == "child" else "desktop-agent",
            child_read_roots=(str(tmp_path),) if lane == "child" else None)
    events = [e["payload"] for e in result["timeline"] if e["kind"] == "tool_result"]
    assert [e["toolCallId"] for e in events] == [f"read-{i}" for i in range(len(calls))]
    assert [e["status"] for e in events] == [
        "failed" if lane == "child" and i == 2 else "ok" for i in range(len(calls))]
    assert not barrier.broken
    assert [m["tool_call_id"] for m in model.requests[-1]["messages"] if m["role"] == "tool"] == [
        e["toolCallId"] for e in events]
