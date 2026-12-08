from __future__ import annotations
from backend.compaction.storage import recovery_path

import json
from pathlib import Path

import pytest

from tests.test_native_runtime_gateway import call, finish, setup_gateway

from backend.tools.contracts import AgentGatewayError


def _project(root: Path) -> Path:
    project = root / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1\n", encoding="utf-8"
    )
    return project


def _setup_write(project: Path, replies: list[object]):
    gateway, model, _ = setup_gateway(project, replies)
    handler_calls: list[dict[str, object]] = []

    def handler(arguments: dict[str, object]) -> dict[str, object]:
        handler_calls.append(dict(arguments))
        path = Path(str(arguments["path"]))
        path.write_text(str(arguments["content"]), encoding="utf-8")
        return {
            "ok": True,
            "status": "done",
            "path": arguments["path"],
            "persistenceState": "persisted",
            "persistedReadback": True,
            "readback": {"text": path.read_text(encoding="utf-8")},
        }

    gateway.register_tool(
        "fixture_write",
        "When to use: write one fixture file. When NOT to use: read or inspect only.",
        "write",
        handler,
        write=True,
    )
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}
    gateway.approval_transactions.register_write_handler(
        "fixture_write", "Write one fixture file.", "high", handler
    )
    return gateway, model, handler_calls, project


def _write_replies(project: Path) -> list[object]:
    return [
        call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call(
            "write",
            "fixture_write",
            {"projectRoot": str(project), "path": str(project / "Assets" / "out.txt"), "content": "hello"},
        ),
    ]


def test_native_pending_write_approval_apply_resume_readback_and_final_evidence(tmp_path: Path) -> None:
    project = _project(tmp_path)
    # Build the fixture once, then use the same native provider sequence for
    # the live gateway call and its approval continuation.
    gateway, model, handler_calls, _ = _setup_write(
        project,
        [
            *_write_replies(project),
            finish,
        ],
    )

    first = gateway.turns.run_turn(
        {
            "message": "write fixture",
            "sessionId": "native-approval-session",
            "clientTurnId": "native-approval-turn",
            "projectRoot": str(project),
            "maxAgenticTurns": 5,
        }
    )
    approval_id = next(iter(gateway._approvals))
    approval = gateway._approvals[approval_id]
    assert first["write"]["status"] == "awaiting_approval"
    assert approval["status"] == "pending"
    native = gateway._runtime_session_state._native_conversations["native-approval-session"]
    assert "_nativeConversation" not in approval["taskContext"]
    assert native["messages"][-1]["tool_calls"][0]["id"] == "write"
    assert handler_calls == []

    gateway.approval_transactions.approve(approval_id)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done"
    assert applied["readback"] == {"text": "hello"}
    assert applied["result"]["persistedReadback"] is True
    assert applied["result"]["readback"] == {"text": "hello"}
    assert len(handler_calls) == 1

    resumed = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
    assert resumed is not None
    assert resumed["plan"]["nextStep"] == "done"
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    assert [item["tool_call_id"] for item in snapshot["messages"] if item.get("role") == "tool"] == [
        "phase", "write", "final"
    ]
    write_results = [
        item for item in snapshot["messages"]
        if item.get("role") == "tool" and item.get("tool_call_id") == "write"
    ]
    assert len(write_results) == 1
    observations = json.loads(write_results[0]["content"])["observations"]
    assert len(observations) == 1
    assert "checkpointId=" + applied["checkpoint"]["id"] in observations[0]["observation"]
    assert '"readback":{"text":"hello"}' in observations[0]["observation"]
    assert len(handler_calls) == 1
    assert len(model.requests) == 3


@pytest.mark.parametrize("commit_recovers", [False, True])
def test_inline_frozen_approval_is_admitted_once_through_resume(tmp_path, monkeypatch, commit_recovers):
    from backend.sessions import history_format
    from backend.sessions.history_format import recovery_identity
    from tests.test_native_history_storage import recovery_record

    project = _project(tmp_path)
    gateway, model, writes, _ = _setup_write(project, [*_write_replies(project), finish])
    session = "legacy-frozen"
    first = gateway.turns.run_turn({
        "message": "write fixture", "sessionId": session, "clientTurnId": "original",
        "projectRoot": str(project), "maxAgenticTurns": 5,
    })
    approval_id = first["approval_id"]
    approval = gateway._approvals[approval_id]
    gateway.approval_transactions.approve(approval_id)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done" and len(writes) == 1

    state = gateway.runtime_sessions
    store = state._ports.native_history_store
    frozen_path, = store.directory.glob("approval-*.json")
    frozen = json.loads(frozen_path.read_bytes())
    recovery = recovery_record("frozen approval")
    frozen["native"]["compactionRecovery"] = [recovery]
    frozen_bytes = json.dumps(frozen).encode()
    frozen_path.write_bytes(frozen_bytes)
    binding = frozen["native"]["binding"]
    before = state.native_conversation(session, binding=binding)
    durable_path = store._path(session, binding)
    durable_before = durable_path.read_bytes()
    target = recovery_path(store.directory, session, recovery)
    write_atomic = store._write_atomic
    attempts = 0

    def write(path, data):
        nonlocal attempts
        if path == target:
            attempts += 1
            if attempts == 1 or not commit_recovers:
                raise PermissionError("recovery file is read-only")
        return write_atomic(path, data)

    normalize = history_format.normalize_compaction_recovery
    identity = recovery_identity(recovery)
    admissions = 0

    def count(value):
        nonlocal admissions
        if recovery_identity(value) == identity:
            admissions += 1
        return normalize(value)

    monkeypatch.setattr(store, "_write_atomic", write)
    monkeypatch.setattr(history_format, "normalize_compaction_recovery", count)
    if commit_recovers:
        resumed = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
        assert resumed["plan"]["nextStep"] == "done"
        saved = state.native_conversation(session, binding=binding)
        assert saved == store.load(session, binding)["native"]
        assert "compactionRecovery" not in saved
        entry, = saved["compactionRecoveryIndex"]
        assert store.read_recovery(session, binding, entry) == recovery
        assert sum(m.get("tool_call_id") == "write" for m in saved["messages"]) == 1
    else:
        with pytest.raises(PermissionError, match="recovery file is read-only"):
            gateway.continuations.resume_runtime_task_after_approval(approval, applied)
        assert not target.exists()
        assert state.native_conversation(session, binding=binding) == before
        assert durable_path.read_bytes() == durable_before
        assert len(model.requests) == 2
    assert frozen_path.read_bytes() == frozen_bytes and len(writes) == 1
    assert attempts == 2
    assert admissions == 1


def test_large_native_pending_approval_uses_durable_history_reference(tmp_path: Path) -> None:
    project = _project(tmp_path)
    gateway, _model, handler_calls, _ = _setup_write(
        project, [*_write_replies(project), finish]
    )
    initial_history = [
        {"role": "assistant", "content": "history-" + ("x" * 50_000)}
        for _ in range(92)
    ]
    first = gateway.turns.run_turn(
        {
            "message": "write fixture",
            "sessionId": "native-large-approval-session",
            "clientTurnId": "native-large-approval-turn",
            "projectRoot": str(project),
            "maxAgenticTurns": 5,
            "history": initial_history,
        }
    )
    approval_id = first["approval_id"]
    approval = gateway._approvals[approval_id]
    context = approval["taskContext"]
    native_ref = context["_nativeConversationRef"]
    assert "_nativeConversation" not in context

    persisted = json.loads(
        (project / "audit" / "pending-approvals.json").read_text(encoding="utf-8")
    )
    persisted_context = persisted["approvals"][0]["taskContext"]
    assert "_nativeConversation" not in persisted_context
    assert persisted_context["_nativeConversationRef"] == {
        "schema": "vrcforge.native-history-ref.v1",
        "approvalId": approval_id,
        "sessionId": "native-large-approval-session",
        "binding": native_ref["binding"],
    }

    restarted, _resumed_model, restarted_calls, _ = _setup_write(project, [finish])
    restored = restarted._approvals[approval_id]
    assert "_nativeConversation" not in restored["taskContext"]
    restarted.approval_transactions.approve(approval_id)
    applied = restarted.approval_transactions.apply_approved({"approval_id": approval_id})
    resumed = restarted.continuations.resume_runtime_task_after_approval(restored, applied)
    assert resumed is not None and resumed["plan"]["nextStep"] == "done"
    assert len(handler_calls) == 0 and len(restarted_calls) == 1


def test_native_revision_preserves_same_call_rejection_without_reexecuting_handler(tmp_path: Path) -> None:
    project = _project(tmp_path)
    gateway, _model, handler_calls, _ = _setup_write(
        project,
        [
            *_write_replies(project),
            {"role": "assistant", "content": "The proposed write was rejected."},
        ],
    )
    gateway.turns.run_turn(
        {
            "message": "write fixture",
            "sessionId": "native-revision-session",
            "clientTurnId": "native-revision-turn",
            "projectRoot": str(project),
            "maxAgenticTurns": 5,
        }
    )
    approval_id = next(iter(gateway._approvals))
    approval = gateway._approvals[approval_id]
    revision = gateway.approval_transactions.request_approval_revision(
        approval_id, reason="Use a different target."
    )
    resumed = gateway.continuations.resume_runtime_task_after_approval(
        approval, revision, revision_requested=True
    )

    assert revision["ok"] is True
    assert revision["approval"]["status"] == "revision_requested"
    assert resumed is not None
    assert handler_calls == []
    snapshot = next(iter(gateway._runtime_session_state._native_conversations.values()))
    assert not gateway._runtime_session_state._native_pending(snapshot)
    assert snapshot["messages"][-1] == {
        "role": "assistant",
        "content": "The proposed write was rejected.",
    }
    assert [item["tool_call_id"] for item in snapshot["messages"] if item.get("role") == "tool"] == [
        "phase", "write"
    ]


def test_native_approval_freeze_isolated_from_later_same_session_history(tmp_path: Path) -> None:
    project = _project(tmp_path)
    original, _model, _calls, _ = _setup_write(project, _write_replies(project))
    initial = original.turns.run_turn({
        "message": "write fixture", "sessionId": "native-freeze-session",
        "clientTurnId": "before-freeze", "projectRoot": str(project), "maxAgenticTurns": 5,
    })
    approval_id = initial["approval_id"]
    saved = original._runtime_session_state._native_conversations["native-freeze-session"]
    later = {**saved, "messages": [*saved["messages"], {"role": "user", "content": "later same SID"}]}
    with original.runtime_sessions.shared_state_lock:
        original.runtime_sessions._save_native("native-freeze-session", later)

    restarted, resumed_model, calls, _ = _setup_write(project, [finish])
    restored = restarted._approvals[approval_id]
    restarted.approval_transactions.approve(approval_id)
    applied = restarted.approval_transactions.apply_approved({"approval_id": approval_id})
    with pytest.raises(AgentGatewayError, match="already been settled|earlier user turn|pending"):
        restarted.continuations.resume_runtime_task_after_approval(restored, applied)
    assert len(calls) == 1
    assert resumed_model.requests == []
    native_files = list((project / "audit" / "native-history").glob("*.json"))
    assert any("later same SID" in path.read_text(encoding="utf-8") for path in native_files)


def test_native_pending_restart_approve_executes_once_and_resumes_from_durable_snapshot(tmp_path: Path) -> None:
    project = _project(tmp_path)
    original, original_model, original_calls, _ = _setup_write(project, _write_replies(project))
    initial = original.turns.run_turn({
        "message": "write fixture",
        "sessionId": "native-restart-success",
        "clientTurnId": "before-restart",
        "projectRoot": str(project),
        "maxAgenticTurns": 5,
    })
    approval_id = initial["approval_id"]
    assert initial["write"]["status"] == "awaiting_approval"
    assert original_calls == []
    saved = original._runtime_session_state._native_conversations["native-restart-success"]

    # Recreate all runtime owners against the same files, without copying any
    # conversation, approval or task state from the original gateway.
    restarted, resumed_model, restarted_calls, _ = _setup_write(project, [finish])
    assert restarted.runtime_sessions._native_conversations == {}
    restored = restarted._approvals[approval_id]
    assert restored["status"] == "pending"
    assert "_nativeConversation" not in restored["taskContext"]
    assert restored["taskContext"]["_nativeConversationRef"]["binding"] == saved["binding"]
    assert restarted_calls == []
    assert "private-fixture-replay" not in json.dumps(restarted.approval_transactions.list_approvals())

    restarted.approval_transactions.approve(approval_id)
    applied = restarted.approval_transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done"
    assert applied["result"]["persistedReadback"] is True
    assert applied["result"]["readback"] == {"text": "hello"}
    assert len(restarted_calls) == 1 and original_calls == []

    resumed = restarted.continuations.resume_runtime_task_after_approval(restored, applied)
    assert resumed is not None and resumed["plan"]["nextStep"] == "done"
    assert len(original_model.requests) == 2
    assert len(resumed_model.requests) == 1
    messages = resumed_model.requests[0]["messages"]
    persisted_prefix = [
        {key: value for key, value in item.items() if key != "runtimeInputSource"}
        for item in saved["messages"]
    ]
    assert persisted_prefix[0]["role"] == "user"
    assert saved["messages"][0]["runtimeInputSource"] == "runtime"
    persisted_prefix[0].update(role="system", runtimeTurnTrigger=True)
    assert messages[:len(persisted_prefix)] == persisted_prefix
    write_receipts = [item for item in messages if item.get("tool_call_id") == "write"]
    assert len(write_receipts) == 1
    result = json.loads(write_receipts[0]["content"])
    assert result["status"] == "completed"
    assert result["actionId"] == restored["taskContext"]["requestedActionId"]
    assert any(item.get("actionId") == result["actionId"] and item["outcome"]["status"] == "done"
               for item in result["observations"])

    snapshot = restarted.runtime_sessions.native_conversation("native-restart-success", binding=saved["binding"])
    assert not restarted.runtime_sessions._native_pending(snapshot)
    assert [item["tool_call_id"] for item in snapshot["messages"] if item.get("role") == "tool"] == [
        "phase", "write", "final"
    ]
    assert "private-fixture-replay" not in json.dumps(resumed)
    # Repeated delivery of the same terminal approval cannot execute or sample again.
    assert restarted.continuations.resume_runtime_task_after_approval(restored, applied) is None
    assert (project / "Assets" / "out.txt").read_bytes() == b"hello"
    assert len(restarted_calls) == 1 and len(resumed_model.requests) == 1

def test_native_auto_approved_write_returns_its_checkpoint_inline(tmp_path: Path) -> None:
    from tests.test_native_permission_modes import _set_mode

    project = _project(tmp_path)
    gateway, _model, writes, _ = _setup_write(project, [*_write_replies(project), finish])
    _set_mode(gateway, "roslyn_full_auto")
    result = gateway.turns.run_turn({
        "message": "write fixture",
        "sessionId": "native-auto-checkpoint",
        "clientTurnId": "auto-checkpoint-turn",
        "projectRoot": str(project),
    })
    assert result["plan"]["nextStep"] == "done"
    assert len(writes) == 1
    approval = next(iter(gateway._approvals.values()))
    assert approval["status"] == "applied"
    snapshot = next(iter(gateway.runtime_sessions._native_conversations.values()))
    reply = next(m for m in snapshot["messages"] if m.get("tool_call_id") == "write")
    outcome = json.loads(reply["content"])["observations"][0]["outcome"]
    assert outcome["status"] == "done"
    assert outcome["persistenceState"] == "persisted"
    checkpoints = gateway.checkpoint_recovery.list_checkpoints({"projectRoot": str(project)})
    assert approval["checkpoint"]["id"] in {item["id"] for item in checkpoints["checkpoints"]}
