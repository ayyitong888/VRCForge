import json
from zipfile import ZipFile

import pytest

from agent_handoff_graph import handoff_view, parse_handoff_graph
from agent_handoff_folding import pack_native_handoff, settled_operation_rows
from agent_handoff_operations import (
    lookup_native_handoff_receipt, native_archive_read_successors, native_handoff_operations,
    native_handoff_package_selector_archive, native_handoff_receipt_fields,
)
from agent_handoff_sources import source_nodes
from agent_tool_result_reader import bind_tool_result_context, read_tool_result
from backend.agent.handoff_reads import handoff_read_facts
from backend.compaction.completion_facts import handoff_next_action_section, receipt_evidence
from context_compaction import NATIVE_TRANSACTION_PREFIX, compact_context
from outfit_package_inspector import ArchiveInspectionIndex, inspect_outfit_package
from tests.test_handoff_package_preflight import native_plan


INSPECT = "vrcforge_inspect_outfit_package"
COMPLETE = {"status": "complete", "processedCount": 2, "totalCount": 2, "remainingCount": 0}


def _messages(parent, items, *, reverse_results=False):
    calls, results = [], []

    def emit(identity, name, arguments, body):
        calls.append({"id": identity, "type": "function",
                      "function": {"name": name, "arguments": json.dumps(arguments)}})
        results.append({"role": "tool", "tool_call_id": identity, "content": json.dumps(body)})

    steps, rows = [], []
    for key, step, observation in items:
        if parent:
            steps.append({"id": key, **step})
            rows.append({"stepId": key, **observation})
        else:
            emit(key, "call_tool", step, {"observations": [observation]})
    if parent:
        emit(parent, "call_batch", {"steps": steps},
             {"batch": {"count": len(steps), "notExecuted": []},
              "observations": rows[::-1] if reverse_results else rows})
    return [{"role": "assistant", "tool_calls": calls}, *results, {"role": "assistant", "content": "OK"}]


def _inspection(key, arguments, receipt):
    return (key, {"tool": INSPECT, "arguments": arguments},
            {"actionId": "act-" + key, "kind": "skill", "runtimeTool": INSPECT,
             "outcome": {"status": "ok"}, "handoffReceipt": receipt})


def _compact(messages, operations, prior=None, **options):
    entry = {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(messages[:-1])}
    result = compact_context([entry], summarizer=lambda _: "Summary.", handoff=True,
                             native_narrative=True, input_mode="native", real_context_limit=128000,
                             outstanding_operations=operations, prior_handoff=prior, **options)
    assert result["ok"], result
    return result, parse_handoff_graph(result["machineHandoff"])


def _original(snapshot, selector):
    def lookup(key, identity):
        assert key == "executionId"
        return lookup_native_handoff_receipt(snapshot, identity)

    with bind_tool_result_context("owner", "resume", "", [], handoff_lookup=lookup):
        page = read_tool_result(selector, sanitize=str)
        return json.loads(page["text"])


@pytest.mark.parametrize("parent,order,reverse", [
    (None, "AB", False), ("group", "AB", False), ("group", "BA", False), ("group", "AB", True),
])
def test_partial_and_complete_are_independent_in_operations_and_machine_handoff(parent, order, reverse):
    cursor = "archive_" + "a" * 32 + "_1"
    request = {"tool": INSPECT, "arguments": {"archiveCursor": cursor}}
    partial = {**COMPLETE, "status": "partial", "processedCount": 1, "remainingCount": 1, "nextRequest": request}
    items = [_inspection(key, {"packagePath": f"C:/{key}.zip"},
                         {"sourceRead": partial if key == "A" else COMPLETE}) for key in order]
    messages = _messages(parent, items, reverse_results=reverse)
    ops = native_handoff_operations({"messages": messages}, current_updates_only=True)
    assert {op["actionId"] for op in ops} == {"act-A", "act-B"}
    for op in ops:
        key = op["actionId"][-1]
        assert op["selectors"] == {"packagePath": f"C:/{key}.zip"}
        assert op["id"] == op["callId"] == (parent or key)
        if parent:
            assert op["stepId"] == key
    result, graph = _compact(messages, ops)
    tasks = {key: node for key, node in graph["nodes"].items() if node.get("toolTask")}
    assert {task["toolTask"]["actionId"]: task["status"] for task in tasks.values()} == {
        "act-A": "pending", "act-B": "done",
    }
    assert list(handoff_view(graph)["resumeReads"].values()) == [request]
    if parent:
        archive = native_handoff_package_selector_archive({"messages": messages})
        packed = parse_handoff_graph(pack_native_handoff(result["machineHandoff"], archive))
        facts = _facts(packed, archive)
        done, = facts["completedSourceReads"]
        assert (done["stepId"], done["packagePath"]) == ("B", "C:/B.zip")
        assert facts["unfinishedSourceReads"][0]["stepId"] == "A"
    edges = [(graph["nodes"][a], tasks[b]) for a, rel, b in graph["edges"] if rel == "attempt_of"]
    assert len(edges) == 2
    for attempt, task in edges:
        assert attempt["toolAttempt"]["actionId"] == task["toolTask"]["actionId"]
        if parent:
            assert attempt["toolAttempt"]["stepId"] == task["toolTask"]["stepId"]
    selector = {"executionId": parent, "stepId": "A"} if parent else {"executionId": "A"}
    assert _original({"compactionRecovery": [result["recovery"]]}, selector)["handoffReceipt"]["sourceRead"] == partial


def _facts(graph, archive):
    index = next((node for node in graph["nodes"].values() if node.get("settledOperationIndex")), {})
    return handoff_read_facts(graph, handoff_view(graph), list(settled_operation_rows(index)), archive, lambda: ())


def test_same_package_with_two_independent_cursors_advances_only_the_consumed_step():
    items = []
    for key in "ab":
        request = {"tool": INSPECT, "arguments": {"archiveCursor": "archive_" + key * 32 + "_1"}}
        read = {**COMPLETE, "status": "partial", "processedCount": 1, "remainingCount": 1, "nextRequest": request}
        items.append(_inspection(key, {"packagePath": "C:/shared.zip"}, {"sourceRead": read}))
    messages = _messages("group", items)
    first, graph = _compact(messages, native_handoff_operations({"messages": messages}))
    tasks = {node["toolTask"]["stepId"]: key for key, node in graph["nodes"].items() if node.get("toolTask")}
    assert set(tasks) == {"a", "b"}
    for source, relation, target in graph["edges"]:
        if relation == "attempt_of":
            assert tasks[graph["nodes"][source]["toolAttempt"]["stepId"]] == target
    continuation = items[0][2]["handoffReceipt"]["sourceRead"]["nextRequest"]
    messages = _messages("more", [_inspection("read", continuation["arguments"], {"sourceRead": COMPLETE})])
    ops = native_handoff_operations({"messages": messages}, prior_graph=graph, current_updates_only=True)
    _, updated = _compact(messages, ops, first["machineHandoff"])
    assert updated["nodes"][tasks["a"]]["status"] == "done"
    assert list(handoff_view(updated)["resumeReads"]) == [tasks["b"]]


@pytest.mark.parametrize("parent,order", [(None, "AB"), ("next", "AB"), ("next", "BA")])
def test_real_archive_page_rejoins_original_task_across_compaction(tmp_path, parent, order):
    reader = ArchiveInspectionIndex(tmp_path / "archive.sqlite", "owner")
    path = tmp_path / "A.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("one.png", b"")
        archive.writestr("two.png", b"")
    first = inspect_outfit_package(path, max_entries=1, archive_index=reader)
    request = first["sourceRead"]["nextRequest"]
    cursor = request["arguments"]["archiveCursor"]
    original = _messages("group" if parent else None, [
        _inspection("open", {"packagePath": str(path)}, native_handoff_receipt_fields({"tool": INSPECT, "result": first})),
        _inspection("other", {"packagePath": "C:/B.zip"}, {"sourceRead": COMPLETE}),
    ])
    snapshot = {"messages": original}
    archive = native_handoff_package_selector_archive(snapshot)
    prior, graph = _compact(original, native_handoff_operations(snapshot))
    task_id, = handoff_view(graph)["resumeReads"]
    last = inspect_outfit_package(None, archive_cursor=cursor, archive_index=reader)
    assert last["sourceRead"]["status"] == "complete"
    call, result = native_plan("B", package_path="C:/B.zip")
    items = {
        "A": _inspection("A", request["arguments"], native_handoff_receipt_fields({"tool": INSPECT, "result": last})),
        "B": ("B", json.loads(call["tool_calls"][0]["function"]["arguments"]),
              json.loads(result["content"])["observations"][0]),
    }
    messages = _messages(parent, [items[k] for k in order])
    assert native_archive_read_successors(messages) == {(INSPECT, cursor): None}
    view = handoff_view(graph)
    facts = handoff_read_facts(graph, view, [], archive, lambda: native_handoff_operations({"messages": messages}))
    assert not view.get("resumeReads") and "unfinishedSourceReads" not in facts
    fact, = facts["completedSourceReads"]
    assert fact["packagePath"] == str(path) and fact["processedCount"] == 2
    assert fact["sourceCallId"] == (parent or "A")
    if parent:
        assert fact["stepId"] == "A"
    current = {"messages": messages, "compactionRecovery": [prior["recovery"]], "handoffArchive": archive}
    ops = native_handoff_operations(current, current_updates_only=True, prior_graph=graph)
    after, updated = _compact(messages, ops, prior["machineHandoff"])
    assert not handoff_view(updated).get("resumeReads")
    task = updated["nodes"][task_id]
    assert task["status"] == "done" and task["toolTask"]["sourceRead"] == last["sourceRead"]
    assert len([node for node in updated["nodes"].values() if node.get("toolTask", {}).get("sourceRead")]) == 2
    packed = parse_handoff_graph(pack_native_handoff(after["machineHandoff"], archive))
    for current_graph in (updated, packed):
        facts = _facts(current_graph, archive)
        assert fact in facts["completedSourceReads"]
        assert cursor not in json.dumps(facts)


def test_next_action_keys_include_child_and_keep_the_reader_contract_when_folded():
    operations = [{"callId": "group", "stepId": k, "tool": INSPECT, "state": "partial",
                   "nextAction": {"tool": INSPECT, "arguments": {"packagePath": k}}} for k in "AB"]
    for budget in (1, 500):
        section = handoff_next_action_section([*operations, operations[0]], [], [], budget, 4000)
        rows = json.loads(section.splitlines()[1])
        assert [row["originalReceipt"] for row in rows] == [{"executionId": "group", "stepId": k} for k in "AB"]
        assert all(("nextAction" in row) == (budget == 500) for row in rows)
    assert not handoff_next_action_section(operations, [{"role": "tool", "tool_call_id": "group"}], [], 500, 4000)


def test_group_write_is_one_receipt_with_two_readable_members_and_a_distinct_sibling():
    items = [(k, {"tool": "edit", "arguments": {}}, {}) for k in ("read", "w1", "w2")]
    messages = _messages("group", items)
    suggestion = {"tool": "check", "arguments": {"jobId": "one"}}
    write = {"stepIds": ["w1", "w2"], "runtimeTool": "write_group", "kind": "write",
             "outcome": {"status": "done"}, "handoffReceipt": {"nextAction": suggestion}}
    data = json.loads(messages[1]["content"])
    data["observations"] = [{"stepId": "read", "runtimeTool": "inspect", "outcome": {"status": "ok"}}, write]
    messages[1]["content"] = json.dumps(data)
    snapshot = {"messages": messages}
    ops = native_handoff_operations(snapshot)
    assert len(ops) == len(source_nodes([], ops)) == 2
    assert [row["stepIds"] for row in ops if row.get("operationKind") == "write"] == [["w1", "w2"]]
    evidence = receipt_evidence(write, "group", 1)
    assert evidence["stepIds"] == ["w1", "w2"]
    assert _original(snapshot, evidence["originalReceipt"]) == write
    for step in write["stepIds"]:
        assert _original(snapshot, {"executionId": "group", "stepId": step}) == write
