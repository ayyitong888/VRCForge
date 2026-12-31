"""Drive follow-ups and question continuations through the native turn owner."""

import json
from threading import Event

import pytest

from backend.approval.review import review_auto_approval
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, run


@pytest.mark.parametrize("answer_question", [False, True])
def test_manual_mode_local_play_after_user_input(tmp_path, answer_question):
    project = tmp_path / "UnityProject"
    play = "vrcforge_set_play_mode"
    first = (call("ask", "vrcforge_ask_user", {"question": "Exit Play Mode now?"})
             if answer_question else {"role": "assistant", "content": "The preview is ready."})
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [
        first, call("exit", play, {"projectPath": str(project), "isPlaying": False}),
        {"role": "assistant", "content": "Exited Play Mode."},
    ])
    _set_mode(gateway, "approval")
    calls = []

    def exit_play(arguments):
        calls.append(arguments["isPlaying"])
        return {"ok": True, "isPlaying": False}

    gateway.register_tool(play, "Set Play Mode.", "write/project", exit_play, write=True)
    gateway.approval_transactions.register_write_handler(
        play, "Set Play Mode.", "low", exit_play, pre_write_checkpoint_required=False)
    gateway.register_tool("vrcforge_ask_user", "Ask for a decision.", "plan/preview",
                          gateway.continuations.create_runtime_question, effect="session")
    run(gateway, project, message="Preview then exit when I confirm.", clientTurnId="preview")
    if answer_question:
        done = Event()
        gateway.turns._runtime_turn_completed = lambda _: done.set()
        question, = gateway.questions.list(session_id="native-session", project_root=str(project))["questions"]
        gateway.questions.answer(question["questionId"], {
            "sessionId": "native-session", "projectRoot": str(project), "answer": "Exit now.",
        })
        assert done.wait(5)
        assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    else:
        run(gateway, project, message="Exit now.", clientTurnId="exit")
    assert calls == [False]
    assert not any(a["status"] == "pending" for a in gateway.approval_transactions.list_approvals())


@pytest.mark.parametrize("case", ["resume", "status", "complete", "edit"])
def test_native_followup_reviews_only_the_current_unfinished_assignment(tmp_path, case):
    project = tmp_path / "UnityProject"
    objective = "Prepare both requested changes."
    message = "Proceed with the remaining work." if case == "resume" else "What have you finished?"
    progress = "vrcforge_progress_replace"
    item = {"id": "parts", "title": "Prepare both parts.",
            "status": "completed" if case == "complete" else "in_progress"}
    gateway, _, writes = _write_gateway_for_mode(tmp_path, [
        call("plan", progress, {"items": [item]}),
        {"role": "assistant", "content": "Here is the current plan."},
        *[call(key, "fixture_write", {"projectRoot": str(project), "value": key})
          for key in ("first", "second")],
    ])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.register_tool(progress, "Update progress.", "plan/preview", gateway.progress_writes.replace,
                          effect="session")
    reviews = []

    def decide(prompt):
        reviews.append(json.loads(prompt.splitlines()[-1]))
        return json.dumps({"decision": "resume_task"} if case == "resume"
                          else {"decision": "deny", "reason": "No current authorization to continue."})

    gateway.approval_transactions.auto_approval_reviewer = lambda record: review_auto_approval(record, decide)
    run(gateway, project, message=objective, clientTurnId="original", maxAgenticTurns=2)
    source = {"source": "app_user_message", "sessionId": "native-session", "projectRoot": str(project),
              "clientTurnId": "followup", "message": message}
    if case == "edit":
        source["replacesClientTurnId"] = "original"
    result = run(gateway, project, message=message, clientTurnId="followup", maxAgenticTurns=2,
                 _humanUserMessageSource=source)
    assert reviews
    assert all(review["permissionMode"] == "roslyn_full_auto" for review in reviews)
    review = reviews[0]
    assert review["userObjective"] == message
    if case in {"resume", "status"}:
        assignment = review["unfinishedAssignment"]
        assert assignment["objective"] == objective
        assert [row["progressId"] for row in assignment["openWork"]] == ["parts"]
    else:
        assert "unfinishedAssignment" not in review
    if case == "resume":
        assert [args["value"] for args in writes] == ["first", "second"]
    else:
        assert not writes
        assert not any(row["status"] == "pending" for row in gateway.approval_transactions.list_approvals())
        # The native turn may issue another planned action after the first denial.
        assert len(reviews) == 2


def _curve(project, key, clip, value):
    return call(key, "vrcforge_write_animation_curve", {
        "projectRoot": str(project), "clipPath": f"Assets/{clip}.anim", "curves": [{
            "bindingPath": "Body", "componentType": "SkinnedMeshRenderer", "propertyName": "blendShape.Fit",
            "constantFloat": value, "overwriteExisting": True,
        }],
    })


def _curve_gateway(tmp_path, replies):
    gateway, _, writes = _write_gateway_for_mode(tmp_path, replies)
    tool = "vrcforge_write_animation_curve"
    def preview(args, _):
        evidence = [{"clipPath": args["clipPath"], "exists": True, "assetGuid": "1" * 32}]
        return {**args, "previewClips": evidence}, {"ok": True, "preview": True, "clipFiles": evidence}
    def apply(args):
        writes.append((args["clipPath"], args["curves"][0]["constantFloat"]))
        return {"ok": True, "committed": True, "verified": True, "commitState": "complete",
                "persistedReadback": True, "readback": {"persisted": True, "clips": args["previewClips"]}}
    gateway.register_tool(tool, "Adjust the animation.", "write/fixture", apply, write=True)
    gateway.approval_transactions.register_write_handler(tool, "Adjust", "low", apply, request_preparer=preview)
    return gateway, writes


@pytest.mark.parametrize(("entry", "blocking"), [
    *((entry, blocking) for entry in ("text", "custom", "handoff", "visual", "annotated") for blocking in (True, False)),
])
def test_answer_can_confirm_one_active_assignment_for_multiple_writes(tmp_path, blocking, entry):
    project = tmp_path / "UnityProject"
    progress, ask = "vrcforge_progress_replace", "vrcforge_ask_user"
    objective = "Prepare both parts after I confirm the preview."
    question = "Continue preparing both parts?"
    options = [{"id": "keep", "label": "Keep"}, {"id": "replace", "label": "Replace"}]
    prompt = {"question": question, "blocking": blocking}
    reply = {"answer": "Yes, proceed with both."}
    if entry != "text":
        prompt["options"] = options
        reply["answerAction"] = "custom"
    if entry in ("handoff", "visual", "annotated"):
        ask = "vrcforge_call_user"
        if entry == "handoff":
            prompt.update(completedWork="Preview ready", userAction="Inspect both",
                          afterUserAction="Finish the pair")
        else:
            prompt.update(kind="visual_checkpoint", options=[
                {"id": "accept", "label": "Looks good", "resolution": "pass"},
                {"id": "adjust", "label": "Needs changes", "resolution": "fail"}])
            reply.update(answerAction="option", selectedOptionId="adjust", answer="Adjust the fit of both parts.")
            if entry == "annotated":
                reply.update(answer="Needs changes", attachments=[{
                    "id": "fixture-image", "name": "preview.png", "type": "image/png", "payloadKind": "data_url",
                    "dataUrl": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1cAAAAASUVORK5CYII=",
                }])
    gateway, writes = _curve_gateway(tmp_path, [
        call("start", progress, {"items": [{"id": "parts", "title": "Prepare both parts.", "status": "in_progress"}]}),
        call("ask", ask, prompt),
        *([] if blocking else [call("read", "fixture_read", {})]),
        _curve(project, "first", "Parts", 20), _curve(project, "second", "Parts", 35),
        {"role": "assistant", "content": "I prepared both parts."},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    reviews = []
    done = Event()

    def answer():
        pending, = gateway.questions.list(session_id="native-session", project_root=str(project))["questions"]
        return gateway.questions.answer(pending["questionId"], {
            "sessionId": "native-session", "projectRoot": str(project), **reply,
        })

    def read(_):
        assert answer()["runtimeContinuation"]["mode"] == "steer"
        return {"ok": True}

    gateway.register_tool(progress, "Update progress.", "plan/preview", gateway.progress_writes.replace, effect="session")
    gateway.register_tool(ask, "Ask for a decision.", "plan/preview",
                          gateway.continuations.call_user if ask == "vrcforge_call_user"
                          else gateway.continuations.create_runtime_question, effect="session")
    gateway.register_tool("fixture_read", "Inspect.", "read/debug", read, write=False)
    gateway.approval_transactions.auto_approval_reviewer = lambda record: review_auto_approval(
        record, lambda prompt: reviews.append(json.loads(prompt.splitlines()[-1])) or '{"decision":"resume_task"}')
    run(gateway, project, message=objective, clientTurnId="origin", maxAgenticTurns=7)
    if blocking:
        gateway.turns._runtime_turn_completed = lambda _: done.set()
        answer()
        assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    review, = reviews
    assert review["question"] == question
    assert review["currentAnswer"] == reply["answer"]
    if entry == "annotated":
        assert review["hasAnswerAttachments"] is True and "data:image" not in json.dumps(review)
    assert review["unfinishedAssignment"]["objective"] == objective
    assert writes == [("Assets/Parts.anim", 20), ("Assets/Parts.anim", 35)]


def test_revision_replaces_the_rejected_proposal_and_scopes_later_writes(tmp_path):
    project = tmp_path / "UnityProject"
    progress = "vrcforge_progress_replace"
    objective = "Adjust the fit, keeping the same Avatar."
    gateway, writes = _curve_gateway(tmp_path, [
        call("start", progress, {"items": [{"id": "fit", "title": objective, "status": "in_progress"}]}),
        _curve(project, "proposal", "Old", 10),
        _curve(project, "revision", "Fit", 20), _curve(project, "refine", "Fit", 35),
        _curve(project, "unrelated", "Other", 40),
    ])
    gateway.register_tool(progress, "Update progress.", "plan/preview", gateway.progress_writes.replace, effect="session")
    _set_mode(gateway, "approval")
    first = run(gateway, project, message=objective, clientTurnId="origin")
    service = gateway.approval_transactions
    revision = service.request_approval_revision(first["approval_id"], reason="Adjust Fit only.",
                                                 deny_reason_code="wrong_target", note="Keep the rest intact.")
    _set_mode(gateway, "roslyn_full_auto")
    evidence = []
    def decide(prompt):
        row = json.loads(prompt.splitlines()[-1])
        evidence.append(row)
        return ('{"decision":"resume_task"}' if row["arguments"]["clipPath"] == "Assets/Fit.anim"
                else '{"decision":"deny","reason":"Different asset."}')
    service.auto_approval_reviewer = lambda record: review_auto_approval(record, decide)
    result = gateway.continuations.resume_runtime_task_after_approval(
        revision["approval"], revision, revision_requested=True)
    assert writes == [("Assets/Fit.anim", 20), ("Assets/Fit.anim", 35)]
    assert result["write"]["status"] == "not_executed"
    assert "approval_id" not in result
    assert not any(row["status"] == "pending" for row in service.list_approvals())
    assert [row["arguments"]["clipPath"] for row in evidence] == ["Assets/Fit.anim", "Assets/Other.anim"]
    for row in evidence:
        assert row["userObjective"] == objective
        assert row["permissionMode"] == "roslyn_full_auto"
        assert row["requestedRevision"] == {"reasonCode": "wrong_target", "reason": "Adjust Fit only.",
                                            "note": "Keep the rest intact."}
        assert row["unfinishedAssignment"]["objective"] == objective
