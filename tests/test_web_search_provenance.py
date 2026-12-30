from backend.agent.observe import timeline_event
from backend.providers.web_search import _WEB_SEARCH_RECEIPT
from backend.sessions.display_projection import activity_fields


def make_event(tool, marker):
    return timeline_event(
        "tool_result", turn_id="turn", sequence=1, label="", summary="", status="completed",
        tool=tool, phase="", subagent_status="", action_id="", message_id="", author_role="",
        call_trace={"webSearch": {"provider": "Test", "sources": []}, "webSearchTrusted": marker},
        capture_result=None, pagination=None,
    )


def test_host_receipt_mints_public_provenance_and_string_spoof_is_removed():
    trusted = make_event("renamed_provider_search", _WEB_SEARCH_RECEIPT)
    assert trusted["payload"]["webSearchTrusted"] == "provider_receipt_v1"
    assert activity_fields("tool_result", trusted["payload"])["webSearchTrusted"] == "provider_receipt_v1"

    legacy = {"payload": {"tool": "vrcforge_web_search", "webSearch": {"provider": "Test", "sources": []}}}
    assert "webSearchTrusted" not in activity_fields("tool_result", legacy["payload"])
    assert activity_fields("tool_result", legacy["payload"])["webSearch"]["provider"] == "Test"
    local_tool = {**legacy["payload"], "callEventId": "local-search-call"}
    assert activity_fields("tool_result", local_tool) == {}

    for tool, marker in (("ordinary_tool", "provider_receipt_v1"),
                         ("vrcforge_web_search", "provider_receipt_v1")):
        untrusted = make_event(tool, marker)
        assert "webSearch" not in untrusted["payload"] and "webSearchTrusted" not in untrusted["payload"]
        assert activity_fields("tool_result", untrusted["payload"]) == {}


def test_projection_drops_oversized_url_without_returning_a_truncated_url():
    payload = {
        "tool": "vrcforge_web_search",
        "webSearch": {"provider": "Test", "sources": [
            {"title": "Too long", "url": "https://example.test/" + "a" * 2048},
        ]},
    }
    projected = activity_fields("tool_result", payload)
    assert projected["webSearch"]["sources"] == []
