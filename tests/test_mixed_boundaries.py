"""Static exclusions and explicit independent segments through the normal native planner."""
from copy import deepcopy
from dataclasses import replace

import pytest

from backend.host import composition
from backend.unity.transaction_contract import NAME
from tests.test_batch_writes import group
from tests.test_native_batch_approval import setup_group
from tests.test_native_call_batch import batch_result
from tests.test_native_runtime_gateway import run
from tests.test_unity_edit_transaction import transaction_service


def run_boundary(state, monkeypatch, steps):
    gateway = state["gateway"]
    effects = []
    for name in ("vrcforge_set_play_mode", "vrcforge_import_outfit_package"):
        registered = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(name)
        gateway.approval_transactions._ports.state.write_handlers[name] = replace(
            registered, request_preparer=lambda *_: effects.append("prepare"),
            handler=lambda _: effects.append("apply"),
        )
    gateway.register_tool("vrcforge_search_text", "Search files.", "read/debug",
                          lambda _: effects.append("read") or {"ok": True}, write=False)
    _, model = setup_group(state, monkeypatch, "auto", propose=lambda original: original.__setitem__(slice(None), steps))
    run(gateway, state["project"], message="Work on the specified project.", maxAgenticTurns=2)
    content = batch_result(model)
    assert not effects and not state["apply"] and not state["review"] and not state["checkpoint"]
    return content["observations"][0]


def test_imports_in_one_recovery_group_explain_reload_before_any_job(group, monkeypatch):
    steps = [{"tool": "unity_import_outfit_package", "atomicityGroup": "shared",
              "arguments": {"projectPath": str(group["project"]), "packagePath": str(group["project"] / f"{i}.unitypackage")}}
             for i in range(2)]
    error = run_boundary(group, monkeypatch, steps)
    assert "invalid_group" in str(error)
    assert "reload code" in str(error) and "own job, checkpoint and recovery" in str(error)


@pytest.mark.parametrize("share_group", [False, True])
def test_exit_play_follows_search_but_does_not_share_recovery(group, monkeypatch, share_group):
    from approved_unity_execution import current_approved_unity_execution
    from editor_state_completion import verified_editor_receipt

    gateway = group["gateway"]
    effects = []
    name = "vrcforge_set_play_mode"
    registered = composition.AGENT_GATEWAY.approval_transactions.registered_write_handler(name)
    def exit_play(args):
        request = {"isPlaying": args["isPlaying"]}
        current_approved_unity_execution().claim("vrc_set_play_mode", request, group["project"]).complete()
        effects.append(args["isPlaying"])
        return {"ok": True, "transitionScheduled": True}

    group["owner"]._ports.state.write_handlers[name] = replace(
        registered, handler=exit_play,
        verification_finalize_handler=lambda *_: verified_editor_receipt({"isPlayMode": False}, {}),
    )
    gateway.register_tool("vrcforge_search_text", "Search files.", "read/debug",
                          lambda _: effects.append("read") or {"ok": True}, write=False)
    steps = [{"tool": "search_text", "arguments": {"path": "Assets/Loop.anim", "query": "attribute", "maxCount": 12}},
             {"id": "exit", "tool": "unity_set_play_mode", "arguments": {"projectPath": str(group["project"]), "isPlaying": False}}]
    if share_group:
        steps[1]["atomicityGroup"] = "shared"
        steps.append({**deepcopy(steps[1]), "id": "another"})
    _, model = setup_group(group, monkeypatch, "roslyn_full_auto", propose=lambda rows: rows.__setitem__(slice(None), steps))
    run(gateway, group["project"], message="Search the file then exit Play.", maxAgenticTurns=2)
    content = batch_result(model)
    if share_group:
        assert "invalid_group" in str(content) and not effects
    else:
        assert effects == ["read", False], str(content)[:900]
        assert content["batch"].get("committedStepIds") == ["exit"], str(content)[-1700:]
    assert not group["checkpoint"] and not group["apply"]


@pytest.mark.parametrize("malformed", [False, True])
def test_only_explicit_contiguous_segments_get_separate_checkpoints(group, monkeypatch, malformed):
    def label(steps):
        steps[1]["atomicityGroup"] = "a"
        steps[2]["atomicityGroup"] = "b"
        if malformed:
            steps.append({**deepcopy(steps[1]), "id": "extra"})

    gateway, model = setup_group(group, monkeypatch, "auto", propose=label)
    run(gateway, group["project"], message="Apply both separately approved changes.", maxAgenticTurns=2)
    content = batch_result(model)
    if malformed:
        assert "invalid_group" in str(content) and not group["apply"] and not group["checkpoint"]
    else:
        assert len(group["apply"]) == len(group["checkpoint"]) == 2, str(content)[:780]
        assert content["batch"]["committedStepIds"] == ["x", "y"]
        assert [len(item["steps"]) for item in group["apply"]] == [1, 1]
        assert all(record["targetTool"] == NAME for record in group["owner"]._ports.state.approvals.values())


def test_each_manual_segment_keeps_its_own_approval_and_stops_when_next_denied(group, monkeypatch):
    from tests.test_native_runtime_continuations import _binding
    import json

    def segments(steps):
        steps[1]["atomicityGroup"] = "one"
        steps[2]["atomicityGroup"] = "two"
        steps.append({"id": "observe", "tool": "vrcforge_read_text_file", "arguments": {"path": "output"}})

    gateway, _ = setup_group(group, monkeypatch, "approval", propose=segments)
    first = run(gateway, group["project"], message="Apply the separately selected changes.")
    owner = group["owner"]
    approval_id = first["approval_id"]
    pending = gateway._approvals[approval_id]
    owner.approve(approval_id)
    applied = owner.apply_approved({"approval_id": approval_id})
    gateway.continuations.resume_runtime_task_after_approval(pending, applied)
    assert len(group["apply"]) == len(group["checkpoint"]) == 1
    second, = [row for key, row in gateway._approvals.items() if key != approval_id]
    assert second["taskContext"]["_batchWrites"][0]["id"] == "y"
    owner.reject(second["id"])
    gateway.continuations.resume_runtime_task_after_approval(
        second, {"status": "rejected", "taskCompletion": {
            "status": "failed", "outcome": {"status": "failed", "summary": "rejected"}}}, rejected=True)
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(group["project"]))
    receipt = json.loads(next(m["content"] for m in snapshot["messages"] if m.get("tool_call_id") == "group"))
    assert receipt["batch"]["committedStepIds"] == ["x"]
    assert receipt["batch"]["notExecuted"] == ["y", "observe"]
    assert receipt["observations"][-1]["stepIds"] == ["y"]
    assert len(group["apply"]) == 1
