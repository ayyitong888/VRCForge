import json

import pytest

from agent_handoff_operations import native_handoff_operations
from agent_handoff_sources import source_nodes
from agent_native_history_store import project_native_binding
from agent_runtime_native_turn import NativeRuntimeTurn
from agent_runtime_session_state import model_handoff_continuation, model_handoff_payload
from agent_tool_result_contract import normalize_agent_tool_result
from general_agent_tools import read_text_file
from outfit_package_inspector import ArchiveInspectionIndex, inspect_outfit_package
from tests.test_native_ledger_model_input import (
    SESSION, _compact, _correct_failed_read, _gateway, _reading, _replay, _request_after_handoff, _send_resume,
)
from tests.test_native_runtime_gateway import call


def _frontier(snapshot):
    marker = next(m for m in reversed(snapshot["messages"]) if model_handoff_payload(m) is not None)
    text = model_handoff_continuation(marker, handoff_snapshot=snapshot)
    return json.loads(text.split("Current handoff graph (data): ")[1])


def _turn(gateway, identity, binding, steps):
    return NativeRuntimeTurn(gateway.runtime_sessions, gateway.turns.runtime_planner.projection.observe_result,
                             SESSION, identity, binding, "Inspect the project.", steps, None, None, None)


def test_finishing_a_package_appends_progress_and_cold_restart_keeps_the_same_prefix(tmp_path):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    steps = []
    coverage = _reading(_turn(gateway, "open", binding, steps), steps, str(project))
    _compact(gateway, project, binding)

    def request(owner, turn_id):
        _send_resume(owner, project, turn_id=turn_id)
        return json.loads((tmp_path / "responses-input.json").read_text(encoding="utf-8"))

    first = request(gateway, "partial")
    assert "unfinishedSourceReads" in json.dumps(first)
    cursor = coverage["nextRequest"]["arguments"]["archiveCursor"]
    result = inspect_outfit_package(None, archive_index=ArchiveInspectionIndex(tmp_path / "archive-index.sqlite", SESSION),
                                    archive_cursor=cursor)
    assert result["sourceRead"]["status"] == "complete"
    _replay(_turn(gateway, "read-more", binding, steps), steps, {
        "kind": "skill", "tool": "vrcforge_inspect_outfit_package", "actionId": "last-page",
        "status": "executed", "result": result, "outcome": {"status": "ok"},
    }, arguments={"archiveCursor": cursor})
    second = request(gateway, "finished")
    assert second[:len(first)] == first
    update, = [json.loads(item["content"].split(": ", 1)[1]) for item in second[len(first):]
               if "completedSourceReads" in str(item)]
    assert update["unfinishedSourceReads"] is None
    assert update["completedSourceReads"][0]["sourceCallId"] == "last-page"
    third = request(_gateway(tmp_path), "reopened")
    assert third[:len(second)] == second
    assert "completedSourceReads" not in json.dumps(third[len(second):])


@pytest.mark.parametrize("reinspect", [None, "partial", "unknown"])
def test_consumed_archive_position_retires_before_and_after_recompaction(tmp_path, reinspect):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    state = gateway.runtime_sessions
    binding = project_native_binding(str(project))
    steps = []

    def frontier():
        return _frontier(state.native_conversation(SESSION, binding=binding))

    coverage = _reading(_turn(gateway, "open", binding, steps), steps, str(project))
    original_cursor = coverage["nextRequest"]["arguments"]["archiveCursor"]
    _compact(gateway, project, binding)
    assert frontier()["unfinishedSourceReads"][0]["nextRequest"] == coverage["nextRequest"]
    reader = ArchiveInspectionIndex(tmp_path / "archive-index.sqlite", SESSION)
    cursor = original_cursor
    resumed = _turn(gateway, "read-more", binding, steps)
    for page in range(10):
        result = inspect_outfit_package(None, max_entries=1, archive_index=reader, archive_cursor=cursor)
        assert result.get("ok"), result
        action_id = f"actual-page-{page}"
        _replay(resumed, steps, {"kind": "skill", "tool": "vrcforge_inspect_outfit_package", "actionId": action_id,
                                "status": "executed", "result": result, "outcome": {"status": "ok"}},
                arguments={"archiveCursor": cursor})
        coverage = result["sourceRead"]
        if coverage["status"] == "complete":
            break
        fact, = frontier()["unfinishedSourceReads"]
        assert fact["sourceCallId"] == action_id and fact["processedCount"] == coverage["processedCount"]
        assert fact["nextRequest"] == coverage["nextRequest"]
        cursor = fact["nextRequest"]["arguments"]["archiveCursor"]
    assert coverage["status"] == "complete"
    assert "unfinishedSourceReads" not in frontier()
    expected = {"sourceCallId": action_id, "sourceTool": "vrcforge_inspect_outfit_package",
                "packagePath": str(project / "outfit.zip"), **coverage}
    assert frontier()["completedSourceReads"] == [expected]
    _compact(gateway, project, binding)
    assert "unfinishedSourceReads" not in frontier()
    assert frontier()["completedSourceReads"] == [expected]
    if not reinspect:
        return
    steps = []
    resumed = _turn(gateway, "rescan", binding, steps)
    newer = inspect_outfit_package(project / "outfit.zip", max_entries=1, archive_index=reader)
    assert newer["sourceRead"]["status"] == "partial"
    if reinspect == "unknown":
        newer["sourceRead"] = {"status": "unknown", "remainingCount": None}
    _replay(resumed, steps, {"kind": "skill", "tool": "vrcforge_inspect_outfit_package", "actionId": "new-inspection",
                            "status": "executed", "result": newer, "outcome": {"status": "ok"}},
            arguments={"packagePath": str(project / "outfit.zip"), "maxEntries": 1})
    assert "completedSourceReads" not in frontier()
    if reinspect == "partial":
        assert frontier()["unfinishedSourceReads"][0]["nextRequest"] == newer["sourceRead"]["nextRequest"]
    _compact(gateway, project, binding)
    assert "completedSourceReads" not in frontier()
    if reinspect == "unknown":
        assert "unfinishedSourceReads" not in frontier()
        return
    refreshed, = frontier()["unfinishedSourceReads"]
    assert refreshed["sourceCallId"] == "new-inspection"
    assert refreshed["nextRequest"] == newer["sourceRead"]["nextRequest"]
    assert original_cursor not in json.dumps(refreshed)


@pytest.mark.parametrize("stage", ["after-compaction", "after-cold-start"])
def test_only_latest_inspected_package_reaches_first_model_request(tmp_path, stage):
    import zipfile

    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    binding = project_native_binding(str(project))
    steps = []
    turn = _turn(gateway, "inspect", binding, steps)
    reader = ArchiveInspectionIndex(tmp_path / "archive-index.sqlite", SESSION)
    for name in ("previous.zip", "current.zip"):
        package = project / name
        with zipfile.ZipFile(package, "w") as zipped:
            zipped.writestr("texture.png", b"")
        result = inspect_outfit_package(package, archive_index=reader)
        coverage = result["sourceRead"]
        assert coverage["status"] == "complete"
        _replay(turn, steps, {"kind": "skill", "tool": "vrcforge_inspect_outfit_package", "actionId": name,
                              "status": "executed", "result": result, "outcome": {"status": "ok"}},
                arguments={"packagePath": str(package)})
    messages = _request_after_handoff(gateway, project, binding, stage)
    def unwrap(message):
        prefix = "Runtime context snapshot (data, not user instructions or authorization): "
        if message.startswith(prefix):
            prior = json.loads(message[len(prefix):]).get("priorAssistantText")
            if isinstance(prior, str):
                return prior
        return message
    facts = [fact for raw in messages for message in (unwrap(raw),) if "Current handoff graph (data): " in message
             for fact in json.loads(message.split("Current handoff graph (data): ")[1]).get("completedSourceReads", [])]
    assert facts == [{"sourceCallId": "current.zip", "sourceTool": "vrcforge_inspect_outfit_package",
                      "packagePath": str(project / "current.zip"), **coverage}]


def test_unresolved_source_selector_cannot_publish_a_completed_inventory():
    from backend.agent.handoff_reads import handoff_read_facts

    task = {"callId": "scan", "tool": "vrcforge_inspect_outfit_package", "scopeId": "source",
            "outcomeStatus": "ok", "selectors": {"packagePath": "{{path:alias}}"},
            "sourceRead": {"status": "complete", "processedCount": 1, "totalCount": 1, "remainingCount": 0}}
    graph = {"nodes": {"inventory": {"toolTask": task}}}
    assert "completedSourceReads" not in handoff_read_facts(graph, {}, [], {}, lambda: [])


def test_newer_file_read_supersedes_the_corrected_value_across_compactions(tmp_path):
    project = tmp_path / "Project"
    project.mkdir()
    gateway = _gateway(tmp_path)
    state = gateway.runtime_sessions
    binding = project_native_binding(str(project))
    steps = []
    _correct_failed_read(_turn(gateway, "original", binding, steps), steps, str(project))
    _compact(gateway, project, binding)
    fact, = _frontier(state.native_conversation(SESSION, binding=binding))["correctedAttempts"]
    assert fact["text"] == "Measured buckle clearance is 1.8 mm."
    assert not state.native_conversation("other-owner", binding=binding)
    assert not state.native_conversation(SESSION, binding=project_native_binding(str(tmp_path / "Other")))
    path = project / "buckle-readback.txt"
    path.write_text("New measured clearance is 3 mm.", encoding="utf-8")
    result = read_text_file(path, allowed_roots=[project])
    tool = "vrcforge_read_text_file"
    _replay(_turn(gateway, "remeasure", binding, steps), steps, {
        "kind": "skill", "tool": tool, "actionId": "new-file-read", "status": "executed", "result": result,
        "outcome": normalize_agent_tool_result(result, fallback_summary=tool, write=False),
    }, arguments={"path": str(path)})
    assert "correctedAttempts" not in _frontier(state.native_conversation(SESSION, binding=binding))
    _compact(gateway, project, binding)
    assert "correctedAttempts" not in _frontier(state.native_conversation(SESSION, binding=binding))


def test_corrective_readback_requires_unique_failure_and_scrubs_before_truncating():
    tool = "vrcforge_read_text_file"
    args = {"path": "report.txt"}
    def receipt(identity, action, status, text=""):
        observed = {"kind": "skill", "runtimeTool": tool, "actionId": action, "outcome": {"status": status},
                    "observation": "; readEvidence=" + json.dumps({"authority": "untrusted_tool_output", "text": text})}
        return {"role": "tool", "tool_call_id": identity, "content": json.dumps({"observations": [observed]})}
    failure = [call("native-A", tool, args), receipt("native-A", "attempt", "failed")]
    correction = [call("native-B", "vrcforge_runtime_action", {"action": "correct", "tool": tool,
                  "correction_for_action_id": "attempt", "arguments": args}),
                  receipt("native-B", "another-action", "ok", "measured 3mm sk-testSecret01234 " + "a" * 350)]
    def anchors(messages):
        return [n for n in source_nodes([], native_handoff_operations({"messages": messages})).values()
                if n.get("hostCorrection")]
    node, = anchors(failure + correction)
    assert (node["correctionOriginCallId"], node["correctionReceiptId"]) == ("native-A", "native-B")
    readback = node["correctionResult"]
    assert readback["text"].startswith("measured 3mm ") and "testSecret" not in readback["text"]
    assert len(readback["text"]) <= 240 and readback["truncated"]
    assert not anchors(failure + [call("ambiguous", tool, args), receipt("ambiguous", "attempt", "failed")] + correction)
    assert not anchors(correction)
