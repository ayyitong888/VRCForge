from backend.context import assembly as context_assembly
from backend.context import observations
from backend.context import prompt as legacy_prompt
import json
from unittest.mock import patch

import pytest

from backend.context.observations import sanitize_planner_observation_text as sanitize
from agent_tool_result_reader import (
    MAX_PAGE_CHARS, TOOL_NAME, bind_tool_result_context, observation_result_continuation,
    page_next_request_arguments, read_tool_result, result_continuation, result_reference,
)


def retained(result, *, tool="vrcforge_scan_fx_animator", index=0, action="same-action"):
    step = {"index": index, "actionId": action, "tool": tool, "status": "executed", "result": result}
    step["resultRead"] = result_continuation("session", "turn", "project", step, sanitize)
    return step


def read(step, **params):
    return read_tool_result({"resultRef": step["resultRead"]["resultRef"], **params}, sanitize=sanitize)


@pytest.mark.parametrize("window,counts", [({}, [20, 20, 9]), ({"limit": 6}, [6] * 8 + [1])])
def test_short_rows_use_available_page_space_unless_window_is_explicit(window, counts):
    rows = [{"name": f"Shape{i}", "value": i} for i in range(49)]
    step = retained({"rows": rows})
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/rows", **window)
        received = []
        for count in counts:
            assert page["offset"] == len(received)
            assert page["returnedItems"] == count
            received.extend(item["value"] for item in page["items"])
            if page["hasMore"]:
                page = read_tool_result(page_next_request_arguments(page), sanitize=sanitize)
        assert received == rows
        assert not page["hasMore"] and "nextRequest" not in page


def test_missing_model_field_points_to_the_readable_raw_source():
    step = retained({"managers": [{"name": "manager"}]})
    step["modelInformation"] = {"retainedBy": "agent_tool_result_reader", "authority": "untrusted_tool_output",
                                "payload": {"text": "One manager."}}
    step["modelInformationRead"] = {"resultRef": step["resultRead"]["resultRef"]}
    with bind_tool_result_context("session", "turn", "project", [step]):
        missing = read(step, jsonPointer="/managers", source="owner_model", offset=0, limit=1,
                       matchNameOrPath="manager")
        assert missing["ok"] is False
        retry = missing["next"]["arguments"]
        assert retry == {"resultRef": step["resultRead"]["resultRef"], "source": "result",
                         "jsonPointer": "/managers", "offset": 0, "limit": 1,
                         "matchNameOrPath": "manager"}
        page = read_tool_result(retry, sanitize=sanitize)
        assert page["source"] == "result" and page["jsonPointer"] == "/managers"
        assert page["items"][0]["value"] == {"name": "manager"}
        absent = read(step, jsonPointer="/elsewhere", source="owner_model")
        assert absent["next"]["arguments"]["source"] == "owner_model"


def scan_result():
    return {"parameters": [{"name": f"Parameter{i}", "type": "Bool"} for i in range(27)] + [
        {"name": "衣柜", "type": "Int", "default_int": 0, "used_by_condition": True}],
        "layers": [{"name": "Wardrobe", "states": [{"name": "Rest"}]}]}


def test_lookup_pages_exact_public_members_and_preserves_source_coordinates():
    rows = [{"name": f"Variant {index}"} for index in range(86)]
    rows[15] = {"privatePath": "Assets/Target.prefab"}
    rows[40] = {"name": "Target", "assetPath": "Assets/Target.prefab"}
    rows[85] = {"name": "Target", "path": "Assets/Alt/Target.prefab"}
    step = retained({"prefabCandidates": rows, "otherCandidates": [rows[40]],
                     "keyed": {"name/with~escapes": {"id": "probe"}}})
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/prefabCandidates", matchNameOrPath="Target", limit=1)
        assert page["lookup"]["retainedItems"] == 86
        assert page["totalItems"] == 2 and page["hasMore"] is True
        assert observations.model_source_completeness({"tool": TOOL_NAME, "result": page}) == []
        assert page["items"][0]["jsonPointer"] == "/prefabCandidates/40"
        request = page_next_request_arguments(page)
        assert request and request["matchNameOrPath"] == "Target"
        following = read_tool_result(request, sanitize=sanitize)
        assert following["items"][0]["jsonPointer"] == "/prefabCandidates/85"
        assert following["hasMore"] is False
        exact = read(step, jsonPointer="/prefabCandidates", matchNameOrPath="Assets/Target.prefab")
        assert [item["value"] for item in exact["items"]] == [rows[40]]
        keyed = read(step, jsonPointer="/keyed", matchNameOrPath="name/with~escapes")
        assert keyed["items"][0]["jsonPointer"] == "/keyed/name~1with~0escapes"
        assert [item["value"] for item in read(step, jsonPointer=keyed["items"][0]["jsonPointer"])["items"]] == ["probe"]
        assert read(step, jsonPointer="/prefabCandidates", matchNameOrPath="Targ")["items"] == []
    with bind_tool_result_context("other", "turn", "project", [step]):
        with pytest.raises(PermissionError):
            read(step, jsonPointer="/prefabCandidates", matchNameOrPath="Target")


def test_exact_lookup_miss_preserves_source_paging_and_filter_scope():
    scan = retained({"items": [{"name": f"Item{index}"} for index in range(10)],
                     "totalCount": 726, "offset": 0, "hasMore": True,
                     "nextRequest": {"avatarPath": "Avatar", "offset": 10, "maxItems": 10,
                                     "outputPath": "", "refreshAssets": False}},
                    tool="vrcforge_scan_avatar_items")
    face = retained({"blendshapes": [], "filterScope": "face", "selectedAvatar": {"avatarPath": "Avatar"},
                     "blendshapeNames": ["SomeShape"], "rendererPaths": ["Avatar/Body"]},
                    tool="vrcforge_scan_blendshapes", index=1)
    outfit = retained({"prefabCandidates": [{"path": f"Assets/Urban Grace/Color {index}.prefab"} for index in range(36)]},
                      tool="vrcforge_inspect_outfit_package", index=2)
    with bind_tool_result_context("session", "turn", "project", [scan, face, outfit]):
        past = read(scan, jsonPointer="/items", offset=726)
        assert past["items"] == [] and not past["hasMore"]
        head = read(scan, jsonPointer="/items", matchNameOrPath="Head")
        assert head["totalItems"] == 0 and head["hasMore"] is False
        assert head["lookup"]["sourceCoverage"] == {"scope": "source_page", "offset": 0, "totalItems": 726, "hasMore": True}
        assert head["lookup"]["sourceNextRequest"] == {
            "tool": scan["tool"], "arguments": {"avatarPath": "Avatar", "offset": 10, "maxItems": 10},
        }
        shapes = read(face, jsonPointer="/blendshapes", matchNameOrPath="SomeShape")
        assert shapes["lookup"]["sourceCoverage"]["filterScope"] == "face"
        assert shapes["lookup"]["sourceRequery"] == {
            "tool": face["tool"], "arguments": {"avatarPath": "Avatar", "scope": "all", "blendshapeNames": ["SomeShape"], "rendererPaths": ["Avatar/Body"]},
        }
        dresses = read(outfit, jsonPointer="/prefabCandidates", matchNameOrPath="Urban Grace")
        assert dresses["totalItems"] == 0
        assert dresses["lookup"]["matchMode"] == "exact"
        browse = dresses["lookup"]["browseRequest"]
        assert read_tool_result(browse["arguments"], sanitize=sanitize)["totalItems"] == 36


@pytest.mark.parametrize(("tool", "field"), [
    ("vrcforge_scan_blendshapes", "blendshapes"),
    ("vrcforge_scan_fx_animator", "parameters"),
    ("vrcforge_scan_avatar_items", "items"),
])
def test_observation_starts_at_the_only_large_result_collection(tool, field):
    rows = [{"name": f"Item {index}"} for index in range(32)]
    step = retained({"summary": {"count": len(rows)}, "avatars": [{"name": "Avatar"}], field: rows}, tool=tool)
    _, observation = observation_result_continuation(step, {}, sanitize)
    assert step["resultRead"]["nextRequest"]["arguments"]["jsonPointer"] == ""
    request = observation["nextRequest"]["arguments"]
    assert request["jsonPointer"] == "/" + field and request["offset"] == 0
    with bind_tool_result_context("session", "turn", "project", [step]):
        assert read_tool_result(request, sanitize=sanitize)["items"][0]["value"] == rows[0]


def test_observation_keeps_explicit_cursor_and_does_not_guess_between_large_collections():
    rows = [{"name": f"Item {index}"} for index in range(32)]
    step = retained({"parameters": rows, "layers": rows})
    assert observation_result_continuation(step, {}, sanitize)[1]["nextRequest"]["arguments"]["jsonPointer"] == ""
    step["resultRead"]["nextRequest"]["arguments"].update(jsonPointer="/layers", offset=3)
    observation = observation_result_continuation(step, {"layers": rows[:3]}, sanitize)[1]
    assert observation["nextRequest"]["arguments"]["jsonPointer"] == "/layers"
    assert observation["nextRequest"]["arguments"]["offset"] == 3


@pytest.mark.parametrize("lookup", [False, True])
def test_real_gateway_issues_current_turn_ref_and_reader_recovers_tail_parameter(lookup):
    import test_agent_loop_p0 as loop_tests
    fixture = loop_tests.AgentLoopP0Tests("test_loaded_skill_policy_blocks_disallowed_tool_then_allows_real_evidence")
    fixture.setUp()
    gateway = fixture.gateway
    name = "vrcforge_test_rich_scan"
    gateway.register_tool(name, "When to use: inspect fixture. When NOT to use: writes.", "read/debug", lambda _: scan_result(), effect="read")
    seen = []

    def planner(*args, **kwargs):
        state = kwargs.get("loop_state") or []
        if not state:
            return {"planner": "llm", "skillNeeded": True, "skillTool": name, "skillParams": {}, "continueLoop": True, "nextStep": "call_skill"}
        seen.append(state[-1])
        if len(state) == 1:
            observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, gateway.turns.runtime_planner.projection, state[-1])
            assert "resultContinuation=" in observation
            continuation = state[-1]["resultRead"]
            assert any(row["jsonPointer"] == "/parameters" and row["count"] == 28 for row in continuation["collections"])
            target = {"matchNameOrPath": "衣柜"} if lookup else {"offset": 26, "limit": 1}
            return {"planner": "llm", "skillNeeded": True, "skillTool": "vrcforge_read_tool_result",
                    "skillParams": {"resultRef": continuation["resultRef"], "jsonPointer": "/parameters", **target},
                    "continueLoop": True, "nextStep": "call_skill"}
        if len(state) == 2 and not lookup:
            request = state[-1]["result"]["nextRequest"]
            assert request["arguments"]["jsonPointer"] == "/parameters"
            assert request["arguments"]["offset"] == 27
            return {"planner": "llm", "skillNeeded": True, "skillTool": request["tool"],
                    "skillParams": request["arguments"], "continueLoop": True, "nextStep": "call_skill"}
        assert state[-1]["result"]["items"][0]["value"] == scan_result()["parameters"][27]
        observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, gateway.turns.runtime_planner.projection, state[-1])
        assert "衣柜" in observation and '"type":"Int"' in observation
        return {"planner": "llm", "reply": "衣柜 Int", "nextStep": "done",
                "completionClaim": {"satisfied": True, "evidenceActionIds": [step["actionId"] for step in state]}}

    try:
        with patch.object(gateway.turns.runtime_planner, "plan_agent_turn", side_effect=planner):
            response = gateway.turns.run_turn({"message": "Inspect the supplied parameter result", "session_id": "reader-test"})
        assert response["plan"]["nextStep"] == "done"
        expected_readers = 1 if lookup else 2
        assert [step["tool"] for step in response["steps"]] == [name] + [TOOL_NAME] * expected_readers
        assert len(seen) == expected_readers + 1
    finally:
        gateway._tools.pop(name, None)
        fixture.tearDown()


def test_result_hint_reuses_dispatch_tools_without_loading_skills():
    from dataclasses import replace
    from backend.agent.planner import RuntimePlannerService
    from backend.host import composition

    source = replace(composition.create_runtime_planner_catalog(), read_skills=lambda *_: pytest.fail("hint loaded skills"))
    planner = RuntimePlannerService(catalog=source, desktop=composition.AGENT_GATEWAY.desktop)
    step = {"resultRead": {"nextRequest": {"tool": TOOL_NAME, "arguments": {"offset": 12}}}}
    planner.begin_catalog_dispatch("execution", False, queued=False)
    planner.catalog_view.read("execution", project_context_active=False, tools_only=True)
    with patch.object(type(source), "read_tools", side_effect=AssertionError("reread tools")):
        projected = observations.planner_result_read_step(planner.projection, step)
    assert projected["resultRead"]["nextRequest"] == {"tool": "read_tool_result", "arguments": {"offset": 12}}
    assert step["resultRead"]["nextRequest"]["tool"] == TOOL_NAME
    with patch.object(type(source), "read_tools", wraps=source.read_tools) as read:
        planner.begin_catalog_dispatch("planning", True, queued=True)
        assert observations.planner_result_read_step(planner.projection, step) == projected
        read.assert_called_once_with("planning", project_context_active=True)


def test_reader_is_fresh_core_read_in_both_contexts_and_layers():
    from backend.host import composition
    for project in (False, True):
        for layer in ("planning", "execution"):
            catalog = composition.create_runtime_planner_catalog().read(layer, project_context_active=project)
            tool = next(item for item in catalog.visible_tools if item.runtime_name == TOOL_NAME)
            assert tool.block == "core" and not tool.write
            assert set(tool.input_schema["properties"]) - {"promptSkillProvenance"} == {
                "resultRef", "messageId", "executionId", "source", "jsonPointer", "offset", "limit",
                "textOffset", "matchNameOrPath", "historyQuery", "archiveId", "receiptId", "stepId", "captureId",
            }
            prompt = legacy_prompt.build_llm_plan_prompt(composition.AGENT_GATEWAY.turns.runtime_planner.projection,
                "Read omitted data", [], exposure_layer=layer, project_context_active=project, internal_tool_blocks=["core"])
            assert "- read_tool_result" in prompt


def test_archive_search_pages_colliding_literal_matches_and_scopes_exact_reads():
    from context_compaction import compact_context

    literal = "[beta.+]"
    recovery = compact_context([
        {"role": "tool", "text": "a" * 200 + literal + str(i) + "b" * 200}
        for i in range(9)
    ] + [{"role": "tool", "text": "beta000"}])["recovery"]
    owned = lambda: [recovery, recovery]
    rows = []
    with bind_tool_result_context("owner", "first", "project", [], recovery_lookup=owned):
        args = {"historyQuery": literal.upper()}
        while True:
            page = read_tool_result(args, sanitize=sanitize)
            assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= MAX_PAGE_CHARS
            rows.extend(page["items"])
            if not page["hasMore"]:
                break
            args = page["nextRequest"]["arguments"]
    assert [row["archiveId"] for row in rows] == [f"{recovery['sourceDigest']}:{i}" for i in range(9)]
    args = {key: rows[-1][key] for key in ("archiveId", "textOffset")}
    with bind_tool_result_context("owner", "later", "project", [], recovery_lookup=owned):
        assert read_tool_result(args, sanitize=sanitize)["text"].startswith(rows[-1]["excerpt"])
    with bind_tool_result_context("other", "turn", "project", []):
        assert read_tool_result({"historyQuery": literal}, sanitize=sanitize)["items"] == []
        with pytest.raises(ValueError, match="unavailable"):
            read_tool_result(args, sanitize=sanitize)


def test_history_search_prioritizes_exact_receipts_and_keeps_archive_pointers():
    from context_compaction import NATIVE_TRANSACTION_PREFIX, compact_context

    receipt_id = "call-kept-source"
    grouped_text = "Grouped evidence includes the needle"
    grouped = [{"role": "assistant", "tool_calls": [{"id": "call-grouped-source"}]},
               {"role": "tool", "content": grouped_text, "tool_call_id": "call-grouped-source"}]
    recovery = compact_context([
        *[{"role": "tool", "text": "needle anonymous source"} for _ in range(9)],
        {"role": "tool", "content": "a" * 200 + "Needle actual receipt", "tool_call_id": receipt_id},
        {"role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(grouped)},
    ])["recovery"]
    archive_id = f"{recovery['sourceDigest']}:9"
    lookup = lambda _identity: [{"receiptId": "action-ledger-only", "role": "tool", "text": "Needle old owner read"}]
    with bind_tool_result_context("owner", "next", "project", [],
                                  recovery_lookup=lambda: [recovery], receipt_lookup=lookup):
        page = read_tool_result({"historyQuery": "receipt needle"}, sanitize=sanitize)
        archived, = page["items"]
        assert archived["receiptId"] == receipt_id
        assert "Needle actual receipt" in archived["excerpt"]
        page = read_tool_result({"historyQuery": "needle"}, sanitize=sanitize)
        archived, transaction, retained = page["items"][:3]
        assert (archived["receiptId"], archived["archiveId"]) == (receipt_id, archive_id)
        assert transaction["receiptId"] == "call-grouped-source" and transaction["excerpt"] == grouped_text
        assert retained["receiptId"] == "action-ledger-only" and "archiveId" not in retained
        for row in (archived, transaction, retained):
            read_args = row["nextRequest"]["arguments"]
            assert read_args == {"receiptId": row["receiptId"]}
            full = read_tool_result(read_args, sanitize=sanitize)
            assert full["textOffset"] == 0
            assert full["text"][row["textOffset"]:].startswith(row["excerpt"])
        assert read_tool_result({"receiptId": receipt_id}, sanitize=sanitize)["text"].endswith("Needle actual receipt")
        assert read_tool_result({"receiptId": "action-ledger-only"}, sanitize=sanitize)["text"] == "Needle old owner read"
        with pytest.raises(ValueError, match="unavailable"):
            read_tool_result({"receiptId": archive_id}, sanitize=sanitize)


def test_history_search_explains_empty_conjunction_and_exhausted_offset():
    receipts = [
        {"receiptId": "action_capture", "role": "tool", "text": "Capture completed."},
        {"receiptId": "action_variant", "role": "tool", "text": "Selected Cobalt variant."},
    ]
    with bind_tool_result_context("owner", "turn", "project", [], receipt_lookup=lambda _: receipts):
        empty = read_tool_result({"historyQuery": "capture cobalt"}, sanitize=sanitize)
        assert empty["items"] == [] and not empty["hasMore"]
        assert "same record" in empty["readHint"] and "receiptId" in empty["readHint"]
        first = read_tool_result({"historyQuery": "cobalt"}, sanitize=sanitize)
        item, = first["items"]
        assert read_tool_result(item["nextRequest"]["arguments"], sanitize=sanitize)["text"] == receipts[1]["text"]
        exhausted = read_tool_result({"historyQuery": "cobalt", "offset": 1}, sanitize=sanitize)
        assert exhausted["items"] == [] and "offset" in exhausted["readHint"]


def test_recovery_pages_reach_the_resumed_provider_with_their_actual_scope():
    from context_compaction import compact_context
    from tests.test_native_context_compaction import fixture, plan
    from tests.test_provider_protocol_clients import _native_chat_settings
    from vrchat_blendshape_agent import build_openai_compatible_request_payload

    original = "begin record\n" + "sampled value " * 1100 + "\nlast recorded value"
    archive = compact_context([{"role": "tool", "text": original}])["recovery"]
    pointer = {"archiveId": archive["sourceDigest"] + ":0"}
    old_step = {"index": 0, "actionId": "old-read", "tool": "vrcforge_test_read", "result": {"field": "temporary data"}}
    transient = result_continuation("s", "previous", "", old_step, sanitize)["resultRef"]
    state, planner, model, turn = fixture(prior=False, limit=96_000)
    with bind_tool_result_context("s", "current", "", [], recovery_lookup=lambda: [archive]):
        first = read_tool_result(pointer, sanitize=sanitize)
        last = read_tool_result(first["nextRequest"]["arguments"], sanitize=sanitize)
        empty = read_tool_result({"historyQuery": "absent keyword"}, sanitize=sanitize)
        for args, reason in [
            ({"archiveId": archive["sourceDigest"] + ":1"}, "record index"),
            ({"archiveId": "0" * 64 + ":0"}, "archive is unavailable"),
            ({"resultRef": transient}, "runtime turn"),
        ]:
            with pytest.raises((ValueError, PermissionError), match=reason) as failure:
                read_tool_result(args, sanitize=sanitize)
            assert "historyQuery" in str(failure.value)

    for index, (args, result) in enumerate([(pointer, first), (first["nextRequest"]["arguments"], last),
                                             ({"historyQuery": "absent keyword"}, empty)]):
        call_id = f"archive-read-{index}"
        state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": "read_tool_result", "arguments": json.dumps(args)}}]})
        observation = planner.projection.observe_result({"kind": "skill", "status": "executed", "tool": TOOL_NAME, "result": result})
        state.settle_native_call("s", binding="b", call_id=call_id, content=json.dumps({"observations": [observation]}))
    plan(planner, turn)
    request = model.requests[-1]
    messages = build_openai_compatible_request_payload(
        _native_chat_settings(), request["instructions"], native_messages=request["messages"], native_tools=request["tools"],
    )["messages"]
    pages = [json.loads(json.loads(row["content"])["observations"][0]["observation"].split("; retainedResultPage=", 1)[1])
             for row in messages if row.get("tool_call_id", "").startswith("archive-read-")]
    head, tail, miss = pages
    assert head["text"] + tail["text"] == original
    assert head["nextRequest"]["arguments"] == {**pointer, "textOffset": len(head["text"])}
    assert not tail["hasMore"] and miss["items"] == [] and "same record" in miss["readHint"]


@pytest.mark.parametrize(("query", "match"), [("Echo", "EchoFT"), ("闈㈡崟", "闈㈡崟閰嶇疆鏂囦欢")])
def test_history_search_returns_nearby_excerpt_and_receipt_for_full_text(query, match):
    from context_compaction import compact_context

    receipt_id = "call-package-source"
    source = "Beginning of retained result. " * 12 + f"Package record: {match}. " + "Additional details. " * 12
    recovery = compact_context([{"role": "tool", "content": source, "tool_call_id": receipt_id}])["recovery"]
    with bind_tool_result_context("owner", "next", "project", [], recovery_lookup=lambda: [recovery]):
        hit, = read_tool_result({"historyQuery": query}, sanitize=sanitize)["items"]
        assert hit["receiptId"] == receipt_id
        assert hit["excerpt"] == source[hit["textOffset"]:hit["textOffset"] + len(hit["excerpt"])]
        assert "Package record: " + match in hit["excerpt"]
        assert len(hit["excerpt"]) < len(source) // 2
        args = hit["nextRequest"]["arguments"]
        assert args == {"receiptId": receipt_id}
        full = read_tool_result(args, sanitize=sanitize)
        assert full["textOffset"] == 0 and full["text"] == source and not full["hasMore"]


def test_handoff_pages_all_oversized_attachment_descriptions():
    rows = [{"name": "item" + str(i) + "x" * 220, "messageId": str(i)} for i in range(80)]
    record = {"text": "original message", "attachments": rows}
    with bind_tool_result_context("owner", "turn", "project", [], handoff_lookup=lambda *_: record):
        request, parts = {"messageId": "original"}, []
        while True:
            page = read_tool_result(request, sanitize=sanitize)
            assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= 12000
            assert page["attachmentsInText"] is True
            parts.append(page["text"])
            if not page["hasMore"]:
                break
            request = page["nextRequest"]["arguments"]
        message, data = "".join(parts).split("\n", 1)
        assert message == record["text"]
        assert json.loads(data)["attachments"] == [{**row, "availability": "retained"} for row in rows]


def test_occurrence_refs_are_scoped_and_context_expires_on_error():
    first = retained({"value": 1})
    second = retained({"value": 2}, index=1)
    assert first["resultRead"]["resultRef"] != second["resultRead"]["resultRef"]
    with bind_tool_result_context("session", "turn", "project", [first, second]):
        assert read(first)["items"][0]["value"] == 1
        assert read(second)["items"][0]["value"] == 2
        with pytest.raises(PermissionError):
            read_tool_result({"resultRef": "forged"}, sanitize=sanitize)
    for scope in [("other", "turn", "project"), ("session", "later", "project"), ("session", "turn", "other")]:
        with bind_tool_result_context(*scope, [first]):
            with pytest.raises(PermissionError):
                read(first)
    with pytest.raises(RuntimeError):
        with bind_tool_result_context("session", "turn", "project", [first]):
            raise RuntimeError("cancel/error")
    with pytest.raises(PermissionError):
        read(first)


@pytest.mark.parametrize("tool", ["vrcforge_get_compile_errors", "vrcforge_capture_screenshot",
                                  "vrcforge_agent_desktop_action", "vrcforge_capture_multi_screenshot", "vrcforge_read_recent_logs",
                                  "vrcforge_list_memory", "vrcforge_read_text_file", TOOL_NAME])
def test_restricted_channel_cannot_be_read_even_with_forged_reference(tool):
    step = retained({"privateDump": "must not leak", "result": {"rawResult": "hidden"}}, tool=tool)
    assert step["resultRead"] == {}
    step["resultRead"] = {"resultRef": result_reference("session", "turn", "project", step)}
    with bind_tool_result_context("session", "turn", "project", [step]):
        with pytest.raises(PermissionError):
            read(step)


@pytest.mark.parametrize("pointer", ["/control_token", "/privateDump/public", "/rawResult/public", "/stdout", "/headers/Authorization"])
def test_pointer_selection_cannot_bypass_sensitive_ancestors(pointer):
    step = retained({"control_token": "control-sentinel", "privateDump": {"public": "secret"},
                     "rawResult": {"public": "secret"}, "stdout": "secret",
                     "headers": {"Authorization": "secret"}, "public": "visible"})
    with bind_tool_result_context("session", "turn", "project", [step]):
        with pytest.raises(PermissionError):
            read(step, jsonPointer=pointer)
        root = read(step)
    assert [row["value"] for row in root["items"]] == ["visible"]
    assert "secret" not in json.dumps(root) and "control-sentinel" not in json.dumps(root)


def test_bounded_pages_advance_without_dropping_rows_and_nested_target_is_exact():
    long_name = "state_" + "x" * 600
    step = retained({"rows": [{"name": f"Item{i}", "description": "x" * 3000} for i in range(28)],
                     "layers": [{"states": [{"name": long_name}] * 28}]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        offset = 0
        pointers = []
        while True:
            page = read(step, jsonPointer="/rows", offset=offset, limit=20)
            assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= MAX_PAGE_CHARS
            pointers.extend(row["jsonPointer"] for row in page["items"])
            if not page["hasMore"]:
                break
            next_offset = page["nextRequest"]["arguments"]["offset"]
            assert next_offset > offset
            offset = next_offset
        tail = read(step, jsonPointer="/layers/0/states", offset=27)
        name = tail["items"][0].get("value", {}).get("name")
        assert name is None or name == long_name
        exact = read(step, jsonPointer="/layers/0/states/27/name")
        assert exact["items"][0].get("value") == long_name
    assert pointers == [f"/rows/{i}" for i in range(28)]


def test_read_receipts_provide_exact_next_page_until_real_read_finishes():
    from agent_task_loop import AgentTaskLoop
    from agent_tool_result_contract import normalize_agent_tool_result

    step = retained({"rows": list(range(48))})
    loop = AgentTaskLoop("Read all 48 rows")
    args = {"resultRef": step["resultRead"]["resultRef"], "jsonPointer": "/rows", "limit": 20}
    offsets = []
    results = []
    with bind_tool_result_context("session", "turn", "project", [step]):
        while True:
            page = read_tool_result(args, sanitize=sanitize)
            offsets.append(page["offset"])
            results.extend(item["value"] for item in page["items"])
            outcome = normalize_agent_tool_result(page, write=False, fallback_summary="Read rows")
            loop.record_action(kind="skill", tool=TOOL_NAME, arguments=args, raw_result=page, outcome=outcome)
            if not page["hasMore"]:
                assert outcome["status"] == "ok"
                assert loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "done"})["nextStep"] == "done"
                break
            assert outcome["status"] == "truncated"
            assert outcome["nextRequest"] == page["nextRequest"]
            args = outcome["nextRequest"]["arguments"]
    assert offsets == [0, 20, 40]
    assert results == list(range(48))


def test_default_12000_page_keeps_medium_candidate_list_and_source_unchanged():
    import hashlib
    from copy import deepcopy
    import agent_tool_result_reader as reader

    result = {
        "recognitionCoverage": {"candidateEnumerationComplete": False},
        "groups": [{"classification": "candidate", "rows": [
            {"name": f"Item{i}", "description": "x" * 300, "value": i} for i in range(12)
        ]}],
    }
    original = deepcopy(result)
    before = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    step = retained(result, tool="vrcforge_scan_wardrobe")

    def collect_pages():
        pages = []
        offset = 0
        while True:
            page = read(step, jsonPointer="/groups/0/rows", offset=offset, limit=20)
            pages.append(page)
            if not page["hasMore"]:
                return pages
            offset = page["nextRequest"]["arguments"]["offset"]

    with bind_tool_result_context("session", "turn", "project", [step]):
        with patch.object(reader, "MAX_PAGE_CHARS", 6000):
            old_pages = collect_pages()
        page = collect_pages()[0]
    after = hashlib.sha256(json.dumps(result, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    assert page["hasMore"] is False
    assert page["returnedItems"] == 12
    assert [row["jsonPointer"] for row in page["items"]] == [f"/groups/0/rows/{i}" for i in range(12)]
    facts = {row["jsonPointer"]: row["facts"] for row in page["sourceConstraints"]}
    assert facts["/groups/0"] == {"classification": "candidate"}
    assert facts["/recognitionCoverage"] == {"candidateEnumerationComplete": False}
    assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= MAX_PAGE_CHARS
    assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) < sum(
        len(json.dumps(old, ensure_ascii=False, separators=(",", ":"))) for old in old_pages
    )
    assert result == original and before == after


def test_json_pointer_escaping_and_no_owner_argument_override():
    step = retained({"a/b~c": [{"name": "Exact"}]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        assert read(step, jsonPointer="/a~1b~0c")["items"][0]["value"] == {"name": "Exact"}
        with pytest.raises(ValueError):
            read(step, projectPath="other")
        for pointer in ("/a~2b", "relative", "/a~1b~0c/01", "/a~1b~0c/8"):
            with pytest.raises((ValueError, PermissionError)):
                read(step, jsonPointer=pointer)


def test_missing_result_field_returns_bounded_legal_pointer_hints():
    step = retained({"preferredCommandInstaller": {"path": "safe"}, "other": [1, 2]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/commandInstaller")
    assert page["ok"] is False
    assert page["errorCode"] == "result_pointer_unavailable"
    assert page["error"] == "Requested result field is unavailable"
    assert {item["jsonPointer"] for item in page["availableFields"]} == {
        "/preferredCommandInstaller", "/other",
    }
    assert "safe" not in json.dumps(page)


def test_live_reader_schema_exposes_executable_bounds_and_rejects_r2_mistakes():
    from backend.host import composition
    from backend.tools.schemas import validate_planner_tool_arguments
    from unity_tool_schema_projection import canonical_unity_read_tool_input_schema

    schema = canonical_unity_read_tool_input_schema(TOOL_NAME)
    assert schema["additionalProperties"] is False
    assert [branch["required"] for branch in schema["oneOf"]] == [
        ["resultRef"], ["messageId"], ["executionId"], ["receiptId"], ["historyQuery"], ["archiveId"],
        ["receiptId", "source"],
    ]
    assert schema["properties"]["limit"]["minimum"] == 1
    assert "maximum" not in schema["properties"]["limit"]
    assert schema["properties"]["offset"]["minimum"] == 0
    assert "RFC6901" in schema["properties"]["jsonPointer"]["description"]
    assert "~1" in schema["properties"]["jsonPointer"]["description"]
    catalog = composition.create_runtime_planner_catalog().read("planning", project_context_active=True)
    actual = next(tool for tool in catalog.visible_tools if tool.runtime_name == TOOL_NAME)
    valid = {"resultRef": "result_" + "a" * 32, "jsonPointer": "/parameters", "offset": 6, "limit": 20}
    assert validate_planner_tool_arguments(actual.input_schema, valid)["ok"]
    assert validate_planner_tool_arguments(actual.input_schema, {**valid, "limit": 28})["ok"]
    for wrong in ({**valid, "limit": 0}, {**valid, "query": "衣柜"}, {**valid, "jsonPointer": "parameters"}):
        assert not validate_planner_tool_arguments(actual.input_schema, wrong)["ok"]


def test_reader_caps_large_item_request_and_preserves_exact_next_page():
    step = retained({"parameters": [{"name": str(index)} for index in range(42)]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        first = read(step, jsonPointer="/parameters", offset=1, limit=33)
        assert (first["requestedLimit"], first["effectiveLimit"], first["returnedItems"]) == (33, 20, 20)
        assert first["hasMore"]
        assert first["nextRequest"] == {"tool": TOOL_NAME, "arguments": {
            "resultRef": step["resultRead"]["resultRef"], "source": "result",
            "jsonPointer": "/parameters", "offset": 21, "limit": 20,
        }}
        second = read_tool_result(first["nextRequest"]["arguments"], sanitize=sanitize)
        assert second["items"][0]["jsonPointer"] == "/parameters/21"


def test_planner_only_suggests_a_leading_slash_for_a_valid_exact_read():
    from agent_tool_result_reader import INPUT_SCHEMA
    from backend.tools.schemas import validate_planner_tool_arguments

    request = {"resultRef": "result_" + "b" * 32, "jsonPointer": "state/a~1b",
               "source": "owner_model", "limit": 33, "offset": 7, "matchNameOrPath": "Actual asset"}
    rejected = validate_planner_tool_arguments(INPUT_SCHEMA, request, tool_name=TOOL_NAME)
    assert not rejected["ok"] and rejected["code"] == "planner_invalid_response"
    assert [(issue["path"], issue["code"]) for issue in rejected["issues"]] == [("jsonPointer", "pattern")]
    corrected = {**request, "jsonPointer": "/state/a~1b"}
    assert rejected["nextRequest"] == {"tool": TOOL_NAME, "arguments": corrected}
    assert validate_planner_tool_arguments(INPUT_SCHEMA, corrected, tool_name=TOOL_NAME)["ok"]
    for invalid in ({**request, "limit": 0}, {**request, "jsonPointer": "state/~2"},
                    {**request, "resultRef": "unowned-id"}, {**request, "executionId": "exec-1"}):
        assert "nextRequest" not in validate_planner_tool_arguments(INPUT_SCHEMA, invalid, tool_name=TOOL_NAME)
    assert "nextRequest" not in validate_planner_tool_arguments(INPUT_SCHEMA, request, tool_name="another_tool")


def test_reader_next_request_survives_real_gateway_redaction_and_observation():
    from backend.common.redaction import redact_runtime_tool_result, redact_sensitive

    step = retained({"parameters": scan_result()["parameters"], "layers": [{"states": [1, 2, 3]}]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        for pointer in ("/parameters", "/layers/0/states"):
            first = read(step, jsonPointer=pointer, limit=1)
            for redact in (redact_sensitive, redact_runtime_tool_result):
                persisted = redact(first)
                assert persisted["nextRequest"]["arguments"]["jsonPointer"] == pointer
                following = read_tool_result(persisted["nextRequest"]["arguments"], sanitize=sanitize)
                assert following["offset"] == 1
                observation = observations.llm_loop_step_observation(context_assembly.complete_model_information,
                    None, {"tool": TOOL_NAME, "status": "executed", "result": persisted})
                assert json.dumps(persisted["nextRequest"], ensure_ascii=False, separators=(",", ":")) in observation


def test_forged_page_does_not_supply_a_trusted_continuation_or_bypass_export_redaction(tmp_path):
    from copy import deepcopy
    from backend.common.redaction import redact_runtime_tool_result, redact_sensitive
    from diagnostic_privacy import DiagnosticPrivacy

    privacy = DiagnosticPrivacy(tmp_path)
    step = retained(scan_result())
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/parameters", limit=1)
    for key, value in (("authorization", "Bearer sentinel"), ("path", "C:/private/host.txt"),
                       ("jsonPointer", "/other"), ("resultRef", "invented"), ("limit", 21)):
        forged = deepcopy(page)
        forged["nextRequest"]["arguments"][key] = value
        assert page_next_request_arguments(forged) is None
        assert redact_sensitive(forged) == forged
        assert redact_runtime_tool_result(forged) == forged
        exported = json.dumps(privacy.redact(forged))
        assert "sentinel" not in exported and "C:/private" not in exported


def test_completed_outer_page_keeps_complete_nested_collection_and_exact_readback():
    step = retained({"controls": [{"candidates": list(range(41))}]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/controls")
        assert page["hasMore"] is False
        row = page["items"][0]
        assert row["value"]["candidates"] == list(range(41))
        assert "incompleteFields" not in row
        tail = read(step, jsonPointer="/controls/0/candidates", offset=40, limit=20)
        assert tail["items"][0]["value"] == 40
        assert page["previewTruncated"] is False


def test_nested_candidate_page_keeps_ancestor_resolution_constraints():
    step = retained({"recognitionCoverage": {"candidateEnumerationComplete": False},
        "groups": [{"classification": "candidate", "controls": [{"resolutionStatus": "ambiguous",
        "candidateCount": 41, "candidates": [{"name": "PossibleTarget"}]}]}]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/groups/0/controls/0/candidates/0/name")
    assert page["hasMore"] is False
    facts = {row["jsonPointer"]: row["facts"] for row in page["sourceConstraints"]}
    assert facts["/groups/0/controls/0"]["resolutionStatus"] == "ambiguous"
    assert facts["/groups/0/controls/0"]["candidateCount"] == 41
    assert facts["/groups/0"]["classification"] == "candidate"
    assert facts["/recognitionCoverage"]["candidateEnumerationComplete"] is False
    assert page["items"][0]["value"] == "PossibleTarget"


def test_ancestor_constraints_are_scoped_bounded_and_redacted():
    step = retained({"groups": [{"classification": "candidate", "privateEvidence": {"resolutionStatus": "secret"},
        "evidence": {"analysisRequired": True, "apiKey": "SECRET"},
        "other": {"resolutionStatus": "resolved"}, "values": list(range(30))}]})
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read(step, jsonPointer="/groups/0/values")
    rendered = json.dumps(page)
    assert "privateEvidence" not in rendered and "SECRET" not in rendered
    assert not any(row["jsonPointer"].endswith("/other") for row in page["sourceConstraints"])
    assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))) <= MAX_PAGE_CHARS
