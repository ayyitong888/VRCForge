from backend.compaction.storage import recovery_path
import json
import threading
import subprocess
import sys
import hashlib

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts


def owner(path):
    return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), NativeHistoryStore(path)))


@pytest.mark.parametrize("dispatch", ["", "c"])
def test_restart_preserves_dispatch_marker_and_pending_result_meaning(tmp_path, dispatch):
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    state.begin_native_turn("s", binding="b", turn_id="t2", message="continue")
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


def recovery_record(label):
    entries = [
        {"role": "user", "text": f"{label} user"},
        {"role": "assistant", "text": f"{label} assistant"},
    ]
    source_digest = hashlib.sha256(
        json.dumps(entries, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    summary = f"{label} summary"
    return {
        "schema": "vrcforge.context_compaction_recovery.v1",
        "authority": "historical_context_data",
        "sourceEntries": entries,
        "sourceDigest": source_digest,
        "summary": summary,
        "summaryDigest": hashlib.sha256(summary.encode()).hexdigest(),
        "summarySource": "fallback",
    }


def test_standalone_restore_admits_inline_body_and_checks_binding(tmp_path):
    state = owner(tmp_path)
    initial = state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    record = recovery_record("independent restore")
    valid = {**initial, "compactionRecovery": [record]}
    path = state._ports.native_history_store._path("s", "b")
    original = path.read_bytes()
    for invalid, message in [
        ({**valid, "binding": "foreign"}, "binding mismatch"),
        ({**valid, "compactionRecovery": [{**record, "summary": "changed"}]}, "summaryDigest"),
    ]:
        with pytest.raises(ValueError, match=message):
            state.restore_native_conversation("s", binding="b", snapshot=invalid)
        assert state.native_conversation("s", binding="b") == initial
        assert path.read_bytes() == original

    restored = state.restore_native_conversation("s", binding="b", snapshot=valid)
    assert restored == json.loads(path.read_bytes())["native"]
    assert "compactionRecovery" not in restored
    assert state.native_recoveries("s", binding="b") == [record]


def test_two_compaction_rounds_keep_distinct_sources_and_frozen_approval(tmp_path):
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    state.begin_native_turn("s", binding="b", turn_id="t2", message="continue")
    first_recovery = recovery_record("first")
    first = state.replace_native_compacted_history(
        "s", binding="b", expected_snapshot=state.native_conversation("s", binding="b"),
        summary="first summary", recovery=first_recovery,
    )
    store = state._ports.native_history_store
    approval_ref = store.save_approval("approval-first", "s", first, {})
    second_recovery = recovery_record("second")
    state.replace_native_compacted_history(
        "s", binding="b", expected_snapshot=first,
        summary="second summary", recovery=second_recovery,
    )

    restarted = owner(tmp_path)
    assert "compactionRecovery" not in restarted.native_conversation("s", binding="b")
    index = restarted.native_recovery_index("s", binding="b")
    assert all("sourceEntries" not in entry for entry in index)
    assert [entry["sourceDigest"] for entry in index] == [
        first_recovery["sourceDigest"], second_recovery["sourceDigest"],
    ]
    assert restarted.native_read_recovery("s", binding="b", entry=index[0]) == first_recovery
    assert restarted.native_read_recovery("s", binding="b", entry=index[1]) == second_recovery
    frozen = store.load_approval(approval_ref)
    assert frozen["native"]["messages"][0]["content"] == "first summary"
    assert frozen["native"]["compactionRecoveryIndex"] == index[:1]


def test_legacy_inline_snapshot_is_saved_again_while_cold_source_stays_complete(tmp_path):
    store = NativeHistoryStore(tmp_path)
    recovery = recovery_record("legacy")
    legacy = {
        "binding": "b", "turnId": "t", "activeTurnStart": 0,
        "messages": [
            {"role": "user", "content": "legacy request"},
            {"role": "assistant", "content": "legacy summary"},
        ],
        "compactionRecovery": [recovery],
    }
    store._path("s", "b").parent.mkdir(parents=True, exist_ok=True)
    store._path("s", "b").write_text(
        json.dumps({"version": 1, "sessionId": "s", "native": legacy, "selections": {}}),
        encoding="utf-8",
    )

    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="next", message="continue")
    index = state.native_recovery_index("s", binding="b")
    assert len(index) == 1
    assert state.native_read_recovery("s", binding="b", entry=index[0]) == recovery


def test_legacy_recovery_locator_survives_mixed_save_and_frozen_approval(tmp_path):
    store = NativeHistoryStore(tmp_path)
    legacy = recovery_record("legacy")
    # The 44c4028 filename is retained even when the JSON has different whitespace.
    blob = "7911481acafb81ef073002a45e0bf897fc64a32ac0e544065edfdeb922051506"
    path = tmp_path / f"{hashlib.sha256(b's').hexdigest()}-recovery-{blob}.json"
    path.write_text(json.dumps(legacy, indent=2), encoding="utf-8")
    entry = {key: legacy[key] for key in ("sourceDigest", "summaryDigest", "summarySource")}
    entry.update(sourceEntryCount=len(legacy["sourceEntries"]), blobDigest=blob)
    snapshot = {"binding": "b", "messages": [], "compactionRecoveryIndex": [entry]}
    store.save("s", snapshot, {})
    approval = store.save_approval("old-approval", "s", snapshot, {})

    # Same digest pair, distinct summary provenance. Both survive, in order.
    provider = {**legacy, "summarySource": "provider"}
    store.save("s", {**store.load("s", "b")["native"], "compactionRecovery": [legacy, provider, provider]}, {})
    current = store.load("s", "b")["native"]
    old, new = current["compactionRecoveryIndex"]
    assert "compactionRecovery" not in current
    assert old == entry
    assert "blobDigest" not in new
    assert store.read_recovery("s", "b", new) == provider
    frozen = store.load_approval(approval)["native"]["compactionRecoveryIndex"]
    assert frozen == [old]
    assert store.read_recovery("s", "b", frozen[0]) == legacy


@pytest.fixture
def legacy_inline_store(tmp_path):
    state = owner(tmp_path)
    native = state.begin_native_turn("s", binding="b", turn_id="t", message="original request")
    store = state._ports.native_history_store
    ref = state.freeze_native_conversation("existing", "s", native)
    state.clear()
    bodies = [recovery_record("first"), recovery_record("second")]
    paths = (store._path("s", "b"), next(tmp_path.glob("approval-*.json")))
    for path in paths:
        value = json.loads(path.read_bytes())
        value["native"]["compactionRecovery"] = bodies
        path.write_text(json.dumps(value), encoding="utf-8")
    return state, store, ref, bodies, paths


@pytest.mark.parametrize("frozen", [False, True])
def test_legacy_read_keeps_all_bodies_after_partial_cold_write(legacy_inline_store, monkeypatch, frozen):
    from backend.sessions import history_format

    state, store, ref, bodies, paths = legacy_inline_store
    originals = [path.read_bytes() for path in paths]
    bad_path = recovery_path(store.directory, "s", bodies[1])
    normal_write = store._write_atomic
    calls = []
    normalize = history_format.normalize_compaction_recovery

    def count(value):
        calls.append(value)
        return normalize(value)

    def fail_second(target, raw):
        if target == bad_path:
            raise PermissionError("derived file is read-only")
        normal_write(target, raw)

    monkeypatch.setattr(history_format, "normalize_compaction_recovery", count)
    monkeypatch.setattr(store, "_write_atomic", fail_second)
    if frozen:
        snapshot = state.frozen_native_conversation(ref)
    else:
        snapshot = state.native_conversation("s", binding="b")
        assert state.native_recoveries("s", binding="b") == bodies
    assert snapshot["compactionRecovery"] == bodies
    assert "compactionRecoveryIndex" not in snapshot
    assert calls == bodies
    assert recovery_path(store.directory, "s", bodies[0]).is_file()
    assert not bad_path.exists()
    assert [path.read_bytes() for path in paths] == originals

    with pytest.raises(PermissionError, match="derived file"):
        if frozen:
            state.freeze_native_conversation("new", "s", snapshot)
        else:
            state.begin_native_turn("s", binding="b", turn_id="next", message="continue")
    assert [path.read_bytes() for path in paths] == originals
    assert list(store.directory.glob("approval-*.json")) == [paths[1]]
    if not frozen:
        def fail_commit(target, raw):
            if target == paths[0]:
                raise PermissionError("native snapshot is read-only")
            normal_write(target, raw)

        monkeypatch.setattr(store, "_write_atomic", fail_commit)
        with pytest.raises(PermissionError, match="native snapshot"):
            state.freeze_native_tool_block_ids("s", binding="b", block_ids=["core"])
        assert state.native_conversation("s", binding="b") == snapshot
        assert paths[0].read_bytes() == originals[0]
        monkeypatch.setattr(store, "_write_atomic", normal_write)
        assert state.freeze_native_tool_block_ids("s", binding="b", block_ids=["core"]) == ["core"]
        saved = state.native_conversation("s", binding="b")
        assert "compactionRecovery" not in saved
        assert store.load("s", "b")["native"] == saved
        assert state.native_recoveries("s", binding="b") == bodies
        assert calls == bodies


@pytest.mark.parametrize("invalid", ["summary", "locator"])
def test_legacy_read_preserves_admission_errors_before_failed_migration(legacy_inline_store, monkeypatch, invalid):
    state, store, ref, bodies, paths = legacy_inline_store
    payload = json.loads(paths[1].read_bytes())
    if invalid == "summary":
        payload["native"]["compactionRecovery"][1]["summary"] = "changed"
        error, message = ValueError, "summaryDigest"
    else:
        entry = {k: bodies[1][k] for k in ("sourceDigest", "summaryDigest", "summarySource")}
        payload["native"]["compactionRecoveryIndex"] = [{**entry, "sourceEntryCount": 2, "blobDigest": "../invalid"}]
        error, message = OSError, "blob address"
    paths[1].write_text(json.dumps(payload), encoding="utf-8")

    def fail_derived(target, raw):
        assert "-recovery-" in target.name
        raise PermissionError("cannot write derived file")

    monkeypatch.setattr(store, "_write_atomic", fail_derived)
    with pytest.raises(error, match=message):
        state.frozen_native_conversation(ref)
    with pytest.raises(ValueError, match="session is invalid"):
        state.frozen_native_conversation({**ref, "sessionId": "other"})


def test_partial_inline_migration_preserves_existing_cold_locators(legacy_inline_store, monkeypatch):
    from agent_runtime_native_turn import NativeRuntimeTurn
    from agent_runtime_session_state import native_handoff_message_sources

    state, store, _, bodies, paths = legacy_inline_store
    cold = recovery_record("already cold")
    snapshot = json.loads(paths[0].read_bytes())
    cold_entry, existing_inline = store.prepare_snapshot("s", {
        "compactionRecovery": [cold, bodies[0]],
    })["compactionRecoveryIndex"]
    existing_inline["blobDigest"] = "a" * 64
    original_index = [cold_entry, existing_inline]
    snapshot["native"]["compactionRecoveryIndex"] = original_index
    paths[0].write_text(json.dumps(snapshot), encoding="utf-8")
    original_bytes = paths[0].read_bytes()

    def fail_derived(target, raw):
        assert target == recovery_path(store.directory, "s", existing_inline)
        raise PermissionError("cannot migrate legacy locator")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_write_atomic", fail_derived)
        mixed = state.native_conversation("s", binding="b")
        assert mixed["compactionRecoveryIndex"] == original_index
        index = state.native_recovery_index("s", binding="b")
        assert index[:2] == original_index
        assert state.native_recoveries("s", binding="b") == [cold, *bodies]
        assert paths[0].read_bytes() == original_bytes
        sources = native_handoff_message_sources(mixed)
        turn = NativeRuntimeTurn(state, None, "s", "t", "b", "", [], None, None, None, compaction_only=True)
        view = turn.handoff_snapshot(mixed)
        assert view["compactionRecovery"] == [cold, *bodies]
        assert native_handoff_message_sources(view) == sources
        def unexpected_read(*args):
            pytest.fail("already hydrated handoff attempted a cold read")
        patch.setattr(store, "read_recovery", unexpected_read)
        assert turn.handoff_snapshot(view) == view
    state.freeze_native_tool_block_ids("s", binding="b", block_ids=["core"])
    saved = state.native_conversation("s", binding="b")
    assert "compactionRecovery" not in saved
    assert saved["compactionRecoveryIndex"] == index
    assert store.read_recovery("s", "b", existing_inline) == bodies[0]
    assert native_handoff_message_sources(saved) == sources


def test_normal_save_does_not_read_cold_recovery_blob(tmp_path, monkeypatch):
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    state.begin_native_turn("s", binding="b", turn_id="t2", message="continue")
    recovery = recovery_record("cold")
    state.replace_native_compacted_history(
        "s", binding="b", expected_snapshot=state.native_conversation("s", binding="b"),
        summary="cold summary", recovery=recovery,
    )
    restarted = owner(tmp_path)
    store = restarted._ports.native_history_store
    def unexpected_read(*_args, **_kwargs):
        raise AssertionError("normal native save read a cold recovery blob")
    monkeypatch.setattr(store, "read_recovery", unexpected_read)
    restarted.begin_native_turn("s", binding="b", turn_id="next", message="continue")


def test_old_approval_recovery_merges_into_current_locator_after_session_advances(tmp_path):
    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    recovery = recovery_record("authoritative")
    state.add_native_recoveries("s", binding="b", recoveries=[recovery])
    current = state.native_conversation("s", binding="b")
    entry, = current["compactionRecoveryIndex"]
    store = state._ports.native_history_store
    stale = {**entry, "sourceEntryCount": 1, "blobDigest": "f" * 64}
    ref = store.save_approval("old", "s", {**current, "compactionRecoveryIndex": [stale]}, {})
    facts = [{"path": "Assets/Accessory.prefab"}]
    state.restore_native_conversation("s", binding="b", snapshot={
        **current, "compactionRecoveryIndex": [{**entry, "packageInventoryFacts": facts}],
    })
    state.begin_native_turn("s", binding="b", turn_id="next", message="later instruction")

    restored = state.restore_native_conversation("s", binding="b", snapshot=store.load_approval(ref)["native"])
    assert restored["compactionRecoveryIndex"] == [{**entry, "packageInventoryFacts": facts}]
    assert restored["messages"][-1]["content"] == "later instruction"
    assert state.native_read_recovery("s", binding="b", entry=stale) == recovery
    assert state.native_read_recovery("s", binding="other", entry=entry) is None


def test_recovery_normalized_once_at_runtime_and_legacy_store_intake(tmp_path, monkeypatch):
    from backend.sessions import history_format

    state = owner(tmp_path)
    state.begin_native_turn("s", binding="b", turn_id="t", message="inspect")
    recovery = recovery_record("once")
    original = history_format.normalize_compaction_recovery
    calls = []

    def normalize(value):
        calls.append(value)
        return original(value)

    monkeypatch.setattr(history_format, "normalize_compaction_recovery", normalize)
    state.add_native_recoveries("s", binding="b", recoveries=[recovery])
    hot = state.native_conversation("s", binding="b")
    assert "compactionRecovery" not in hot
    assert len(hot["compactionRecoveryIndex"]) == 1
    state.begin_native_turn("s", binding="b", turn_id="t2", message="continue")
    assert calls == [recovery]

    store = state._ports.native_history_store
    inline = {**hot, "compactionRecovery": [recovery]}
    store.save("direct", inline, {})
    assert calls == [recovery] * 2
    store._path("legacy", "b").write_text(json.dumps({
        "version": 1, "sessionId": "legacy", "native": inline, "selections": {},
    }), encoding="utf-8")
    assert "compactionRecovery" not in owner(tmp_path).native_conversation("legacy", binding="b")
    assert calls == [recovery] * 3
    with pytest.raises(ValueError):
        store.save("invalid", {**hot, "compactionRecovery": [{**recovery, "summary": "changed"}]}, {})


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
    from tests.test_native_runtime_gateway import setup_gateway, run, call, finish
    first, first_model, invoked = setup_gateway(tmp_path, [
        call("read-1", "vrcforge_read_text_file", {"path": "a.txt"}), finish])
    run(first, tmp_path)
    assert len(invoked) == 1
    # Bind exactly as the gateway does; provider metadata is scoped to the turn.
    with first.turns.runtime_planner.turn_scope.bind({}):
        binding = first.turns.runtime_planner.turn_scope.native_conversation_binding(str(tmp_path))
    saved = first.runtime_sessions.native_conversation("native-session", binding=binding)
    restarted, resumed_model, resumed_invoked = setup_gateway(tmp_path, [
        {"role": "assistant", "content": "continued"}])
    run(restarted, tmp_path, message="Continue", clientTurnId="second-turn",
        history=[{"role": "agent", "text": "UI-only summary must not replace tool history"}])
    sent = resumed_model.requests[0]
    persisted = saved["messages"]
    first_wire_prefix = first_model.requests[-1]["messages"][:-1]
    assert sent["messages"][:len(first_wire_prefix)] == first_wire_prefix
    tail_projected = [{key: value for key, value in row.items() if key not in {"runtimeInputSource", "messageId"}}
                      for row in persisted[len(first_wire_prefix):]]
    assert sent["messages"][len(first_wire_prefix):len(persisted)] == tail_projected
    assert sent["messages"][len(persisted)] == {"role": "user", "content": "Continue"}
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
