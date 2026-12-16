"""Regression tests for de-O(N^2) native state batching, CoW safety, and incremental helpers."""
from __future__ import annotations

import copy
import json
import threading
from pathlib import Path
from typing import Any

import pytest

import agent_native_handoff_blocks as handoff_blocks
from agent_native_history_store import NativeHistoryStore
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import (
    NATIVE_RUNTIME_CONTEXT_PREFIX,
    NATIVE_RUNTIME_STATE_PREFIX,
    AgentRuntimeSessionState,
    AgentRuntimeSessionStatePorts,
)
from backend.approval.checkpoint_timing import StatCachedApplyRecoveryReader
from backend.approval.recovery_values import APPLY_RECOVERY_SCHEMA
from backend.context.native import retained_tool_definitions
from backend.sessions.history_format import NATIVE_TRANSACTION_PREFIX


def _state(tmp_path: Path) -> tuple[AgentRuntimeSessionState, NativeHistoryStore]:
    store = NativeHistoryStore(tmp_path)
    return AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), store)), store


def _count_saves(store: NativeHistoryStore, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    calls: list[tuple[str, dict[str, Any]]] = []
    real_save = store.save

    def _spy_save(session_id: str, native: dict[str, Any], selections: dict[str, Any]):
        calls.append((session_id, copy.deepcopy(native)))
        return real_save(session_id, native, selections)

    monkeypatch.setattr(store, "save", _spy_save)
    return calls


def _turn(state: AgentRuntimeSessionState, *, turn_id: str = "t1", loop_state: list[dict[str, Any]] | None = None) -> NativeRuntimeTurn:
    return NativeRuntimeTurn(
        state,
        lambda item, **_kw: dict(item),
        "s1",
        turn_id,
        "b1",
        "inspect project",
        loop_state if loop_state is not None else [],
        None,
        None,
        None,
    )


def _tool_call(call_id: str, name: str = "vrcforge_read", args: str = "{}") -> dict[str, Any]:
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": args}}


def test_admit_settle_order_and_dispatch_minimize_store_saves_and_preserve_crash_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, store = _state(tmp_path)
    saves = _count_saves(store, monkeypatch)
    turn = _turn(state, turn_id="t1")
    assert len(saves) == 1  # begin_native_turn

    # admit() with tool_calls merges assistant append + empty activeDispatchCallId into 1 save.
    saves.clear()
    turn.admit({"role": "assistant", "tool_calls": [_tool_call("c1"), _tool_call("c2")]})
    assert len(saves) == 1
    assert state.native_conversation("s1", binding="b1")["activeDispatchCallId"] == ""

    # Crash recovery from persisted state still classifies unstarted calls as not_executed.
    fresh_state = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(threading.RLock(), NativeHistoryStore(tmp_path)))
    recovered = fresh_state.begin_native_turn("s1", binding="b1", turn_id="t2", message="resume")
    statuses = {
        m["tool_call_id"]: json.loads(m["content"])["status"]
        for m in recovered["messages"]
        if m["role"] == "tool"
    }
    assert statuses == {"c1": "not_executed", "c2": "not_executed"}

    # _settle_unexecuted with 4 queued calls uses 1 batched save.
    state2, store2 = _state(tmp_path / "batch")
    saves2 = _count_saves(store2, monkeypatch)
    turn2 = _turn(state2, turn_id="t1")
    turn2.admit({"role": "assistant", "tool_calls": [_tool_call(f"q{i}") for i in range(4)]})
    saves2.clear()
    turn2._settle_unexecuted("cancelled")
    assert len(saves2) == 1
    assert state2.native_pending_call_ids("s1", binding="b1") == set()

    # order_native_tools skips save when order is unchanged; saves once when changed.
    saves2.clear()
    first_order = state2.order_native_tools("s1", binding="b1", visible_names=["a", "b"])
    assert first_order == ["a", "b"]
    assert len(saves2) == 1
    saves2.clear()
    assert state2.order_native_tools("s1", binding="b1", visible_names=["a", "b"]) == ["a", "b"]
    assert len(saves2) == 0


def test_parallel_read_dispatch_skips_redundant_disk_save_and_preserves_legacy_key_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, store = _state(tmp_path)
    saves = _count_saves(store, monkeypatch)
    turn = _turn(state, turn_id="t1")
    turn.admit({"role": "assistant", "tool_calls": [_tool_call("p1"), _tool_call("p2")]})
    turn.mark_parallel_reads(["p1", "p2"])

    saves.clear()
    # Dispatching p1 (which is in activeParallelReadIds) skips disk save when persist=False.
    receipt = turn.next_receipt()
    assert receipt["tool_calls"][0]["id"] == "p1"
    assert len(saves) == 0
    assert state.native_conversation("s1", binding="b1")["activeDispatchCallId"] == "p1"

    # Explicit no-op mark_native_dispatch when activeDispatchCallId already matches skips save.
    state.mark_native_dispatch("s1", binding="b1", call_id="p1")
    assert len(saves) == 0

    # If a snapshot lacks activeDispatchCallId key (legacy form), marking "" must persist the key.
    snap = state.native_conversation("s1", binding="b1")
    assert snap is not None
    del snap["activeDispatchCallId"]  # simulate legacy in-memory snapshot without the key
    state.mark_native_dispatch("s1", binding="b1", call_id="")
    assert len(saves) == 1
    assert "activeDispatchCallId" in saves[0][1]


def test_deferred_selection_flush_batches_with_snapshot_save_and_survives_save_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, store = _state(tmp_path)
    saves = _count_saves(store, monkeypatch)
    turn = _turn(state, turn_id="t1")
    turn.admit({"role": "assistant", "tool_calls": [_tool_call("s_call")]})

    # Unchanged selection emits 0 saves.
    state.load_internal_tool_block_selected("s1", "avatar", ["read_menu"])
    saves.clear()
    state.load_internal_tool_block_selected("s1", "avatar", ["read_menu"])
    assert len(saves) == 0

    # Inside defer_native_selection_flush, selection change + settle_native_calls merges into 1 save.
    saves.clear()
    with state.defer_native_selection_flush("s1"):
        state.load_internal_tool_block_selected("s1", "materials", ["mat_inspect"])
        assert len(saves) == 0
        state.settle_native_calls("s1", binding="b1", results={"s_call": '{"ok":true}'})
        assert len(saves) == 1
    assert len(saves) == 1  # No extra flush needed on context exit.

    # Dirty selection with no intervening snapshot save flushes on context exit, and keeps dirty flag if save raises.
    saves.clear()
    fail_once = [True]
    orig_save = store.save

    def _flaky_save(sid, native, selections):
        if fail_once[0]:
            fail_once[0] = False
            raise PermissionError("disk locked")
        return orig_save(sid, native, selections)

    monkeypatch.setattr(store, "save", _flaky_save)
    with pytest.raises(PermissionError, match="disk locked"):
        with state.defer_native_selection_flush("s1"):
            state.load_internal_tool_block_selected("s1", "scene", ["scene_inspect"])
    assert "s1" in state._dirty_native_selections  # noqa: SLF001
    state.flush_native_selection("s1")
    assert "s1" not in state._dirty_native_selections  # noqa: SLF001


def test_cow_mutations_leave_live_snapshot_untouched_when_save_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    state, store = _state(tmp_path)
    state.begin_native_turn("s1", binding="b1", turn_id="t1", message="hi")
    before_no_pending = copy.deepcopy(state.native_conversation("s1", binding="b1"))

    real_save = store.save
    fail_save = lambda *_a, **_k: (_ for _ in ()).throw(PermissionError("readonly"))
    monkeypatch.setattr(store, "save", fail_save)
    runtime_state_msg = {
        "role": "system",
        "content": (
            NATIVE_RUNTIME_STATE_PREFIX
            + json.dumps({
                "exposureLayer": "planning",
                "projectContextActive": False,
                "allowedRuntimeActions": [],
                "availableToolNames": [],
            })
        ),
    }
    with pytest.raises(PermissionError, match="readonly"):
        state.append_native_runtime_state("s1", binding="b1", message=runtime_state_msg)
    assert state.native_conversation("s1", binding="b1") == before_no_pending

    monkeypatch.setattr(store, "save", real_save)
    state.append_native_assistant("s1", binding="b1", message={"role": "assistant", "tool_calls": [_tool_call("k1")]})
    before = copy.deepcopy(state.native_conversation("s1", binding="b1"))

    monkeypatch.setattr(store, "save", fail_save)
    for fn in (
        lambda: state.settle_native_calls("s1", binding="b1", results={"k1": '{"ok":true}'}),
        lambda: state.mark_native_dispatch("s1", binding="b1", call_id="k1"),
    ):
        with pytest.raises(PermissionError, match="readonly"):
            fn()
        assert state.native_conversation("s1", binding="b1") == before


def test_incremental_refresh_handoff_transactions_and_retained_tool_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No transaction keys -> O(1) early exit without scanning messages.
    no_tx_snapshot = {
        "handoffArchive": {"other:1": {"text": "keep"}},
        "messages": [{"handoffOmittedCallId": "never-read"}],
    }
    handoff_blocks.refresh_handoff_transactions(no_tx_snapshot)
    assert no_tx_snapshot["handoffArchive"] == {"other:1": {"text": "keep"}}

    # Selective refresh updates only matching settled_call_ids and copy-on-writes handoffArchive.
    tx1_id = handoff_blocks._identity("transaction", "a1")  # noqa: SLF001
    tx2_id = handoff_blocks._identity("transaction", "b1")  # noqa: SLF001
    orig_archive = {
        tx1_id: {"text": "old-1"},
        tx2_id: {"text": "old-2"},
    }
    snapshot = {
        "handoffArchive": orig_archive,
        "messages": [
            {"role": "system", "content": NATIVE_TRANSACTION_PREFIX + "omitted", "handoffOmittedCallId": "a1"},
            {"role": "assistant", "tool_calls": [_tool_call("a1")]},
            {"role": "tool", "tool_call_id": "a1", "content": "res-a1"},
            {"role": "system", "content": NATIVE_TRANSACTION_PREFIX + "omitted", "handoffOmittedCallId": "b1"},
            {"role": "assistant", "tool_calls": [_tool_call("b1")]},
            {"role": "tool", "tool_call_id": "b1", "content": "res-b1"},
        ],
    }
    handoff_blocks.refresh_handoff_transactions(snapshot, settled_call_ids={"b1"})
    assert orig_archive[tx1_id]["text"] == "old-1"
    assert orig_archive[tx2_id]["text"] == "old-2"
    assert snapshot["handoffArchive"] is not orig_archive
    assert snapshot["handoffArchive"][tx1_id]["text"] == "old-1"
    assert "res-b1" in snapshot["handoffArchive"][tx2_id]["text"]

    # retained_tool_definitions fast-skip matches normal tool messages, deltas, and full resets.
    tool_loaded = {
        "role": "tool",
        "tool_call_id": "t1",
        "content": json.dumps({
            "observations": [{
                "loadedToolDefinitions": [
                    {"name": "alpha", "description": "A"},
                    {"name": "beta", "description": "B"},
                ],
            }],
        }),
    }
    host_delta = {
        "role": "system",
        "runtimeObservation": True,
        "content": NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({
            "loadedToolDefinitionsMode": "delta",
            "loadedToolDefinitions": [{"name": "gamma", "description": "G"}],
        }),
    }
    host_reset = {
        "role": "system",
        "runtimeObservation": True,
        "content": NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps({
            "loadedToolDefinitions": [{"name": "alpha", "description": "A2"}],
        }),
    }
    ignored_tool = {"role": "tool", "tool_call_id": "t0", "content": json.dumps({"ok": True, "observations": [{"data": 1}]})}
    assert retained_tool_definitions([ignored_tool, tool_loaded, host_delta]) == {
        "alpha": {"name": "alpha", "description": "A"},
        "beta": {"name": "beta", "description": "B"},
        "gamma": {"name": "gamma", "description": "G"},
    }
    assert retained_tool_definitions([ignored_tool, tool_loaded, host_delta, host_reset]) == {
        "alpha": {"name": "alpha", "description": "A2"},
    }


def test_stat_cached_apply_recovery_reader_skips_unchanged_and_refreshes_on_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_path = tmp_path / "apply-recoveries.jsonl"
    entry1 = {"schema": APPLY_RECOVERY_SCHEMA, "id": "rec-1", "status": "needs_recovery"}
    entry2 = {"schema": APPLY_RECOVERY_SCHEMA, "id": "rec-2", "status": "resolved"}
    log_path.write_text(json.dumps(entry1) + "\nbad-json-line\n", encoding="utf-8")

    reader = StatCachedApplyRecoveryReader()
    bad_calls: list[int] = []
    first = list(reader.iter_entries(log_path, schema=APPLY_RECOVERY_SCHEMA, on_bad_line=lambda: bad_calls.append(1)))
    assert first == [entry1]
    assert len(bad_calls) == 1

    # With unchanged stat, iter_entries must not reopen the file.
    real_open = Path.open
    open_calls: list[Path] = []

    def _spy_open(self: Path, *args: Any, **kwargs: Any):
        open_calls.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _spy_open)
    bad_calls.clear()
    second = list(reader.iter_entries(log_path, schema=APPLY_RECOVERY_SCHEMA, on_bad_line=lambda: bad_calls.append(1)))
    assert second == [entry1]
    assert len(bad_calls) == 1
    assert open_calls == []

    # Mutate returned dict to prove cached entries yield fresh copies.
    second[0]["status"] = "mutated"
    third = list(reader.iter_entries(log_path, schema=APPLY_RECOVERY_SCHEMA))
    assert third == [entry1]

    # Append a new line -> stat changes -> file is reopened and new record returned.
    with real_open(log_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry2) + "\n")
    fourth = list(reader.iter_entries(log_path, schema=APPLY_RECOVERY_SCHEMA))
    assert fourth == [entry1, entry2]
    assert open_calls == [log_path]
