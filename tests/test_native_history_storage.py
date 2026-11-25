import json
import threading
import subprocess
import sys

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts


def owner(path):
    return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), NativeHistoryStore(path)))


@pytest.mark.parametrize("dispatch", ["", "c"])
def test_restart_preserves_dispatch_marker_and_pending_result_meaning(tmp_path, dispatch):
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "read", "arguments": "{}"}},
    ]})
    state.mark_native_dispatch("s", binding="b", call_id=dispatch)

    fresh = owner(tmp_path).begin_native_turn("s", binding="b", turn_id="next", message="continue")

    result = next(json.loads(item["content"]) for item in fresh["messages"] if item["role"] == "tool")
    assert result["status"] == ("execution_unknown" if dispatch else "not_executed")


def populate(state):
    state.begin_native_turn("s", binding="project|provider", turn_id="t1", message="inspect")
    state.load_internal_tool_block_selected("s", "avatar", ["read_menu"])
    state.order_native_tools("s", binding="project|provider", visible_names=["core", "read_menu"])
    state.append_native_assistant("s", binding="project|provider", message={
        "role": "assistant", "content": None, "reasoning_content": "original reasoning",
        "tool_calls": [{"id": "call1", "type": "function", "function": {"name": "read_menu", "arguments": '{"page":1}'}}]})
    state.settle_native_call("s", binding="project|provider", call_id="call1", content='{"page":1,"hasMore":true}')
    state.append_native_assistant("s", binding="project|provider", message={"role": "assistant", "content": "found"})
    return state.native_conversation("s", binding="project|provider")


def test_restart_and_append_preserve_exact_native_messages_and_tool_order(tmp_path):
    before = populate(owner(tmp_path))
    restarted = owner(tmp_path)
    restarted.restore_session("s", [{"role": "agent", "text": "lossy UI summary"}], "now")
    assert restarted.internal_tool_selections("s") == {"avatar": ["read_menu"]}
    assert restarted.internal_tool_blocks("s") == frozenset({"core", "avatar"})
    after = restarted.begin_native_turn("s", binding="project|provider", turn_id="t2", message="continue")
    assert json.dumps(after["messages"][:-1], ensure_ascii=False) == json.dumps(before["messages"], ensure_ascii=False)
    assert after["messages"][-1] == {"role": "user", "content": "continue"}
    assert after["toolOrder"] == before["toolOrder"]
    assert restarted.order_native_tools("s", binding="project|provider", visible_names=["read_menu", "core"]) == before["toolOrder"]


def test_corrupt_history_fails_without_flattening_or_overwriting(tmp_path):
    populate(owner(tmp_path))
    path = next(tmp_path.glob("*.json"))
    path.write_text("broken", encoding="utf-8")
    with pytest.raises(ValueError):
        owner(tmp_path).begin_native_turn("s", binding="project|provider", turn_id="t2", message="continue",
            initial_history=[{"role": "agent", "text": "flattened"}])
    assert path.read_text() == "broken"


def test_pending_call_is_settled_on_next_turn_not_reexecuted(tmp_path):
    """Pending calls at a new user turn are crash-window orphans (7110908):
    the next turn settles them honestly instead of raising or re-executing."""
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="u")
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "tool_calls": [
        {"id": "c", "type": "function", "function": {"name": "write", "arguments": "{}"}}]})
    fresh = state.begin_native_turn("s", binding="b", turn_id="next", message="continue")
    settled = [json.loads(message["content"]) for message in fresh["messages"]
               if message.get("role") == "tool" and message.get("tool_call_id") == "c"]
    assert settled and settled[0]["status"] == "execution_unknown"
    assert settled[0]["isError"] is True


def test_scoping_delete_and_memory_clear(tmp_path):
    state = owner(tmp_path)
    original = populate(state)
    assert owner(tmp_path).native_conversation("s", binding="other-project") is None
    assert owner(tmp_path / "another-profile").native_conversation("s", binding="project|provider") is None
    state.clear()
    assert state.native_conversation("s", binding="project|provider") == original
    state.discard_session("s")
    assert owner(tmp_path).native_conversation("s", binding="project|provider") is None


def test_atomic_write_failure_keeps_previous_disk_and_memory(tmp_path, monkeypatch):
    state = owner(tmp_path)
    before = populate(state)
    def fail(*args):
        raise OSError("disk unavailable")
    monkeypatch.setattr("agent_native_history_store.os.replace", fail)
    # Persistence failures surface as the bounded wrapper with the raw cause
    # chained; the private temp file is cleaned either way.
    with pytest.raises(OSError, match="Could not persist local native history."):
        state.append_native_user("s", binding="project|provider", message="new")
    assert state.native_conversation("s", binding="project|provider") == before
    assert owner(tmp_path).native_conversation("s", binding="project|provider") == before
    assert not list(tmp_path.glob(".native-*"))


def test_real_gateway_restart_request_keeps_original_native_prefix(tmp_path):
    from agent_runtime_input import RuntimeInputSource
    from tests.test_native_runtime_gateway import setup_gateway, run, call, finish
    first, first_model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish])
    run(first, tmp_path)
    assert len(invoked) == 1
    # Bind exactly as the gateway does; provider metadata is scoped to the turn.
    with first.runtime_planner.bind_turn({}):
        binding = first.runtime_planner.native_conversation_binding(str(tmp_path))
    saved = first.runtime_sessions.native_conversation("native-session", binding=binding)
    restarted, resumed_model, resumed_invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "continued"}])
    run(restarted, tmp_path, message="Continue", clientTurnId="second-turn",
        history=[{"role": "agent", "text": "UI-only summary must not replace tool history"}])
    sent = resumed_model.requests[0]
    persisted = saved["messages"]
    projected = [{key: value for key, value in row.items() if key != "runtimeInputSource"}
                 for row in persisted]
    assert sent["messages"][:len(projected)] == projected
    assert sent["messages"][len(projected)] == {"role": "user", "content": RuntimeInputSource.RUNTIME.model_text("Continue")}
    assert sent["tools"] == first_model.requests[-1]["tools"]
    assert {k: v for k, v in sent.items() if k != "messages"} == {
        k: v for k, v in first_model.requests[-1].items() if k != "messages"}
    assert not resumed_invoked


def test_unload_after_restart_is_persisted(tmp_path):
    populate(owner(tmp_path))
    state = owner(tmp_path)
    assert state.unload_internal_tool_block("s", "avatar") == frozenset({"core"})
    assert owner(tmp_path).internal_tool_selections("s") == {}


def test_fresh_python_process_restores_after_writer_exits(tmp_path):
    script = "from pathlib import Path; from tests.test_native_history_storage import owner,populate; import sys; populate(owner(Path(sys.argv[1])))"
    subprocess.run([sys.executable, "-c", script, str(tmp_path)], check=True, timeout=30)
    restored = owner(tmp_path).begin_native_turn("s", binding="project|provider", turn_id="t2", message="continue")
    assert [m["role"] for m in restored["messages"]] == ["user", "assistant", "tool", "assistant", "user"]
    assert restored["messages"][1]["reasoning_content"] == "original reasoning"
    assert restored["messages"][2]["content"] == '{"page":1,"hasMore":true}'


def test_switch_binding_then_switch_back_preserves_both_histories(tmp_path):
    state = owner(tmp_path)
    first = populate(state)
    state.begin_native_turn("s", binding="other-route", turn_id="t2", message="another model")
    state.append_native_assistant("s", binding="other-route", message={"role": "assistant", "content": "second"})
    restarted = owner(tmp_path)
    recovered = restarted.begin_native_turn("s", binding="project|provider", turn_id="t3", message="back")
    assert recovered["messages"][:-1] == first["messages"]
    other = owner(tmp_path).native_conversation("s", binding="other-route")
    assert other["messages"][-1]["content"] == "second"
    restarted.discard_session("s")
    assert not list(tmp_path.glob("*.json"))

def test_legacy_history_needs_project_proof_before_cross_provider_adoption(tmp_path):
    from agent_native_history_store import project_native_binding
    from agent_runtime_session_state import NATIVE_RUNTIME_STATE_PREFIX

    state = owner(tmp_path)
    binding = project_native_binding(str(tmp_path))
    host = NATIVE_RUNTIME_STATE_PREFIX + json.dumps({
        "projectPath": str(tmp_path), "projectContextActive": True,
        "exposureLayer": "planning", "allowedRuntimeActions": [], "availableToolNames": [],
    })
    old = {"binding": "old-route", "turnId": "t", "activeTurnStart": 0,
           "messages": [{"role": "user", "content": "keep this history"}, {"role": "system", "content": host}]}
    store = NativeHistoryStore(tmp_path)
    store.save("s", old, {})
    # A newer unscoped file in the same session cannot prove ownership through user text.
    store.save("s", {**old, "binding": "unknown", "messages": [{"role": "user", "content": host}]}, {})
    state.prepare_project_history("s", binding, "new-route", "b" * 64)
    assert state.native_conversation("s", binding=binding)["messages"] == old["messages"]
    foreign = project_native_binding(str(tmp_path / "other"))
    state.prepare_project_history("s", foreign, "new-route", "b" * 64)
    assert state.native_conversation("s", binding=foreign) is None
    with pytest.raises(ValueError, match="does not belong"):
        state.prepare_project_history("s", foreign, "new-route", "b" * 64, frozen=old, scoped_source=True)
    assert owner(tmp_path).native_conversation("s", binding=binding)["messages"] == old["messages"]


def test_restart_distinguishes_parallel_reads_from_unstarted_write(tmp_path):
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "tool_calls": [
        {"id": identity, "type": "function", "function": {"name": "fixture", "arguments": "{}"}}
        for identity in ("read-c", "read-b", "read-a", "write")
    ]})
    state.mark_native_dispatch("s", binding="b", call_id="read-c")
    state.mark_native_parallel_reads("s", binding="b", call_ids=["read-b", "read-a"])
    state.settle_native_call("s", binding="b", call_id="read-c", content='{"status":"ok"}')
    state.mark_native_dispatch("s", binding="b", call_id="read-b")

    fresh = owner(tmp_path).begin_native_turn("s", binding="b", turn_id="next", message="continue")
    results = [(item["tool_call_id"], json.loads(item["content"])["status"])
               for item in fresh["messages"] if item["role"] == "tool"]
    assert results == [("read-c", "ok"), ("read-b", "execution_unknown"),
                       ("read-a", "execution_unknown"), ("write", "not_executed")]
