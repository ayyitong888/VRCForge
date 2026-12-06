"""Offline native runtime review from a verified write to the linked human verdict."""
import json
from dataclasses import replace

import pytest
from PIL import Image

import dashboard_server as dashboard
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, run
from tests.test_blendshape_write_receipt import TARGET, _raw


ASK = "vrcforge_ask_user"
CAPTURE = "vrcforge_capture_multi_screenshot"
AUDIT = "vrcforge_vision_audit_multi"
TOGGLE = "vrcforge_toggle_scene_object"


def _question(request, text, target, calls, rechecks=""):
    actions = {}
    for message in request["messages"]:
        if message["role"] == "tool" and message.get("tool_call_id") in calls:
            for observation in json.loads(message["content"]).get("observations", []):
                if observation.get("actionId"):
                    actions[message["tool_call_id"]] = observation["actionId"]
    assert set(actions) == set(calls), (actions, calls)
    return call("review-" + calls[-1], ASK, {
        "kind": "visual_checkpoint", "question": text, "visualEvidenceTarget": target,
        "reviewedTodoIds": ["appearance"], "reviewedActionIds": [actions[key] for key in calls],
        **({"rechecksQuestionId": rechecks} if rechecks else {}),
    })


@pytest.mark.parametrize("scenario", ["covered-arm", "whole-outfit", "blendshape"])
def test_native_visual_review_keeps_verified_write_and_finishes_after_linked_pass(tmp_path, monkeypatch, scenario):
    local = scenario == "covered-arm"
    audit_requested = scenario == "whole-outfit"
    target = "Avatar/Arm" if local else "Avatar"
    part = target + ("/Sleeve" if local else "/Outfit")
    original = "袖子下面手臂是否完整？" if local else "整套换装是否显示？"
    followup = "近景里手臂可见吗？" if local else "新的全身图中整套衣服都能看到吗？"
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path / "UnityProject")}
    todo = {"id": "appearance", "title": original, "status": "in_progress", "completionChecks": [
        {"tool": "fixture_write", "result": {"persistedReadback": True}},
        {"tool": CAPTURE, "result": {"readbackVerified": True}},
        {"tool": ASK, "result": {"question": original, "resolution": "pass"}},
    ]}
    receipt = {}
    reviewed = ["after", "audit"] if audit_requested else ["after"]
    change = call("change", TOGGLE, {"projectPath": scope["projectRoot"], "objectPath": part,
                                     "active": not local, "saveAssets": False})
    if scenario == "blendshape":
        change = call("change", "vrcforge_apply_blendshapes", {"projectPath": scope["projectRoot"], "avatar": "Avatar",
                      "adjustments": [{"renderer_path": TARGET["rendererPath"], "blendshape_name": TARGET["blendshapeName"],
                                       "target_weight": 100}]})
    replies = [
        call("todo", "vrcforge_progress_replace", {"items": [todo]}),
        call("setup", "fixture_write", {"projectRoot": scope["projectRoot"], "value": "avatar configured"}),
        call("before", CAPTURE, {}),
        lambda request: _question(request, original, target, ["before"]),
        change,
        *([{"role": "assistant", "content": "已应用形态调整。"}] if scenario == "blendshape" else []),
        call("after", CAPTURE, {}),
        *([] if not audit_requested else [lambda _: call("audit", AUDIT, {
            "captureReceipt": receipt["captureReceipt"], "verificationQuestion": original,
        })]),
        lambda request: _question(request, followup, target, reviewed, initial["questionId"]),
    ]
    gateway, _, original_writes = _write_gateway_for_mode(tmp_path, replies)
    _set_mode(gateway, "roslyn_full_auto")
    gateway.register_tool("vrcforge_progress_replace", "Update the task TODO.", "plan/preview",
                          gateway.replace_agent_progress, effect="session")
    gateway.register_tool(ASK, "Ask the user to review the images.", "plan/preview",
                          gateway.create_runtime_question, effect="session")

    active = local
    def toggle(_settings, object_path, new_active, save_assets):
        nonlocal active
        assert save_assets is False
        before, active = active, new_active
        return {"ok": True, "readbackVerified": True, "committed": True, "gameObjectPath": object_path,
                "sceneSaved": False, "inMemoryReadback": True, "oldActive": before, "newActive": active}

    monkeypatch.setattr(dashboard, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(dashboard, "toggle_scene_object_direct", toggle)
    gateway.register_tool(TOGGLE, "Toggle the fixture object.", "write/fixture", dashboard.toggle_scene_object_sync, write=True)
    gateway.approval_transactions.register_write_handler(TOGGLE, "Toggle visibility.", "medium", dashboard.toggle_scene_object_sync,
                                                        pre_write_checkpoint_required=False)
    if scenario == "blendshape":
        def apply_shape(_params):
            nonlocal active
            active = True
            return _raw()
        tool = "vrcforge_apply_blendshapes"
        gateway.register_tool(tool, "Apply the shape adjustment.", "write/fixture", apply_shape, write=True)
        gateway.approval_transactions.register_write_handler(tool, "Apply shape.", "medium", apply_shape,
                                                             pre_write_checkpoint_required=False)

    authority = dashboard.ManagedVisualCaptureAuthority(tmp_path)
    monkeypatch.setattr(dashboard, "MANAGED_VISUAL_CAPTURE_AUTHORITY", authority)
    binding = {"taskId": "preview", "sessionId": scope["sessionId"], "approvalId": "capture", "requestedActionId": "view"}
    def capture(_params):
        frames = []
        for angle, channel in (("front", 64), ("back", 128)):
            image = tmp_path / f"vision_{angle}.png"
            Image.new("RGB", (8, 8), (channel, 180 if active else 20, 10)).save(image)
            frames.append({"imagePath": str(image), "angle": angle, "imageUrl": "/artifacts/" + image.name,
                           "captureScope": "avatar", "cameraEvidence": {"targetPath": target, "orthographicSize": 1.25}})
        receipt.update(authority.issue(frames, binding=binding))
        return {"ok": True, "readbackVerified": True, "captures": frames, **receipt}

    gateway.register_tool(CAPTURE, "Capture the preview.", "read/debug", capture, write=False)
    prompts = []
    if audit_requested:
        def analyze(prompt, attachments):
            prompts.append(prompt)
            assert attachments
            return {"status": "analyzed", "text": json.dumps({
                "status": "pass", "targetAssessable": True, "summary": "The outfit is visible in this view.",
                "issues": [], "annotations": [],
            })}
        monkeypatch.setattr(dashboard.PROVIDER_VISION, "analyze_prompt", analyze)

        def audit(params):
            return dashboard.audit_managed_avatar_multi_screenshot_sync(dashboard.ManagedVisionAuditMultiRequest(
                captureReceipt=params["captureReceipt"], verificationQuestion=params["verificationQuestion"],
            ), task_binding=binding)
        gateway.register_tool(AUDIT, "Audit a managed capture.", "read/debug", audit, write=False)
        # The test catalog normally projects external visibility, which excludes internal vision.
        catalog = gateway.runtime_planner._catalog
        read = catalog.read
        def internal_catalog(*args, **kwargs):
            snapshot = read(*args, **kwargs)
            descriptor = replace(catalog._tool(gateway._tools[AUDIT]), block="core")
            return replace(snapshot, visible_tools=(*snapshot.visible_tools, descriptor))
        monkeypatch.setattr(catalog, "read", internal_catalog)

    def pending_question(response):
        assert response["plan"]["nextStep"] == "needs_user_action", [(s["tool"], s["status"], s.get("error")) for s in response["steps"]]
        [question] = gateway.questions.list(session_id=scope["sessionId"], project_root=scope["projectRoot"])["questions"]
        return question

    def current_todo():
        [item] = gateway.list_agent_progress(session_id=scope["sessionId"], project_root=scope["projectRoot"])["items"]
        return item

    first = run(gateway, tmp_path, **scope, clientTurnId="initial", message=original)
    initial = pending_question(first)
    assert initial["question"] == original
    original_evidence = current_todo()["completionEvidence"]
    assert set(original_evidence) == {"0", "1"}
    gateway.questions.answer(initial["questionId"], {**scope, "answer": "手臂没了" if local else "整套没有显示",
                                                     "resolution": "fail", "settleOnly": True})
    rejected = current_todo()
    assert rejected["pendingVisualReviewIds"] == [initial["questionId"]]
    assert rejected["completionEvidence"] == {"0": original_evidence["0"]}

    if scenario == "blendshape":
        adjusted = run(gateway, tmp_path, **scope, clientTurnId="adjust", message="先应用形态调整")
        write = next(step for step in adjusted["steps"] if step["tool"] == tool)
        assert write["outcome"]["committed"] is True
    second = run(gateway, tmp_path, **scope, clientTurnId="recheck", message=followup)
    updated = pending_question(second)
    assert updated["question"] == followup and updated["rechecksQuestionId"] == initial["questionId"]
    if audit_requested:
        assert len(prompts) == 2 and all(original in prompt for prompt in prompts)
        audit_step = next(step for step in second["steps"] if step["tool"] == AUDIT)
        assert audit_step["result"]["visualVerified"] and audit_step["result"]["captureEvidenceId"] == receipt["captureEvidenceId"]
    gateway.questions.answer(updated["questionId"], {**scope, "answer": "通过", "resolution": "pass", "settleOnly": True})
    completed = current_todo()
    assert completed["status"] == "completed" and not completed["pendingVisualReviewIds"]
    assert completed["completionEvidence"] == {
        "0": original_evidence["0"], "1": next(s["actionId"] for s in second["steps"] if s["tool"] == CAPTURE),
        "2": updated["questionId"],
    }
    assert len(original_writes) == 1


def test_new_switch_problem_gets_its_own_todo_after_verified_setup(tmp_path):
    project = str(tmp_path / "UnityProject")
    scope = {"sessionId": "native-session", "projectRoot": project}
    target = "Avatar/CoatA"
    message = "刚才好一点，换回去又不对"
    read = "vrcforge_read_text_file"
    original = {"id": "setup", "title": "Apply the coat adjustment", "completionChecks": [
        {"tool": "fixture_write", "result": {"persistedReadback": True}}]}
    switch_check = {"tool": read, "arguments": {"path": "switch-back.txt"}, "result": {"text": "restored"}}

    def correct(request):
        assert message in str(request["messages"])
        return call("new-task", "vrcforge_progress_create", {
            "title": "Verify coat A after switching back", "status": "in_progress",
            "investigation": {"targetRefs": [target], "feedbackRefs": ["switch-feedback"],
                              "lastAttempt": {"actionRef": applied}, "next": "Observe the switched-back state"},
            "completionChecks": [switch_check],
        })

    def observe_switch(_request):
        gateway._advance_runtime_todos(scope["sessionId"], project, [{
            "id": applied, "tool": written["tool"], "arguments": {}, "result": written["result"]}])
        old, correction = rows()
        assert old["status"] == "completed" and old["completionEvidence"] == {"0": applied}
        assert correction["status"] == "in_progress" and not correction["completionEvidence"]
        assert correction["investigation"]["lastAttempt"] == {"actionRef": applied}
        assert correction["completionChecks"] == [switch_check]
        return call("observe-switch", read, {"path": "switch-back.txt"})

    gateway, _, writes = _write_gateway_for_mode(tmp_path, [
        call("setup", "fixture_write", {"projectRoot": project, "value": "coat adjustment"}),
        {"role": "assistant", "content": "Adjustment applied."}, correct, observe_switch,
        {"role": "assistant", "content": "Switch verified."},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.register_tool("vrcforge_progress_create", "Create a work item.", "plan/preview",
                          gateway.create_agent_progress, effect="session")
    gateway.register_tool(read, "Read the recorded switch state.", "read/debug", lambda _: {"text": "restored"}, write=False)
    gateway.replace_agent_progress({**scope, "items": [original]})

    def rows():
        return gateway.list_agent_progress(session_id=scope["sessionId"], project_root=project)["items"]

    first = run(gateway, tmp_path, **scope, clientTurnId="fit", message="Apply the coat adjustment")
    written = next(step for step in first["steps"] if step["tool"] == "fixture_write")
    applied = written["actionId"]
    assert rows()[0]["completionEvidence"] == {"0": applied}
    run(gateway, tmp_path, **scope, clientTurnId="switch-feedback", message=message)
    assert rows()[1]["status"] == "completed"
    assert rows()[1]["investigation"]["targetRefs"] == [target]
    assert len(writes) == 1
