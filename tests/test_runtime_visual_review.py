from copy import deepcopy
from types import SimpleNamespace
import threading

import pytest

from backend.agent import visual_review
from chat_resource_image import public_capture_previews
from tests.test_agent_question_service import _service, AgentQuestionServiceError
from tests.test_wardrobe_coverage import AVATAR, PARAMETER, measurement, review, step, wardrobe

JOB = "c" * 32
IDS = [f"{JOB}:{i}" for i in (6, 7, 8)]


def observation():
    def view(index, region):
        return dict(viewIndex=index % 3, sourceViewIndex=index % 3, mimeType="image/png", viewRegion=region,
                    projectionVerified=True, includesFeet=True,
                    resourceUri=f"vrcforge://runtime-observation/{JOB}/frames/{index}?context=runtime%3Aparent&revision=1&store={'a'*32}")
    frames = []
    for i in range(3):
        frame = view(i*3, "full")
        frame.update(sampleIndex=i-1, stateIndex=0, unityFrame=i*30, actualElapsedSeconds=i*1.2,
                     stability="no_transition_observed_stability_unconfirmed",
                     parameters=[dict(parameterName=PARAMETER, expected=7, actual=7, matches=True)],
                     regions=[{"measurement": measurement(7)["result"]}],
                     additionalViews=[view(i*3+1, "upper"), view(i*3+2, "lower")])
        frames.append(frame)
    identity = dict(avatarPath=AVATAR, jobId=JOB, coreIdentity="editor",
                    avatarInstanceId=17, animatorInstanceId=53, managerPath="Manager")
    start = step("start_runtime_observation", write=True, persistent=False, **identity)
    read = step("get_runtime_observation", **identity, schema="vrcforge.runtime_observation.v1",
                width=512, height=768, frames=frames, sampledFrameCount=2, verified=True,
                observationRunId=JOB, status="completed", runStatus="completed", coverageComplete=True,
                taskIndex=0, taskCount=1, taskReceipts=[dict(jobId=JOB, taskIndex=0, status="completed", stateIndices=[0], viewIndices=[0,1,2])],
                restoration=[dict(parameterName=PARAMETER, initialValue=0, actualValue=0, restored=True)],
                outfitClipping=dict(diagnostic_only=[-1,0], confirm_settled_target_first=[1]))
    read["modelSeenCaptureIds"] = IDS
    return [*wardrobe(), start, read]


def prepare(steps, feedback=(), **args):
    args = dict({"kind":"visual_checkpoint", "question":"Inspect?", "reviewedTodoIds":["t"],
                 "visualEvidenceTarget":AVATAR, "reviewedCaptureIds":IDS, "modelReview":"settled_normal_clear"}, **args)
    visual_review.prepare(args,"parent","Project",steps,feedback,"live","chat",
                          SimpleNamespace(read_events=lambda **kw:[]),None)
    return args


def test_native_observation_frames_bind_to_exact_question_and_slot(tmp_path):
    steps = observation()
    assert len(public_capture_previews(steps[-1]["result"])) == 9
    slot = review(steps)["slots"][2]
    assert slot["gmVerified"] and slot["meshChecked"] and slot["viewCoverage"] == ["full","upper","lower"]
    args = prepare(steps)
    evidence = args["_validatedVisualEvidence"]
    assert evidence["reviewedActionIds"] == ["get_runtime_observation"]
    assert [img["label"] for img in evidence["reviewedCaptures"]] == ["full","upper","lower"]
    service = _service(tmp_path, threading.RLock(), [])
    question = service.create({**args,"sessionId":"parent","projectRoot":"Project"})["question"]
    with pytest.raises(AgentQuestionServiceError,match="display"):
        service.answer(question["questionId"],{"selectedOptionId":"pass"})
    uris = [img["resourceUri"] for img in question["reviewedCaptures"]]
    answer = service.answer(question["questionId"],{"selectedOptionId":"pass","displayedCaptureUris":uris})
    assert answer["question"]["resolution"] == "pass"


@pytest.mark.parametrize("problem",["diagnostic","unseen","unstable","mismatch","restoration","wrong_identity",
                                     "drift","old_read","hidden","missing","known_issue","no_mesh","stale_opinion"])
def test_bad_observation_cannot_be_sent_for_acceptance(tmp_path,problem):
    steps = observation()
    read = steps[-1]
    result = read["result"]
    frame = result["frames"][-1]
    args = {}
    feedback = []
    if problem == "diagnostic": args["reviewedCaptureIds"] = [JOB+":3"]
    if problem == "unseen": read["modelSeenCaptureIds"] = IDS[:-1]
    if problem == "unstable": frame["stability"] = "in_transition"
    if problem == "mismatch": frame["parameters"][0]["actual"] = 16
    if problem == "restoration": result["restoration"][0]["restored"] = False
    if problem == "wrong_identity": result["avatarInstanceId"] = 123
    if problem in ("drift","old_read"):
        steps.append(step("write_animation_curve",write=True))
        if problem == "old_read": steps.append(deepcopy(read))
    if problem == "hidden": frame["temporaryHidden"] = True
    if problem == "missing": frame["additionalViews"][1].pop("resourceUri")
    if problem == "known_issue": args["modelReview"] = "needs_adjustment"
    if problem == "no_mesh": frame["regions"] = [{"omitted":True}]
    if problem == "stale_opinion":
        feedback = [dict(questionId="old",visualEvidenceTarget=AVATAR,reviewedTodoIds=["t"],
                         reviewedCaptures=[{"resourceUri":frame["resourceUri"]}],answeredAt="2026-01-01")]
    values = prepare(steps,feedback,**args)
    with pytest.raises(AgentQuestionServiceError,match="visual"):
        _service(tmp_path,threading.RLock(),[]).create({**values,"sessionId":"parent","projectRoot":"Project"})


def test_native_reply_records_only_the_sheets_that_survived_projection(tmp_path):
    from pathlib import Path
    from tests.test_native_runtime_gateway import setup_gateway, call, run, finish
    from test_runtime_observation_images import observation as published_observation

    read, _, reader = published_observation(tmp_path)
    result = read["result"]
    result["observationRunId"] = result["jobId"]
    Path(result["frames"][0]["additionalViews"][0]["imagePath"]).write_bytes(b"missing")
    gateway, model, _ = setup_gateway(tmp_path, [call("capture", read["tool"], {}), finish])
    gateway.register_tool(read["tool"], "When to use: read frames. When NOT to use: write.",
                          "plan/preview", lambda _: result, write=False)
    gateway.turns.runtime_planner._tool_image_reader = reader
    turn = run(gateway, tmp_path)
    observed, = [s for s in turn["steps"] if s["tool"] == read["tool"]]
    assert len(model.requests) == 2
    assert set(observed["modelSeenCaptureIds"]) == {f"{result['jobId']}:{i}" for i in range(4,14)}


def test_review_survives_split_views_but_never_combines_two_runs():
    steps = observation()
    start, first = steps[-2:]
    start.update(status="pending")
    start["result"].update(status="pending", mutationStarted=True, committed=False, verified=False)
    second = deepcopy(first)
    tasks = []
    for idx, read in enumerate((first, second)):
        job = f"{idx+12:x}" * 32
        read["actionId"] = "part-" + str(idx)
        result = read["result"]
        tasks.append(dict(jobId=job,taskIndex=idx, status="completed",stateIndices=[0], viewIndices=[idx]))
        result.update(taskIndex=idx, taskCount=2, taskReceipts=tasks, jobId=job)
        for i, sample in enumerate(result["frames"]):
            extra = sample.pop("additionalViews")
            if idx:
                sample.update(extra[0])
            sample.update(viewIndex=0,resourceUri=sample["resourceUri"].replace(JOB, job).replace(
                f"/frames/{3*i+idx}?",f"/frames/{i}?"))
        read["modelSeenCaptureIds"] = [job+":2"]
    steps.append(second)
    ids = [t["jobId"]+":2" for t in tasks]
    values = prepare(steps,reviewedCaptureIds=ids)
    assert values["_validatedVisualEvidence"].get("observationRunId") == JOB
    assert review(steps)["slots"][2]["viewCoverage"] == ["full","upper"]
    other = deepcopy(start)
    other["result"]["jobId"] = second["result"]["observationRunId"] = tasks[1]["jobId"]
    steps.insert(-1,other)
    assert prepare(steps,reviewedCaptureIds=ids)["_validatedVisualEvidence"]["reviewError"]


def test_native_get_through_card_and_authenticated_todo_answer(tmp_path):
    from functools import partial
    from hashlib import sha256
    from PIL import Image
    from backend.context.resources import read_native_tool_image_resource
    from chat_resource_image import read_chat_scene_image_resource
    from mcp_resource_registry import McpResourceRegistry
    from runtime_frame_resources import publish_verified_frames
    from runtime_observation import frame_images
    from tests.test_native_runtime_gateway import setup_gateway, call, run

    steps = observation()
    read = steps.pop()
    raw = read["result"]
    raw.update(width=512, height=768, readback={}, stateBatch={"additionalViews":[{},{}]})
    scope = dict(sessionId="native-session",projectRoot=str(tmp_path))
    ask = "vrcforge_call_user"
    replies = [call("get", read["tool"], {"jobId":JOB,"avatarPath":AVATAR}),
               call("check", ask, dict(kind="visual_checkpoint", question="Inspect?", reviewedTodoIds=["t"],
                                        visualEvidenceTarget=AVATAR,reviewedCaptureIds=IDS,modelReview="settled_normal_clear"))]
    gateway, model, _ = setup_gateway(tmp_path, replies)
    registry = McpResourceRegistry(tmp_path / "registry")
    registry.context = gateway.resources.context
    gateway.resources.registry = registry
    gateway.turns.runtime_planner._tool_image_reader = partial(read_native_tool_image_resource,gateway.resources)
    root = tmp_path / "runtime-observations"
    (root / JOB).mkdir(parents=True)
    frames = list(frame_images(raw["frames"]))
    for i, image in enumerate(frames):
        path = root / JOB / f"{i:03d}.png"
        Image.new("RGB",(512,768),(15,i,19)).save(path)
        image.update(imagePath=str(path),sha256=sha256(path.read_bytes()).hexdigest())
    with gateway.resources.resource_context("runtime:native-session"), registry.project_context(tmp_path):
        images = iter(publish_verified_frames(registry,{**raw,"frames":frames},root,{"project":{"root":str(tmp_path)}}))
        for frame in raw["frames"]:
            frame.update(next(images))
            frame["additionalViews"] = [next(images),next(images)]
    gateway.register_tool(read["tool"], "When to use: read. When NOT to use: edit.",
                          "plan/preview", lambda _:raw,write=False)
    gateway.register_tool(ask, "When to use: review. When NOT to use: edit.",
                          "plan/preview",gateway.continuations.call_user,effect="session")
    gateway.runtime_runs.append({**scope,"event":"runtime_turn_completed","turnId":"initial",
                                 "clientTurnId":"prior","steps":steps,"status":"completed"})
    gateway.progress_writes.replace({**scope,"items":[{"id":"t","title":"Inspect","status":"in_progress",
        "investigation":{"avatarPath":AVATAR},"completionChecks":[{"tool":ask,"result":{"resolution":"pass"}}]}]})
    turn = run(gateway,tmp_path,**scope)
    assert turn["plan"]["nextStep"] == "needs_user_action", [(s["tool"],s["status"],s.get("error")) for s in turn["steps"]]
    question, = gateway.questions.list(session_id=scope["sessionId"],project_root=str(tmp_path))["questions"]
    assert question["reviewedVisualReceiptIds"] == [turn["turnId"]+":get"]
    assert question["requiresCaptureDisplay"] and len(model.requests)==2
    uris = [frame["resourceUri"] for frame in question["reviewedCaptures"]]
    assert len(uris) == 3
    for uri in uris:
        content = read_chat_scene_image_resource(registry,uri=uri,session_id=scope["sessionId"],client_turn_id="native-turn",
            project_path=str(tmp_path),chat={"sessionId":scope["sessionId"],"projectPath":str(tmp_path)},
            runtime_timeline_reader=gateway.runtime_runs.read_timeline)
        assert content["pngBase64"]
    gateway.questions.answer(question["questionId"],{**scope,"resolution":"pass","settleOnly":True,"displayedCaptureUris":uris})
    todo, = gateway.progress.scoped_todos(scope["sessionId"],str(tmp_path))
    assert todo["status"] == "completed" and todo["completionEvidence"]["0"] == question["questionId"]


def test_write_after_opening_the_card_invalidates_pending_pass(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    scope = dict(sessionId="parent",projectRoot=str(tmp_path))
    question = gateway.questions.create({**scope,**prepare(observation())})["question"]
    gateway.runtime_runs.append({**scope,"event":"runtime_turn_completed","turnId":"changed",
                                 "clientTurnId":"next","steps":[step("write_animation_curve",write=True)]})
    uris = [image["resourceUri"] for image in question["reviewedCaptures"]]
    with pytest.raises(AgentQuestionServiceError, match="changed"):
        gateway.questions.answer(question["questionId"],{**scope,"selectedOptionId":"pass","displayedCaptureUris":uris})
    assert gateway.questions.get_public(question["questionId"])["status"] == "pending"


def test_confirmed_mesh_protrusion_is_a_measurement_but_cannot_pass():
    steps = observation()
    mesh = steps[-1]["result"]["frames"][-1]["regions"][0]["measurement"]["meshCoverage"]
    mesh["pairs"][0]["confirmedProtrudingCount"] = 1
    assert review(steps)["slots"][2]["meshChecked"]
    assert "protrusion" in prepare(steps)["_validatedVisualEvidence"]["reviewError"]


def test_unseen_alternate_frame_cannot_recheck_an_opinion_from_after_capture():
    steps = observation()
    for write in steps[:-2]:
        write["harnessObservedAt"] = "2026-12-30T02:00:00+00:00"
    steps[-2]["harnessObservedAt"] = "2026-12-30T12:00:00+09:00"
    feedback = [dict(questionId="older", visualEvidenceTarget=AVATAR, reviewedTodoIds=["t"],
                     answeredAt="2026-12-30T04:00:00+00:00")]
    assert prepare(steps, feedback)["_validatedVisualEvidence"].get("reviewError")
    steps[-2]["harnessObservedAt"] = "2026-12-30T04:01:00+00:00"
    assert prepare(steps, feedback)["_validatedVisualEvidence"].get("observationRunId") == JOB


def test_explicit_missing_reference_or_wrong_target_cannot_downgrade_to_an_empty_checkpoint():
    steps = observation()
    args = dict(kind="visual_checkpoint", reviewedCaptureIds=["missing"], reviewedTodoIds=["t"],
                visualEvidenceTarget=AVATAR)
    visual_review.prepare(args, "parent", "Project", steps, [], "live", "chat",
                          SimpleNamespace(read_events=lambda **kw: []), None)
    assert args["_validatedVisualEvidence"].get("reviewError")
    assert prepare(steps, [{"questionId": "q", "visualEvidenceTarget": AVATAR}],
                   rechecksQuestionId="q", visualEvidenceTarget="Other")["_validatedVisualEvidence"].get("reviewError")


def test_same_pending_card_cannot_be_submitted_twice(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    args = {**prepare(observation()), "sessionId": "parent", "projectRoot": "Project"}
    service.create(args)
    with pytest.raises(AgentQuestionServiceError, match="reviewed"):
        service.create(args)


def test_region_measurements_for_an_existing_avatar_need_no_invented_wardrobe_write():
    steps = observation()[-2:]
    assert prepare(steps)["_validatedVisualEvidence"].get("observationRunId") == JOB
    steps[-1]["result"]["frames"][-1]["additionalViews"][1]["includesFeet"] = False
    assert prepare(steps)["_validatedVisualEvidence"].get("reviewError")


def test_an_unsettled_play_view_is_only_for_diagnosis():
    from tests.test_wardrobe_coverage import photo
    view = photo(2, "lower", stable=False)
    args = dict(kind="visual_checkpoint", reviewedTodoIds=["t"], visualEvidenceTarget=AVATAR,
                reviewedCaptureIds=[public_capture_previews(view["result"])[0]["preview"]["captureId"]])
    visual_review.prepare(args, "parent", "Project", [view], [], "live", "chat",
                          SimpleNamespace(read_events=lambda **kw: []), None)
    assert args["_validatedVisualEvidence"].get("reviewError")


def test_a_past_scene_gallery_is_readable_but_cannot_be_resubmitted_after_a_write(tmp_path):
    from tests.test_wardrobe_coverage import photo
    picture = photo(7, "full", "upper", "lower")
    args = {"kind": "visual_checkpoint", "question": "Inspect?", "reviewedTodoIds": ["t"],
            "visualEvidenceTarget": AVATAR, "reviewedCaptureIds": [
                p["preview"]["captureId"] for p in public_capture_previews(picture["result"])]}
    ledger = SimpleNamespace(read_events=lambda **kw: [])
    steps = [picture, step("delete_gameobject", write=True)]
    visual_review.prepare(args, "parent", "Project", steps, [], "live", "chat", ledger, None)
    evidence = args["_validatedVisualEvidence"]
    assert len(evidence["reviewedCaptures"]) == 3 and evidence.get("reviewError")
    fresh = photo(8, "upper")
    fresh_id = public_capture_previews(fresh["result"])[0]["preview"]["captureId"]
    mixed = {**args, "reviewedCaptureIds": [*args["reviewedCaptureIds"], fresh_id]}
    visual_review.prepare(mixed, "parent", "Project", [*steps, fresh], [], "live", "chat", ledger, None)
    gallery = mixed["_validatedVisualEvidence"]
    assert len(gallery["reviewedCaptures"]) == 4 and gallery.get("reviewError")
    visual_review.prepare(args, "parent", "Project", [picture], [], "live", "chat", ledger, None)
    question = _service(tmp_path, threading.RLock(), []).create({
        **args, "sessionId": "parent", "projectRoot": "Project"})["question"]
    assert question["requiresCaptureDisplay"]


@pytest.mark.parametrize("bad_first", [True, False])
def test_hidden_or_unseen_protrusion_in_another_task_of_same_state_blocks_this_view(bad_first):
    steps = observation()
    good = steps[-1]
    bad = deepcopy(good)
    job = "d" * 32
    bad["actionId"] = "another-task"
    bad.pop("modelSeenCaptureIds")
    bad["result"].update(jobId=job, taskIndex=1)
    for row in (good, bad):
        row["result"]["taskCount"] = 2
        row["result"]["taskReceipts"].append(dict(jobId=job, taskIndex=1, status="completed",
                                                  stateIndices=[0], viewIndices=[1]))
    frame = bad["result"]["frames"][-1]
    frame["regions"][0]["measurement"]["meshCoverage"]["pairs"][0]["confirmedProtrudingCount"] = 2
    for sample in bad["result"]["frames"]:
        sample.update(sample.pop("additionalViews")[0])
        sample["resourceUri"] = sample["resourceUri"].replace(JOB, job)
    steps.insert(-1 if bad_first else len(steps), bad)
    assert "protrusion" in prepare(steps)["_validatedVisualEvidence"]["reviewError"]


def test_successful_media_history_uses_the_post_budget_cells_only(monkeypatch):
    import json
    from backend.context import tool_images
    from backend.sessions.tool_media import ToolMediaHistory

    read = observation()[-1]
    read.pop("modelSeenCaptureIds")
    rows = []
    for index in range(5):
        label = {"tool": read["tool"], "jobId": JOB, "views": [{"fileIndex": index}]}
        rows.append({"runtimeToolMedia": True, "content": tool_images.MESSAGE_MARKER + " " + json.dumps(label),
                     "runtimeTurnMedia": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]})
    request = {"messages": rows}
    monkeypatch.setattr(tool_images.budget, "native_context_guard",
                        lambda *a, **kw: dict(imageCount=5, workBudgetTokens=100, beforeTokens=150))
    tool_images.guard_tool_request({}, {}, request)
    history = ToolMediaHistory(None)
    history.remember(rows, request["messages"], {"first"})
    visual_review.record_seen([read], history)
    assert read["modelSeenCaptureIds"] == [f"{JOB}:{n}" for n in range(1, 5)]


def test_omitting_model_declaration_does_not_accept_otherwise_valid_frames():
    args = prepare(observation(), modelReview=None)
    assert args["_validatedVisualEvidence"].get("reviewError")
    args.pop("modelReview")
    visual_review.prepare(args, "parent", "Project", observation(), [], "live", "chat",
                          SimpleNamespace(read_events=lambda **kw: []), None)
    assert args["_validatedVisualEvidence"].get("reviewError")
    assert "observationRunId" not in args["_validatedVisualEvidence"]


def test_failed_model_dispatch_does_not_mark_any_image_seen(tmp_path):
    from tests.test_native_runtime_gateway import setup_gateway, call, run
    from test_runtime_observation_images import observation as published_observation

    def fail(request):
        assert any(msg.get("runtimeTurnMedia") for msg in request["messages"])
        raise ValueError("fixture dispatch unsuccessful")

    read, _, reader = published_observation(tmp_path)
    result = read["result"]
    result["observationRunId"] = result["jobId"]
    gateway, model, _ = setup_gateway(tmp_path, [call("capture", read["tool"], {}), fail])
    gateway.register_tool(read["tool"], "When to use: read frames. When NOT to use: write.",
                          "plan/preview", lambda _: result, write=False)
    gateway.turns.runtime_planner._tool_image_reader = reader
    turn = run(gateway, tmp_path)
    assert len(model.requests) == 2
    observed, = [s for s in turn["steps"] if s["tool"] == read["tool"]]
    assert "modelSeenCaptureIds" not in observed
