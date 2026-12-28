"""Replay committed wardrobe and measurement receipts at the public delivery boundaries."""
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from agent_runtime_event_projection import project_runtime_turn_event
from backend.agent import visual_review
from backend.agent.settlement import settle_public_reply
from chat_display_projection import project_response

AVATAR = "Model 17"
PARAMETER = "CustomSelector"


def step(name, *, write=False, **result):
    return {
        "actionId": name, "tool": "vrcforge_" + name, "kind": "write" if write else "skill",
        "status": "done" if write else "executed",
        "result": {"ok": True, **({"committed": True, "readbackVerified": True} if write else {}), **result},
    }


def wardrobe():
    return [step("add_wardrobe_outfit", write=True, avatarPath=AVATAR, parameterName=PARAMETER,
                 assignedValue=value, outfitName=f"Layer {value}", onObjects=[f"Item {value}"],
                 wardrobeDefaultValue=0, defaultWardrobeStateNames=["Source"], verified=True, preview=False)
            for value in (2, 7, 16)]


def select(value):
    return step("gesture_manager_set_parameter", write=True, persistent=False, avatarPath=AVATAR,
                parameterName=PARAMETER, requestedValue=value, afterValue=value)


def photo(value, *regions, session="parent", feet=True, stable=True):
    job = f"{value + 1:032x}"
    frames = []
    for i, region in enumerate(regions):
        uri = (f"vrcforge://runtime-observation/{job}/frames/{i}?context={quote('runtime:' + session)}"
               f"&revision=1&store={'d' * 32}&projectStore={'a' * 32}")
        frames.append(dict(viewIndex=i, sampleIndex=0, viewRegion=region, projectionVerified=True, includesFeet=feet,
                           mimeType="image/png", resourceUri=uri))
    return step("capture_views", schema="vrcforge.scene_observation.v1", status="completed", verified=True,
                avatarPath=AVATAR, jobId=job, width=640, height=1280, frames=frames,
                parameterReadback={PARAMETER: value}, poseStable=stable)


def measurement(value):
    body, retained = f"{AVATAR}/Skin", f"{AVATAR}/First layer"
    outer = f"{AVATAR}/Item {value}/Fabric"
    return step("inspect_skinned_mesh_deformation", meshCoverage={
        "schema": "vrcforge.mesh_coverage.v1", "complete": True, "avatarPath": AVATAR,
        "bodyPath": body, "retainedPaths": [retained], "outerPaths": [outer], "unmeasuredPairs": [],
        "pairs": [{"innerPath": inner, "outerPath": target, "candidateVertexCount": 123, "status": "measured"}
                  for inner, target in [(body, retained), (body, outer), (retained, outer)]],
    })


def review(steps, events=()):
    def read_events(*, session_id, predicate, **_):
        return [row for row in events if row["sessionId"] == session_id and predicate(row)]
    args = {"kind": "visual_checkpoint", "reviewedActionIds": ["invented"], "reviewedCaptureIds": []}
    visual_review.prepare(args, "parent", "Project", steps, [], "live", "chat",
                         SimpleNamespace(read_events=read_events), lambda *_: {"task": "child"})
    return args["_validatedVisualEvidence"].get("wardrobeCoverage", {})


def test_actual_sparse_slots_expose_every_picture_and_exact_notice_at_both_boundaries():
    steps = wardrobe()
    for value in (0, 2, 7, 16):
        views = ["full", "upper"] + (["lower"] if value in (2, 7) else [])
        steps.extend([select(value), photo(value, *views), measurement(value)])
    coverage = review(steps)
    assert [s["value"] for s in coverage["slots"]] == [0, 2, 7, 16]
    assert [len(s["captures"]) for s in coverage["slots"]] == [2, 3, 3, 2]
    assert all(s["gmVerified"] and s["meshChecked"] and not s["stale"] for s in coverage["slots"])
    notice = "四套做好了，其中两套我还没检查下半身，可能有穿模。要我现在检查吗？"
    assert coverage["notice"] == notice
    plan, _, _ = settle_public_reply(
        {"nextStep": "done", "steps": steps}, handoff_terminal=None, task_loop=SimpleNamespace(snapshot=lambda: {"actions": []}),
        assess_task_terminal=lambda plan: plan, native_binding=False, last_plan={}, params={},
        native_turn=SimpleNamespace(settle=lambda plan: None), turn_id="t",
        model_messages={"reply": {"id": "r", "phase": "final_answer", "text": "已完成。"}},
        iterations=1, budget_pause=None, vision_payload=None, publish_model_messages=lambda *a, **kw: None,
        wardrobe_review=lambda: coverage,
    )
    assert plan["reply"].startswith(notice + "\n\n") and plan["publicMessages"][0]["text"].startswith(notice)
    public = project_runtime_turn_event({"continuationSource": "foreground_completed", "turnId": "t", "plan": plan, "sessionId": "parent", "clientTurnId": "live"})
    assert public["plan"]["wardrobeCoverage"] == coverage
    assert project_response(public)["plan"]["wardrobeCoverage"] == coverage


def test_write_invalidates_previous_coverage_and_stale_images_but_transient_actions_do_not():
    steps = wardrobe() + [select(2), photo(2, "full", "upper", "lower"), measurement(2)]
    steps.extend([step("set_play_mode", write=True, persistent=False), step("capture_screenshot", write=True)])
    assert review(steps)["slots"][1]["viewCoverage"] == ["full", "upper", "lower"]
    steps.extend([step("write_animation_curve", write=True), select(7), photo(7, "full")])
    slots = review(steps)["slots"]
    old = slots[1]
    assert old["stale"] and not old["captures"] and not old["viewCoverage"]
    assert not old["gmVerified"] and not old["meshChecked"]
    assert slots[2]["viewCoverage"] == ["full"] and not slots[2]["stale"]


def test_incomplete_projections_and_unsettled_or_foreign_receipts_cannot_claim_coverage():
    fake = photo(2, "upper", "lower", feet=False)
    fake["result"]["frames"][0].pop("projectionVerified")
    fake["result"]["frames"][0]["camera"] = {"viewRegion": "lower", "projectionVerified": True}
    mesh = measurement(2)
    mesh["result"]["meshCoverage"]["pairs"].pop()
    steps = wardrobe() + [select(2), photo(2, "lower", stable=False), fake, mesh, photo(7, "full")]
    slots = review(steps)["slots"]
    assert all(not s["viewCoverage"] and not s["meshChecked"] for s in slots)
    assert not review([step("add_wardrobe_outfit", write=True, preview=True, avatarPath=AVATAR,
                            parameterName=PARAMETER, assignedValue=32), step("scan_wardrobe", wardrobes=[{}])])


def test_only_owned_child_receipts_join_the_original_chat_in_time_order():
    def row(sid, turn, project, when, steps):
        return dict(sessionId=sid, clientTurnId=turn, projectRoot=project, createdAt=when,
                    event="runtime_turn_completed", steps=steps)
    events = [
        row("parent", "first", "Project", "01", wardrobe()),
        row("child", "task", "Project", "02", [select(2), photo(2, "full", session="child")]),
        row("child", "stranger", "Project", "03", [step("set_property", write=True)]),
        row("parent", "elsewhere", "Other", "04", [step("set_property", write=True)]),
    ]
    slot = review([], events)["slots"][1]
    assert slot["viewCoverage"] == ["full"]
    assert slot["captures"][0]["clientTurnId"] == "task" and slot["captures"][0]["sessionId"] == "child"
    # The child finishes after the foreground write but before its parent closes the turn.
    write = dict(step("set_property", write=True), harnessObservedAt="01:15")
    assert review([write], events)["slots"][1]["viewCoverage"] == ["full"]


def test_only_the_selected_slot_can_receive_current_stable_evidence():
    steps = wardrobe()
    for value in (2, 7, 16, 0):
        steps.extend([select(value), photo(value, "full", "upper", "lower"), measurement(value)])
    assert not review(steps)["notice"]
    no_readback = photo(7, "upper")
    no_readback["result"].pop("parameterReadback")
    changes = [step("write_animation_curve", write=True), select(7), photo(7, "full"),
               no_readback, photo(2, "lower"), measurement(7)]
    slot = review(steps + changes)["slots"][2]
    assert slot["viewCoverage"] == ["full"] and not slot["meshChecked"]


def test_question_persists_the_verified_triptych_and_only_the_origin_can_read_it(tmp_path):
    import threading

    from chat_resource_image import public_capture_previews, read_chat_scene_image_resource
    from mcp_resource_registry import McpResourceRegistry
    from runtime_frame_resources import publish_verified_frames
    from tests.test_agent_question_service import _service
    from tests.test_runtime_observation import complete_receipt

    registry = McpResourceRegistry(tmp_path / "registry")
    registry.context.set("runtime:parent")
    project = str(tmp_path)
    request, receipt = complete_receipt(tmp_path)
    result = photo(2, "full", "upper", "lower")["result"]
    result.update(width=request["width"], height=request["height"], scenePath="Assets/test.unity",
                  jobId=receipt["jobId"], readback={"frameCount": 3})
    for frame, original in zip(result["frames"], receipt["frames"]):
        frame.update(original)
    result["frames"] = publish_verified_frames(
        registry, result, tmp_path / "runtime-observations", {"project": {"root": project}})
    coverage = review(wardrobe() + [select(2), step("capture_views", **result)])
    service = _service(tmp_path, threading.RLock(), [])
    qid = service.create({"sessionId": "parent", "projectRoot": project, "question": "Check?",
                          "kind": "visual_checkpoint", "_validatedVisualEvidence": {"wardrobeCoverage": coverage}})[
                              "question"]["questionId"]
    slot = service.get_public(qid)["wardrobeCoverage"]["slots"][1]
    assert len(slot["captures"]) == 3  # Show the actual image even when it does not prove coverage.
    assert slot["viewCoverage"] == ["upper", "lower"]  # A square view cannot prove full portrait coverage.
    captures = public_capture_previews(result)

    def timeline(**_):
        return {"run": {"sessionId": "parent", "clientTurnId": "live", "projectRoot": project},
                "events": [{"kind": "tool_result", "payload": {"captures": captures}}]}

    params = dict(chat={"sessionId": "parent", "projectPath": project}, session_id="parent", project_path=project,
                  runtime_timeline_reader=timeline, uri=slot["captures"][-1]["resourceUri"])
    image = read_chat_scene_image_resource(registry, **params, client_turn_id="live")
    assert image["sha256"] == receipt["frames"][2]["sha256"] and image["pngBase64"]
    with pytest.raises(ValueError):
        read_chat_scene_image_resource(registry, **params, client_turn_id="foreign")
