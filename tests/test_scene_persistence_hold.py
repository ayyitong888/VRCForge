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


def test_full_permission_blocks_scene_save_after_published_promise_without_visual_feedback(tmp_path):
    gateway, saved = _save_gateway(tmp_path, [
        _save_call(tmp_path, promise="收到。我不会保存。现在继续检查原始网格。"),
    ])

    response = run(gateway, tmp_path, message="Continue examining the preview.")

    assert not saved
    [approval] = gateway.approval_transactions.list_approvals()
    assert approval["status"] == "pending"
    assert "Saving was deferred" in approval["explicitApprovalReason"]
    assert response["write"].get("result", {}).get("sceneSaved") is not True


def test_hold_survives_new_turn_and_explicit_user_instruction_releases_it(tmp_path):
    gateway, saved = _save_gateway(tmp_path, [
        {"role": "assistant", "content": "I will continue checking the preview."},
        _save_call(tmp_path),
        _save_call(tmp_path, call_id="save-after-release"),
        {"role": "assistant", "content": "The scene was saved."},
    ])
    run(gateway, tmp_path, clientTurnId="hold", message="先不要保存。")
    run(gateway, tmp_path, clientTurnId="technical-step", message="现在可以保存场景了。", _humanUserMessageSource={})
    assert not saved
    [approval] = gateway.approval_transactions.list_approvals()
    assert approval["status"] == "pending"

    response = run(gateway, tmp_path, clientTurnId="release", message="现在可以保存场景了。")

    assert len(saved) == 1
    assert response["write"]["result"]["sceneSaved"] is True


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
