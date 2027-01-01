"""Offline native runtime review from a verified write to the linked human verdict."""
from dashboard_api_models import ManagedVisionAuditMultiRequest
from backend.unity import backup

from backend.unity import outfits
import json
from dataclasses import replace
from functools import partial

import pytest
from PIL import Image

from backend.unity import vision_audit
from backend.context.resources import read_native_tool_image_resource
from mcp_resource_registry import McpResourceRegistry
from scene_capture_preview import publish_scene_capture_preview
from backend.host import composition as dashboard
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_runtime_gateway import call, run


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


@pytest.mark.parametrize("resolution", ["later", "uncertain"])
def test_unassessed_review_retains_the_capture_and_original_question(tmp_path, resolution):
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    scope = {"sessionId": "s", "projectRoot": str(tmp_path)}
    gateway.progress_writes.replace({**scope, "items": [{"id": "appearance", "title": "Review appearance",
        "completionChecks": [{"tool": CAPTURE, "result": {"readbackVerified": True}},
                             {"tool": ASK, "result": {"resolution": "pass"}}]}]})
    frame = "turn:capture"
    gateway.progress.advance("s", str(tmp_path), [{"id": frame, "tool": CAPTURE, "arguments": {},
                                                  "result": {"readbackVerified": True}}])
    q = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": "Is the sleeve visible?",
                                  "reviewedTodoIds": ["appearance"],
                                  "_validatedVisualEvidence": {"reviewedVisualReceiptIds": [frame]}})["question"]
    gateway.questions.answer(q["questionId"], {**scope, "resolution": resolution, "answer": resolution})
    [todo] = gateway.progress.scoped_todos("s", str(tmp_path))
    assert todo["completionEvidence"] == {"0": frame}
    assert not todo.get("rejectedVisualActionIds")
    assert not todo.get("pendingVisualReviewIds")
    [issue] = gateway.questions.unresolved_visual_feedback(session_id="s", project_root=str(tmp_path))
    assert issue["questionId"] == q["questionId"] and issue["resolution"] == resolution


@pytest.mark.parametrize("local", [True, False], ids=["covered-arm", "whole-outfit"])
def test_native_visual_review_keeps_verified_write_and_records_linked_pass(tmp_path, monkeypatch, local):
    target = "Avatar/Arm" if local else "Avatar"
    part = target + ("/Sleeve" if local else "/Outfit")
    original = "袖子下面手臂是否完整？" if local else "整套换装是否显示？"
    followup = "近景里手臂可见吗？" if local else "新的全身图中整套衣服都能看到吗？"
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path / "UnityProject")}
    todo = {"id": "appearance", "title": original, "status": "in_progress", "completionChecks": [
        {"tool": "fixture_write", "result": {"persistedReadback": True}},
        {"tool": CAPTURE, "result": {"readbackVerified": True}},
        {"tool": ASK, "result": {"question": original, "resolution": "pass"}},
    ], "investigation": {"avatarPath": "Avatar"}}
    receipt = {}
    previews = []
    reviewed = ["change", "after"] if local else ["after", "audit"]
    replies = [
        call("todo", "vrcforge_progress_replace", {"items": [todo]}),
        call("setup", "fixture_write", {"projectRoot": scope["projectRoot"], "value": "avatar configured"}),
        call("before", CAPTURE, {}),
        lambda request: _question(request, original, target, ["before"]),
        call("change", "call_tool", {
            "tool": TOGGLE,
            "arguments": {"projectPath": scope["projectRoot"], "objectPath": part,
                          "active": not local, "saveAssets": False},
        }),
        call("after", CAPTURE, {}),
        *([] if local else [lambda _: call("audit", AUDIT, {
            "captureReceipt": receipt["captureReceipt"], "verificationQuestion": original, "reviewMode": "whole_group",
        })]),
        lambda request: _question(request, followup, target, reviewed, initial["questionId"]),
    ]
    gateway, model, original_writes = _write_gateway_for_mode(tmp_path, replies)
    gateway.resources.registry = McpResourceRegistry(tmp_path / "images")
    gateway.turns.runtime_planner._tool_image_reader = partial(read_native_tool_image_resource, gateway.resources)
    _set_mode(gateway, "roslyn_full_auto")
    gateway.approval_transactions.auto_approval_reviewer = lambda _: pytest.fail("Unexpected independent review")
    gateway.register_tool("vrcforge_progress_replace", "Update the task TODO.", "plan/preview",
                          gateway.progress_writes.replace, effect="session")
    gateway.register_tool(ASK, "Ask the user to review the images.", "plan/preview",
                          gateway.continuations.create_runtime_question, effect="session")

    active = local
    def toggle(_settings, request):
        nonlocal active
        assert request["saveAssets"] is False
        object_path = request["objectPath"]
        before, active = active, request["active"]
        return {"ok": True, "readbackVerified": True, "committed": True, "gameObjectPath": object_path,
                "sceneSaved": False, "inMemoryReadback": True, "oldActive": before, "newActive": active}

    monkeypatch.setattr(backup, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(outfits, "toggle_scene_object_direct", toggle)
    gateway.register_tool(TOGGLE, "Toggle the fixture object.", "write/fixture", backup.toggle_scene_object_sync, write=True)
    gateway.approval_transactions.register_write_handler(TOGGLE, "Toggle visibility.", "medium", backup.toggle_scene_object_sync,
                                                        pre_write_checkpoint_required=False)

    authority = dashboard.ManagedVisualCaptureAuthority(tmp_path)
    monkeypatch.setattr(vision_audit, "MANAGED_VISUAL_CAPTURE_AUTHORITY", authority)
    binding = {"taskId": "preview", "sessionId": scope["sessionId"], "approvalId": "capture", "requestedActionId": "view"}
    def capture(_params):
        frames = []
        for angle, channel in (("front", 64), ("back", 128)):
            image = tmp_path / f"vision_{angle}.png"
            Image.new("RGB", (8, 8), (channel, 180 if active else 20, 10)).save(image)
            preview = publish_scene_capture_preview(gateway.resources.registry, image, scope["projectRoot"], binding,
                                                    "runtime:" + scope["sessionId"])
            previews.append(preview["resourceUri"])
            frames.append({"imagePath": str(image), "angle": angle, "imageUrl": "/artifacts/" + image.name, "preview": preview,
                           "captureScope": "avatar", "cameraEvidence": {"targetPath": target, "orthographicSize": 1.25}})
        receipt.update(authority.issue(frames, binding=binding))
        return {"ok": True, "readbackVerified": True, "captures": frames, **receipt}

    gateway.register_tool(CAPTURE, "Capture the preview.", "read/debug", capture, write=False)
    prompts = []
    if not local:
        def analyze(prompt, attachments):
            prompts.append(prompt)
            assert attachments
            return {"status": "analyzed", "text": json.dumps({
                "status": "pass", "targetAssessable": True, "summary": "The outfit is visible in this view.",
                "issues": [], "annotations": [],
            })}
        monkeypatch.setattr(vision_audit.PROVIDER_VISION, "analyze_prompt", analyze)

        def audit(params):
            return vision_audit.audit_managed_avatar_multi_screenshot_sync(ManagedVisionAuditMultiRequest(
                captureReceipt=params["captureReceipt"], verificationQuestion=params["verificationQuestion"],
                reviewMode=params["reviewMode"],
            ), task_binding=binding)
        gateway.register_tool(AUDIT, "Audit a managed capture.", "read/debug", audit, write=False)
        # The test catalog normally projects external visibility, which excludes internal vision.
        catalog = gateway.turns.runtime_planner._catalog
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
        [item] = gateway.progress.list(session_id=scope["sessionId"], project_root=scope["projectRoot"])["items"]
        return item

    first = run(gateway, tmp_path, **scope, clientTurnId="initial", message=original)
    initial = pending_question(first)
    assert initial["question"] == original
    assert [c["resourceUri"] for c in initial["reviewedCaptures"]] == previews
    messages = model.requests[-1]["messages"]
    position = next(i for i, m in enumerate(messages) if m.get("tool_call_id") == "before")
    assert len(messages[position + 1]["runtimeTurnMedia"]) == 2
    original_evidence = current_todo()["completionEvidence"]
    assert set(original_evidence) == {"0", "1"}
    assert original_evidence["1"] == f"{first['turnId']}:before"
    gateway.questions.answer(initial["questionId"], {**scope, "answer": "手臂没了" if local else "整套没有显示",
                                                     "resolution": "fail", "settleOnly": True})
    rejected = current_todo()
    assert not rejected.get("pendingVisualReviewIds")
    assert original_evidence["1"] in rejected["rejectedVisualActionIds"]
    assert rejected["completionEvidence"] == {"0": original_evidence["0"]}

    # settleOnly did not deliver a linked answer. The user now starts an independent correction.
    second = run(gateway, tmp_path, **scope, clientTurnId="recheck", message="请修正可见性并重新检查。" + followup)
    [issue] = runtime_contexts(model.requests[-1], "questionTask")[-1]["openVisualFeedback"]
    assert issue["question"] == original
    assert issue["answer"] == ("手臂没了" if local else "整套没有显示")
    assert issue["questionId"] == initial["questionId"] and issue["resolution"] == "fail"
    updated = pending_question(second)
    assert [c["resourceUri"] for c in updated["reviewedCaptures"]] == previews[2:]
    assert updated["question"] == followup and updated["rechecksQuestionId"] == initial["questionId"]
    if not local:
        assert len(prompts) == 2 and all(original in prompt for prompt in prompts)
        audit_step = next(step for step in second["steps"] if step["tool"] == AUDIT)
        assert audit_step["result"]["visualVerified"] and audit_step["result"]["captureEvidenceId"] == receipt["captureEvidenceId"]
    gateway.questions.answer(updated["questionId"], {**scope, "answer": "通过", "resolution": "pass", "settleOnly": True,
                                                       "displayedCaptureUris": previews[2:]})
    completed = current_todo()
    assert completed["status"] == "in_progress" and not completed.get("pendingVisualReviewIds")
    assert completed["completionEvidence"] == {
        "0": original_evidence["0"], "1": f"{second['turnId']}:after",
        "2": updated["questionId"],
    }
    [visual_fact] = [row for row in completed["milestones"] if row["capability"] == "visual_review:appearance"]
    assert visual_fact["target"] == "Avatar"
    assert visual_fact["status"] == "completed" and visual_fact["receiptId"] == updated["questionId"]
    assert visual_fact["source"] == "authenticated_question_answer" and visual_fact["observedAt"]
    assert len(original_writes) == 1


@pytest.mark.parametrize("quote", ["不通过", "先看看", "The sleeve looks right now.", None])
def test_only_explicit_feedback_update_settles_a_visual_failure_and_never_the_missing_capture(tmp_path, quote):
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [
        call("accept", "vrcforge_progress_update", {
            "progressId": "appearance", "acceptanceQuote": quote, "status": "completed",
        }), {"role": "assistant", "content": "Recorded."},
    ])
    scope = {"sessionId": "s", "projectRoot": str(tmp_path / "UnityProject")}
    writes = gateway.progress_writes
    writes.replace({**scope, "items": [
        {"id": name, "title": name, "completionChecks": [
            {"tool": CAPTURE, "result": {"readbackVerified": True}}]}
        for name in ("appearance", "other")
    ]})

    def review(todo, resolution, recheck=""):
        question = gateway.questions.create({
            **scope, "kind": "visual_checkpoint", "question": "Is " + todo + " visible?",
            "reviewedTodoIds": [todo], **({"rechecksQuestionId": recheck} if recheck else {}),
        })["question"]
        gateway.questions.answer(question["questionId"], {**scope, "answer": resolution, "resolution": resolution})
        return question["questionId"]

    def open_ids():
        return {row["questionId"] for row in gateway.questions.unresolved_visual_feedback(
            session_id="s", project_root=scope["projectRoot"])}

    first = review("appearance", "fail")
    other = review("other", "fail")
    assert open_ids() == {first, other}
    if quote:
        gateway.register_tool("vrcforge_progress_update", "Update progress.", "plan/preview",
                              lambda args: writes.update(args["progressId"], args), effect="session")
        run(gateway, tmp_path, **scope, message=quote)
        def sent(request):
            return {issue["questionId"] for task in runtime_contexts(request, "questionTask")
                    for issue in task.get("openVisualFeedback", [])}
        assert sent(model.requests[0]) == {first, other}
        assert sent(model.requests[1]) == {first, other}
    before = gateway.progress.find("appearance", scope)
    passed = review("appearance", "pass", first)
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    item = gateway.progress.find("appearance", scope)
    assert item["status"] == before["status"] and not item["completionEvidence"]
    assert not item.get("pendingVisualReviewIds")
    assert open_ids() == {first, other}
    gateway.questions.visual_feedback({**scope, "questionId": first, "status": "resolved",
                                       "summary": "User confirmed appearance.", "evidenceQuestionIds": [passed]})
    assert open_ids() == {other}
    assert gateway.progress.find("other", scope)["status"] != "completed"
    latest = review("appearance", "fail")
    assert open_ids() == {latest, other}
    declined = gateway.progress.find("appearance", scope)
    assert declined["status"] == before["status"] and not declined["completionEvidence"]


def test_shared_feedback_tracks_each_todo_after_acceptance_and_replacement(tmp_path):
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    scope = {"sessionId": "s", "projectRoot": str(tmp_path)}
    writes = gateway.progress_writes
    writes.replace({**scope, "items": [{"id": name, "title": name} for name in ("left", "right")]})
    request = {**scope, "kind": "visual_checkpoint", "question": "Both sleeves visible?"}
    first = gateway.questions.create({**request, "reviewedTodoIds": ["left", "right"]})["question"]["questionId"]
    gateway.questions.answer(first, {**scope, "resolution": "fail", "answer": "Neither"})
    passed = gateway.questions.create({**request, "reviewedTodoIds": ["left"],
                                       "rechecksQuestionId": first})["question"]["questionId"]
    gateway.questions.answer(passed, {**scope, "resolution": "pass", "answer": "Left is fixed"})
    [issue] = gateway.questions.unresolved_visual_feedback(session_id="s", project_root=str(tmp_path))
    assert issue["reviewedTodoIds"] == ["left", "right"]
    assert gateway.progress.find("left", scope)["status"] == "pending"
    assert gateway.progress.find("right", scope)["status"] == "pending"
    gateway.questions.visual_feedback({**scope, "questionId": first, "status": "partial",
                                       "summary": "Left confirmed.", "remaining": "Right sleeve",
                                       "evidenceQuestionIds": [passed]})
    writes.update("right", {**scope, "status": "cancelled"})
    writes.replace({**scope, "items": [{"id": "next", "title": "Next item"}]})
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    [issue] = gateway.questions.unresolved_visual_feedback(session_id="s", project_root=str(tmp_path))
    assert issue["remaining"] == "Right sleeve"
    gateway.questions.visual_feedback({**scope, "questionId": first, "status": "resolved",
                                       "summary": "Right sleeve review cancelled by the user."})
    assert not gateway.questions.unresolved_visual_feedback(session_id="s", project_root=str(tmp_path))


@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("tool, expected", [
    ("vrcforge_scene_save", {"sceneSaved": True}),
    ("vrcforge_read_text_file", {"text": "expected"}),
])
def test_visual_verdict_never_supplies_technical_evidence(tmp_path, later, tool, expected):
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    scope = {"sessionId": "s", "projectRoot": str(tmp_path)}
    checks = [{"tool": tool, "result": expected}]
    writes = gateway.progress_writes
    writes.replace({**scope, "items": [{"id": "look", "title": "Look", "status": "in_progress",
                                        "completionChecks": [] if later else checks}]})
    card = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": "Looks good?",
                                     "reviewedTodoIds": ["look"]})["question"]
    gateway.questions.answer(card["questionId"], {**scope, "resolution": "pass", "answer": "Yes"})
    if later:
        assert gateway.progress.find("look", scope)["status"] == "in_progress"
        writes.update("look", {**scope, "completionChecks": checks})
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    item = gateway.progress.find("look", scope)
    assert item["status"] == "in_progress" and item["completionEvidence"] == {}
    assert item["milestones"][0]["receiptId"] == card["questionId"]
    gateway.progress.advance("s", str(tmp_path), [{"id": "real", "tool": tool, "arguments": {}, "result": expected}])
    item = gateway.progress.find("look", scope)
    assert item["status"] == "completed" and item["completionEvidence"] == {"0": "real"}
