from backend.context.knowledge import todo_knowledge_focus
from tests.test_native_runtime_gateway import setup_gateway


def test_feedback_scopes_the_last_attempt_and_its_receipts_to_the_work_item():
    capture = "fa1c3b25-fcb1-4e17-80e0-37c7dc27898e"
    preview = {"captureId": capture, "resourceUri": f"vrcforge://scene-capture-preview/{capture}?revision=2",
               "schema": "vrcforge.scene_capture_preview.v1", "mimeType": "image/png"}
    attempt = {
        "actionRef": "apply", "expected": "change is visible", "effect": "only the parameter was read back",
        "disposition": "unconfirmed", "deliveryRefs": ["picture"],
    }
    investigation = {
        "targetRefs": ["current target"], "currentQuestion": "Did the evaluated surface change?",
        "desired": "a visible change", "observed": "parameter read back", "lastAttempt": attempt,
        "feedbackRefs": ["question-answer:q"], "deliveryRefs": ["picture"],
    }
    work = {"progressId": "item", "instanceId": "todo:birth", "updatedAt": "revision",
            "status": "in_progress", "investigation": investigation}
    old = {**work, "progressId": "old", "investigation": {**investigation, "feedbackRefs": ["other"]}}
    steps = [
        {"index": 0, "actionId": "apply", "tool": "apply", "resultRead": {"resultRef": "owned"}},
        {"index": 1, "actionId": "picture", "tool": "capture", "historical": True,
         "result": {"preview": {"resourceUri": "older image"}}},
        {"index": 2, "actionId": "picture", "tool": "capture", "result": {"angle": "front", "preview": preview}},
        *({"index": i, "actionId": str(i), "tool": "scan", "resultRead": {"resultRef": f"scan-{i}"}}
          for i in range(3, 7)),
    ]

    context, _, owner, comparisons, _ = todo_knowledge_focus({"questionId": "q"}, [old, work], steps, False)

    assert owner == work
    assert comparisons == [investigation]
    assert context["workItemRefs"] == [{"progressId": "item", "instanceId": "todo:birth", "updatedAt": "revision"}]
    assert context["recentResults"][:2] == [
        {"actionId": "apply", "tool": "apply", "index": 0, "resultRef": "owned"},
        {"actionId": "picture", "tool": "capture", "index": 2, "captures": [{"angle": "front", "preview": preview}]},
    ]
    assert [r["index"] for r in context["recentResults"]] == [0, 2, 4, 5, 6]


def test_disputed_capture_keeps_its_origin_and_recorded_version(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [])
    questions = gateway.questions
    evidence = {"originTurnId": "original-turn", "reviewedActionIds": ["repeatable-action"],
                "reviewedVisualReceiptIds": ["original-receipt"],
                "reviewedCaptures": [{"resourceUri": "original-preview?revision=2", "label": "front"}]}
    base = {"questionId": "q", "sessionId": "session", "projectRoot": str(tmp_path)}
    questions._persistence.append({**base, **evidence, "event": "question_created", "kind": "visual_checkpoint",
                                   "question": "Review this version?", "status": "pending"})
    questions._persistence.append({**base, "event": "question_answered", "status": "answered",
                                   "answer": "There is still a gap."})
    issues = questions.unresolved_visual_feedback(session_id="session", project_root=str(tmp_path))
    issue, = questions.model_visual_feedback(issues)
    assert {key: issue.get(key) for key in evidence} == evidence
