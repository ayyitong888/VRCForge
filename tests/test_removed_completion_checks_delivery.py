"""Model request and recovery boundaries for removed TODO acceptance checks."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_handoff_legacy_receipt import projected_object
from agent_tool_result_reader import bind_tool_result_context, read_tool_result, result_reference
from backend.context.observations import sanitize_planner_observation_text
from tests.test_runtime_planner_service import FakeModel, PlannerModelResult, service
from tests import test_native_ledger_model_input as ledger
from tests.test_native_runtime_gateway import NativeModel, call, run


def _seed(gateway, project):
    checks = [{"tool": "fixture_read", "arguments": {"label": "A"}, "result": {"value": "one"}},
              {"subtaskId": "look", "target": "Avatar", "capability": "visual_review:look"},
              {"tool": "fixture_read", "result": {"long": "length-marker " * 1800}},
              {"tool": "fixture_read", "result": {"password": "private-value"}},
              {"tool": "fixture_read", "result": {"value": "unread-fifth-condition"}},
              {"tool": "fixture_read", "result": {"value": "sixth-condition"}}]
    scope = {"sessionId": ledger.SESSION, "projectRoot": str(project)}
    owner = gateway.progress_writes.replace({**scope, "items": [{"id": "old", "title": "Check fit",
                                      "completionChecks": checks}]})["items"][0]
    gateway.progress.advance(ledger.SESSION, str(project), [
        {"id": "verified-one", "tool": "fixture_read", "arguments": {"label": "A"}, "result": {"value": "one"}},
        *({"id": f"verified-{i}", "tool": "fixture_read", "arguments": {}, "result": check["result"]}
          for i, check in enumerate(checks[2:], 2))])
    return owner["instanceId"], checks[1]


def _tool_message(request, identity):
    return next(json.loads(row["content"]) for row in request["messages"] if row.get("tool_call_id") == identity)


@pytest.fixture
def removal_turn(tmp_path, monkeypatch):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = ledger._gateway(tmp_path)
    gateway.register_tool("vrcforge_progress_replace", "When to use: replace TODOs. When NOT to use: write assets.",
                          "plan/preview", gateway.progress_writes.replace, effect="session")
    owner, pending = _seed(gateway, project)
    def lookup(request):
        obs = _tool_message(request, "removed-fit")["observations"][0]
        summary = projected_object(obs["observation"], "removalReceipt")
        assert summary["totalCount"] == 6 and summary["omittedCount"] == 2
        rows = summary["removedCompletionChecks"]
        assert [r["checkIndex"] for r in rows] == [0, 1, 2, 3]
        assert rows[0]["check"]["arguments"] == {"label": "A"} and rows[0]["evidenceRef"] == "verified-one"
        assert rows[1]["check"]["subtaskId"] == "look" and rows[1]["evidenceRef"] is None
        assert all(r["instanceId"] == owner for r in rows)
        assert rows[2]["detailLimited"] and rows[3]["detailLimited"]
        assert "private-value" not in json.dumps(summary)
        page = summary["currentTurnRead"]
        assert page["jsonPointer"] == "/removedCompletionChecks"
        return call("read-sixth", "vrcforge_read_tool_result", {**page, "jsonPointer": page["jsonPointer"] + "/5/check/result/value"})

    model = NativeModel([call("removed-fit", "vrcforge_progress_replace", {"items": [
        {"id": "next", "title": "Finish visual review", "completionChecks": [pending]}]}), lookup,
                         {"role": "assistant", "content": "Finished."}])
    with monkeypatch.context() as patch:
        patch.setattr(gateway.turns.runtime_planner, "_model", model)
        result = run(gateway, project, sessionId=ledger.SESSION, chatId=ledger.SESSION,
                     clientTurnId="remove-checks", message="Remove the old card.", maxAgenticTurns=3)
    assert len(model.requests) == 3, result["plan"]
    assert "unread-fifth-condition" not in json.dumps(model.requests)
    assert "sixth-condition" in json.dumps(_tool_message(model.requests[-1], "read-sixth"))
    write = next(step for step in result["steps"] if step["tool"] == "vrcforge_progress_replace")
    assert len(write["result"]["removedCompletionChecks"]) == 6
    legacy_model = FakeModel(PlannerModelResult('{"action":"reply","reply":"Reported."}'))
    service(model=legacy_model).plan_agent_turn("Report the work.", {}, {}, loop_state=[write])
    legacy, = legacy_model.prompts
    assert "private-value" not in legacy and "private-value" not in json.dumps(model.requests[1])
    ref = result_reference(ledger.SESSION, "reader", str(project), write)
    with bind_tool_result_context(ledger.SESSION, "reader", str(project), [{**write, "resultRead": {"resultRef": ref}}]):
        def read(pointer):
            return read_tool_result({"resultRef": ref, "jsonPointer": "/removedCompletionChecks/" + pointer},
                                    sanitize=sanitize_planner_observation_text)
        assert read("0/check/expectedArguments/label")["items"][0]["value"] == "A"
        with pytest.raises(PermissionError):
            read("3/check/result/password")
        page = read("2/check/result/long")
        text = page["items"][0]["value"]
        assert page["hasMore"]
        while page.get("hasMore"):
            page = read_tool_result(page["nextRequest"]["arguments"], sanitize=sanitize_planner_observation_text)
            text += page["items"][0]["value"]
        assert text.strip() == ("length-marker " * 1800).strip()
    assert "removalReceipt=" in legacy and '"evidenceRef":"verified-one"' in legacy
    (tmp_path / "legacy-prompt.txt").write_text(legacy, encoding="utf8")
    (tmp_path / "native-tool-input.json").write_text(json.dumps(model.requests[1]["messages"], ensure_ascii=False), encoding="utf8")

    return gateway, project, write


def test_handoff_keeps_three_recent_removal_receipts_and_lookup_for_older_ones():
    from backend.context.removed_checks import remember_removal

    hint = {}
    remember_removal(hint, {})
    assert hint == {}
    receipts = [{"totalCount": i + 1, "historyRead": {"receiptId": f"removedChecks:action-{i}:result-{i}"}}
                for i in range(5)]
    for receipt in receipts:
        remember_removal(hint, receipt)
    remember_removal(hint, receipts[-1])
    assert hint["events"] == [{"removedCount": r["totalCount"], "historyRead": r["historyRead"]} for r in receipts[-3:]]
    assert hint["olderReceipts"] == {"historyQuery": "removedCompletionChecks"}


def test_native_removed_check_history(removal_turn):
    gateway, project, _ = removal_turn
    binding = ledger.project_native_binding(str(project))
    ledger._compact(gateway, project, binding)
    ledger._compact(gateway, project, binding)
    # An independent interpreter reopens the same isolated native recovery data.
    repo = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(repo / "tests"), env.get("PYTHONPATH"))))
    child = subprocess.run(
        [sys.executable, "-B", "-m", "tests.test_removed_completion_checks_delivery", str(project)],
        cwd=repo, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
    )
    assert child.returncode == 0, child.stderr



def test_legacy_removed_check_compaction(removal_turn):
    from dataclasses import replace
    from types import SimpleNamespace
    from backend.compaction.recovery import TurnRecovery
    from tests.test_native_model_handoff import ModelHandoff

    gateway, project, write = removal_turn
    planner = gateway.turns.runtime_planner
    handoff = ModelHandoff()
    with gateway.turns.runtime_planner.turn_scope.bind({}):
        replacement, compact, blocked = replace(planner.legacy_compaction, compactor=handoff).compact(
            message="Report the work.", params={"_contextCompactionLimit": 10000}, rejected_input_tokens=100000,
            observe={}, history=[{"role": "agent", "text": "earlier observations " * 4000},
                                 {"role": "agent", "text": "Continue."}],
            loop_state=[write], context_usage={"exact": True, "lastInputTokens": 5200,
                                               "lastPromptEstimatedTokens": 5000, "peakInputTokens": 10000})
    assert not blocked and compact["applied"], json.dumps(compact)
    entries = [row for prompt in handoff.prompts
               for row in json.loads(prompt.split("\nREDACTED_ENTRIES=", 1)[1])]
    removal, = [json.loads(row["text"].split(": ", 1)[1]) for row in entries
                if row.get("text", "").startswith("Removed TODO completion checks (historical tool data): ")]
    assert removal["receiptId"] == write["actionId"]
    assert removal["removedCompletionChecks"][0]["evidenceRef"] == "verified-one"
    assert removal["removedCompletionChecks"][1]["evidenceRef"] is None
    resumed = FakeModel(PlannerModelResult('{"action":"reply","reply":"Reported."}'))
    service(model=resumed).plan_agent_turn("Report the work.", {}, {}, history=replacement)
    assert removal["historyRead"]["receiptId"] in resumed.prompts[0]
    hint_line, = [line for line in resumed.prompts[0].splitlines() if "historicalRemovedChecks" in line]
    delivered = json.loads(json.loads(hint_line.split("authorization): ", 1)[1])["text"])
    assert delivered["historicalRemovedChecks"]["events"] == [{"removedCount": 6, "historyRead": removal["historyRead"]}]
    recovery = TurnRecovery(ledger.SESSION, "resume", str(project), sessions=gateway.runtime_sessions,
                            runs=gateway.runtime_runs, native_turn=SimpleNamespace(), native_binding="",
                            model_context_steps=[], steps=[])
    recovery.restore([compact["recovery"]], [])
    assert not list(recovery.current_history_receipts(None))
    assert not list(recovery.current_history_receipts(write["actionId"]))
    with bind_tool_result_context(ledger.SESSION, "resume", str(project), [],
                                  recovery_lookup=recovery.current_recoveries, receipt_lookup=recovery.current_history_receipts):
        old = read_tool_result({"receiptId": write["actionId"]}, sanitize=sanitize_planner_observation_text)
        assert "removalReceipt=" in old["text"] and "verified-one" in old["text"]
        assert "unread-fifth-condition" not in old["text"]
        request = projected_object(old["text"], "removalReceipt")["historyRead"]
        assert request == removal["historyRead"]
        page = read_tool_result(request, sanitize=sanitize_planner_observation_text)
        text = page["text"]
        while page.get("hasMore"):
            page = read_tool_result(page["nextRequest"]["arguments"], sanitize=sanitize_planner_observation_text)
            text += page["text"]
        rows = json.loads(text)["removedCompletionChecks"]
        assert len(rows) == 6 and rows[4]["check"]["result"] == {"value": "unread-fifth-condition"}
        assert rows[0]["check"]["expectedArguments"] == {"label": "A"}
        assert "private-value" not in text



if __name__ == "__main__":
    project = Path(sys.argv[1])
    g = ledger._gateway(project.parent)
    binding = ledger.project_native_binding(str(project))
    ledger._send_resume(g, project)
    wire = json.loads((project.parent / "responses-input.json").read_text(encoding="utf8"))
    hints = [json.loads(text.split(": ", 1)[1])["historicalRemovedChecks"]
             for text in ledger._visible_messages(wire) if text.startswith("Runtime context snapshot (data")
             and '"historicalRemovedChecks"' in text]
    assert len(hints) == 1 and len(hints[0]["events"]) == 1, hints
    event, = hints[0]["events"]
    assert event["removedCount"] == 6
    assert "unread-fifth-condition" not in json.dumps(wire)
    assert "historyQuery" in json.dumps(wire)
    history = g.runtime_sessions.native_recoveries(ledger.SESSION, binding=binding)
    with bind_tool_result_context(ledger.SESSION, "resume", str(project), [], recovery_lookup=lambda: history):
        query = read_tool_result({"historyQuery": "removedCompletionChecks"}, sanitize=sanitize_planner_observation_text)
        assert any(row.get("receiptId") == "removed-fit" for row in query["items"]), query
        page = read_tool_result({"receiptId": "removed-fit"}, sanitize=sanitize_planner_observation_text)
        text = page["text"]
        while page.get("hasMore"):
            page = read_tool_result(page["nextRequest"]["arguments"], sanitize=sanitize_planner_observation_text)
            text += page["text"]
        obs = json.loads(text)["observations"][0]
        summary = projected_object(obs["observation"], "removalReceipt")
        assert summary["removedCompletionChecks"][0]["evidenceRef"] == "verified-one"

    with bind_tool_result_context(ledger.SESSION, "resume", str(project), [], recovery_lookup=lambda: history,
                                  receipt_lookup=lambda identity: g.runtime_runs.iter_history_receipts(
                                      session_id=ledger.SESSION, project_root=str(project), receipt_id=identity)):
        assert not read_tool_result({"historyQuery": "unread-fifth-condition"},
                                    sanitize=sanitize_planner_observation_text)["items"]
        assert "unread-fifth-condition" not in text
        request = event["historyRead"]
        assert request == summary["historyRead"]
        page = read_tool_result(request, sanitize=sanitize_planner_observation_text)
        contents = page["text"]
        assert page["hasMore"]
        while page.get("hasMore"):
            page = read_tool_result(page["nextRequest"]["arguments"], sanitize=sanitize_planner_observation_text)
            contents += page["text"]
        all_checks = json.loads(contents)["removedCompletionChecks"]
        assert [r["checkIndex"] for r in all_checks] == list(range(6))
        assert all_checks[4]["check"]["result"] == {"value": "unread-fifth-condition"}
        assert all_checks[0]["check"]["expectedArguments"] == {"label": "A"}
        assert all_checks[2]["check"]["result"]["long"] == "length-marker " * 1800
        assert "private-value" not in contents
        different_occurrence = request["receiptId"].rsplit(":", 1)[0] + ":result_other_turn"
        with pytest.raises(ValueError, match="unavailable"):
            read_tool_result({"receiptId": different_occurrence}, sanitize=sanitize_planner_observation_text)
    for session, root in ((ledger.SESSION, str(project) + "-other"), ("other", str(project))):
        assert not list(g.runtime_runs.iter_history_receipts(session_id=session, project_root=root,
                                                             receipt_id=request["receiptId"]))
    persisted = g.runtime_runs.list_runs(limit=5, session_id=ledger.SESSION, project_root=str(project))
    raw = next(step["result"] for run_row in persisted["runs"] for step in run_row.get("steps", [])
               if step.get("actionId") == summary["actionId"])
    assert raw["removedCompletionChecks"][4]["check"]["result"]["value"] == "unread-fifth-condition"
