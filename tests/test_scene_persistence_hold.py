from pathlib import Path

import pytest

from agent_question_service import AgentQuestionServiceError
from tests.test_native_permission_modes import _set_mode
from tests.test_native_runtime_gateway import call, run, setup_gateway


def _save_gateway(tmp_path: Path, replies: list[dict]):
    for directory in ("Assets", "Packages", "ProjectSettings"):
        (tmp_path / directory).mkdir()
    gateway, _, _ = setup_gateway(tmp_path, replies)
    _set_mode(gateway, "roslyn_full_auto")
    saved = []

    def save(arguments):
        saved.append(arguments)
        return {"ok": True, "committed": True, "sceneSaved": True, "persistedReadback": True}

    tool = "vrcforge_scene_save"
    gateway.register_tool(tool, "When to use: save a scene. When NOT to use: preview it.", "write/fixture", save, write=True)
    gateway.approval_transactions.register_write_handler(tool, "Save the scene.", "high", save)
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _project: {"ok": True}
    return gateway, saved


def _save_call(project: Path, *, call_id: str = "save-scene", promise: str = "") -> dict:
    proposal = call(call_id, "vrcforge_scene_save", {"action": "save", "projectPath": str(project)})
    if promise:
        proposal["content"] = promise
    return proposal


def _answer(gateway, project: Path, question_text: str, *, feedback: str = "", resolution: str = "",
            rechecks: str = "", session: str = "native-session") -> str:
    scope = {"sessionId": session, "projectRoot": str(project)}
    result = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": question_text,
                                       **({"rechecksQuestionId": rechecks} if rechecks else {})})
    question_id = result["question"]["questionId"]
    gateway.questions.answer(question_id, {**scope, "answer": feedback or resolution, "resolution": resolution,
                                          "selectedOptionId": "custom"})
    return question_id


@pytest.mark.parametrize("resolution", ["", "fail", "uncertain", "later"])
def test_full_permission_requires_one_time_scene_confirmation_after_visual_feedback(tmp_path, resolution):
    gateway, saved = _save_gateway(tmp_path, [_save_call(tmp_path)])
    _answer(gateway, tmp_path, "Is the preview correct?", feedback="The original detail is still missing.",
            resolution=resolution)

    response = run(gateway, tmp_path, message="Keep working on the preview.")

    assert not saved
    [approval] = gateway.approval_transactions.list_approvals()
    assert approval["status"] == "pending"
    assert approval["requiresExplicitApproval"] is True
    assert "Visual feedback" in approval["explicitApprovalReason"]
    assert response["write"].get("result", {}).get("sceneSaved") is not True
    approval_id = approval["id"]
    gateway.approval_transactions.approve(approval_id, expected_project_root=str(tmp_path))
    applied = gateway.approval_transactions.apply_approved({"approvalId": approval_id})
    assert applied["result"]["sceneSaved"] is True
    assert len(saved) == 1
    assert gateway.questions.unresolved_visual_feedback(session_id="native-session", project_root=str(tmp_path))


def test_assistant_example_creates_no_save_policy(tmp_path):
    gateway, saved = _save_gateway(tmp_path, [
        {"role": "assistant", "content": "下面是说明示例。我不会保存。"},
        _save_call(tmp_path),
        {"role": "assistant", "content": "Saved."},
    ])
    run(gateway, tmp_path, clientTurnId="example", message="Explain the example.")
    response = run(gateway, tmp_path, clientTurnId="release", message="Save the scene and continue.")

    assert len(saved) == 1
    assert response["write"]["result"]["sceneSaved"] is True


def test_explicit_task_deferral_is_scoped_and_can_be_released(tmp_path):
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway, saved = _save_gateway(tmp_path, [
        _save_call(tmp_path), _save_call(tmp_path, call_id="save-after-release"),
        {"role": "assistant", "content": "Saved."},
    ])
    pending = gateway.create_agent_progress({**scope, "title": "检查手臂", "status": "in_progress",
                                             "deferSceneSave": True, "investigation": {"targetRefs": ["CoatA"]}})["progress"]
    gateway.update_agent_progress(pending["progressId"], {**scope, "investigation": {"targetRefs": ["CoatA/Mesh"]}})
    run(gateway, tmp_path, clientTurnId="hold", message="先别把这个场景写回磁盘")
    assert not saved
    [approval] = gateway.approval_transactions.list_approvals()
    assert approval["status"] == "pending" and "deferred" in approval["explicitApprovalReason"]
    assert not gateway._scene_persistence_hold_reason("different-session", str(tmp_path))
    assert not gateway._scene_persistence_hold_reason("native-session", str(tmp_path / "other-project"))

    gateway.update_agent_progress(pending["progressId"], {**scope, "deferSceneSave": False})
    response = run(gateway, tmp_path, clientTurnId="release", message="Save the scene and continue.")
    assert len(saved) == 1
    assert response["write"]["result"]["sceneSaved"] is True


def test_replanned_or_completed_todo_releases_its_save_deferral(tmp_path):
    gateway, _ = _save_gateway(tmp_path, [])
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    held = {"id": "review", "title": "Review sleeve", "deferSceneSave": True}
    hold = lambda: gateway._scene_persistence_hold_reason("native-session", str(tmp_path))
    gateway.replace_agent_progress({**scope, "items": [held]})
    assert hold()
    gateway.update_agent_progress("review", {**scope, "summary": "Taking the second image"})
    assert hold()
    gateway.update_agent_progress("review", {**scope, "status": "completed"})
    assert not hold()
    gateway.replace_agent_progress({**scope, "items": [{"id": "review", "title": "Review another task"}]})
    assert not hold()


@pytest.mark.parametrize("has_objection", [False, True])
def test_skipped_visual_checkpoint_neither_opens_nor_clears_objection(tmp_path, has_objection):
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    gateway, saved = _save_gateway(tmp_path, [_save_call(tmp_path), {"role": "assistant", "content": "Done."}])
    previous = _answer(gateway, tmp_path, "Can you see the arm?", feedback="Still missing.") if has_objection else ""
    question = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": "Review this preview?",
                                         **({"rechecksQuestionId": previous} if previous else {})})["question"]
    settled = gateway.questions.answer(question["questionId"], {**scope, "selectedOptionId": "skip"})["question"]
    assert settled["selectedOptionId"] == "skip" and not settled["resolution"]
    issues = gateway.questions.unresolved_visual_feedback(session_id=scope["sessionId"], project_root=scope["projectRoot"])
    assert [entry["questionId"] for entry in issues] == ([previous] if previous else [])
    run(gateway, tmp_path)
    assert len(saved) == (0 if has_objection else 1)


def test_legacy_checkpoint_reads_visual_objection_again_at_execution(tmp_path):
    gateway, _ = _save_gateway(tmp_path, [])
    service = gateway.approval_transactions
    writes = []
    def observe(stage, _payload):
        if stage == "approval_started":
            _answer(gateway, tmp_path, "Is the preview acceptable?", feedback="The arm disappeared.")

    service.apply_lifecycle_observer = observe
    service.checkpoint_scene_persist_handler = lambda *_: writes.append("persist") or {"ok": True, "saved": True}
    target = "vrcforge_fixture_checkpoint_write"
    service.register_write_handler(target, "Write fixture", "medium", lambda _: writes.append("write") or {"ok": True},
                                   pre_write_checkpoint_required=True)
    result = service._execute_write_request(
        target, {"projectRoot": str(tmp_path)}, "fixture-native-agent",
        scene_persistence_hold=lambda: gateway._scene_persistence_hold_reason("native-session", str(tmp_path)),
    )
    assert not writes
    assert result["status"] == "not_executed"
    [approval] = service.list_approvals()
    assert approval["checkpoint"]["code"] == "scene_persistence_confirmation_required"


def test_linked_visual_pass_releases_only_the_matching_objection(tmp_path):
    gateway, saved = _save_gateway(tmp_path, [
        _save_call(tmp_path),
        _save_call(tmp_path, call_id="save-after-review"),
        {"role": "assistant", "content": "The scene was saved."},
    ])
    first = _answer(gateway, tmp_path, "Do the hands appear correctly?", feedback="Part is missing.")
    _answer(gateway, tmp_path, "Is the default outfit correct?", resolution="pass")
    with pytest.raises(AgentQuestionServiceError, match="this session and project"):
        _answer(gateway, tmp_path, "Accept the revised preview?", resolution="pass", rechecks=first, session="other")
    with pytest.raises(AgentQuestionServiceError, match="this session and project"):
        _answer(gateway, tmp_path / "other-project", "Accept the revised preview?", resolution="pass", rechecks=first)
    run(gateway, tmp_path, clientTurnId="unrelated-pass", message="Continue the check.")
    assert not saved

    _answer(gateway, tmp_path, "Are the hands visible in the new close-up?", resolution="pass", rechecks=first)
    response = run(gateway, tmp_path, clientTurnId="linked-pass", message="Continue with the approved preview.")

    assert len(saved) == 1
    assert response["write"]["result"]["sceneSaved"] is True
