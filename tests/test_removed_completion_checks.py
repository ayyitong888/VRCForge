"""Report removed registered checks from scoped journal readbacks."""
import pytest

from backend.tasks.progress import ProgressEvidence
from backend.tools.contracts import AgentGatewayError
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _seed


def tool_check(value):
    return {"tool": "fixture_read", "arguments": {}, "result": {"value": value}}


MILESTONE = {"subtaskId": "look", "target": "Avatar", "capability": "visual_review:look"}


def row(i, checks):
    return {"id": i, "title": "Same title", "completionChecks": checks}


def test_full_replacement_reports_omitted_cards_beyond_display_page_and_own_evidence(tmp_path):
    d = _domain(tmp_path)
    others = [row(str(i), [tool_check(i)]) for i in range(51)]
    cards = [*others, row("a", [tool_check("A"), MILESTONE]), row("b", [tool_check("B")])]
    _seed(d, cards)
    for scope in ({**SCOPE, "sessionId": "other"}, {**SCOPE, "projectRoot": "other"}):
        d.replace({**scope, "items": [row("a", [tool_check("foreign")])]}, ProgressEvidence())
    d.advance(*SCOPE.values(), [{"id": "only-a", "tool": "fixture_read", "arguments": {}, "result": {"value": "A"}}])
    old = {r["progressId"]: r for r in d.scoped_todos(*SCOPE.values())}
    receipt = d.replace({**SCOPE, "items": others}, ProgressEvidence())
    assert len(receipt["items"]) == 50 and receipt["readbackVerified"]
    assert receipt["removedCompletionChecks"] == [
        {"progressId": i, "instanceId": old[i]["instanceId"], "title": "Same title",
         "checkIndex": index, "check": check, "evidenceRef": ref}
        for i, index, check, ref in (("a", 0, tool_check("A"), "only-a"), ("a", 1, MILESTONE, None),
                                     ("b", 0, tool_check("B"), None))]
    cleared = d.replace({**SCOPE, "items": []}, ProgressEvidence())
    assert [r["progressId"] for r in cleared["removedCompletionChecks"]] == [str(i) for i in range(51)]
    assert "removedCompletionChecks" not in d.replace({**SCOPE, "items": []}, ProgressEvidence())
    assert "removedCompletionChecks" not in d.delete("a", SCOPE)


@pytest.mark.parametrize("method", ["update", "replace"])
def test_same_card_reorder_duplicates_types_redaction_and_deletion(tmp_path, method):
    d = _domain(tmp_path)
    hidden = tool_check({"_nativeConversation": "private", "visible": "public"})
    first = tool_check(True)
    _seed(d, [row("a", [first, first, tool_check(1), hidden, MILESTONE])])
    def change(**fields):
        if method == "update":
            return d.update("a", {**SCOPE, **fields}, ProgressEvidence())
        return d.replace({**SCOPE, "items": [{"id": "a", "title": fields.pop("title", "Rename"), **fields}]},
                         ProgressEvidence())
    assert "removedCompletionChecks" not in change(title="Rename")
    assert "removedCompletionChecks" not in change(completionChecks=[hidden, first, first, tool_check(1), MILESTONE])
    with pytest.raises(AgentGatewayError) as bad:
        change(completionChecks=[])
    assert bad.value.status_code == 400
    with pytest.raises(AgentGatewayError) as unverified:
        change(status="completed")
    assert unverified.value.status_code == 409
    reduced = change(completionChecks=[first, MILESTONE])["removedCompletionChecks"]
    assert [(r["checkIndex"], r["check"]) for r in reduced] == [
        (0, tool_check({"visible": "public"})), (2, first), (3, tool_check(1))]
    assert all(r["title"] == "Rename" and r["evidenceRef"] is None for r in reduced)
    removed = change(status="deleted")["removedCompletionChecks"]
    assert [r["check"] for r in removed] == [first, MILESTONE]
    assert "removedCompletionChecks" not in d.delete("a", SCOPE)
    assert "removedCompletionChecks" not in d.find("a", SCOPE)


def test_registered_true_and_one_are_distinct_even_at_equal_counts(tmp_path):
    d = _domain(tmp_path)
    _seed(d, [row("a", [tool_check({"nested": [True]})])])
    receipt = d.update("a", {**SCOPE, "completionChecks": [tool_check({"nested": [1]})]}, ProgressEvidence())
    [removed] = receipt["removedCompletionChecks"]
    assert removed["check"]["result"]["value"]["nested"][0] is True
    assert receipt["progress"]["completionChecks"][0]["result"]["value"]["nested"][0] == 1
