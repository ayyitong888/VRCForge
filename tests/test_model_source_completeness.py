from backend.context import assembly as context_assembly
from backend.context import observations
import json

from backend.context.observations import sanitize_planner_observation_text
from agent_tool_result_reader import retain_model_information, bind_tool_result_context, read_tool_result


def test_source_limit_is_visible_before_large_tool_body():
    step = {"tool": "fixture_scan", "result": {
        "items": [{"name": "object" * 5000}],
        "summary": {"truncated": True, "itemCount": 2000},
    }}
    text = context_assembly.complete_model_information(None, step)
    assert text.startswith('sourceCompleteness=')
    receipt = json.loads(text.split('; ', 1)[0].split('=', 1)[1])
    assert receipt == [{"jsonPointer": "/summary", "facts": {"truncated": True, "itemCount": 2000}}]


def test_source_metadata_does_not_infer_completion_or_expose_arbitrary_fields():
    step = {"result": {"summary": {"truncated": False, "token": "private", "itemCount": "not-a-count"}}}
    receipt = observations.model_source_completeness(step)
    assert receipt == [{"jsonPointer": "/summary", "facts": {"truncated": False}}]
    assert observations.model_source_completeness({"result": {"items": []}}) == []


def test_binding_source_paging_is_visible_before_large_body():
    # Shape and counts from the real selected-binding response: only 16 of 20
    # matches were returned, despite successful transport of this response.
    step = {"result": {
        "bindings": [{"path": "object" * 5000}],
        "summary": {"matchedBindingCount": 20, "returnedBindingCount": 16},
        "paging": {"bindingOffset": 0, "nextBindingOffset": 16,
                   "keyDetailsOmitted": False, "allSelectedDetailsReturned": False,
                   "token": "private", "nextRequest": {"secret": "private"}},
    }}
    text = context_assembly.complete_model_information(None, step)
    receipt = json.loads(text.split('; ', 1)[0].split('=', 1)[1])
    assert receipt == [
        {"jsonPointer": "/summary", "facts": {"matchedBindingCount": 20, "returnedBindingCount": 16}},
        {"jsonPointer": "/paging", "facts": {
            "keyDetailsOmitted": False, "allSelectedDetailsReturned": False,
            "bindingOffset": 0, "nextBindingOffset": 16}},
    ]


def test_binding_last_page_preserves_explicit_null_without_inventing_completion():
    facts = observations.model_source_completeness({"result": {"paging": {
        "bindingOffset": 16, "nextBindingOffset": None,
        "allSelectedDetailsReturned": False, "nextClipOffset": "invalid",
    }}})
    assert facts == [{"jsonPointer": "/paging", "facts": {
        "allSelectedDetailsReturned": False, "bindingOffset": 16,
        "nextBindingOffset": None,
    }}]


def test_every_page_carries_producer_limits_independently_of_page_completion():
    step = {"index": 0, "tool": "fixture_scan", "result": {
        "summary": {"truncated": True, "itemCount": 2000}}}
    facts = observations.model_source_completeness(step)
    text = "safe source data " * 2400
    step.update(retain_model_information("owner", "turn", "project", step,
        {"text": text, "sourceCompleteness": facts}, sanitize_planner_observation_text))
    page = step["modelInformationRead"]["page"]
    pieces = []
    with bind_tool_result_context("owner", "turn", "project", [step]):
        while True:
            assert page["sourceCompleteness"] == facts
            pieces.append(page["items"][0]["value"])
            if not page["hasMore"]:
                break
            page = read_tool_result(page["nextRequest"]["arguments"], sanitize=sanitize_planner_observation_text)
    assert "".join(pieces) == text
    assert page["sourceCompleteness"][0]["facts"]["truncated"] is True


def test_text_page_extent_uses_the_returned_cursor_without_inventing_a_full_read():
    page = {"hasMore": True, "textOffset": 12, "textTotalChars": 100, "nextCursor": 123,
            "nextRequest": {"tool": "read", "arguments": {"textOffset": 26, "path": "private"}}}
    assert observations.model_source_completeness({"result": page}) == [
        {"jsonPointer": "", "facts": {"hasMore": True, "textOffset": 12,
                                     "nextTextOffset": 26, "textTotalChars": 100}},
    ]
    page.pop("nextRequest")
    assert observations.model_source_completeness({"result": page})[0]["facts"] == {
        "hasMore": True, "textOffset": 12, "textTotalChars": 100,
    }


def test_exact_retained_field_preserves_producer_limits_separately_from_its_own_page():
    from agent_tool_result_reader import result_continuation

    step = {"index": 0, "actionId": "sample", "tool": "fixture_scan", "result": {
        "frames": [{"state": "ready"}], "hasMore": True, "truncated": True,
        "nextRequest": {"tool": "fixture_scan", "arguments": {"offset": 1, "token": "private"}},
    }}
    sanitize = sanitize_planner_observation_text
    step["resultRead"] = result_continuation("owner", "turn", "project", step, sanitize)
    with bind_tool_result_context("owner", "turn", "project", [step]):
        ref = step["resultRead"]["resultRef"]
        page = read_tool_result({"resultRef": ref, "jsonPointer": "/frames/0/state"}, sanitize=sanitize)
        assert page["items"][0]["value"] == "ready" and page["hasMore"] is False
        assert page["sourceCompleteness"] == [
            {"jsonPointer": "", "facts": {"hasMore": True, "truncated": True, "nextOffset": 1}},
        ]
        assert "private" not in json.dumps(page)
        assert page["sourceNextRequestPointer"] == "/nextRequest"
        route = read_tool_result({"resultRef": ref, "jsonPointer": page["sourceNextRequestPointer"]}, sanitize=sanitize)
        assert any(item.get("value") == "fixture_scan" for item in route["items"])
