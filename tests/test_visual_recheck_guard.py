from pathlib import Path

import pytest

from agent_general_no_progress import (
    VISUAL_REVIEW_NEEDS_EVIDENCE, visual_recheck_has_evidence, visual_review_observations,
)
from agent_task_loop import AgentTaskLoop
from tests.test_native_runtime_gateway import call, run, setup_gateway


WIDE_AT = "2026-01-01T00:00:00+00:00"
REJECTION_AT = "2026-01-01T00:01:00+00:00"
NEW_AT = "2026-01-01T00:02:00+00:00"
TARGET = "Avatar/DisputedMesh"


def capture(action_id, *, path="Avatar", mode="framed", size=1.2, at=NEW_AT, verified=True):
    return {"tool": "vrcforge_capture_screenshot", "status": "done", "actionId": action_id, "visualObservedAt": at,
            "result": {"ok": True, "readbackVerified": verified, "imageUrl": "/artifacts/probe.png",
                       "captureScope": "avatar", "capture": {"cameraMode": mode},
                       "cameraEvidence": {"targetPath": path, "projection": "orthographic", "orthographicSize": size}}}


def visibility(action_id, *, active, path=TARGET + "/Cover"):
    return {"tool": "vrcforge_toggle_scene_object", "status": "done", "actionId": action_id, "visualObservedAt": NEW_AT,
            "result": {"ok": True, "readbackVerified": True, "gameObjectPath": path, "saveAssets": False,
                       "oldActive": not active, "newActive": active}}


def issue(question_id="prior"):
    return {"questionId": question_id, "question": "Does the covered part appear correctly?",
            "answer": "The part inside the cover is still missing.", "answeredAt": REJECTION_AT,
            "visualEvidenceTarget": TARGET}


@pytest.mark.parametrize(("mode", "path", "size", "observed_at", "verified", "expected"), [
    ("framed", "Avatar", 1.2, NEW_AT, True, False),
    ("framed", TARGET, 1.2, NEW_AT, True, True),
    ("free", "AnotherAvatar/DisputedMesh", 0.2, NEW_AT, True, False),
    ("free", TARGET, 0.2, WIDE_AT, True, False),
    ("free", TARGET, 0.2, NEW_AT, False, False),
    ("free", TARGET, 0.2, NEW_AT, True, True),
])
def test_visual_recheck_depends_on_verified_target_and_freshness(mode, path, size, observed_at, verified, expected):
    arguments = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["new"]}
    snaps = [capture("new", path=path, mode=mode, size=size, at=observed_at, verified=verified)]
    assert visual_recheck_has_evidence(issue(), arguments, visual_review_observations(snaps)) is expected


def test_verified_removal_and_new_capture_allow_recheck_until_cover_is_restored():
    arguments = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["hide", "new"]}
    hidden = visibility("hide", active=False)
    restored = visibility("restore", active=True)
    assert visual_recheck_has_evidence(issue(), arguments, visual_review_observations([hidden, capture("new")]))
    assert not visual_recheck_has_evidence(issue(), arguments, visual_review_observations([hidden, restored, capture("new")]))


@pytest.mark.parametrize("tool", ["vrcforge_toggle_scene_object", "vrcforge_set_gameobject_active"])
def test_unrelated_sibling_toggle_cannot_justify_a_repeat(tool):
    hidden = {**visibility("hide", active=False, path="Avatar/Hat"), "tool": tool}
    args = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["hide", "view"]}
    assert not visual_recheck_has_evidence(issue(), args, visual_review_observations([hidden, capture("view")]))


@pytest.mark.parametrize("size,expected", [(1.2, False), (1.0, True)])
def test_new_framing_on_the_same_part_uses_the_camera_receipt(size, expected):
    previous = visual_review_observations([capture("original-review", path=TARGET, size=1.2, at=WIDE_AT)])
    args = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["new"]}
    views = visual_review_observations([capture("new", path=TARGET, size=size)])
    assert visual_recheck_has_evidence(issue(), args, views, previous) is expected


@pytest.mark.parametrize("reference,expected", [("Original/DisputedMesh", True), ("Original/OtherMesh", False)])
def test_same_part_baseline_with_matching_framing(reference, expected):
    previous = visual_review_observations([capture("original-review", path=TARGET, at=WIDE_AT)])
    args = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["baseline", "current"]}
    steps = [capture("baseline", path=reference), capture("current", path=TARGET)]
    assert visual_recheck_has_evidence(issue(), args, visual_review_observations(steps), previous) is expected


def test_repaired_outfit_and_new_full_body_view_allow_direct_review_without_an_audit():
    original = {**issue(), "visualEvidenceTarget": "Avatar"}
    previous = visual_review_observations([capture("old", at=WIDE_AT)])
    frame = capture("new-view")
    repaired = visibility("show", path="Avatar/Outfit", active=True)
    args = {"rechecksQuestionId": "prior", "visualEvidenceTarget": "Avatar", "reviewedActionIds": ["show", "new-view"]}
    assert visual_recheck_has_evidence(original, args, visual_review_observations([repaired, frame]), previous)


@pytest.mark.parametrize("write_at,status,outcome,result", [
    (WIDE_AT, "done", {"status": "done", "committed": True}, {}),
    ("2026-01-01T00:03:00+00:00", "done", {"status": "done", "committed": True}, {}),
    (NEW_AT, "awaiting_approval", {"status": "awaiting_approval"}, {}),
    (NEW_AT, "done", {"status": "done", "committed": True, "changed": False}, {}),
    (NEW_AT, "done", {"status": "done", "mutationStarted": True, "mutationApplied": False}, {}),
    (NEW_AT, "executed", {"status": "ok"}, {"preview": True}),
])
def test_same_view_requires_an_applied_change_between_objection_and_capture(write_at, status, outcome, result):
    previous = visual_review_observations([capture("old", path=TARGET, at=WIDE_AT)])
    write = {"kind": "write", "status": status, "actionId": "adjust", "visualObservedAt": write_at,
             "outcome": outcome, "result": result}
    observations = visual_review_observations([write, capture("current", path=TARGET)])
    assert not visual_recheck_has_evidence(issue(), {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["current"]},
                                           observations, previous)


@pytest.mark.parametrize("receipt,expected", [("new-frame", True), ("other-frame", False)])
def test_whole_outfit_audit_must_use_the_new_shown_capture(receipt, expected):
    original = {**issue(), "question": "Is the complete outfit visible?", "visualEvidenceTarget": "Avatar"}
    previous = visual_review_observations([capture("old", at=WIDE_AT)])
    frame = capture("new-view")
    frame["result"]["captureEvidenceId"] = "new-frame"
    audit = {"actionId": "audit", "status": "done", "visualObservedAt": NEW_AT, "result": {
        "captureEvidenceVerified": True, "captureEvidenceId": receipt, "visualVerified": True,
        "verificationQuestion": "Can you see the outfit from head to toe?"}}
    args = {"visualEvidenceTarget": "Avatar", "reviewedActionIds": ["new-view", "audit"]}
    assert visual_recheck_has_evidence(original, args, visual_review_observations([frame, audit]), previous) is expected


def test_native_runtime_blocks_same_visual_recheck_then_posts_missing_asset_decision(tmp_path: Path):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("repeat", "vrcforge_ask_user", {"kind": "visual_checkpoint", "question": "Does it look OK this time?"}),
        call("decision", "vrcforge_ask_user", {"kind": "decision", "question": "Can you provide the source mesh?"}),
    ])
    gateway.register_tool("vrcforge_ask_user", "When to use: ask. When NOT to use: inspect.", "plan/preview",
                          gateway.create_runtime_question, effect="session")
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    first = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": issue()["question"]})
    question_id = first["question"]["questionId"]
    gateway.questions.answer(question_id, {**scope, "answer": issue()["answer"], "selectedOptionId": "custom"})

    response = run(gateway, tmp_path, message="Continue investigating the preview.")

    first_step = response["steps"][0]
    assert first_step["result"]["code"] == VISUAL_REVIEW_NEEDS_EVIDENCE
    assert first_step["result"]["toolRoutingStarted"] is False
    assert issue()["answer"] in str(model.requests[0]["messages"])
    questions = gateway.questions.list(**{"session_id": scope["sessionId"], "project_root": scope["projectRoot"]})["questions"]
    assert [question["question"] for question in questions] == ["Can you provide the source mesh?"]


def test_gateway_only_links_and_posts_recheck_with_real_observation(tmp_path: Path):
    gateway, _, _ = setup_gateway(tmp_path, [])
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    original = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": issue()["question"]})
    question_id = original["question"]["questionId"]
    feedback = [issue(question_id)]
    gateway.questions.answer(question_id, {**scope, "answer": issue()["answer"], "resolution": "fail"})
    args = {**scope, "kind": "visual_checkpoint", "question": "Can you see it in the new view?",
            "visualEvidenceTarget": TARGET, "reviewedActionIds": ["new"]}
    blocked = gateway._prepare_runtime_visual_checkpoint(dict(args), *scope.values(), [capture("new")], feedback)
    assert blocked and blocked["result"]["code"] == VISUAL_REVIEW_NEEDS_EVIDENCE

    steps = [capture("new", path=TARGET, mode="free", size=0.2)]
    assert gateway._prepare_runtime_visual_checkpoint(args, *scope.values(), steps, feedback) is None
    with gateway._bind_runtime_skill_scope(AgentTaskLoop("Review new view", session_id=scope["sessionId"],
                                                       project_root=scope["projectRoot"])):
        posted = gateway.create_runtime_question(args)["question"]

    assert posted["rechecksQuestionId"] == question_id
    assert posted["reviewedActionIds"] == ["new"]
    assert posted["visualEvidenceTarget"] == TARGET
