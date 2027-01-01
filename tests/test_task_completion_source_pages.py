import json

import pytest

from tests.test_native_runtime_gateway import call, run, setup_gateway
from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result


def test_final_page_with_a_cursor_only_closes_the_same_source():
    loop = AgentTaskLoop("Read A and B")
    def page(path, offset, more):
        raw = {"ok": True, "hasMore": more, "nextOffset": offset + 4}
        return loop.record_action(kind="skill", tool="read_text", arguments={"path": path, "offset": offset},
                                  raw_result=raw, outcome={**raw, "status": "truncated" if more else "ok"})
    first = page("A.txt", 0, True)
    page("B.txt", 0, False)
    assert loop.unfinished_pagination_info()["actionId"] == first["actionId"]
    page("A.txt", 4, False)
    assert loop.unfinished_pagination_info() is None


@pytest.mark.parametrize("unrelated_first", [True, False])
def test_manual_continuation_is_available_separately_from_unrelated_complete_read(tmp_path, unrelated_first):
    tool = "vrcforge_read_text_file"
    requested = "author-manual.txt"
    other = "unrelated.txt"
    cursor = {"path": requested, "textOffset": 20}
    seen = []

    def read(arguments):
        seen.append((arguments["path"], arguments.get("textOffset", 0)))
        if arguments["path"] == other:
            return {"ok": True, "text": "Unrelated text."}
        if arguments.get("textOffset", 0) == 0:
            return {"ok": True, "text": "First page only.", "hasMore": True,
                    "nextRequest": {"tool": tool, "arguments": cursor}}
        assert arguments["textOffset"] == cursor["textOffset"]
        return {"ok": True, "text": "Use the supported variant.", "hasMore": False}

    def continue_manual(request):
        target = next(m for m in request["messages"] if m.get("tool_call_id") == "target")
        receipt, = json.loads(target["content"])["observations"]
        assert receipt["outcome"]["status"] == "truncated"
        assert receipt["next"]["arguments"] == cursor
        return call("continued", receipt["next"]["tool"], receipt["next"]["arguments"])

    def report(request):
        message = next(m for m in request["messages"] if m.get("tool_call_id") == "continued")
        receipt, = json.loads(message["content"])["observations"]
        assert "Use the supported variant." in receipt["observation"]
        return call("final", "vrcforge_runtime_action", {
            "action": "reply", "reply": "Read the entire manual. Use the supported variant.", "completion_claim": {
                "satisfied": True, "evidence_action_ids": [receipt["actionId"]]}})

    reads = [call("unrelated", tool, {"path": other}), call("target", tool, {"path": requested})]
    if not unrelated_first:
        reads.reverse()
    gateway, model, _ = setup_gateway(tmp_path, [
        *reads, continue_manual, report,
    ])
    gateway.register_tool(tool, "When to use: read a file. When NOT to use: writes.", "read/debug", read, write=False)
    result = run(gateway, tmp_path, message=f"Read all pages of {requested} and report its last constraint.")
    assert seen[-1] == (requested, 20)
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == "Read the entire manual. Use the supported variant."
    assert len(model.requests) == 4
    related = [a for a in result["plan"]["task"]["actions"] if a.get("continuedBy")]
    assert len(related) == 1
    assert related[0]["actionId"] == result["steps"][int(unrelated_first)]["actionId"]
    assert related[0]["continuedBy"] == result["steps"][-1]["actionId"]


@pytest.mark.parametrize(("objective", "completed", "optional", "required", "done"), [
    (r"请完整读取D:\Docs\Author-Manual.txt的内容", "d:/docs/author-manual.txt", "d:/docs/notes.txt", False, True),
    ("Read the selected document", "selected.txt", "notes.txt", True, True),
    ("Read long-manual.txt", "manual.txt", "notes.txt", False, False),
    ("Read the selected document", "selected.txt", "notes.txt", False, False),
])
def test_optional_page_requires_evidence_for_the_requested_source(objective, completed, optional, required, done):
    loop = AgentTaskLoop(objective)
    tool = "vrcforge_read_text_file"
    args = {"path": completed, "projectPath": "shared"}
    if required:
        loop.require_action(kind="skill", tool=tool, arguments=args)
    complete = {"ok": True, "text": "Whole first file.", "hasMore": False}
    cited = loop.record_action(kind="skill", tool=tool, arguments=args, raw_result=complete,
                               outcome=normalize_agent_tool_result(complete, write=False, fallback_summary="Read source"))
    cursor = {"tool": tool, "arguments": {"path": optional, "textOffset": 10}}
    page = {"ok": True, "status": "partial", "hasMore": True, "nextRequest": cursor}
    loop.record_action(kind="skill", tool=tool, arguments={"path": optional, "projectPath": "shared"}, raw_result=page,
                       outcome=normalize_agent_tool_result(page, write=False, fallback_summary="First page"))
    result = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "Checked",
                                 "completionClaim": {"satisfied": True, "evidenceActionIds": [cited["actionId"]]}})
    assert result["nextStep"] == "done"
    info = loop.unfinished_pagination_info()
    assert info is not None and info["nextRequest"] == cursor


def test_read_continuation_can_be_served_by_another_tool():
    loop = AgentTaskLoop("Read the complete source")
    cursor = {"tool": "read_source_page", "arguments": {"source": "original", "offset": 10}}
    page = {"ok": True, "status": "partial", "hasMore": True, "nextRequest": cursor}
    first = loop.record_action(kind="skill", tool="open_source", arguments={}, raw_result=page,
                               outcome=normalize_agent_tool_result(page, write=False, fallback_summary="First page"))
    final = {"ok": True, "hasMore": False}
    last = loop.record_action(kind="skill", tool=cursor["tool"], arguments=cursor["arguments"], raw_result=final,
                              outcome=normalize_agent_tool_result(final, write=False, fallback_summary="Last page"))
    result = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "Checked",
                                 "completionClaim": {"satisfied": True, "evidenceActionIds": [last["actionId"]]}})
    assert result["nextStep"] == "done"
    assert result["task"]["status"] == "reported"
    assert result["task"]["evidenceActionIds"] == [last["actionId"]]
    assert loop.unfinished_pagination_info() is None
    assert next(a for a in result["task"]["actions"] if a["actionId"] == first["actionId"])["continuedBy"] == last["actionId"]


def test_missing_cursor_keeps_a_known_partial_source_unverified():
    loop = AgentTaskLoop("Read the whole user guide")
    for path, result in [("other", {"ok": True, "text": "Complete"}),
                         ("user guide", {"ok": True, "text": "First portion", "hasMore": True})]:
        action = loop.record_action(kind="skill", tool="read", arguments={"path": path}, raw_result=result,
                                    outcome=normalize_agent_tool_result(result, write=False, fallback_summary="Read"))
        if path == "other":
            unrelated_id = action["actionId"]
    result = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "Whole guide read",
                                 "completionClaim": {"satisfied": True, "evidenceActionIds": [unrelated_id]}})
    assert result["nextStep"] == "done"
    info = loop.unfinished_pagination_info()
    assert info is not None and "remainingPages" not in info
    assert "taskCompletion" not in result
    assert action["outcome"]["next"]["action"] == "follow_instruction"
    assert "cursor" not in action["outcome"]["next"]["instruction"]


def retained_page(loop, request, *, total, returned, next_arguments=None, text=None):
    raw = {
        "ok": True,
        "schema": "vrcforge.tool_result_page.v1",
        "resultRef": request["resultRef"],
        "source": request.get("source", "result"),
        "sourceStep": 107,
        "sourceTool": "vrcforge_run_validation_report",
        "jsonPointer": request["jsonPointer"],
        "offset": request["offset"],
        "totalItems": total,
        "returnedItems": returned,
        "hasMore": next_arguments is not None,
        **({"textOffset": request["textOffset"]} if "textOffset" in request else {}),
    }
    tool = "vrcforge_read_tool_result"
    if next_arguments is not None:
        raw["nextRequest"] = {"tool": tool, "arguments": next_arguments}
    if text is not None:
        raw.update(textTotalChars=516, items=[{"value": text}])
    return loop.record_action(kind="skill", tool=tool, arguments=request, raw_result={"result": raw},
                              outcome=normalize_agent_tool_result(raw, write=False, fallback_summary="Read page"))


@pytest.mark.parametrize("limit", [20, 10])
def test_retained_continuation_with_omitted_default_closes_parent_page(limit):
    loop = AgentTaskLoop("Read avatar findings")
    first_args = {"resultRef": "result_" + "a" * 32, "jsonPointer": "/findings", "offset": 0, "limit": 25}
    followup = {**first_args, "source": "result", "offset": 15, "limit": 20}
    first = retained_page(loop, first_args, total=25, returned=15, next_arguments=followup)
    first_page = loop.pagination_display(first["actionId"])
    assert first_page == {"hasMore": True, "offset": 0, "totalItems": 25, "returnedItems": 15,
                          "sourceKey": first_page["sourceKey"]}
    pending = loop.unfinished_pagination_info()
    assert pending["sourceTool"] == "vrcforge_run_validation_report"
    assert pending["sourceStep"] == 107 and pending["jsonPointer"] == "/findings"
    assert pending["nextRequest"]["arguments"] == followup
    assert "remainingPages" not in pending

    final = retained_page(loop, {**first_args, "offset": 15, "limit": limit}, total=25, returned=10)

    assert loop.unfinished_pagination_info() is None
    assert loop.pagination_display(final["actionId"]) == {
        "hasMore": False, "offset": 15, "totalItems": 25, "returnedItems": 10,
        "sourceKey": first_page["sourceKey"],
    }
    assert loop.snapshot()["actions"][0]["continuedBy"] == final["actionId"]


@pytest.mark.parametrize("other_selector", [
    {"resultRef": "result_" + "b" * 32},
    {"source": "owner_model"},
    {"jsonPointer": "/warnings"},
    {"offset": 16},
    {"matchNameOrPath": "First warning"},
])
def test_different_retained_page_cannot_close_pending_page(other_selector):
    loop = AgentTaskLoop("Read avatar findings")
    first_args = {"resultRef": "result_" + "a" * 32, "jsonPointer": "/findings", "offset": 0, "limit": 20}
    followup = {**first_args, "source": "result", "offset": 15}
    first = retained_page(loop, first_args, total=25, returned=15, next_arguments=followup)
    unrelated = retained_page(loop, {**followup, **other_selector}, total=25, returned=10)

    assert loop.unfinished_pagination_info()["actionId"] == first["actionId"]
    assert loop.pagination_display(first["actionId"])["sourceKey"] != loop.pagination_display(unrelated["actionId"])["sourceKey"]


def test_retained_text_continuation_uses_its_own_cursor():
    loop = AgentTaskLoop("Read complete findings text")
    first_args = {"resultRef": "result_" + "a" * 32, "jsonPointer": "/details", "offset": 0, "textOffset": 0}
    followup = {**first_args, "source": "result", "textOffset": 512, "limit": 6}
    first = retained_page(loop, first_args, total=1, returned=1, next_arguments=followup)
    wrong = retained_page(loop, {**first_args, "textOffset": 513}, total=1, returned=1)

    assert loop.unfinished_pagination_info()["cursor"] == 512
    source_key = loop.pagination_display(first["actionId"])["sourceKey"]
    assert loop.pagination_display(wrong["actionId"])["sourceKey"] != source_key

    final = retained_page(loop, {**first_args, "textOffset": 512}, total=1, returned=1, text="末页结果")
    assert loop.unfinished_pagination_info() is None
    assert loop.pagination_display(final["actionId"]) == {
        "hasMore": False, "offset": 512, "textLength": 4, "totalChars": 516, "sourceKey": source_key,
    }
