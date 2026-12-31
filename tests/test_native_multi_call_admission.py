"""Offline behavior contracts for multiple proposals with serial supervised writes.

No new batch API is assumed: a standard native assistant receipt carries calls.
Every proposal retains its ordinary per-call execution gates.
"""
import json

import pytest

from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


def _receipt(*items):
    receipt = dict(items[0])
    receipt["tool_calls"] = [entry for item in items for entry in item["tool_calls"]]
    return receipt


def test_two_independent_reads_share_one_model_response_and_keep_results_separate(tmp_path):
    receipt = _receipt(
        call("read-alpha", "vrcforge_read_text_file", {"path": "alpha.txt"}),
        call("read-beta", "vrcforge_read_text_file", {"path": "beta.txt"}),
    )
    gateway, model, invoked = setup_gateway(tmp_path, [receipt, finish])

    def read(arguments):
        invoked.append(arguments["path"])
        return {"text": "result-for-" + arguments["path"]}

    gateway._tools["vrcforge_read_text_file"].handler = read
    result = run(gateway, tmp_path, maxAgenticTurns=2)

    assert sorted(invoked) == ["alpha.txt", "beta.txt"], (
        "Both independent reads must execute from the same assistant receipt; "
        "the blanket parallel_calls_unsupported rejection is the regression."
    )
    # One response requests both reads; the next response is the final answer.
    # There must be no intermediate model call to admit the second read.
    assert len(model.requests) == 2
    history = model.requests[1]["messages"]
    tool_results = {item["tool_call_id"]: item for item in history if item["role"] == "tool"}
    assert set(tool_results) == {"read-alpha", "read-beta"}
    for call_id, own, sibling in (
        ("read-alpha", "alpha.txt", "beta.txt"),
        ("read-beta", "beta.txt", "alpha.txt"),
    ):
        content = tool_results[call_id]["content"]
        assert "result-for-" + own in content
        assert "result-for-" + sibling not in content, "Do not copy the entire batch result to every call ID"
        assert "parallel_calls_unsupported" not in content
        observations = json.loads(content)["observations"]
        assert len(observations) == 1
        assert observations[0]["outcome"]["status"] == "ok"
    assert result["plan"]["nextStep"] == "done"


@pytest.mark.parametrize("mode", ["approval", "auto"])
def test_six_known_writes_share_response_and_keep_serial_approval_boundaries(tmp_path, mode):
    project = str(tmp_path / "UnityProject")
    receipt = _receipt(*(call(f"toggle-{i}", "fixture_write", {"projectRoot": project, "value": i}) for i in range(6)))
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [receipt, finish])
    _set_mode(gateway, mode)
    if mode == "auto":
        gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "allow_auto"
    result = run(gateway, tmp_path, message="Apply the six known independent states", maxAgenticTurns=2)
    if mode == "approval":
        for index in range(6):
            assert len(invoked) == index, "Unapproved later calls must not execute"
            assert len(model.requests) == 1
            approval_id = result["approval_id"]
            approval = gateway._approvals[approval_id]
            gateway.approval_transactions.approve(approval_id)
            applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
            assert applied["status"] == "done"
            assert applied["approval"]["status"] == "applied"
            result = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
            assert result["resumedApprovalId"] == approval_id
            if index < 5:
                assert result["approval_id"] != approval_id
                assert gateway._approvals[result["approval_id"]]["status"] == "pending"
    assert [item["value"] for item in invoked] == list(range(6))
    assert len(model.requests) == 2
    results = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in results] == [f"toggle-{i}" for i in range(6)]
    assert all(len(json.loads(m["content"])["observations"]) == 1 for m in results)


def test_invalid_later_write_keeps_its_own_failure_and_prior_approved_result(tmp_path):
    project = str(tmp_path / "UnityProject")
    receipt = _receipt(call("valid", "fixture_write", {"projectRoot": project, "value": 1}),
                       call("invalid", "fixture_write", {"projectRoot": project, "value": 2}))
    receipt["tool_calls"][1]["function"]["arguments"] = "{invalid"
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [receipt, finish])
    _set_mode(gateway, "auto")
    gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "allow_auto"
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert [args["value"] for args in invoked] == [1]
    assert (tmp_path / "UnityProject" / "after.txt").read_text(encoding="utf-8") == "1"
    replies = {m["tool_call_id"]: json.loads(m["content"]) for m in model.requests[-1]["messages"] if m["role"] == "tool"}
    assert replies["valid"]["observations"][0]["outcome"]["status"] == "done"
    invalid, = replies["invalid"]["observations"]
    assert invalid["status"] == "not_executed" and invalid["toolRoutingStarted"] is False


@pytest.mark.parametrize("mode", ["approval", "auto"])
def test_failed_writes_keep_independent_approval_and_failure_receipts(tmp_path, mode):
    project = str(tmp_path / "UnityProject")
    receipt = _receipt(*(call(f"write-{i}", "fixture_write", {"projectRoot": project, "value": i}) for i in range(3)))
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [receipt, {"role":"assistant","content":"The write failed."}], handler_result={"ok":False,"error":"fixture failure"})
    _set_mode(gateway, mode)
    if mode == "auto":
        gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "allow_auto"
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    if mode == "approval":
        approval_id = result["approval_id"]
        approval = gateway._approvals[approval_id]
        assert approval["status"] == "pending" and not invoked
        gateway.approval_transactions.approve(approval_id)
        applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        assert applied["status"] == "unknown"
        result = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
        assert result and result["resumedApprovalId"] == approval_id
    assert [args["value"] for args in invoked] == ([0] if mode == "approval" else [0, 1, 2])
    from tests.test_native_runtime_continuations import _binding
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    assert not gateway.runtime_sessions._native_pending(snapshot)
    replies = {m["tool_call_id"]: json.loads(m["content"]) for m in snapshot["messages"] if m["role"] == "tool"}
    assert set(replies) == {"write-0", "write-1", "write-2"}
    for identity, reply in replies.items():
        if mode == "approval" and identity != "write-0":
            assert reply["status"] == "not_executed" and reply["next"]
            continue
        observation, = reply["observations"]
        assert observation["outcome"]["status"] == "unknown"
        assert "fixture failure" in str(observation)


def test_single_write_still_requires_the_existing_real_approval_owner(tmp_path):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        call("single-write", "fixture_write", {
            "projectRoot": str(tmp_path / "UnityProject"), "value": "one"
        })
    ])
    _set_mode(gateway, "approval")

    result = run(gateway, tmp_path, message="Write the fixture", maxAgenticTurns=2)

    assert len(model.requests) == 1
    assert result["write"]["status"] == "awaiting_approval"
    assert result["plan"]["nextStep"] == "needs_user_action"
    assert not invoked


@pytest.mark.parametrize("stateful_name,arguments", [
    ("vrcforge_load_internal_tool_block", {"block": "diagnostics_build/compile_logs", "tools": []}),
    ("vrcforge_ask_user", {"question": "Continue?"}),
])
def test_write_false_stateful_calls_remain_serial_not_parallel(tmp_path, stateful_name, arguments):
    receipt = _receipt(
        call("read-alpha", "vrcforge_read_text_file", {"path": "alpha.txt"}),
        call("stateful", stateful_name, arguments),
    )
    gateway, model, invoked = setup_gateway(tmp_path, [receipt, {
        "role": "assistant", "content": "The mixed receipt was not executed."
    }])
    state_changes = []
    def stateful(params):
        assert len(invoked) == 1, "The prior read must finish before state changes"
        state_changes.append(params)
        return {"ok": True}
    gateway.register_tool(
        stateful_name, "When to use: update runtime state. When NOT to use: as a pure read.",
        "plan/preview", stateful,
        write=False,
    )

    run(gateway, tmp_path, maxAgenticTurns=2)

    assert gateway._tools[stateful_name].write is False
    assert len(state_changes) == 1
    assert len(invoked) == 1
    assert len(model.requests) == 2


def test_mixed_read_write_read_resumes_only_pending_write_then_remaining_read(tmp_path):
    project = str(tmp_path / "UnityProject")
    receipt = _receipt(
        call("before", "vrcforge_read_text_file", {"path": "before.txt"}),
        call("write", "fixture_write", {"projectRoot": project, "value": "approved"}),
        call("after", "vrcforge_read_text_file", {"path": "after.txt"}),
    )
    gateway, model, writes = _write_gateway_for_mode(tmp_path, [receipt, finish])
    reads = []
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.",
                          "plan/preview", lambda args: reads.append(args["path"]) or {"text": args["path"]}, write=False)
    _set_mode(gateway, "approval")
    initial = run(gateway, tmp_path, message="Read, write once, then read", maxAgenticTurns=2)
    assert reads == ["before.txt"] and writes == []
    assert len(model.requests) == 1
    assert initial["write"]["status"] == "awaiting_approval"
    approval_id = initial["approval_id"]
    approval = gateway._approvals[approval_id]
    gateway.approval_transactions.approve(approval_id)
    applied = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done"
    resumed = gateway.continuations.resume_runtime_task_after_approval(approval, applied)
    assert reads == ["before.txt", "after.txt"]
    assert len(writes) == 1 and len(model.requests) == 2
    assert resumed["plan"]["nextStep"] == "done"
    results = {m["tool_call_id"]: json.loads(m["content"]) for m in model.requests[1]["messages"] if m["role"] == "tool"}
    assert set(results) == {"before", "write", "after"}
    assert "before.txt" in json.dumps(results["before"])
    assert "after.txt" not in json.dumps(results["before"])
    assert "after.txt" in json.dumps(results["after"])
    assert "approved" not in json.dumps(results["after"])


def test_stop_after_first_read_settles_remaining_call_without_dispatch(tmp_path):
    from tests.test_native_runtime_continuations import _binding
    receipt = _receipt(call("first", "vrcforge_read_text_file", {"path": "one"}),
                       call("later", "vrcforge_read_text_file", {"path": "two"}))
    gateway, model, reads = setup_gateway(tmp_path, [receipt])
    def read(args):
        reads.append(args["path"])
        gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return {"text": "first finished"}
    gateway._tools["vrcforge_read_text_file"].handler = read
    result = run(gateway, tmp_path)
    assert result["plan"]["nextStep"] == "cancelled"
    assert reads == ["one"] and len(model.requests) == 1
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    assert not gateway.runtime_sessions._native_pending(snapshot)
    later = next(m for m in snapshot["messages"] if m.get("tool_call_id") == "later")
    assert json.loads(later["content"])["status"] == "not_executed"


def test_loader_cannot_authorize_a_previously_unadvertised_same_receipt_call(tmp_path):
    receipt = _receipt(call("load", "vrcforge_load_internal_tool_block", {"tools": []}),
                       call("guess", "fixture_late_read", {}))
    gateway, model, _ = setup_gateway(tmp_path, [receipt, {"role": "assistant", "content": "Not completed"}])
    late = []
    def load(_args):
        gateway.register_tool("fixture_late_read", "When to use: read. When NOT to use: write.",
                              "plan/preview", lambda args: late.append(args) or {"ok": True}, write=False)
        return {"ok": True}
    gateway.register_tool("vrcforge_load_internal_tool_block", "When to use: load. When NOT to use: write.", "plan/preview", load, effect="session")
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert not late
    result = next(m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "guess")
    observation, = json.loads(result["content"])["observations"]
    assert observation["status"] == "not_executed" and observation["toolRoutingStarted"] is False
    assert observation["code"] == "planner_invalid_response"


def test_real_question_pauses_queue_until_answer(tmp_path):
    import threading
    receipt = _receipt(call("question", "vrcforge_ask_user", {"question": "Continue?"}),
                       call("after-question", "vrcforge_read_text_file", {"path": "after.txt"}))
    gateway, model, reads = setup_gateway(tmp_path, [receipt, finish])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
                          "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    completed = threading.Event()
    gateway.turns._runtime_turn_completed = lambda payload: completed.set()
    first = run(gateway, tmp_path, maxAgenticTurns=2)
    assert first["plan"]["nextStep"] == "needs_user_action"
    assert not reads and len(model.requests) == 1
    question = gateway.questions.list(session_id="native-session", project_root=str(tmp_path), include_answered=True)["questions"][0]
    try:
        gateway.questions.answer(question["questionId"], {"sessionId": "native-session", "projectRoot": str(tmp_path), "answer": "yes"})
        assert completed.wait(5)
    finally:
        assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert len(reads) == 1 and len(model.requests) == 2
    messages = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert {m["tool_call_id"] for m in messages} == {"question", "after-question"}
    question_result = next(m for m in messages if m["tool_call_id"] == "question")
    assert "fixture-body" not in question_result["content"]


def test_scope_denials_return_individual_read_failures_to_model(tmp_path):
    from tests.test_native_runtime_continuations import _binding
    receipt = _receipt(call("deny", "vrcforge_read_text_file", {"path": "one"}),
                       call("later", "vrcforge_read_text_file", {"path": "two"}))
    gateway, model, reads = setup_gateway(tmp_path, [receipt, {"role": "assistant", "content": "Both reads were denied."}])
    gateway._tools["vrcforge_read_text_file"].handler = lambda args: reads.append(args["path"]) or {
        "ok": False, "error": "Scope denied"}
    run(gateway, tmp_path)
    assert sorted(reads) == ["one", "two"] and len(model.requests) == 2
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    assert not gateway.runtime_sessions._native_pending(snapshot)
    replies = {m["tool_call_id"]: json.loads(m["content"]) for m in snapshot["messages"] if m["role"] == "tool"}
    assert set(replies) == {"deny", "later"}
    for reply in replies.values():
        observation, = reply["observations"]
        assert observation["outcome"]["status"] == "failed"
        assert "Scope denied" in str(observation)


def test_steer_discards_remaining_proposals_before_replanning(tmp_path):
    receipt = _receipt(call("first", "vrcforge_read_text_file", {"path": "one"}),
                       call("second", "vrcforge_read_text_file", {"path": "two"}))
    gateway, model, reads = setup_gateway(tmp_path, [receipt, finish])
    def read(args):
        reads.append(args["path"])
        if args["path"] == "one":
            gateway.runtime_sessions.submit_steer(session_id="native-session", target_client_turn_id="native-turn",
                input_id="steer-test", message="Keep the answer short")
        return {"text": args["path"]}
    gateway._tools["vrcforge_read_text_file"].handler = read
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    assert result["plan"]["nextStep"] == "done"
    assert reads == ["one"] and len(model.requests) == 2
    messages = model.requests[1]["messages"]
    assert any(m.get("role") == "user" and "Keep the answer short" in m.get("content", "") for m in messages)


@pytest.mark.parametrize("budget", [1, 2])
def test_steer_after_read_prevents_queued_write_and_respects_model_budget(tmp_path, budget):
    receipt = _receipt(call("first", "vrcforge_read_text_file", {"path": "one"}),
                       call("write", "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": "no"}))
    gateway, model, writes = _write_gateway_for_mode(tmp_path, [receipt, finish])
    _set_mode(gateway, "approval")
    reads = []
    def read(args):
        reads.append(args["path"])
        accepted = gateway.runtime_sessions.submit_steer(session_id="native-session", target_client_turn_id="native-turn",
            input_id="no-write", message="Do not modify anything")
        assert accepted["accepted"]
        return {"text": "read complete"}
    gateway.register_tool("vrcforge_read_text_file", "When to use: read. When NOT to use: write.", "plan/preview", read, write=False)
    result = run(gateway, tmp_path, maxAgenticTurns=budget)
    assert reads == ["one"] and not writes
    assert not gateway.approval_transactions.list_approvals()
    assert len(model.requests) == budget
    assert result["plan"]["nextStep"] == ("paused" if budget == 1 else "done")


@pytest.mark.parametrize(("mode", "boundary", "stop"), [
    ("auto", "review", False),
    ("auto", "review", True),
    ("roslyn_full_auto", "checkpoint_created", False),
    ("auto", "checkpoint_created", True),
])
def test_pending_user_input_supersedes_an_automatic_write_before_dispatch(tmp_path, mode, boundary, stop):
    project = tmp_path / "UnityProject"
    proposal = call("stale", "fixture_write", {"projectRoot": str(project), "value": "original"})
    gateway, model, writes = _write_gateway_for_mode(tmp_path, [proposal, finish])
    _set_mode(gateway, mode)
    service = gateway.approval_transactions
    message = "Use the second outfit by default instead."

    def interrupt(stage, _):
        if stage != boundary:
            return
        if stop:
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session", "clientTurnId": "native-turn"})
        else:
            assert gateway.turns.steering.submit_runtime_steer({
                "sessionId": "native-session", "chatId": "wardrobe", "targetClientTurnId": "native-turn",
                "clientTurnId": "correction", "message": message,
            })["accepted"]

    service.auto_approval_reviewer = lambda approval: interrupt("review", approval) or "allow_auto"
    service.apply_lifecycle_observer = interrupt
    result = run(gateway, project, chatId="wardrobe", message="Use the original outfit.", maxAgenticTurns=2)
    assert not writes
    assert not service._ports.checkpoint.active_apply_recoveries()
    assert result["steps"][0]["status"] == "not_executed"
    if stop:
        assert result["plan"]["nextStep"] == "cancelled" and len(model.requests) == 1
        approval, = service.list_approvals()
        assert service.apply_approved({"approval_id": approval["id"]})["status"] == "not_executed"
        assert not writes
    else:
        assert len(model.requests) == 2
        assert [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "user"][-1] == message
        assert result["consumedSteerInputIds"] == ["correction"]


def test_stop_question_settles_remaining_proposals(tmp_path):
    from agent_runtime_native_turn import NativeRuntimeTurn
    from tests.test_native_runtime_continuations import _binding
    receipt = _receipt(call("question", "vrcforge_ask_user", {"question": "Continue?"}),
                       call("later", "vrcforge_read_text_file", {"path": "two"}))
    gateway, model, reads = setup_gateway(tmp_path, [receipt])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: otherwise.",
                          "plan/preview", gateway.continuations.create_runtime_question, effect="session")
    run(gateway, tmp_path)
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    cancelled = NativeRuntimeTurn.cancel_question(gateway.runtime_sessions, {"sessionId": "native-session", "_nativeConversation": snapshot})
    assert set(cancelled) == {"question", "later"}
    assert not reads and len(model.requests) == 1
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    assert not gateway.runtime_sessions._native_pending(snapshot)


@pytest.mark.parametrize("cancel", [False, True])
def test_write_queue_is_serial_and_stop_prevents_later_writes(tmp_path, cancel):
    import threading
    import time
    from tests.test_native_runtime_continuations import _binding
    receipt = _receipt(*(call(f"serial-{i}", "fixture_write", {
        "projectRoot": str(tmp_path / "UnityProject"), "value": i,
    }) for i in range(6)))
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [receipt, finish])
    _set_mode(gateway, "auto")
    gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "allow_auto"
    gate = threading.Lock()
    write = gateway.approval_transactions._ports.state.write_handlers["fixture_write"].handler
    invoked = []
    def handler(args):
        assert gate.acquire(blocking=False), "Only one writer may be in flight"
        try:
            invoked.append(args["value"])
            if cancel:
                gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
            time.sleep(0.01)
            return write(args)
        finally:
            gate.release()
    gateway.approval_transactions.register_write_handler("fixture_write", "Write fixture", "medium", handler)
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    assert invoked == ([0] if cancel else list(range(6)))
    assert result["plan"]["nextStep"] == ("cancelled" if cancel else "done")
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    assert not gateway.runtime_sessions._native_pending(snapshot)


def test_plan_mode_rejects_write_receipt_without_any_side_effect(tmp_path):
    receipt = _receipt(*(call(f"write-{i}", "fixture_write", {
        "projectRoot": str(tmp_path / "UnityProject"), "value": i,
    }) for i in range(2)))
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [receipt, finish])
    _set_mode(gateway, "auto")
    gateway.approval_transactions.auto_approval_reviewer = lambda _approval: "allow_auto"
    run(gateway, tmp_path, planMode=True, maxAgenticTurns=2)
    assert not invoked
    assert not gateway.approval_transactions.list_approvals()


def test_failed_read_does_not_drop_owned_progress_update_with_prior_evidence(tmp_path):
    prior = call("prior-evidence", "vrcforge_read_text_file", {"path": "original.txt"})
    receipt = _receipt(
        call("failed-read", "vrcforge_read_text_file", {"path": "missing.png"}),
        call("progress", "vrcforge_progress_update", {"id": "item", "status": "completed"}),
    )
    gateway, model, _ = setup_gateway(tmp_path, [prior, receipt, {"role": "assistant", "content": "Checked."}])
    updates = []
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway.progress_writes.replace({**scope, "items": [{"id": "item", "title": "Read original.txt"}]})
    gateway._tools["vrcforge_read_text_file"].handler = lambda arguments: (
        {"ok": False, "error": "Image reader unavailable",
         "recoveryToolCall": {"tool": "load_internal_tool_block", "arguments": {"query": "image reader unavailable", "tools": []}}}
        if arguments["path"] == "missing.png"
        else {"text": "prior evidence"}
    )
    gateway.register_tool(
        "vrcforge_progress_update", "Update the owned progress record.", "plan/preview",
        lambda arguments: updates.append(arguments) or gateway.progress_writes.update(arguments["id"], arguments),
        effect="session",
    )

    run(gateway, tmp_path, maxAgenticTurns=3)

    assert len(updates) == 1
    assert updates[0]["sessionId"] == "native-session"
    from tests.test_native_runtime_continuations import _binding
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    replies = {m["tool_call_id"]: json.loads(m["content"]) for m in snapshot["messages"] if m["role"] == "tool"}
    failed_receipt = replies["failed-read"]["observations"][0]
    assert failed_receipt["outcome"]["status"] == "failed"
    assert failed_receipt["what"] and failed_receipt["why"]
    assert failed_receipt["next"]["action"] == "call_tool"
    assert failed_receipt["next"]["tool"] == "load_internal_tool_block"
    assert failed_receipt["next"]["arguments"]["query"]
    assert replies["progress"]["observations"][0]["outcome"]["status"] == "ok"
    prior_receipt, = replies["prior-evidence"]["observations"]
    assert prior_receipt["outcome"]["status"] == "ok" and "prior evidence" in str(prior_receipt)
    assert gateway.progress.list(session_id="native-session", project_root=str(tmp_path), exact_scope=True)["items"][0]["status"] == "completed"


def test_malformed_dispatch_envelope_keeps_an_individual_rejection_receipt(tmp_path):
    invalid = call("invalid-parameters", "call_tool", {
        "tool": "vrcforge_read_text_file", "parameters": {"path": []},
    })
    receipt = _receipt(call("valid-read", "vrcforge_read_text_file", {"path": "valid.txt"}), invalid)
    gateway, _, invoked = setup_gateway(tmp_path, [receipt, {"role": "assistant", "content": "Checked."}])

    result = run(gateway, tmp_path, maxAgenticTurns=2)

    from tests.test_native_runtime_continuations import _binding
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    replies = {m["tool_call_id"]: json.loads(m["content"]) for m in snapshot["messages"] if m["role"] == "tool"}
    assert [item["path"] for item in invoked] == ["valid.txt"]
    outcome = replies["invalid-parameters"]["observations"][0]
    assert outcome["code"] == "planner_invalid_response"
    assert outcome["toolRoutingStarted"] is False
    assert all(outcome[key] for key in ("what", "why", "next"))
    trace = next(e["payload"] for e in result["timeline"] if e["payload"].get("toolCallId") == "invalid-parameters")
    assert trace["dispatchStarted"] is False
    assert trace["modelReplyOrdinal"] == 1 and trace["startedAt"] == trace["endedAt"]


def test_three_one_second_local_reads_truly_overlap_and_keep_reply_ordinal(tmp_path):
    from datetime import datetime
    import threading
    import time

    ids = ["slow-a", "slow-b", "slow-c"]
    receipt = _receipt(*(call(identity, "fixture_read", {"path": identity}) for identity in ids))
    gateway, model, _ = setup_gateway(tmp_path, [receipt, finish])
    starting = threading.Barrier(len(ids))

    def read(args):
        starting.wait(timeout=3)
        time.sleep(1.0)
        return {"text": args["path"]}

    gateway.register_tool("fixture_read", "Read one requested fixture.", "read/debug", read, effect="read")
    result = run(gateway, tmp_path, maxAgenticTurns=2)
    assert result["modelReplyCount"] == len(model.requests) == 2
    tools = [event["payload"] for event in result["timeline"] if event["kind"] == "tool_result"]
    assert [tool["toolCallId"] for tool in tools] == ids
    assert all(tool["effect"] == "read" and tool["modelReplyOrdinal"] == 1 and tool["status"] == "ok"
               and tool["dispatchStarted"] is True for tool in tools)
    starts = [datetime.fromisoformat(tool["startedAt"]) for tool in tools]
    ends = [datetime.fromisoformat(tool["endedAt"]) for tool in tools]
    assert max(starts) < min(ends)
    assert 0.99 <= (max(ends) - min(starts)).total_seconds() < 2.0
    tool_messages = [row for row in model.requests[1]["messages"] if row["role"] == "tool"]
    assert [row["tool_call_id"] for row in tool_messages] == ids


def test_unity_reads_remain_serial_and_break_a_local_read_group(tmp_path):
    from dataclasses import replace
    from profiled_tool_registry import UNITY_PROJECT_ACCESS

    ids = ("local-before", "unity-one", "unity-two", "local-after")
    receipt = _receipt(*(call(identity, "fixture_unity" if identity.startswith("unity") else "fixture_local",
                              {"path": identity}) for identity in ids))
    gateway, model, _ = setup_gateway(tmp_path, [receipt, finish])
    trace = []

    def read(args):
        trace.append(args["path"])
        return {"text": args["path"]}

    for name in ("fixture_unity", "fixture_local"):
        gateway.register_tool(name, "Read a fixture.", "read/debug", read, effect="read")
    catalog_read = gateway.turns.runtime_planner._catalog.read

    def unity_profile(*args, **kwargs):
        catalog = catalog_read(*args, **kwargs)
        def project(tool):
            return replace(tool, capabilities=(UNITY_PROJECT_ACCESS,)) if tool.name == "fixture_unity" else tool
        return replace(catalog, visible_tools=tuple(map(project, catalog.visible_tools)),
                       routable_tools=tuple(map(project, catalog.routable_tools)))

    gateway.turns.runtime_planner._catalog.read = unity_profile
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert trace == list(ids)
    messages = [row for row in model.requests[-1]["messages"] if row["role"] == "tool"]
    assert [row["tool_call_id"] for row in messages] == list(ids)


def test_cancelled_parallel_group_preserves_started_reads_and_does_not_dispatch_following_session_call(tmp_path):
    import threading
    from tests.test_native_runtime_continuations import _binding

    receipt = _receipt(
        call("first", "fixture_read", {"path": "first"}),
        call("second", "fixture_read", {"path": "second"}),
        call("after", "fixture_session", {}),
    )
    gateway, model, _ = setup_gateway(tmp_path, [receipt])
    started = threading.Barrier(2)
    changed = []

    def read(args):
        started.wait(timeout=3)
        if args["path"] == "first":
            gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return {"text": args["path"] + " is retained"}

    gateway.register_tool("fixture_read", "Read a fixture.", "read/debug", read, effect="read")
    gateway.register_tool("fixture_session", "Change session state.", "plan/preview",
                          lambda args: changed.append(args), effect="session")
    result = run(gateway, tmp_path)
    assert len(model.requests) == 1 and not changed
    assert result["plan"]["nextStep"] == "cancelled"
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    receipts = {row["tool_call_id"]: json.loads(row["content"]) for row in snapshot["messages"] if row["role"] == "tool"}
    assert "first is retained" in json.dumps(receipts["first"])
    assert "second is retained" in json.dumps(receipts["second"])
    assert receipts["after"]["status"] == "not_executed" and receipts["after"]["next"]
