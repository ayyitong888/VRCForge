import json
from pathlib import Path

import pytest

from agent_handoff_guidance import guidance_continuation
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, native_runtime_observation
from agent_tool_result_reader import bind_tool_result_context, read_tool_result, retain_model_information
from context_compaction import MODEL_HANDOFF_PREFIX, compact_context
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


def test_compact_and_recover_server_delivered_wardrobe_section_with_a_gap():
    name = "vrcforge-avatar-wardrobe"
    package = Path(__file__).resolve().parents[1] / "artifacts" / "skills" / name
    file = "references/workflow.md"
    guide = (package / file).read_text(encoding="utf-8")
    identity = {"name": name, "file": file, "version": json.loads((package / "manifest.json").read_text(encoding="utf-8"))["version"]}
    start, end = guide.index("## 4."), guide.index("## 5.")

    def host_page(left, right, **changes):
        delivery = {**identity, "start": left, "end": right, "totalChars": len(guide),
                    "text": guide[left:right], **changes}
        return native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
            {"relatedContext": {"deliveries": [delivery]}}, ensure_ascii=False))

    compactor = _NarrativeCompactor("Continue checking the selected outfit.")
    state, planner, _, turn = fixture(compactor, prior=False, limit=64000)
    state.append_native_user("s", binding="b", message=host_page(start, end)["content"], human=False)
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Checking the outfit."})
    with planner.bind_turn({}):
        planner.maybe_compact_native_context(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"], turn.compaction
    assert guide[start:end].splitlines()[0] in "".join(compactor.prompts)
    [continuation] = [json.loads(row["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):]) for row in turn.snapshot()["messages"]
                      if row.get("runtimeObservation") and "archivedGuidanceReads" in row["content"]]
    [source] = continuation["archivedGuidanceReads"]
    assert source == {**identity, "archiveId": source["archiveId"], "bodyVisible": False,
                      "page": {"source": "related_context", "coordinates": "file", "textOffset": start, "textEnd": end, "textTotalChars": len(guide)}}
    need = {**identity, "archiveId": source["archiveId"], "textOffset": start,
            "detail": "Per-outfit fit procedure", "neededFor": "Check the active outfit."}
    middle = (start + end) // 2
    retained = [host_page(start, middle), host_page(middle + 1, end), host_page(middle, middle + 1, text=""),
                host_page(middle, middle + 1, version="different"), {"role": "user", "content": host_page(middle, middle + 1)["content"]}]
    status = guidance_continuation([source], (), retained, {}, need=need)
    assert status["guidanceRecovery"]["reader"]["arguments"] == {"archiveId": source["archiveId"]}
    assert len(status["archivedGuidanceReads"][0]["visiblePages"]) == 2
    retained.append(host_page(middle, middle + 1))
    assert "guidanceRecovery" not in guidance_continuation([source], (), retained, {}, need=need)
    with bind_tool_result_context("s", "later", "", [], recovery_lookup=turn.recoveries):
        recovered = read_tool_result({"archiveId": source["archiveId"]}, sanitize=sanitize_planner_observation_text)
    assert guide[start:end].splitlines()[0] in recovered["text"]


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
    assert "guidanceReadStatus" not in payload and "guidanceRecovery" not in payload
    sources = payload["archivedGuidanceReads"]
    assert len(sources) == (2 if mode in {"paged", "full"} else 1)
    if mode == "full":
        assert sources[1]["file"] == other["file"]
    assert sources[0]["name"] == arguments["name"] and sources[0]["file"] == arguments["file"]
    assert all(source["version"] == "1.2.0" and not source["bodyVisible"] for source in sources)
    if mode == "paged":
        assert [r["page"]["textOffset"] for r in sources] == [0, page["textOffset"]]
        assert all(r["page"]["hasMore"] for r in sources)
        first_page_only = [row for row in before["messages"]
                           if row.get("tool_call_id") == "read-guide"]
        for index, source in enumerate(sources):
            need = {**arguments, "archiveId": source["archiveId"], "textOffset": source["page"]["textOffset"],
                    "detail": "Anchor offset procedure", "neededFor": "Compare the anchor offsets."}
            projection = guidance_continuation(sources, (), first_page_only, {}, need=need)
            if index == 0:
                assert "guidanceRecovery" not in projection
            else:
                assert projection["guidanceRecovery"]["source"]["page"] == source["page"]
                assert projection["guidanceRecovery"]["reader"]["arguments"] == {"archiveId": source["archiveId"]}
        first, second = sources
        combined = {**first, "page": {**first["page"], "textEnd": second["page"]["textEnd"]}}
        need = {**need, "archiveId": first["archiveId"], "textOffset": first["page"]["textOffset"]}
        # Even coincident numbers in a serialized tool result refer to a different text.
        file_page = {**first, "page": {"source": "related_context", "coordinates": "file",
                                      **{key: first["page"][key] for key in ("textOffset", "textEnd", "textTotalChars")}}}
        assert "guidanceRecovery" in guidance_continuation([file_page], (), first_page_only, {}, need=need)
        assert "guidanceRecovery" in guidance_continuation([combined], (), first_page_only, {}, need=need)
        assert "guidanceRecovery" not in guidance_continuation([combined], (), before["messages"], {}, need=need)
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
    assert "guidanceReadStatus" not in second and "guidanceRecovery" not in second
    if fresh == "first_page":
        [visible] = inherited["visiblePages"]
        assert visible["textOffset"] == 0 < visible["textEnd"] < visible["textTotalChars"] and visible["hasMore"]
        need = {**args, "archiveId": inherited["archiveId"], "detail": "Final anchor group",
                "neededFor": "Compare the final anchor group."}
        recovery = guidance_continuation([inherited], (), messages, {}, need=need)["guidanceRecovery"]
        assert recovery["source"]["archiveId"] == inherited["archiveId"]
    with bind_tool_result_context("s", "later", "", [], recovery_lookup=turn.recoveries):
        read = read_tool_result({"archiveId": inherited["archiveId"]}, sanitize=sanitize_planner_observation_text)
    assert original in read["text"]


def test_compaction_exports_a_concrete_missing_step_with_exact_reader():
    compactor = _NarrativeCompactor("Inspect the active anchor bindings.")
    state, planner, model, turn = fixture(compactor, prior=False, limit=272000)
    tool = "vrcforge_read_installed_skill"
    args = {"name": "anchor-guide", "file": "references/anchors.md"}
    body = "Compare the marked anchors in the original baseline. " * 650
    _settle(state, tool, "read-original", args, planner.native_result_observation({
        "tool": tool, "status": "executed", "result": {"ok": True, **args, "content": body},
    }))
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": "Reviewing anchors."})
    with planner.bind_turn({}):
        planner.maybe_compact_native_context(_request(planner, turn.snapshot()), turn, force=True)
    snapshot = turn.snapshot()
    context = next(json.loads(row["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):])
                   for row in snapshot["messages"] if "archivedGuidanceReads" in str(row.get("content")))
    [source] = context["archivedGuidanceReads"]
    archive_id = source["archiveId"]
    old_line = f"继续前须先读取 `SKILL.md`，archive `{archive_id}`，`bodyVisible=false`。"
    action = "Compare the current anchor bindings with the original baseline."
    compactor.prose = {"reply": action + "\n" + old_line, "guidanceNeed": {
        "archiveId": archive_id, **args, "detail": "Baseline anchor comparison", "neededFor": action,
    }}
    state.append_native_user("s", binding="b", input_id="followup", message="Compare against the original baseline.")
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": "Earlier anchor observations. " * 150,
    })
    with planner.bind_turn({}):
        planner.maybe_compact_native_context(_request(planner, turn.snapshot()), turn, force=True)
    assert turn.compaction["applied"], json.dumps(turn.compaction)
    plan(planner, turn)
    messages = _messages(model.requests[-1])
    transmitted = json.dumps(messages, ensure_ascii=False)
    assert action in transmitted and old_line in transmitted
    continuation = next(row["content"] for row in messages if "archivedGuidanceReads" in str(row.get("content")))
    recovery = json.loads(continuation[continuation.index("{"):])["guidanceRecovery"]
    assert recovery["detail"] == "Baseline anchor comparison"
    assert recovery["neededFor"] == action
    assert recovery["source"] == {**args, "version": None, "archiveId": archive_id}
    assert recovery["reader"] == {"tool": "vrcforge_read_tool_result", "arguments": {"archiveId": archive_id}}
    args = recovery["reader"]["arguments"]
    with bind_tool_result_context("s", "later", "", [], recovery_lookup=turn.recoveries):
        while args:
            result = read_tool_result(args, sanitize=sanitize_planner_observation_text)
            if "textOffset" not in args:
                assert result["hasMore"]
            _settle(state, "vrcforge_read_tool_result", f"recovered-{result['textOffset']}", args,
                    planner.native_result_observation({"tool": "vrcforge_read_tool_result", "status": "executed", "result": result}))
            plan(planner, turn)
            context = next(row["content"] for row in _messages(model.requests[-1]) if "archivedGuidanceReads" in str(row.get("content")))
            pending = json.loads(context[context.index("{"):]).get("guidanceRecovery")
            args = result.get("nextRequest", {}).get("arguments")
            assert (pending["reader"]["arguments"] if pending else None) == args


def test_native_provider_history_suppresses_legacy_reread_only_in_generated_blocks():
    _, planner, _, _ = fixture(_NarrativeCompactor("Inspect the live anchors."), prior=False, limit=16000)
    archive_id = f"{'a' * 64}:3"
    locator = {"archiveId": archive_id, "name": "anchor-guide", "file": "SKILL.md", "bodyVisible": False}
    old_line = f"继续前须先读取 `SKILL.md`，archive `{archive_id}`，`bodyVisible=false`。"
    old_snapshot = {"archivedGuidanceReads": [locator], "guidanceReadStatus": "Read the archived Skill."}
    fact = "先不要保存，左臂还没验收；"
    after = "保留作者原装与用户体型。"
    mixed = f"{fact}`bodyVisible=false`，archive `{archive_id}`。{after}"
    history = [
        {"role": "assistant", "content": MODEL_HANDOFF_PREFIX + mixed + "\n" + old_line},
        native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(old_snapshot)),
        {"role": "user", "content": old_line},
    ]
    projected = planner._project_provider_history(history)
    assert projected[0]["content"] == MODEL_HANDOFF_PREFIX + fact + after
    assert json.loads(projected[1]["content"][len(NATIVE_RUNTIME_CONTEXT_PREFIX):]) == {"archivedGuidanceReads": [locator]}
    assert projected[2]["content"] == old_line
    assert old_line in history[0]["content"] and "guidanceReadStatus" in history[1]["content"]


def test_later_compaction_page_keeps_an_unresolved_guidance_need():
    archive = "a" * 64 + ":3"
    source = {"name": "anchor-guide", "file": "SKILL.md", "archiveId": archive}
    need = {**source, "detail": "Compare against the anchor baseline", "neededFor": "Read the baseline."}
    prompts = []
    def summarize(prompt):
        prompts.append(prompt)
        return {"reply": "Continue the anchor check.", **({"guidanceNeed": need} if len(prompts) == 1 else {})}

    result = compact_context(
        [{"role": "agent", "text": "Previous diagnostics."}], summarizer=summarize,
        handoff=True, native_narrative=True, real_context_limit=16000, prior_guidance=[source],
        task_inputs=[{"id": f"note-{i}", "source": "user", "text": f"Note {i} " + "历史留言" * 170} for i in range(60)],
    )
    assert result["ok"] and len(prompts) >= 2
    assert result["_guidanceNeed"] == need
