"""Internal result paging is an observation, not an implicit task obligation."""
import json
import re

import pytest

from tests.test_native_call_batch import batch, batch_result
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from agent_task_loop import AgentTaskLoop


def result_reference(request, call_id):
    receipt = next(message for message in request["messages"] if message.get("tool_call_id") == call_id)
    return re.search(r"\bresult_[0-9a-f]{32}\b", receipt["content"]).group()


def test_read_pages_can_follow_the_published_offset_without_repeating_the_scan(tmp_path):
    def pages(request):
        args = {"resultRef": result_reference(request, "inspect"), "jsonPointer": "/items", "limit": 2}
        return batch(
            {"id": "first", "tool": "vrcforge_read_tool_result", "arguments": args},
            {"id": "next", "tool": "vrcforge_read_tool_result", "arguments": {
                **args, "offset": {"$from": "first", "pointer": "/nextOffset"}}},
        )

    gateway, model, calls = setup_gateway(tmp_path, [
        call("inspect", "vrcforge_get_gameobject", {"gameObjectPath": "Avatar"}), pages, finish,
    ])
    values = [{"name": f"Item {i}", "detail": "data " * 80} for i in range(100)]
    gateway.register_tool("vrcforge_get_gameobject", "Inspect.", "plan/preview",
                          lambda args: calls.append(args) or {"ok": True, "items": values}, write=False)
    run(gateway, tmp_path, maxAgenticTurns=3)
    receipt = batch_result(model)
    assert len(calls) == 1 and receipt["batch"]["notExecuted"] == []
    first, second = (json.loads(row["observation"].split("; retainedResultPage=", 1)[1])
                     for row in receipt["observations"])
    assert first["hasMore"] and second["offset"] == first["nextRequest"]["arguments"]["offset"] == 2
    assert second["resultRef"] == first["resultRef"]


def test_last_page_with_omitted_values_keeps_each_field_readable_in_the_same_batch(tmp_path):
    def fields(request):
        ref = result_reference(request, "inspect")
        return batch(*[
            {"id": identity, "tool": "vrcforge_read_tool_result",
             "arguments": {"resultRef": ref, "jsonPointer": pointer, "limit": 1}}
            for identity, pointer in [
                ("index", "/groups"), ("first", "/groups/0/items/0/name"), ("second", "/groups/0/items/1/name"),
            ]
        ])

    gateway, model, _ = setup_gateway(tmp_path, [
        call("inspect", "vrcforge_get_gameobject", {"gameObjectPath": "Avatar"}), fields, finish,
    ])
    calls = []
    values = [{"name": f"Item {i}", "detail": "data " * 80} for i in range(100)]

    def inspect(args):
        calls.append(args)
        return {"ok": True, "groups": [{"items": values}]}

    gateway.register_tool("vrcforge_get_gameobject", "Inspect a scene object.", "plan/preview", inspect, write=False)
    run(gateway, tmp_path, maxAgenticTurns=3)
    receipt = batch_result(model)
    rows = receipt["observations"]
    assert len(calls) == 1 and [r["stepId"] for r in rows] == ["index", "first", "second"]
    pages = [json.loads(r["observation"].split("; retainedResultPage=", 1)[1]) for r in rows]
    assert pages[0]["hasMore"] is False and pages[0]["previewTruncated"] is True
    assert pages[0]["items"][0]["nextRequest"]["arguments"]["jsonPointer"] == "/groups/0"
    assert [p["items"][0]["value"] for p in pages[1:]] == [values[0]["name"], values[1]["name"]]
    assert [r["outcome"]["status"] for r in rows] == ["truncated", "ok", "ok"]
    assert receipt["batch"]["incompleteStepIds"] == ["index"]
    assert receipt["batch"]["notExecuted"] == []


def test_failed_optional_result_page_does_not_poison_later_evidence(tmp_path):
    refs = []

    def read_page(pointer):
        def reply(request):
            def visit(value):
                if isinstance(value, dict):
                    if str(value.get("resultRef", "")).startswith("result_"):
                        refs.append(value["resultRef"])
                    for child in value.values():
                        visit(child)
                elif isinstance(value, list):
                    for child in value:
                        visit(child)
            if not refs:
                for message in request["messages"]:
                    if message["role"] == "tool":
                        visit(json.loads(message["content"]))
                        refs.extend(re.findall(r"result_[0-9a-f]{32}", message["content"]))
            assert refs, "The model must receive an actual current-turn reference"
            return call(pointer, "vrcforge_read_tool_result", {
                "resultRef": refs[0], "jsonPointer": pointer, "limit": 1,
            })
        return reply

    gateway, model, _ = setup_gateway(tmp_path, [
        call("inspect", "vrcforge_get_gameobject", {"gameObjectPath": "Avatar"}),
        read_page("/controls"),
        read_page("/wardrobeCandidates/0/controls"),
        {"role": "assistant", "content": "Read the first page; more results remain."},
    ])
    gateway.register_tool(
        "vrcforge_get_gameobject", "When to use: inspect. When NOT to use: write.",
        "plan/preview", lambda args: {
            "ok": True, "wardrobeCandidates": [{"controls": [
                {"name": "Outfit" + str(i), "description": "evidence " * 200}
                for i in range(30)
            ]}],
        },
        write=False,
    )
    result = run(gateway, tmp_path)
    readers = [s for s in result["steps"] if s.get("tool") == "vrcforge_read_tool_result"]
    assert [s["status"] for s in readers] == ["failed", "executed"], json.dumps({
        "steps": [(s.get("tool"), s.get("status")) for s in result["steps"]],
        "plan": {k: result["plan"].get(k) for k in ("nextStep", "reply", "plannerFailure")},
    })
    assert "Requested result field is unavailable" in json.dumps(readers[0])
    assert readers[1]["result"]["hasMore"] is True
    assert "Outfit0" in json.dumps(readers[1]["result"])
    assert result["plan"]["reply"].startswith("Read the first page; more results remain.")
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["task"]["status"] == "reported"
    assert result["turnStatus"]["status"] == "completed"
    assert not result["task"]["requirements"] and not result["plan"].get("completionGate")
    assert len(model.requests) == 4


def test_explicitly_required_reader_failure_still_blocks_completion():
    loop = AgentTaskLoop("Read the required evidence")
    args = {"resultRef": "result_" + "a" * 32, "jsonPointer": "/controls"}
    loop.require_action(kind="skill", tool="vrcforge_read_tool_result", arguments=args)
    loop.record_action(
        kind="skill", tool="vrcforge_read_tool_result", arguments=args,
        raw_result={"ok": False, "error": "Requested result field is unavailable"},
        outcome={"status": "failed", "summary": "Requested result field is unavailable"},
    )
    gated = loop.gate_terminal({
        "planner": "llm", "nextStep": "done", "reply": "Checked",
        "completionClaim": {"satisfied": True},
    })
    assert gated["nextStep"] == "tool_failed"


@pytest.mark.parametrize("followup", ["next-page", "other-field", "other-result", "direct-final", "shell-page", "planner-failure"])
def test_validation_findings_pagination_at_turn_end(tmp_path, followup, monkeypatch):
    def read_first_page(request):
        return call("findings-first", "vrcforge_read_tool_result", {
            "resultRef": result_reference(request, "report"), "source": "result",
            "jsonPointer": "/findings", "offset": 0, "limit": 15,
        })

    def read_followup(request):
        reference = result_reference(request, "report")
        first = next(message for message in request["messages"] if message.get("tool_call_id") == "findings-first")
        observation = json.loads(first["content"])["observations"][0]
        facts = json.JSONDecoder().raw_decode(observation["observation"].split("sourceCompleteness=", 1)[1])[0][0]["facts"]
        assert (facts["offset"], facts["returnedItems"], facts["totalItems"], facts["hasMore"]) == (0, 15, 25, True)
        cursor = observation["next"]["arguments"]
        assert cursor == {
            "resultRef": reference, "source": "result", "jsonPointer": "/findings", "offset": 15, "limit": 15,
        }
        arguments = {key: value for key, value in cursor.items() if key != "source"}
        if followup in {"other-field", "direct-final"}:
            arguments.update(jsonPointer="/warnings", offset=0)
        if followup == "other-result":
            arguments.update(resultRef=result_reference(request, "second-report"))
            assert arguments["resultRef"] != reference
        if followup == "planner-failure":
            raise RuntimeError("Fixture provider did not return a reply")
        page = call("followup", "vrcforge_read_tool_result", arguments)
        if followup == "shell-page":
            batch = call("inspect", "vrcforge_runtime_action", {"action": "shell", "shell_command": "Get-Location"})
            batch["tool_calls"].extend(page["tool_calls"])
            return batch
        return page

    original = "The validation report is available.\n\nThe wardrobe scene was saved."

    def final(request):
        if followup == "direct-final":
            return {"role": "assistant", "content": original}
        finishing = finish(request)
        final_call = finishing["tool_calls"][0]
        function = final_call["function"]
        function["arguments"] = json.dumps({**json.loads(function["arguments"]), "reply": original})
        return finishing

    replies = [call("report", "vrcforge_get_gameobject", {"gameObjectPath": "Avatar"}), read_first_page]
    if followup == "other-result":
        replies.append(call("second-report", "vrcforge_get_gameobject", {"gameObjectPath": "Other"}))
    gateway, model, _ = setup_gateway(tmp_path, [*replies, read_followup, final])
    gateway.register_tool(
        "vrcforge_get_gameobject", "When to use: inspect. When NOT to use: write.", "plan/preview",
        lambda args: {"ok": True, "findings": [{"id": i} for i in range(25)], "warnings": ["fixture"]},
        write=False,
    )

    dispatched = []

    def shell(params, **kwargs):
        dispatched.append(params["command"])
        return {"status": "done", "result": {"status": "done", "ok": True, "exitCode": 0, "processTreeIdle": True},
                "outcome": {"status": "pending", "persistenceState": "unknown"}}

    monkeypatch.setattr(gateway.shell, "execute", shell)
    result = run(gateway, tmp_path, maxAgenticTurns=10)
    if followup == "planner-failure":
        assert len(model.requests) == 3
        assert result["plan"]["plannerFailed"]
        return
    if followup == "shell-page":
        assert dispatched == ["Get-Location"]
        ids = [m["tool_call_id"] for m in model.requests[-1]["messages"] if m["role"] == "tool"]
        assert ids[-2:] == ["inspect", "followup"]
    assert result["plan"]["nextStep"] == "done"
    assert result["plan"]["reply"] == original
    assert result["timeline"][-1]["payload"]["summary"] == original
    page_events = [item["payload"]["pagination"] for item in result["timeline"]
                   if item["kind"] == "tool_result" and item["payload"].get("tool") == "vrcforge_read_tool_result"]
    first_page, last_page = page_events
    assert (first_page["offset"], first_page["returnedItems"], first_page["totalItems"], first_page["hasMore"]) == (0, 15, 25, True)
    assert last_page["hasMore"] is False
    assert len(model.requests) == len(replies) + 2
    if followup in {"next-page", "shell-page"}:
        assert (last_page["offset"], last_page["returnedItems"], last_page["totalItems"]) == (15, 10, 25)
        assert first_page["sourceKey"] == last_page["sourceKey"]
    else:
        assert first_page["sourceKey"] != last_page["sourceKey"]


def test_required_page_remains_available_after_verified_write():
    loop = AgentTaskLoop("Read all pages and save the selection")
    args = {"resultRef": "result_" + "a" * 32, "jsonPointer": "/controls"}
    loop.require_action(kind="skill", tool="vrcforge_read_tool_result", arguments=args)
    page = loop.record_action(
        kind="skill", tool="vrcforge_read_tool_result", arguments=args,
        raw_result={"ok": True, "hasMore": True, "nextOffset": 20},
        outcome={"status": "truncated", "hasMore": True, "nextOffset": 20},
    )
    loop.record_action(kind="write", tool="fixture_write", arguments={}, raw_result={"ok": True},
                       outcome={"status": "done", "verification": {"state": "passed"}})
    assert loop.unfinished_pagination_info(settled=True)["actionId"] == page["actionId"]
