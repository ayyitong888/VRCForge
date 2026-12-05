import json

import pytest

from agent_tool_result_reader import bind_tool_result_context, read_tool_result, retain_model_information
from runtime_planner_service import sanitize_planner_observation_text
from tests.test_native_context_compaction import fixture, plan
from tests.test_native_model_handoff import _request
from tests.test_native_narrative_paging import _NarrativeCompactor
from tests.test_provider_protocol_clients import _native_chat_settings
from vrchat_blendshape_agent import build_openai_compatible_request_payload


def _settle(state, tool, call_id, arguments, observation):
    call = {"id": call_id, "type": "function", "function": {"name": "call_tool",
            "arguments": json.dumps({"tool": tool, "arguments": arguments})}}
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None, "tool_calls": [call]})
    state.settle_native_call("s", binding="b", call_id=call_id, content=json.dumps({"observations": [observation]}, ensure_ascii=False))


def _messages(request):
    return build_openai_compatible_request_payload(_native_chat_settings(), request["instructions"],
            native_messages=request["messages"], native_tools=request["tools"])["messages"]


@pytest.mark.parametrize("mode", ["full", "full_owner_text", "paged", "over_budget"])
def test_delivered_guidance_is_scoped_to_compact_and_recoverable_on_demand(mode):
    compactor = _NarrativeCompactor("Continue the authorized task using the manual.")
    state, planner, model, turn = fixture(compactor, prior=False, limit=16000)
    tool = "vrcforge_read_installed_skill"
    marker = "确认基线后核对每个锚点"
    followup = "Use the retained anchor group."
    unseen = "Only in undelivered part of the manual."
    if mode == "paged":
        body = ("ordinary line " * 189 + "\n\n" + marker + "。\n" + r"Path C:\private\case\confidential.asset"
                + "\n" + r"Path D:\secondary\retained.asset"
                + "\npassword=private-test-value\n" + "next line " * 1300 + followup + "more lines " * 2200 + unseen)
    else:
        body = "intro " * (18_000 if mode == "over_budget" else 300) + marker + " appendix" * 200
    arguments = {"name": "anchor-guide", "file": "references/anchors.md"}
    step = {"index": 0, "tool": tool, "status": "executed", "result": {
        "ok": True, **arguments, "version": "1.2.0", "content": body,
    }}
    if mode in {"paged", "full_owner_text"}:
        complete = planner.complete_model_information(step)
        step.update(retain_model_information("s", "current", "", step, {"text": complete}, sanitize_planner_observation_text))
    _settle(state, tool, "read-guide", arguments, planner.native_result_observation(step))
    if mode == "full":
        other = {**arguments, "file": "references/second.md"}
        _settle(state, tool, "read-other", other, planner.native_result_observation(
            {**step, "result": {**step["result"], **other}}))
    if mode == "paged":
        page_args = step["modelInformationRead"]["page"]["nextRequest"]["arguments"]
        with bind_tool_result_context("s", "current", "", [step]):
            page = read_tool_result(page_args, sanitize=sanitize_planner_observation_text)
        assert page["hasMore"]
        for call_id in ("page-two", "page-two-again"):
            _settle(state, "vrcforge_read_tool_result", call_id, page_args, planner.native_result_observation({
                "tool": "vrcforge_read_tool_result", "status": "executed", "result": page}))
    # This decision was made after those tool results reached the normal request.
    settings = _native_chat_settings()
    before = _request(planner, turn.snapshot())
    before_messages = _messages(before)
    before_text = json.loads(next(m["content"] for m in before_messages if m.get("tool_call_id") == "read-guide"))
    assert marker in json.dumps(before_text, ensure_ascii=False)
    if mode == "paged":
        all_receipts = [json.loads(m["content"]) for m in before_messages if m.get("role") == "tool"]
        sent = json.dumps(all_receipts, ensure_ascii=False)
        assert followup in sent and unseen not in sent
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "I will align the anchors next."})
    with planner.bind_turn({}):
        planner.maybe_compact_native_context(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"]
    compact_messages = [build_openai_compatible_request_payload(settings, prompt)["messages"][-1]["content"]
                        for prompt in compactor.prompts]
    compact_text = "\n".join(compact_messages)
    assert "Do not paraphrase them into a shorter rulebook" in compact_text
    if mode == "over_budget":
        assert marker not in compact_text and "omitted" in compact_text.lower()
    else:
        assert marker in compact_text
    if mode == "paged":
        assert compact_text.count(followup) == 1 and unseen not in compact_text
        assert "private-test-value" not in compact_text
        assert "confidential.asset" not in compact_text and "retained.asset" not in compact_text
        assert marker in compact_text
    plan(planner, turn)
    messages = _messages(model.requests[-1])
    text = json.dumps(messages, ensure_ascii=False)
    assert marker not in text and followup not in text and unseen not in text
    continuation = next(row["content"] for row in messages if "archivedGuidanceReads" in str(row.get("content")))
    payload = json.loads(continuation[continuation.index("{"):])
    guidance = payload["guidanceReadStatus"]
    assert "bodyVisible describes full body coverage; false can still include pages" in guidance
    assert "read_installed_skill reads the current installation" in guidance
    assert "For exact earlier content, use read_tool_result with archiveId" in guidance
    sources = payload["archivedGuidanceReads"]
    assert len(sources) == (2 if mode in {"paged", "full"} else 1)
    if mode == "full":
        assert sources[1]["file"] == other["file"]
    assert sources[0]["name"] == arguments["name"] and sources[0]["file"] == arguments["file"]
    assert all(source["version"] == "1.2.0" and not source["bodyVisible"] for source in sources)
    if mode == "paged":
        assert [r["page"]["textOffset"] for r in sources] == [0, page["textOffset"]]
        assert all(r["page"]["hasMore"] for r in sources)
    # Resolve the exact historical transaction via the same session reader.
    recovered = ""
    readback = None
    with bind_tool_result_context("s", "later-turn", "", [], recovery_lookup=turn.recoveries):
        args = {"archiveId": sources[0]["archiveId"]}
        while args:
            result = read_tool_result(args, sanitize=sanitize_planner_observation_text)
            recovered += result["text"]
            if marker in result["text"]:
                readback = (args, result)
            args = result.get("nextRequest", {}).get("arguments")
    assert marker in recovered
    args, result = readback
    _settle(state, "vrcforge_read_tool_result", "reopen", args, planner.native_result_observation({
        "tool": "vrcforge_read_tool_result", "status": "executed", "result": result}))
    plan(planner, turn)
    reopened = next(row for row in _messages(model.requests[-1]) if row.get("tool_call_id") == "reopen")
    assert args["archiveId"] in reopened["content"] and marker in reopened["content"]


@pytest.mark.parametrize("fresh", ["absent", "full", "first_page"])
def test_successive_compacts_use_actual_live_skill_body_and_inherit_recovery(fresh):
    compactor = _NarrativeCompactor("Continue checking the anchor guide.")
    state, planner, model, turn = fixture(compactor, prior=False, limit=64_000)
    tool = "vrcforge_read_installed_skill"
    args = {"name": "anchor-guide", "file": "references/anchors.md"}
    original = "Compare the marked anchors in the original receipt."
    step = {"tool": tool, "index": 0, "status": "executed", "result": {"ok": True, **args, "content": original}}
    _settle(state, tool, "read-original", args, planner.native_result_observation(step))
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Checking anchors."})

    def compact_and_resume():
        with planner.bind_turn({}):
            planner.maybe_compact_native_context(_request(planner, turn.snapshot()), turn, force=True)
        assert turn.compaction["applied"], turn.compaction
        plan(planner, turn)
        messages = _messages(model.requests[-1])
        continuation = next(row["content"] for row in messages if "archivedGuidanceReads" in str(row.get("content")))
        return messages, json.loads(continuation[continuation.index("{"):])

    _, first = compact_and_resume()
    [source] = first["archivedGuidanceReads"]
    state.append_native_user("s", binding="b", input_id="followup", message="Continue checking the same guide.")
    if fresh != "absent":
        # This read will be archived by the second compact. The later read of
        # the same file has a different call ID and stays in the provider tail.
        _settle(state, tool, "archived-again", args, planner.native_result_observation(step))
        fresh_text = "Newly delivered anchor details."
        step["result"]["content"] = fresh_text
        if fresh == "first_page":
            step["result"]["content"] += " more details" * 8000
            step.update(retain_model_information("s", "current", "", step,
                        {"text": planner.complete_model_information(step)}, sanitize_planner_observation_text))
        _settle(state, tool, "read-fresh", args, planner.native_result_observation(step))
    messages, second = compact_and_resume()
    [inherited] = second["archivedGuidanceReads"]
    assert inherited["version"] is None
    assert inherited["bodyVisible"] == (fresh == "full")
    assert (inherited["archiveId"] == source["archiveId"]) == (fresh == "absent")
    if fresh != "absent":
        live = next(row["content"] for row in messages if row.get("tool_call_id") == "read-fresh")
        assert fresh_text in live
    assert ("guidanceReadStatus" in second) == (fresh != "full")
    if fresh == "first_page":
        [visible] = inherited["visiblePages"]
        assert visible["textOffset"] == 0 < visible["textEnd"] < visible["textTotalChars"] and visible["hasMore"]
    with bind_tool_result_context("s", "later", "", [], recovery_lookup=turn.recoveries):
        read = read_tool_result({"archiveId": inherited["archiveId"]}, sanitize=sanitize_planner_observation_text)
    assert original in read["text"]
