"""Report removed registered checks from scoped journal readbacks."""
import pytest

from backend.tasks.progress import ProgressEvidence, ProgressTurn
from backend.tools.contracts import AgentGatewayError
from tests.test_todo_lean_and_readonly import SCOPE, _domain


def _seed(domain, cards):
    quote = "Require the listed checks."
    turn = ProgressTurn(*SCOPE.values(), "", None, (), user_inputs=(("user-request", quote),))
    token = domain.turn.set(turn)
    try:
        items = [{**card, "completionChecks": [{**check, "userQuote": quote} for check in card["completionChecks"]]}
                 for card in cards]
        domain.replace({**SCOPE, "items": items}, ProgressEvidence())
    finally:
        domain.turn.reset(token)


def tool_check(value):
    return {"tool": "fixture_read", "arguments": {}, "result": {"value": value}}


MILESTONE = {"subtaskId": "look", "target": "Avatar", "capability": "visual_review:look"}


def settle_milestone(d):
    fact = {"kind": "completion", "target": "Avatar", "capability": MILESTONE["capability"],
            "source": "authenticated_question_answer", "receiptId": "looked", "status": "completed",
            "observedAt": "2026-01-01T00:00:00+00:00"}
    d.advance(*SCOPE.values(), [{"id": "looked", "tool": "fixture_review", "arguments": {},
                                 "result": {"ok": True}, "milestones": [fact]}])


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
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        d.replace({**SCOPE, "items": others}, ProgressEvidence())
    others[0]["completionChecks"].extend([MILESTONE, tool_check("B")])
    receipt = d.replace({**SCOPE, "items": others}, ProgressEvidence())
    assert len(receipt["items"]) == 50 and receipt["readbackVerified"]
    assert receipt["removedCompletionChecks"] == [
        {"progressId": i, "instanceId": old[i]["instanceId"], "title": "Same title",
         "checkIndex": index, "check": check, "evidenceRef": ref}
        for i, index, check, ref in (("a", 0, tool_check("A"), "only-a"), ("a", 1, MILESTONE, None),
                                     ("b", 0, tool_check("B"), None))]
    followup = [row(str(i), [tool_check(i)]) for i in range(51)]
    d.advance(*SCOPE.values(), [{"id": f"value-{v}", "tool": "fixture_read", "arguments": {},
                                 "result": {"value": v}} for v in [*range(51), "B"]])
    settle_milestone(d)
    d.replace({**SCOPE, "items": followup}, ProgressEvidence())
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
        change(completionChecks=None)
    assert bad.value.status_code == 400
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        change(completionChecks=[])
    with pytest.raises(AgentGatewayError) as unverified:
        change(status="completed")
    assert unverified.value.status_code == 409
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        change(completionChecks=[first, MILESTONE])
    d.advance(*SCOPE.values(), [{"id": ref, "tool": "fixture_read", "arguments": {},
                                 "result": {"value": value}} for ref, value in (
                                     ("hidden", hidden["result"]["value"]), ("bool", True), ("number", 1))])
    reduced = change(completionChecks=[first, MILESTONE])["removedCompletionChecks"]
    assert [(r["checkIndex"], r["check"]) for r in reduced] == [
        (0, tool_check({"visible": "public"})), (2, first), (3, tool_check(1))]
    assert all(r["title"] == "Rename" for r in reduced)
    assert [r["evidenceRef"] for r in reduced] == ["hidden", "bool", "number"]
    settle_milestone(d)
    removed = change(status="deleted")["removedCompletionChecks"]
    assert [r["check"] for r in removed] == [first, MILESTONE]
    assert "removedCompletionChecks" not in d.delete("a", SCOPE)
    assert "removedCompletionChecks" not in d.find("a", SCOPE)


def test_registered_true_and_one_are_distinct_even_at_equal_counts(tmp_path):
    d = _domain(tmp_path)
    _seed(d, [row("a", [tool_check({"nested": [True]})])])
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        d.update("a", {**SCOPE, "completionChecks": [tool_check({"nested": [1]})]}, ProgressEvidence())
    d.advance(*SCOPE.values(), [{"id": "bool", "tool": "fixture_read", "arguments": {},
                                 "result": {"value": {"nested": [True]}}}])
    receipt = d.update("a", {**SCOPE, "status": "pending", "completionChecks": [tool_check({"nested": [1]})]}, ProgressEvidence())
    [removed] = receipt["removedCompletionChecks"]
    assert removed["check"]["result"]["value"]["nested"][0] is True
    assert receipt["progress"]["completionChecks"][0]["result"]["value"]["nested"][0] == 1


@pytest.mark.parametrize("operation", ["delete", "cancel", "update-delete", "replace-cancel", "replace-delete", "clear"])
def test_unfulfilled_registered_check_cannot_be_discarded(operation, tmp_path):
    d = _domain(tmp_path)
    _seed(d, [row("a", [tool_check(True)])])
    before = d.scoped_todos(*SCOPE.values())
    with pytest.raises(AgentGatewayError) as exc:
        if operation == "delete":
            d.delete("a", SCOPE)
        elif operation in {"cancel", "update-delete"}:
            status = "cancelled" if operation == "cancel" else "deleted"
            d.update("a", {**SCOPE, "status": status}, ProgressEvidence())
        else:
            items = [] if operation == "clear" else [{"id": "a", "title": "Edited",
                     "status": "cancelled" if operation == "replace-cancel" else "deleted"}]
            d.replace({**SCOPE, "items": items}, ProgressEvidence())
    assert exc.value.status_code == 409 and d.scoped_todos(*SCOPE.values()) == before


def test_migration_requires_new_unfulfilled_slots_and_does_not_copy_evidence(tmp_path):
    d = _domain(tmp_path)
    shape = tool_check("shape")
    _seed(d, [row("source", [shape, shape, tool_check("seen")]), row("sink", [shape]), row("done", [tool_check("seen")])])
    d.advance(*SCOPE.values(), [{"tool": "fixture_read", "id": "seen", "arguments": {}, "result": {"value": "seen"}}])
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        d.replace({**SCOPE, "items": [row("sink", [shape, shape])]}, ProgressEvidence())
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        d.replace({**SCOPE, "items": [row("sink", [shape]), {**row("done", [shape, shape]), "status": "pending"}]}, ProgressEvidence())
    result = d.replace({**SCOPE, "items": [row("sink", [shape, shape, shape, tool_check("seen")]),
                                          row("done", [tool_check("seen")])]}, ProgressEvidence())
    assert [r["evidenceRef"] for r in result["removedCompletionChecks"]] == [None, None, "seen"]
    assert d.find("sink", SCOPE)["completionEvidence"] == {}



def test_reordered_journal_pages_and_legacy_evidence_follow_exact_typed_checks(tmp_path):
    d = _domain(tmp_path)
    boolean, numeric, other = tool_check(True), tool_check(1), tool_check("other")
    _seed(d, [row("a", [numeric, other])])
    # Prior journal formats recorded page coverage and the receipt set before a visual veto.
    d.journal.append(d.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "completionPages": {"0": ["number-page"]},
        "pendingVisualReviewIds": ["Q"], "visualFeedbackHistory": [{
            "questionId": "Q", "question": "Looks good?", "previousCompletionChecks": [other, boolean],
            "previousCompletionEvidence": {"0": "other-read", "1": "boolean-read"}}]})
    before = d.find("a", SCOPE)
    assert before["completionEvidence"] == {"1": "other-read"}
    after = d.update("a", {**SCOPE, "completionChecks": [other, numeric]}, ProgressEvidence())["progress"]
    assert after["completionPages"] == {"1": ["number-page"]}
    assert after["completionEvidence"] == {"0": "other-read"}
