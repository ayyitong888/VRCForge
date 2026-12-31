"""Drive follow-ups and question continuations through the native turn owner."""

from threading import Event

import pytest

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


@pytest.mark.parametrize("edit", [False, True])
def test_separate_inspection_keeps_earlier_evidence_and_can_be_followed_by_a_change(tmp_path, edit):
    project = tmp_path / "UnityProject"
    progress, read = "vrcforge_progress_replace", "vrcforge_read_text_file"
    answer = "Only the first part is known. The second is still unverified."
    gateway, model, writes = _write_gateway_for_mode(tmp_path, [
        call("plan", progress, {"items": [{"id": "parts", "title": "Prepare both parts.",
             "status": "in_progress", "completionChecks": [{"tool": read, "arguments": {"path": "second"}}]}]}),
        call("status", read, {"path": "first"}),
        {"role": "assistant", "content": answer},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.register_tool(progress, "Update progress.", "plan/preview", gateway.progress_writes.replace,
                          effect="session")
    gateway.register_tool(read, "Read the result.", "read/debug", lambda _: {"ok": True}, write=False)
    reviews = []
    gateway.approval_transactions.auto_approval_reviewer = reviews.append
    run(gateway, project, message="Prepare both parts.", clientTurnId="original", maxAgenticTurns=1)
    session = "native-session"
    earlier = gateway.runtime_sessions.pending_task(session, str(project))
    todo = gateway.progress.model_context(session, str(project))["activeTodo"]
    assert earlier.get("taskId") and todo[0]["completionChecks"]
    source = {"source": "app_user_message", "sessionId": session, "projectRoot": str(project),
              "clientTurnId": "followup", "message": "What have you finished?"}
    if edit:
        source["replacesClientTurnId"] = "original"
    result = run(gateway, project, message=source["message"], clientTurnId="followup", maxAgenticTurns=2,
                 _humanUserMessageSource=source)
    assert result["plan"]["nextStep"] == "done" and result["plan"]["reply"] == answer
    assert not writes and len(model.requests) == 3
    assert gateway.progress.model_context(session, str(project))["activeTodo"] == todo
    assert "Prepare both parts." in str(model.requests[-1]["messages"])
    assert not result["plan"].get("todoCompletionAdvisory")
    model.replies = iter([
        call("first", "call_tool", {
            "tool": "fixture_write", "arguments": {"projectRoot": str(project), "value": "first"}}),
        call("second", "fixture_write", {"projectRoot": str(project), "value": "second"}),
    ])
    run(gateway, project, message="Apply these two changes.", clientTurnId="modify", maxAgenticTurns=2)
    assert [args["value"] for args in writes] == ["first", "second"]
    assert not reviews and len(model.requests) == 5
    assert not any(row["status"] == "pending" for row in gateway.approval_transactions.list_approvals())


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
def test_live_answer_keeps_execution_for_multiple_writes(tmp_path, blocking, entry):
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
    gateway.approval_transactions.auto_approval_reviewer = reviews.append
    run(gateway, project, message=objective, clientTurnId="origin", maxAgenticTurns=7)
    if blocking:
        gateway.turns._runtime_turn_completed = lambda _: done.set()
        answer()
        assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert not reviews
    approvals = list(gateway.approval_transactions._ports.state.approvals.values())
    assert len(approvals) == 2 and all(row["status"] == "applied" for row in approvals)
    current = approvals[0]["taskContext"]["currentWriteRequest"]
    assert current["question"] == question and current["text"] == reply["answer"]
    if entry == "annotated":
        assert current["hasAnswerAttachments"] is True
    assert current["assignmentObjective"] == objective
    assert writes == [("Assets/Parts.anim", 20), ("Assets/Parts.anim", 35)]


def test_revision_replaces_the_rejected_proposal_and_scopes_later_writes(tmp_path):
    project = tmp_path / "UnityProject"
    progress = "vrcforge_progress_replace"
    objective = "Adjust the fit, keeping the same Avatar."
    gateway, writes = _curve_gateway(tmp_path, [
        call("start", progress, {"items": [{"id": "fit", "title": objective, "status": "in_progress"}]}),
        _curve(project, "proposal", "Old", 10),
        _curve(project, "revision", "Fit", 20), _curve(project, "refine", "Fit", 35),
        {"role": "assistant", "content": "Only Fit was adjusted."},
    ])
    gateway.register_tool(progress, "Update progress.", "plan/preview", gateway.progress_writes.replace, effect="session")
    _set_mode(gateway, "approval")
    first = run(gateway, project, message=objective, clientTurnId="origin")
    service = gateway.approval_transactions
    revision = service.request_approval_revision(first["approval_id"], reason="Adjust Fit only.",
                                                 deny_reason_code="wrong_target", note="Keep the rest intact.")
    _set_mode(gateway, "roslyn_full_auto")
    evidence = []
    service.auto_approval_reviewer = evidence.append
    result = gateway.continuations.resume_runtime_task_after_approval(
        revision["approval"], revision, revision_requested=True)
    assert writes == [("Assets/Fit.anim", 20), ("Assets/Fit.anim", 35)]
    assert not evidence
    assert "approval_id" not in result
    assert not any(row["status"] == "pending" for row in service.list_approvals())
    records = list(service._ports.state.approvals.values())
    assert len(records) == 3 and records[0]["status"] != "applied"
    for row in records[1:]:
        assert row["permissionMode"] == "roslyn_full_auto"
        current = row["taskContext"]["currentWriteRequest"]
        assert current["requestedRevision"] == {"reasonCode": "wrong_target", "reason": "Adjust Fit only.",
                                                "note": "Keep the rest intact."}
