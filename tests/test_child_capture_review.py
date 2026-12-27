"""A delegated capture keeps its own turn and remains scoped to its parent chat."""
import threading
from types import SimpleNamespace

import pytest
from PIL import Image

from agent_question_service import RuntimeQuestionResolutionPort
from backend.agent.turns import TurnEngine
from backend.tools.general import general_read_local_image_tool
from agent_general_no_progress import visual_review_observations
from backend.tasks.subagents import SubAgentTaskReads
from chat_resource_image import read_chat_scene_image_resource
from mcp_resource_registry import McpResourceRegistry
from scene_capture_preview import publish_local_image_preview, publish_scene_capture_preview
from tests.test_agent_question_service import _service


def test_review_uses_delegated_turns_in_requested_order_without_granting_sibling_access(tmp_path):
    project = str(tmp_path)
    registry = McpResourceRegistry(tmp_path / "registry")
    tasks = SubAgentTaskReads()
    tasks._lock = threading.RLock()
    tasks._tasks = {}
    events = []
    frames = []
    for i, (chat_id, parent, child) in enumerate((
        ("chat", "parent", "worker"), ("chat", "parent", "worker"),
        ("other", "parent", "worker"), ("chat", "other", "sibling"),
    )):
        task = f"task-{i}"
        tasks._tasks[task] = SimpleNamespace(id=task, parent_chat_id=chat_id, parent_session_id=parent,
                                            project_path=project, child_session_id=child)
        image = tmp_path / f"frame-{i}.png"
        Image.new("RGB", (8, 9), (i, 0, 0)).save(image)
        preview = publish_scene_capture_preview(registry, image, project, {"sessionId": child, "approvalId": task},
                                                f"runtime:{child}")
        frames.append(preview)
        step = {"actionId": f"action-{i}", "status": "done", "result": {
            "ok": True, "readbackVerified": True, "captures": [{"angle": "front", "preview": preview}]}}
        events.append({"event": "runtime_turn_completed", "sessionId": child, "clientTurnId": task,
                       "projectRoot": project, "steps": [step]})

    def read_events(*, session_id, predicate, **kwargs):
        return [row for row in events if row["sessionId"] == session_id and predicate(row)]

    engine = TurnEngine.__new__(TurnEngine)
    engine._runtime_run_ledger = SimpleNamespace(read_events=read_events)
    engine.child_turn_sessions = tasks.child_turn_sessions
    args = {"kind": "visual_checkpoint", "reviewedCaptureIds": [frames[i]["captureId"] for i in (1, 0, 2, 3)],
            "reviewedActionIds": ["action-1", "action-0", "action-2", "action-3"]}
    engine._prepare_runtime_visual_checkpoint(args, "parent", project, [], [], client_turn_id="ask", chat_id="chat")
    review = args["_validatedVisualEvidence"]
    shown = review["reviewedCaptures"]
    assert [c["resourceUri"] for c in shown] == [frames[1]["resourceUri"], frames[0]["resourceUri"]]
    assert [(c["sessionId"], c["clientTurnId"]) for c in shown] == [("worker", "task-1"), ("worker", "task-0")]
    assert set(review["reviewedVisualActionIds"]) == {"action-0", "action-1"}
    assert review["unavailableCaptureIds"] == [frame["captureId"] for frame in frames[2:]]
    assert tasks.child_turn_sessions("chat", "parent", str(tmp_path / "other")) == {}

    # Older questions retained the requested IDs but persisted an empty public gallery.
    service = _service(tmp_path, threading.RLock(), [])
    service.bind_runtime_resolution(RuntimeQuestionResolutionPort(
        resolve=lambda *_: None, review_captures=engine.review_captures))
    question = service.create({
        "sessionId": "parent", "projectRoot": project, "kind": "visual_checkpoint", "question": "Compare?",
        "_validatedVisualEvidence": {"reviewedCaptures": []},
        "_runtimeTaskSeed": {"sessionId": "parent", "clientTurnId": "ask", "parentChatId": "chat",
                             "requestedArguments": {"kind": "visual_checkpoint", "reviewedCaptureIds": args["reviewedCaptureIds"]}},
    })["question"]
    qid = question["questionId"]
    service.answer(qid, {"sessionId": "parent", "projectRoot": project, "answer": "Pass",
                         "resolution": "pass", "settleOnly": True})
    original = service.log_path.read_bytes()
    restored = service.list(session_id="parent", include_answered=True)["questions"][0]
    assert restored["reviewedCaptures"] == shown and restored["resolution"] == "pass"
    assert restored["unavailableCaptureIds"] == review["unavailableCaptureIds"]
    assert "runtimeTaskSeed" not in restored
    assert service.get_public(qid)["reviewedCaptures"] == shown
    assert service.log_path.read_bytes() == original

    def timeline(*, session_id, client_turn_id, **kwargs):
        row = next(r for r in events if r["clientTurnId"] == client_turn_id)
        return {"run": row, "events": [{"kind": "tool_result", "payload": row["steps"][0]["result"]}]}

    chat = {"id": "chat", "sessionId": "parent", "projectPath": project, "items": []}
    params = dict(chat=chat, project_path=project, runtime_timeline_reader=timeline,
                  child_turn_sessions=tasks.child_turn_sessions, session_id="worker",
                  uri=frames[0]["resourceUri"], client_turn_id="task-0")
    assert read_chat_scene_image_resource(registry, **params)["pngBase64"]
    for change in ({"client_turn_id": "task-1"}, {"chat": {**chat, "id": "other"}},
                   {"chat": {**chat, "sessionId": "other"}}, {"child_turn_sessions": None}):
        with pytest.raises(ValueError):
            read_chat_scene_image_resource(registry, **{**params, **change})

@pytest.mark.parametrize("source", ["current", "history", "child"])
def test_local_image_review_reads_the_authorized_preview(tmp_path, source):
    project = str(tmp_path)
    owner = "worker" if source == "child" else "parent"
    registry = McpResourceRegistry(tmp_path / "registry")
    image = tmp_path / "comparison.png"
    Image.new("RGB", (16, 16)).save(image)
    result = general_read_local_image_tool({
        "path": str(image), "_generalAllowedRoots": [project],
        "_localImagePreviewContext": {"sessionId": owner, "projectRoot": project},
    }, publish_preview=lambda content, root, session: publish_local_image_preview(
        registry, content, project_path=root, session_id=session, context_id=f"runtime:{session}"))
    preview = result["preview"]
    step = {"actionId": "read", "status": "done", "result": result}
    run = {"event": "runtime_turn_completed", "sessionId": owner, "clientTurnId": "read-turn",
           "projectRoot": project, "steps": [step]}

    def events(*, session_id, predicate, **kwargs):
        return [run] if session_id == owner and source != "current" and predicate(run) else []

    engine = TurnEngine.__new__(TurnEngine)
    engine._runtime_run_ledger = SimpleNamespace(read_events=events)
    engine.child_turn_sessions = lambda *_: {"read-turn": owner} if source == "child" else {}
    args = {"kind": "visual_checkpoint", "reviewedActionIds": ["read"],
            "reviewedCaptureIds": [preview["captureId"]]}
    engine._prepare_runtime_visual_checkpoint(
        args, "parent", project, [step] if source == "current" else [], [],
        client_turn_id="read-turn" if source == "current" else "ask", chat_id="chat")
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({**args, "sessionId": "parent", "projectRoot": project, "question": "Compare?"})["question"]
    frame, = question["reviewedCaptures"]
    assert frame["resourceUri"] == preview["resourceUri"]
    assert read_chat_scene_image_resource(
        registry, uri=frame["resourceUri"], session_id=frame.get("sessionId", "parent"),
        client_turn_id=frame["clientTurnId"], project_path=project,
        chat={"id": "chat", "sessionId": "parent", "projectPath": project},
        runtime_timeline_reader=lambda **_: {"run": run, "events": [{"kind": "tool_result", "payload": result}]},
        child_turn_sessions=engine.child_turn_sessions,
    )["pngBase64"]
    if source == "history":
        legacy = service.create({
            "sessionId": "parent", "projectRoot": project, "kind": "visual_checkpoint", "question": "Earlier review?",
            "_validatedVisualEvidence": {"reviewedCaptures": [], "unavailableCaptureIds": [preview["captureId"]]},
            "_runtimeTaskSeed": {"sessionId": "parent", "clientTurnId": "ask", "requestedArguments": args},
        })["question"]
        assert service.get_public(legacy["questionId"])["unavailableCaptureIds"] == [preview["captureId"]]
        service.bind_runtime_resolution(RuntimeQuestionResolutionPort(
            resolve=lambda *_: None, review_captures=engine.review_captures))
        restored = service.get_public(legacy["questionId"])
        assert restored["reviewedCaptures"] == [frame]
        assert not restored.get("unavailableCaptureIds")
    if source == "current":
        for invalid in ({**result, "readbackVerified": False}, {"imageUrl": "file:///unverified.png"}):
            rows = visual_review_observations([{**step, "result": invalid}])
            assert not any(row.get("previewAvailable") for row in rows)
