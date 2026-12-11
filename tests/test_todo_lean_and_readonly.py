"""Batch 02 TODO gates: trusted read-only checks, single-active state and lean views."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from threading import RLock

import pytest

from backend.common.records import EventJournal
from backend.context import native as native_context
from backend.tasks.progress import AgentProgressDomain, ProgressEvidence
from backend.tasks.todo_gates import project_lean_active_todo
from backend.tools.contracts import AgentGatewayError


SCOPE = {"sessionId": "synthetic-session", "projectRoot": "fixture-project"}


def _domain(tmp_path: Path) -> AgentProgressDomain:
    lock = RLock()
    return AgentProgressDomain(lock, EventJournal(lock), tmp_path / "agent-progress.jsonl", lambda _payload: None)


def _check(*, status: str = "open", evidence_ref: str | None = None) -> dict:
    row = {
        "checkId": "check-read-source",
        "origin": "harness",
        "category": "source_read",
        "summaryOneLine": "Read the source through the bound read call",
        "requiredEvidenceKind": "readback",
        "status": status,
    }
    if evidence_ref is not None:
        row["evidenceRef"] = evidence_ref
    return row


def _harness(*checks: dict, epoch: int = 1) -> dict:
    return {
        "harnessChecks": list(checks),
        "pointerId": "pointer-read-source",
        "pointerReadCall": {"tool": "vrcforge_read_text_file", "arguments": {"path": "fixture.txt"}},
        "readEpoch": epoch,
    }


def _seed(domain: AgentProgressDomain, items: list[dict]) -> None:
    domain.replace({**SCOPE, "items": items}, ProgressEvidence())


def test_trusted_harness_attachment_persists_and_model_fields_preserve_it(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "todo-read", "title": "Read the source"}])

    attached = domain.update("todo-read", {**SCOPE, "summary": "Model note"}, ProgressEvidence(),
                             harness=_harness(_check()))
    row = attached["progress"]
    assert row["harnessChecks"][0]["origin"] == "harness"
    assert row["pointerId"] == "pointer-read-source"
    assert row["pointerReadCall"] == {"tool": "vrcforge_read_text_file", "arguments": {"path": "fixture.txt"}}
    assert row["readEpoch"] == 1

    # Ordinary model replacement/update cannot remove or rewrite the trusted fields.
    replaced = domain.replace({**SCOPE, "items": [{"id": "todo-read", "title": "Read the source", "summary": "new"}]},
                              ProgressEvidence())
    assert replaced["items"][0]["harnessChecks"] == [_check()]
    updated = domain.update("todo-read", {**SCOPE, "title": "Read the source carefully"}, ProgressEvidence())
    assert updated["progress"]["harnessChecks"] == [_check()]


@pytest.mark.parametrize("params", [
    {"harnessChecks": [_check()]},
    {"harnessChecks": []},
    {"pointerId": "forged"},
    {"pointerReadCall": {"tool": "vrcforge_read_text_file", "arguments": {"path": "other.txt"}}},
    {"readEpoch": 99},
])
def test_model_progress_input_cannot_write_trusted_harness_fields(tmp_path, params):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "todo-read", "title": "Read the source"}])
    with pytest.raises(AgentGatewayError):
        domain.update("todo-read", {**SCOPE, **params}, ProgressEvidence())


def test_model_cannot_forge_harness_origin_or_verified_status(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "todo-read", "title": "Read the source"}])
    check = {"tool": "read", "result": {"status": "verified"}}
    for forged in ({"origin": "harness"}, {"status": "verified"}):
        with pytest.raises(AgentGatewayError, match="system-owned"):
            domain.update("todo-read", {**SCOPE, "completionChecks": [{**check, **forged}]}, ProgressEvidence())
    assert domain.update("todo-read", {**SCOPE, "completionChecks": [check]}, ProgressEvidence())["ok"]


def test_only_one_active_todo_running_counts_as_in_progress_and_release_allows_claim(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [
        {"id": "todo-one", "title": "First", "status": "running"},
        {"id": "todo-two", "title": "Second", "status": "pending"},
    ])
    with pytest.raises(AgentGatewayError, match="todo-one") as conflict:
        domain.update("todo-two", {**SCOPE, "status": "in_progress"}, ProgressEvidence())
    assert "保留原状态" in str(conflict.value) and "completed" in str(conflict.value)
    with pytest.raises(AgentGatewayError, match="todo-one"):
        domain.create({**SCOPE, "title": "Third", "status": "in_progress"}, ProgressEvidence())
    assert domain.create({**SCOPE, "title": "Unrelated"}, ProgressEvidence())["ok"]
    domain.update("todo-one", {**SCOPE, "status": "blocked"}, ProgressEvidence())
    assert domain.update("todo-two", {**SCOPE, "status": "in_progress"}, ProgressEvidence())["progress"]["status"] == "in_progress"


def _face_tracking_fact(status="completed"):
    return {
        "kind": "completion",
        "target": "Scene/Avatar",
        "property": "capability:face_tracking",
        "capability": "face_tracking",
        "status": status,
        "observedAt": "2026-12-11T20:01:17.510908+00:00",
        "receiptId": "action-face-tracking-readback",
        "source": "vrcforge_gesture_manager_status",
    }


def test_receipt_backed_milestones_are_append_only_across_update_and_replace(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "face", "title": "Verify face tracking", "status": "in_progress"}])
    first = domain.update("face", {
        **SCOPE, "investigation": {"lastAttempt": {"actionRef": "action-face-tracking-readback"}},
    }, ProgressEvidence(receipt_facts=[_face_tracking_fact()]))["progress"]
    assert first["milestones"] == [_face_tracking_fact()]

    updated = domain.update("face", {**SCOPE, "summary": "Wardrobe follow-up remains"}, ProgressEvidence())["progress"]
    assert updated["milestones"] == [_face_tracking_fact()]
    replaced = domain.replace({**SCOPE, "items": [{"id": "face", "title": "Verify face tracking", "summary": "New note"}]},
                              ProgressEvidence())
    assert replaced["items"][0]["milestones"] == [_face_tracking_fact()]


def test_model_cannot_forge_or_replace_receipt_milestones(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "face", "title": "Verify face tracking"}])
    for call in (
        lambda: domain.update("face", {**SCOPE, "milestones": [_face_tracking_fact()]}, ProgressEvidence()),
        lambda: domain.replace({**SCOPE, "items": [{"id": "face", "title": "Verify face tracking",
                                                    "milestones": [_face_tracking_fact()]}]}, ProgressEvidence()),
    ):
        with pytest.raises(AgentGatewayError, match="system-owned"):
            call()


def test_only_cited_receipts_can_append_milestones_and_new_invalidation_is_retained(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "face", "title": "Verify face tracking", "status": "in_progress"}])
    uncited = domain.update("face", {**SCOPE}, ProgressEvidence(receipt_facts=[_face_tracking_fact()]))["progress"]
    assert uncited.get("milestones", []) == []

    domain.update("face", {**SCOPE, "investigation": {"lastAttempt": {"actionRef": "action-face-tracking-readback"}}},
                  ProgressEvidence(receipt_facts=[_face_tracking_fact()]))
    invalidated = {**_face_tracking_fact("invalidated"), "observedAt": "2026-12-12T00:00:00+00:00",
                   "receiptId": "action-face-tracking-invalidated"}
    row = domain.update("face", {
        **SCOPE, "investigation": {"deliveryRefs": ["action-face-tracking-invalidated"]},
    }, ProgressEvidence(receipt_facts=[invalidated]))["progress"]
    assert row["milestones"] == [_face_tracking_fact(), invalidated]
    projection = project_lean_active_todo([row])[0]
    assert projection["milestones"] == [invalidated]


def test_valid_receipt_completes_noncurrent_todo_without_releasing_active_claim(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [
        {"id": "current", "title": "Current work", "status": "in_progress"},
        {"id": "settled", "title": "Settle verified prerequisite", "status": "blocked",
         "completionChecks": [{"tool": "read_source", "arguments": {"path": "avatar.prefab"},
                               "result": {"readbackVerified": True}}]},
    ])
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{
        "id": "readback-1", "tool": "read_source", "arguments": {"path": "avatar.prefab"},
        "result": {"readbackVerified": True},
    }])
    assert domain.find("settled", SCOPE)["status"] == "completed"
    assert domain.find("settled", SCOPE)["completionEvidence"] == {"0": "readback-1"}
    assert domain.find("current", SCOPE)["status"] == "in_progress"


def test_partial_milestone_does_not_complete_a_mixed_todo(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "mixed", "title": "Face plus wardrobe verification", "status": "blocked",
        "completionChecks": [{"tool": "read_face", "result": {"readbackVerified": True}},
                             {"tool": "read_wardrobe", "result": {"readbackVerified": True}}]}])
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        domain.update("mixed", {**SCOPE, "status": "completed"},
                      ProgressEvidence(receipt_facts=[_face_tracking_fact()]))
    assert domain.find("mixed", SCOPE)["status"] == "blocked"


def test_rejected_visual_review_appends_only_its_invalidation(tmp_path):
    domain = _domain(tmp_path)
    accepted = {
        "kind": "completion", "target": "Avatar", "capability": "visual_review:appearance",
        "status": "completed", "observedAt": "2026-12-11T10:00:00+00:00",
        "receiptId": "question-pass", "source": "authenticated_question_answer",
    }
    _seed(domain, [{"id": "appearance", "title": "Review appearance", "status": "in_progress",
                    "investigation": {"avatarPath": "Avatar"}}])
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [{
        "id": "question-pass", "tool": "vrcforge_ask_user", "arguments": {},
        "result": {"resolution": "pass"}, "reviewedTodoIds": ["appearance"],
    }], milestone_facts={"appearance": [accepted]})
    assert domain.reopen_visual_feedback({
        **SCOPE, "questionId": "question-fail", "resolution": "fail", "rechecksQuestionId": "question-pass",
        "reviewedTodoIds": ["appearance"], "answeredAt": "2026-12-12T10:00:00+00:00",
    })
    row = domain.find("appearance", SCOPE)
    assert row["milestones"] == [accepted, {**accepted, "status": "invalidated", "receiptId": "question-fail",
                                                "observedAt": "2026-12-12T10:00:00+00:00"}]


def test_protected_open_check_cannot_be_dropped_deleted_or_status_only_completed(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "todo-protected", "title": "Protected", "status": "pending"}])
    domain.update("todo-protected", {**SCOPE}, ProgressEvidence(), harness=_harness(_check()))
    for params in (
        {**SCOPE, "status": "deleted"},
        {**SCOPE, "status": "completed"},
    ):
        with pytest.raises(AgentGatewayError):
            domain.update("todo-protected", params, ProgressEvidence())
    with pytest.raises(AgentGatewayError):
        domain.replace({**SCOPE, "items": []}, ProgressEvidence())


def test_harness_can_settle_a_check_and_completion_keeps_evidence(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "todo-protected", "title": "Protected", "status": "in_progress"}])
    domain.update("todo-protected", {**SCOPE}, ProgressEvidence(), harness=_harness(_check()))
    verified = _check(status="verified", evidence_ref="readback-1")
    result = domain.update("todo-protected", {**SCOPE, "status": "completed"}, ProgressEvidence(),
                           harness=_harness(verified, epoch=2))
    assert result["progress"]["status"] == "completed"
    assert result["progress"]["harnessChecks"][0]["evidenceRef"] == "readback-1"


def test_matching_model_defined_checks_do_not_close_an_open_harness_check(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "todo-protected", "title": "Protected", "status": "in_progress"}])
    domain.update("todo-protected", {
        **SCOPE, "completionChecks": [{"tool": "read_source", "result": {"readback": True}}],
    }, ProgressEvidence(), harness=_harness(_check()))
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [
        {"id": "read-receipt", "tool": "read_source", "arguments": {}, "result": {"readback": True}},
    ])
    assert domain.find("todo-protected", SCOPE)["completionEvidence"] == {"0": "read-receipt"}
    result = domain.update("todo-protected", {**SCOPE, "summary": "Receipt recorded"}, ProgressEvidence())
    assert result["progress"]["status"] == "in_progress"


def test_bulk_completion_of_unclaimed_pending_items_is_rejected(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [
        {"id": "todo-a", "title": "A", "status": "pending"},
        {"id": "todo-b", "title": "B", "status": "pending"},
    ])
    with pytest.raises(AgentGatewayError):
        domain.replace({**SCOPE, "items": [
            {"id": "todo-a", "title": "A", "status": "completed"},
            {"id": "todo-b", "title": "B", "status": "completed"},
        ]}, ProgressEvidence())
    domain.update("todo-a", {**SCOPE, "status": "in_progress"}, ProgressEvidence())
    domain.update("todo-a", {**SCOPE, "status": "pending"}, ProgressEvidence())
    result = domain.replace({**SCOPE, "items": [
        {"id": "todo-a", "title": "A", "status": "completed"},
        {"id": "todo-b", "title": "B", "status": "completed"},
    ]}, ProgressEvidence())
    assert [item["status"] for item in result["items"]] == ["completed", "completed"]


def test_lean_projection_shapes_and_full_detail_boundary():
    rows = [
        {"progressId": "done", "title": "Done", "status": "completed", "summary": "long " * 20,
         "investigation": {"useOutcomes": [{"detail": "long"}]},
         "harnessChecks": [_check(status="verified", evidence_ref="receipt-done")],
         "completionEvidence": {"0": "receipt-extra"}},
        {"progressId": "active", "title": "Active", "status": "in_progress", "summary": "long",
         "pointerId": "pointer-active", "pointerStale": False, "readEpoch": 7, "harnessChecks": [_check()]},
        {"progressId": "pending", "title": "Pending", "status": "pending", "pointerId": "pointer-pending",
         "harnessChecks": [_check(), {**_check(), "checkId": "second", "status": "verified"}]},
    ]
    projected = project_lean_active_todo(rows, compaction_epoch=7)
    by_id = {row["progressId"]: row for row in projected}
    assert by_id["done"] == {"progressId": "done", "title": "Done", "status": "completed",
                              "evidence": ["receipt-done", "receipt-extra"]}
    assert by_id["active"]["pointerId"] == "pointer-active"
    assert by_id["active"]["pointerStale"] is False
    assert len(by_id["active"]["harnessChecks"]) == 1
    assert by_id["pending"] == {"progressId": "pending", "title": "Pending", "status": "pending",
                                 "pointerId": "pointer-pending", "openChecksCount": 1}
    assert "summary" not in by_id["done"] and "investigation" not in by_id["done"]


def test_native_request_keeps_instruction_prefix_and_history_while_todo_tail_changes():
    from tests.test_native_context_compaction import fixture

    _state, planner, _model, _turn = fixture(prior=False, limit=500_000)
    base = {"exposure_layer": "planning", "project_context_active": False, "project_path": "",
            "internal_tool_blocks": None, "global_instructions": "", "project_instructions": ""}
    first, _ = native_context.build_native_plan_request(
        planner.projection, [], observe={"activeTodo": [{"progressId": "done", "title": "Done", "status": "completed",
                                                          "summary": "private long detail"}]}, **base)
    second, _ = native_context.build_native_plan_request(
        planner.projection, first["messages"], observe={"activeTodo": [{"progressId": "active", "title": "Active", "status": "in_progress"}]}, **base)
    assert second["instructions"] == first["instructions"]
    # The prior runtime-context history is retained; only the new tail slot and
    # the separately emitted runtime-state snapshot are appended.
    assert second["messages"][0] == first["messages"][0]
    tail_message = next(message for message in reversed(second["messages"]) if "activeTodo" in message.get("content", ""))
    tail = json.loads(tail_message["content"].split(": ", 1)[1])
    assert tail["activeTodo"] == [{"progressId": "active", "title": "Active", "status": "in_progress",
                                    "pointerStale": False, "harnessChecks": []}]
