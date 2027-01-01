"""Offline receipt routing across parallel, reordered and newly registered TODOs."""

import pytest

from backend.tasks.progress import ProgressEvidence, ProgressTurn
from backend.tools.contracts import AgentGatewayError
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _restore_pointer, _seed


def _card(key, path=None):
    check = {"tool": "inspect", "result": {"ok": True}}
    if path:
        check["arguments"] = {"path": path}
    return {"id": key, "title": key, "completionChecks": [check]}


def _receipt(key, **fields):
    return {"id": key, "tool": "inspect", "arguments": {"path": key}, "result": {"ok": True}, **fields}


@pytest.mark.parametrize("register_first", [False, True])
def test_ambiguous_receipt_does_not_settle_by_order_or_broadcast(tmp_path, register_first):
    domain = _domain(tmp_path)
    cards = [_card("a"), _card("b")]
    receipt = _receipt("read")
    if register_first:
        _seed(domain, cards)
        domain.advance(*SCOPE.values(), [receipt])
    else:
        domain.turn.set(ProgressTurn(*SCOPE.values(), "", None, (), completion_receipts=(receipt,)))
        _seed(domain, list(reversed(cards)))
    assert all(row["completionEvidence"] == {} for row in domain.project().values())
    domain.advance(*SCOPE.values(), [{**receipt, "reviewedTodoIds": ["a"]}])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "read"}
    domain.advance(*SCOPE.values(), [receipt])
    assert domain.find("b", SCOPE)["completionEvidence"] == {}


def test_receipt_citation_needs_matching_selector_and_cannot_settle_another_card(tmp_path):
    domain = _domain(tmp_path)
    a = {**_card("a", "a"), "investigation": {"lastAttempt": {"actionRef": "b"}}}
    _seed(domain, [a, _card("b", "b")])
    domain.advance(*SCOPE.values(), [_receipt("b")])
    assert all(row["completionEvidence"] == {} for row in domain.project().values())
    domain.advance(*SCOPE.values(), [_receipt("a"), _receipt("b", id="new-read")])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "a"}
    assert domain.find("b", SCOPE)["completionEvidence"] == {"0": "new-read"}


def test_registration_respects_previous_ownership_and_user_checks(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [_card("a", "a"), {"id": "b", "title": "b"}])
    receipt = _receipt("a")
    domain.advance(*SCOPE.values(), [receipt])
    quote = "Inspect a."
    domain.turn.set(ProgressTurn(*SCOPE.values(), "", None, (), completion_receipts=(receipt,),
                                 user_inputs=(("request", quote),)))
    fields = {"completionChecks": [{**_card("b", "a")["completionChecks"][0], "userQuote": quote}]}
    row = domain.update("b", {**SCOPE, **fields}, ProgressEvidence())["progress"]
    assert row["completionEvidence"] == {}
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        domain.update("b", {**SCOPE, "status": "completed"}, ProgressEvidence())
    domain.advance(*SCOPE.values(), [_receipt("a", id="fresh")])
    assert domain.find("b", SCOPE)["completionEvidence"] == {"0": "fresh"}


def test_visual_rejection_does_not_reopen_todos_without_a_rejected_receipt(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": key, "title": key, "status": "completed" if key != "c" else "running"}
                   for key in ("a", "b", "c")])
    assert not domain.record_visual_rejection({**SCOPE, "questionId": "reject", "reviewedTodoIds": ["a", "b"],
                                          "resolution": "fail"})
    assert {row["progressId"]: row["status"] for row in domain.project().values()} == {
        "a": "completed", "b": "completed", "c": "running",
    }


def test_pointer_read_updates_every_matching_active_card_and_no_other_avatar(tmp_path):
    from backend.tasks.todo_milestones import target_for_todo
    from backend.tasks.todo_pointer import WARDROBE_POINTER_ID, WARDROBE_SCAN_TOOL

    domain = _domain(tmp_path)
    _seed(domain, [{"id": key, "title": key, "status": "running" if key == "a" else "in_progress"}
                   for key in ("a", "b", "c")])
    for key, avatar in (("a", "First"), ("b", "Second"), ("c", "First")):
        domain.update(key, {**SCOPE, "investigation": {"avatarPath": avatar}}, ProgressEvidence())
        _restore_pointer(domain, SCOPE, key, {"pointerId": WARDROBE_POINTER_ID})
    domain.note_harness_pointer_read(*SCOPE.values(), lambda: 3, lambda call: call == {
        "tool": WARDROBE_SCAN_TOOL, "arguments": {"avatarPath": "First"},
    }, observed_avatar="First")
    assert [domain.find(key, SCOPE).get("readEpoch", -1) for key in ("a", "b", "c")] == [3, -1, 3]
    assert target_for_todo(domain.find("b", SCOPE)) == "Second"
    assert target_for_todo({"pointerId": WARDROBE_POINTER_ID, "pointerReadCall": {
        "tool": WARDROBE_SCAN_TOOL, "arguments": {"avatarPath": "Archived"},
    }}) == "Archived"


def test_batch_registration_settles_only_matching_user_selectors(tmp_path):
    domain = _domain(tmp_path)
    quote = "Check each file."
    cards = [_card("a", "a"), _card("b", "b")]
    for card in cards:
        card["completionChecks"][0]["userQuote"] = quote
    domain.turn.set(ProgressTurn(*SCOPE.values(), "", None, (), completion_receipts=(_receipt("b"),),
                                 user_inputs=(("request", quote),)))
    _seed(domain, cards)
    assert domain.find("b", SCOPE)["completionEvidence"] == {"0": "b"}
    assert domain.find("a", SCOPE)["completionEvidence"] == {}
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        domain.replace({**SCOPE, "items": [cards[1]]}, ProgressEvidence())
    domain.advance(*SCOPE.values(), [_receipt("a")])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "a"}


def test_same_visual_question_cannot_reopen_a_different_completed_item(tmp_path):
    domain = _domain(tmp_path)
    check = {"tool": "vrcforge_call_user", "result": {"question": "OK?", "resolution": "pass"}}
    _seed(domain, [{"id": "coat", "title": "Review coat", "completionChecks": [check]}])
    domain.advance(*SCOPE.values(), [{"id": "accepted-coat", "tool": "vrcforge_call_user", "arguments": {},
        "result": {"question": "OK?", "resolution": "pass"}, "source": "authenticated_question_answer",
        "visualAcceptance": True, "reviewedTodoIds": ["coat"]}])
    assert domain.find("coat", SCOPE)["completionEvidence"] == {"0": "accepted-coat"}
    domain.update("coat", {**SCOPE, "status": "completed"}, ProgressEvidence())
    declined = {**SCOPE, "questionId": "shoes", "question": "OK?", "visualEvidenceTarget": "Avatar/shoes",
                "resolution": "fail", "runtimeTaskSeed": {"requestedTool": "vrcforge_call_user"}}
    assert not domain.record_visual_rejection(declined)
    assert domain.find("coat", SCOPE)["completionEvidence"] == {"0": "accepted-coat"}
