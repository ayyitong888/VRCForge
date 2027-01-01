"""A historical observation can be inspected without polling or starting Unity."""

from copy import deepcopy
from functools import partial
from pathlib import Path

import pytest

from backend.agent import runtime_review
from backend.context.resources import read_native_tool_image_resource
from native_tool_images import collect_tool_images
from runtime_frame_resources import publish_verified_frames
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from test_runtime_frame_resource_review import fixture

READER = "vrcforge_read_tool_result"
REQUEST = {"receiptId": "action_original", "source": "observation"}


def archived_read(gateway, project):
    root, result, target, _ = fixture(project)
    with gateway.resources.resource_context("runtime:native-session"), gateway.resources.registry.project_context(project):
        frames = publish_verified_frames(gateway.resources.registry, result, root, target)
    result.update(frames=frames, ok=True, sampledFrameCount=1, hasMore=True, truncated=True)
    return {"tool": "vrcforge_get_runtime_observation", "actionId": REQUEST["receiptId"],
            "receiptId": "earlier:call", "status": "executed", "harnessObservedAt": "2026-01-02T03:04:05Z",
            "result": result, "modelSeenCaptureIds": [result["jobId"] + ":0"]}


def test_native_read_reopens_one_exact_image_and_only_linked_assessment(tmp_path):
    def request_image(request):
        assert not any(m.get("runtimeTurnMedia") for m in request["messages"])
        return call("frame", READER, {**REQUEST, "captureId": capture})

    gateway, model, _ = setup_gateway(tmp_path, [call("index", READER, REQUEST), request_image, finish])
    source = archived_read(gateway, tmp_path)
    capture = source["result"]["jobId"] + ":1"
    note = {"tool": "vrcforge_progress_update", "actionId": "work_update",
            "result": {"ok": True, "progress": {"schema": "vrcforge.agent_progress.v1", "progressId": "fit", "investigation": {
                "targetRefs": ["action_original"], "observed": "Front is clear.", "remaining": ["Sleeve"]}}}}
    other = deepcopy(note)
    other["result"]["progress"]["investigation"].update(targetRefs=["other"], observed="Wrong task")
    gateway.runtime_runs.append({"event": "runtime_turn_completed", "sessionId": "native-session",
                                 "turnId": "earlier", "clientTurnId": "old", "projectRoot": str(tmp_path),
                                 "steps": [source, note, other]})
    gateway.turns.runtime_planner._tool_image_reader = partial(read_native_tool_image_resource, gateway.resources)
    turn = run(gateway, tmp_path)
    index, image = [step for step in turn["steps"] if step["tool"] == READER]
    facts = index["result"]
    assert facts["freshness"] == "historical" and facts["sourceHasMore"] and facts["sourceTruncated"]
    assert facts["latestLinkedAssessment"]["observed"] == "Front is clear."
    assert facts["latestLinkedAssessment"]["remaining"] == ["Sleeve"]
    assert [v["deliveryRecorded"] for v in facts["views"]] == [True, False]
    assert not facts["imageRequested"] and "historicalFrame" not in facts
    assert image["modelSeenCaptureIds"] == [capture]
    media = [m for m in model.requests[-1]["messages"] if m.get("runtimeTurnMedia")]
    assert len(media) == 1 and len(media[0]["runtimeTurnMedia"]) == 1
    assert '"fileIndex":1' in media[0]["content"]
    assert "readbackVerified" not in image["result"] and "verified" not in image["result"]
    replay = runtime_review.observation_index([source, image], "earlier:call", None)
    assert all(view["deliveryRecorded"] for view in replay["views"])
    assert source["modelSeenCaptureIds"] == [source["result"]["jobId"] + ":0"]
    prior = deepcopy(note)
    prior["tool"] = "vrcforge_progress_create"
    prior["result"]["progress"]["investigation"] = {
        "lastAttempt": {"actionRef": "action_original", "effect": "Earlier switch"},
        "observed": "An unrelated current check"}
    previous = runtime_review.observation_index([source, prior], REQUEST["receiptId"], None)["latestLinkedAssessment"]
    assert previous["lastAttempt"]["effect"] == "Earlier switch" and "observed" not in previous


def test_historical_image_stays_bound_to_project_session_original_job_and_bytes(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [])
    source = archived_read(gateway, tmp_path)
    image_id = source["result"]["jobId"] + ":1"
    with pytest.raises(ValueError, match="does not belong"):
        runtime_review.observation_index([source], "action_original", "f" * 32 + ":1")
    with pytest.raises(ValueError, match="verified completed"):
        runtime_review.observation_index([{**source, "result": {**source["result"], "verified": False}}], "action_original", image_id)
    page = runtime_review.observation_index([source], "action_original", image_id)
    step = {"tool": READER, "status": "executed",
            "result": {**page, "source": "observation", "authority": "historical_context_data"}}
    reader = partial(read_native_tool_image_resource, gateway.resources)

    def omitted(project):
        part, = collect_tool_images([step], reader, str(project))
        assert "image unavailable" in part["text"]

    with gateway.resources.resource_context("runtime:another-session"):
        omitted(tmp_path)
    with gateway.resources.resource_context("runtime:native-session"):
        omitted(tmp_path / "different-project")
        Path(source["result"]["frames"][1]["imagePath"]).write_bytes(b"changed")
        omitted(tmp_path)


def test_save_only_keeps_the_original_observation_but_later_edits_still_count():
    from tests.test_runtime_visual_review import observation, prepare, step

    observations = observation()
    saved = step("scene_save", write=True, operation="scene_save_save", sceneVerified=True,
                 sceneSaved=True, savedAssets=[], assetSaveErrors=[], destinationScenePath="")

    def changes(*later):
        facts = prepare([*observations, *later])["_validatedVisualEvidence"]["reviewFacts"]
        return facts.get("changedSinceCapture", False)

    assert not changes(saved)
    assert changes(step("write_animation_curve", write=True), saved)
    saved["result"]["savedAssets"] = [{"path": "Assets/changed.mat"}]
    assert changes(saved)


def test_observation_lookup_rejects_same_receipt_in_another_session_or_project(tmp_path):
    from backend.agent.visual_review import retained_observation

    gateway, _, _ = setup_gateway(tmp_path, [])
    read = archived_read(gateway, tmp_path)
    for session, project in (("other", tmp_path), ("native-session", tmp_path / "other")):
        gateway.runtime_runs.append({"event": "runtime_turn_completed", "sessionId": session,
                                     "turnId": "earlier", "clientTurnId": "old", "projectRoot": str(project),
                                     "steps": [read]})
    with pytest.raises(ValueError, match="No original observation"):
        retained_observation(gateway.runtime_runs, "native-session", str(tmp_path), [], "action_original", None)


def test_review_reopens_the_original_local_preview_without_rereading_the_file(tmp_path):
    from PIL import Image
    from backend.agent.visual_review import frame_requests
    from backend.tools.general import general_read_local_image_tool
    from scene_capture_preview import publish_local_image_preview

    gateway, model, _ = setup_gateway(tmp_path, [])
    project, session = str(tmp_path), "native-session"
    path = tmp_path / "comparison.png"
    Image.new("RGB", (48, 32), "red").save(path)
    with gateway.resources.resource_context("runtime:native-session"), gateway.resources.registry.project_context(tmp_path):
        result = general_read_local_image_tool({
            "path": str(path), "_generalAllowedRoots": [project],
            "_localImagePreviewContext": {"sessionId": session, "projectRoot": project},
        }, publish_preview=lambda content, root, owner: publish_local_image_preview(
            gateway.resources.registry, content, project_path=root, session_id=owner, context_id=f"runtime:{owner}"))
    original, = [item for item in result["content"] if item["type"] == "image"]
    original_png = original["data"]
    original["data"] = "[OPAQUE_DATA_OMITTED]"
    Image.new("RGB", (48, 32), "blue").save(path)
    source = {"actionId": "action_picture", "tool": "vrcforge_read_local_image", "status": "executed",
              "result": result, "harnessObservedAt": "2026-01-02T03:04:05Z"}
    gateway.runtime_runs.append({"event": "runtime_turn_completed", "sessionId": session, "projectRoot": project,
                                 "clientTurnId": "shown", "turnId": "old", "steps": [source]})
    preview = result["preview"]
    question = {"sessionId": session, "projectRoot": project, "reviewedVisualReceiptIds": [source["actionId"]],
                "reviewedCaptures": [{"resourceUri": preview["resourceUri"], "clientTurnId": "shown"}]}
    [read] = frame_requests(gateway.runtime_runs, question)
    request = read["nextRequest"]
    assert read["imageIndex"] == 1 and request["arguments"]["captureId"] == preview["captureId"]
    model.replies = iter([call("view", request["tool"], request["arguments"]), finish])
    gateway.turns.runtime_planner._tool_image_reader = partial(read_native_tool_image_resource, gateway.resources)
    turn = run(gateway, tmp_path)
    [step] = [step for step in turn["steps"] if step["tool"] == READER]
    view = step["result"]
    assert view["freshness"] == "historical" and view["receiptObservedAt"] == source["harnessObservedAt"]
    assert "verified" not in view and "jobId" not in view and str(path) not in str(view)
    [media] = [m for m in model.requests[-1]["messages"] if m.get("runtimeTurnMedia")]
    [image] = media["runtimeTurnMedia"]
    assert image["image_url"]["url"] == "data:image/png;base64," + original_png
    with pytest.raises(ValueError, match="does not belong"):
        runtime_review.observation_index([source], source["actionId"], "f" * 32 + ":0")
    [other] = frame_requests(gateway.runtime_runs, {**question, "reviewedVisualReceiptIds": ["different"]})
    assert "nextRequest" not in other


def test_partial_observation_reports_counts_without_publishing_or_borrowing_later_images(tmp_path):
    gateway, _, _ = setup_gateway(tmp_path, [])
    later = archived_read(gateway, tmp_path)
    partial = {"actionId": "partial", "tool": runtime_review.READ,
               "result": {"schema": "vrcforge.runtime_observation.v1", "jobId": "a" * 32,
                          "avatarPath": "Root/ActualAvatar", "status": "partial", "ok": False, "verified": False,
                          "requestedFrameCount": 14, "sampledFrameCount": 4, "error": "sampling deadline expired",
                          "frames": [{"sampleIndex": i, "imagePath": "local-only"} for i in range(-1, 4)]}}
    page = runtime_review.observation_index([partial, later], "partial", None)
    assert page["sourceStatus"] == "partial" and page["sourceVerified"] is False
    assert page["requestedFrameCount"] == 14 and page["sampledFrameCount"] == 4
    assert page["sourceError"] == "sampling deadline expired"
    assert not page["views"] and "local-only" not in str(page)
    with pytest.raises(ValueError, match="verified completed"):
        runtime_review.observation_index([partial, later], "partial", "a" * 32 + ":0")
