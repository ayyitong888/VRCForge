"""Focused rules for turn-local consecutive repeat guard without SHA-256 or cycle hashing."""
import pytest

from backend.agent import retry as agent_retry
from agent_general_no_progress import LOOP_REMINDER, ToolLoopProgress


def record(progress, tool, args, result, *, status="", polling=False, diagnostic_fields=()):
    return progress.record(
        tool=tool,
        arguments=args,
        result=result,
        status=status,
        polling=polling,
        diagnostic_fields=diagnostic_fields,
    )


def test_signature_canonicalizes_nested_arguments_and_results():
    progress = ToolLoopProgress()
    args = {"path": "a.txt", "selection": {"start": 1, "end": 2}}
    reordered = {"selection": {"end": 2, "start": 1}, "path": "a.txt"}
    assert not record(progress, "read", args, {"a": 1, "b": 2})
    assert not record(progress, "read", reordered, {"b": 2, "a": 1})
    assert record(progress, "read", args, {"a": 1, "b": 2}) == "remind"
    assert not record(progress, "read", {**args, "path": "b.txt"}, {"a": 1, "b": 2})


def test_distinct_arguments_do_not_trigger_consecutive_loop():
    progress = ToolLoopProgress()
    for index in range(10):
        assert not record(progress, "read", {"path": str(index)}, "same")


def test_revisiting_same_index_between_distinct_findings_is_not_a_cycle():
    progress = ToolLoopProgress()
    for path in ("index", "coat", "index", "shirt", "index", "skirt", "index"):
        assert not record(progress, "read", {"path": path}, {"text": path})


def test_interleaving_call_resets_consecutive_repeat_streak():
    progress = ToolLoopProgress()
    for _ in range(2):
        assert not record(progress, "read", {"path": "a"}, "old")
    assert not record(progress, "read", {"path": "other"}, "other")
    for _ in range(2):
        assert not record(progress, "read", {"path": "a"}, "old")
    assert record(progress, "read", {"path": "a"}, "old") == "remind"


def test_different_call_clears_reminder_and_starts_fresh_streak():
    progress = ToolLoopProgress()
    target = {"path": "avatar"}
    for _ in range(2):
        assert not record(progress, "read", target, "same avatar key")
    assert record(progress, "read", target, "same avatar key") == "remind"
    progress.reminded_reason = "tool_loop_repeated"
    assert not record(progress, "write", {"path": "new asset"}, {"status": "done"})
    assert not progress.reminded_reason
    for _ in range(2):
        assert not record(progress, "read", target, "same avatar key")
    assert record(progress, "read", target, "same avatar key") == "remind"


def test_identical_calls_hit_remind_at_three_and_stop_at_six():
    progress = ToolLoopProgress()
    target = {"path": "asset"}
    result = {"status": "done"}
    assert record(progress, "write", target, result) == ""
    assert record(progress, "write", target, result) == ""
    assert record(progress, "write", target, result) == "remind"
    progress.reminded_reason = "tool_loop_repeated"
    assert record(progress, "write", target, result) == ""
    assert record(progress, "write", target, result) == ""
    assert record(progress, "write", target, result) == "stop"


def test_pending_and_polling_results_do_not_trigger_repeat_guard():
    progress = ToolLoopProgress()
    target = {"path": "job"}
    for _ in range(8):
        assert not record(progress, "status", target, {"status": "pending"})
        assert not record(progress, "status", target, {"status": "done"}, polling=True)


def test_marked_poll_uses_wait_interval_without_loop_count(tmp_path, monkeypatch):
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    gateway, model, invoked = setup_gateway(tmp_path, [
        *(call(f"poll-{index}", "vrcforge_read_text_file", {"path": "job.txt"}) for index in range(8)),
        finish,
    ])
    gateway._tools["vrcforge_read_text_file"].polling = True
    waits = []
    events = []
    gateway.turns._runtime_status_changed = events.append

    def backoff(seconds, **_):
        assert events[-1]["phase"] == "running_tool"
        assert events[-1]["runningTool"] == "vrcforge_read_text_file"
        waits.append(seconds)
        return True

    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", backoff)
    result = run(gateway, tmp_path, maxAgenticTurns=10)
    assert result["plan"]["nextStep"] == "done"
    assert len(model.requests) == 9 and len(invoked) == 8
    assert all("stallGuidance" not in str(request) for request in model.requests)
    assert len(waits) == 7 and all(0 < delay <= 1 for delay in waits)
    assert "loopPause" not in result["plan"]


def test_marked_poll_reports_expired_wait_before_model_selects_another_read(tmp_path, monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    from backend.agent import loop as turn_loop
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    def choose_alternate(request):
        latest_result = next(message for message in reversed(request["messages"]) if message["role"] == "tool")
        assert "tool_poll_timeout" in json.dumps(latest_result)
        return call("check-other", "vrcforge_read_text_file", {"path": "other.txt"})

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("poll-1", "vrcforge_read_text_file", {"path": "job.txt"}),
        call("poll-2", "vrcforge_read_text_file", {"path": "job.txt"}),
        choose_alternate,
        finish,
    ])
    clock = [0.0]
    monkeypatch.setattr(turn_loop, "time", SimpleNamespace(
        monotonic=lambda: clock[0], perf_counter=time.perf_counter, sleep=time.sleep,
    ))
    tool = gateway._tools["vrcforge_read_text_file"]
    original_handler = tool.handler
    tool.polling = True

    def poll(args):
        clock[0] += 181.0
        return original_handler(args)

    tool.handler = poll
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert result["plan"]["nextStep"] == "done"
    assert [item["path"] for item in invoked] == ["job.txt", "other.txt"]
    assert len(model.requests) == 4


def test_core_observation_receipt_reaches_model_before_next_queued_call(tmp_path, monkeypatch):
    import json
    from core_upgrade_readiness import await_core_upgrade_snapshot
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    name = "vrcforge_core_upgrade_status"
    arguments = {"projectPath": str(tmp_path)}
    target = {"tool": "unity_core_upgrade_status", "arguments": arguments}
    batch = call("core-status", name, arguments)
    batch["tool_calls"].extend(call("queued", "vrcforge_read_text_file", {"path": "queued.txt"})["tool_calls"])

    def inspect_then_choose(request):
        receipts = {message["tool_call_id"]: json.loads(message["content"])
                    for message in request["messages"] if message["role"] == "tool"}
        observation = receipts["core-status"]["observations"][0]
        assert "tool_poll_timeout" in observation["why"]
        assert observation["next"]["action"] == "follow_instruction"
        assert "waiting_for_core_read" in json.dumps(observation)
        assert receipts["queued"]["status"] == "not_executed"
        return call("alternate", "vrcforge_read_text_file", {"path": "alternate.txt"})

    gateway, model, invoked = setup_gateway(tmp_path, [batch, inspect_then_choose, finish])
    clock = [0.0]

    def wait(seconds, **_):
        clock[0] += seconds
        return True

    gateway.register_tool(name, "Check Core readiness.", "read/debug", lambda _: {
        "schema": "vrcforge.core_upgrade_status.v1", "ok": True, "ready": False,
        "status": "waiting_for_core_read", "toolExecutionStatus": "ok", "nextAction": target,
    }, await_observation=lambda read, wait: await_core_upgrade_snapshot(read, wait, timeout=1, clock=lambda: clock[0]), write=False)
    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", wait)
    response = run(gateway, tmp_path)
    assert [item["path"] for item in invoked] == ["alternate.txt"]
    assert len(model.requests) == 3
    assert response["steps"][0]["result"]["status"] == "waiting_for_core_read"


def test_native_batch_delivers_reminder_after_pairing_results_and_settles_remaining_calls(tmp_path):
    import json
    from tests.test_native_runtime_gateway import call, run, setup_gateway

    def batch(index, *, with_tail=False):
        first = call(f"a-{index}", "vrcforge_read_text_file", {"path": "a.txt"})
        second = call(f"b-{index}", "vrcforge_read_text_file", {"path": "a.txt"})
        first["tool_calls"].extend(second["tool_calls"])
        if with_tail:
            tail = call(f"tail-{index}", "vrcforge_read_text_file", {"path": "b.txt"})
            first["tool_calls"].extend(tail["tool_calls"])
        return first

    gateway, model, invoked = setup_gateway(tmp_path, [batch(0), batch(1), batch(2, with_tail=True)])
    result = run(gateway, tmp_path, maxAgenticTurns=6)
    assert result["plan"]["nextStep"] == "loop_suppressed"
    assert len(invoked) == 6
    messages = next(iter(gateway.runtime_sessions._native_conversations.values()))["messages"]
    calls = {item["id"] for message in messages for item in message.get("tool_calls", [])}
    outcomes = {message["tool_call_id"]: json.loads(message["content"])
                for message in messages if message["role"] == "tool"}
    assert calls == outcomes.keys()


def test_explicit_shell_process_poll_after_180s_is_not_killed_by_unity_job_timeout(tmp_path, monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    from backend.agent import loop as turn_loop
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    poll_args = {"action": "poll", "sessionId": "shell-sess-1"}
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("poll-1", "vrcforge_shell_process", poll_args),
        call("poll-2", "vrcforge_shell_process", poll_args),
        finish,
    ])
    clock = [0.0]
    monkeypatch.setattr(turn_loop, "time", SimpleNamespace(
        monotonic=lambda: clock[0], perf_counter=time.perf_counter, sleep=time.sleep,
    ))
    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", lambda seconds, **_: clock.__setitem__(0, clock[0] + seconds) or True)

    def poll_shell(args):
        invoked.append(dict(args))
        clock[0] += 181.0
        return {
            "ok": True,
            "action": "poll",
            "session": {"sessionId": "shell-sess-1", "status": "running" if len(invoked) == 1 else "finished"},
        }

    gateway.register_tool("vrcforge_shell_process", "Poll shell process.", "read/debug", poll_shell, write=False)
    result = run(gateway, tmp_path, maxAgenticTurns=6)
    assert result["plan"]["nextStep"] == "done"
    assert len(invoked) == 2
    tool_messages = [m for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert not any("tool_poll_timeout" in m["content"] for m in tool_messages)
    assert "finished" in json.dumps(tool_messages[-1])


def test_explicit_poll_timeout_does_not_cancel_remaining_queued_calls_in_batch(tmp_path, monkeypatch):
    import json
    import time
    from types import SimpleNamespace
    from backend.agent import loop as turn_loop
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    batch = call("poll-2", "vrcforge_read_text_file", {"path": "job.txt"})
    batch["tool_calls"].extend(call("sibling-read", "vrcforge_read_text_file", {"path": "other.txt"})["tool_calls"])
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("poll-1", "vrcforge_read_text_file", {"path": "job.txt"}),
        batch,
        finish,
    ])
    clock = [0.0]
    monkeypatch.setattr(turn_loop, "time", SimpleNamespace(
        monotonic=lambda: clock[0], perf_counter=time.perf_counter, sleep=time.sleep,
    ))
    monkeypatch.setattr(agent_retry, "wait_for_provider_retry", lambda seconds, **_: clock.__setitem__(0, clock[0] + seconds) or True)
    tool = gateway._tools["vrcforge_read_text_file"]
    original_handler = tool.handler
    tool.polling = True

    def poll(args):
        if args.get("path") == "job.txt":
            clock[0] += 181.0
        return original_handler(args)

    tool.handler = poll
    result = run(gateway, tmp_path, maxAgenticTurns=6)
    assert result["plan"]["nextStep"] == "done"
    assert [item["path"] for item in invoked] == ["job.txt", "other.txt"]
    receipts = {
        m["tool_call_id"]: json.loads(m["content"])
        for m in model.requests[-1]["messages"] if m["role"] == "tool"
    }
    assert "tool_poll_timeout" in json.dumps(receipts["poll-2"])
    assert receipts["sibling-read"].get("status") != "not_executed"
    assert receipts["sibling-read"]["observations"][0]["status"] == "executed"
    assert "fixture-body" in json.dumps(receipts["sibling-read"])


@pytest.mark.parametrize("native", [True, False], ids=["native", "legacy"])
def test_gateway_connectivity_compares_business_facts_without_discarding_elapsed_time(tmp_path, monkeypatch, native):
    from types import SimpleNamespace

    import httpx
    import unity_host_diagnostics as diagnostics
    from tests.test_native_runtime_gateway import call, finish, run, setup_gateway

    client = httpx.Client
    for root, statuses in (("unchanged", [200] * 7), ("changing", [200, 201, 202, 203, 204, 205, 206])):
        sent_statuses = []
        times = iter(value for i in range(7) for value in (i, i + (100 + i) / 1000))
        monkeypatch.setattr(diagnostics, "time", SimpleNamespace(monotonic=lambda: next(times)))

        def respond(_request):
            status = statuses[len(sent_statuses)]
            sent_statuses.append(status)
            return httpx.Response(status)

        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
            transport=httpx.MockTransport(respond), **kwargs,
        ))
        project = tmp_path / root
        gateway, _, _ = setup_gateway(project, [
            *(call(f"diagnose-{i}", diagnostics.NETWORK_TOOL, {}) for i in range(7)), finish,
        ])
        if not native:
            plans = iter([{
                "planner": "llm", "summary": "Check connectivity.", "skillNeeded": True,
                "skillTool": diagnostics.NETWORK_TOOL, "skillParams": {},
                "continueLoop": True, "nextStep": "call_skill",
            }] * 7 + [{"planner": "llm", "summary": "Connectivity checked.", "reply": "The API responded.", "nextStep": "done"}])
            monkeypatch.setattr(gateway.turns.runtime_planner.turn_scope, "native_conversation_binding", lambda _root: "")
            monkeypatch.setattr(gateway.turns.runtime_planner, "plan_agent_turn", lambda *_args, **_kwargs: next(plans).copy())
        diagnostics.register_host_diagnostic_tools(gateway)
        result = run(gateway, project, maxAgenticTurns=9, message="Check VRChat API connectivity.")
        receipts = [step["result"] for step in result["steps"] if step.get("tool") == diagnostics.NETWORK_TOOL]
        assert [receipt["httpStatus"] for receipt in receipts] == sent_statuses
        assert [receipt["elapsedMs"] for receipt in receipts] == list(range(100, 100 + len(receipts)))
        if root == "unchanged":
            assert result["plan"]["nextStep"] == "loop_suppressed"
            assert result["plan"]["reason"] == "tool_loop_repeated"
            assert sent_statuses == [200] * 6
        else:
            assert result["plan"]["nextStep"] == "done"
            assert sent_statuses == statuses


def test_progress_signature_strips_declared_top_level_diagnostics_only():
    progress = ToolLoopProgress()
    receipt = {"elapsedMs": 100, "data": {"elapsedMs": 20}}
    diagnostic = ("elapsedMs",)
    assert record(progress, "net", {}, receipt, diagnostic_fields=diagnostic) == ""
    assert record(progress, "net", {}, {**receipt, "elapsedMs": 101}, diagnostic_fields=diagnostic) == ""
    assert record(progress, "net", {}, {**receipt, "elapsedMs": 102}, diagnostic_fields=diagnostic) == "remind"
    assert record(progress, "net", {}, {"elapsedMs": 103, "data": {"elapsedMs": 21}}, diagnostic_fields=diagnostic) == ""
    assert receipt == {"elapsedMs": 100, "data": {"elapsedMs": 20}}
