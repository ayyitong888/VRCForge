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


def visibility(action_id, *, active):
    return {"tool": "vrcforge_set_gameobject_active", "status": "done", "actionId": action_id, "visualObservedAt": NEW_AT,
            "result": {"ok": True, "readbackVerified": True, "gameObjectPath": "Avatar/Cover",
                       "oldActive": not active, "newActive": active}}


def issue(question_id="prior"):
    return {"questionId": question_id, "question": "Does the covered part appear correctly?",
            "answer": "The part inside the cover is still missing.", "answeredAt": REJECTION_AT,
            "previousObservations": visual_review_observations([capture("prior-shot", at=WIDE_AT)])}


@pytest.mark.parametrize(("mode", "path", "size", "observed_at", "verified", "expected"), [
    ("framed", "Avatar", 1.2, NEW_AT, True, False),
    ("free", TARGET, 1.2, NEW_AT, True, False),
    ("free", "AnotherAvatar/DisputedMesh", 0.2, NEW_AT, True, False),
    ("free", TARGET, 0.2, WIDE_AT, True, False),
    ("free", TARGET, 0.2, NEW_AT, False, False),
    ("free", TARGET, 0.2, NEW_AT, True, True),
])
def test_visual_recheck_depends_on_verified_target_camera_and_freshness(mode, path, size, observed_at, verified, expected):
    arguments = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["new"]}
    snaps = [capture("new", path=path, mode=mode, size=size, at=observed_at, verified=verified)]
    assert visual_recheck_has_evidence(issue(), arguments, visual_review_observations(snaps)) is expected


def test_verified_removal_and_new_capture_allow_recheck_until_cover_is_restored():
    arguments = {"visualEvidenceTarget": TARGET, "reviewedActionIds": ["hide", "new"]}
    hidden = visibility("hide", active=False)
    restored = visibility("restore", active=True)
    assert visual_recheck_has_evidence(issue(), arguments, visual_review_observations([hidden, capture("new")]))
    assert not visual_recheck_has_evidence(issue(), arguments, visual_review_observations([hidden, restored, capture("new")]))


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
