"""Replay committed wardrobe and measurement receipts at the public delivery boundaries."""
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from agent_runtime_event_projection import project_runtime_turn_event
from agent_runtime_turn_identity import continuation_client_turn_id
from backend.agent import visual_review, wardrobe_coverage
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
    history = visual_review._history(SimpleNamespace(read_events=read_events), "parent", "Project", "chat",
                                     lambda *_: {"task": "child"})
    return wardrobe_coverage.build(visual_review._ordered_steps(steps, "parent", "live", history))


def reviewed_question_evidence(steps, action_ids, capture_ids=()):
    def read_events(*, session_id, predicate, **_):
        return []

    args = {"kind": "visual_checkpoint", "reviewedActionIds": action_ids,
            "reviewedCaptureIds": list(capture_ids)}
    visual_review.prepare(args, "parent", "Project", steps, [], "live", "chat",
                         SimpleNamespace(read_events=read_events), lambda *_: {})
    return args["_validatedVisualEvidence"]


def _capture_ids(step):
    from chat_resource_image import public_capture_previews

    return [row["preview"]["captureId"] for row in public_capture_previews(step["result"])]


def ma_component(path, component, **fields):
    readback = dict(gameObjectPath=f"{AVATAR}/{path}", present=True, fields=fields,
                    componentType=f"nadena.dev.modular_avatar.core.ModularAvatar{component}")
    return step("add_modular_avatar_component", write=True, avatarPath=AVATAR,
                verified=True, readback=readback, fields=list(fields))


def ma_switch():
    return [
        ma_component("Switch", "ObjectToggle", Objects=[
            {"Object": {"referencePath": "Item 1"}, "Active": True}]),
        ma_component("Switch", "MenuItem", label="Layer", automaticValue=False,
                     Control=dict(type=102, parameter={"name": PARAMETER}, value=1.0)),
        ma_component("Settings", "Parameters", parameters=[
            dict(nameOrPrefix=PARAMETER, syncType=3, isPrefix=False, defaultValue=0.0)]),
    ]


def menu_snapshot(*values):
    return {"exists": True, "value": {"controls": [
        dict(name=f"Layer {value}", type=102, parameter={"name": PARAMETER}, value=float(value))
        for value in values]}}


def atomic_selector():
    steps = [
        step("ensure_expression_menu_control", write=True, controlType="Toggle",
             parameterName=PARAMETER, controlFloat=2.0, controlName="Layer 2"),
        step("manage_expression_menu", write=True, action="create",
             before=menu_snapshot(9, 2), after=menu_snapshot(9, 2, 7)),
    ]
    for item in steps:
        item["harnessArguments"] = {"avatarPath": AVATAR}
    return steps


@pytest.mark.parametrize(("writes", "values"), [(ma_switch, (False, True)), (atomic_selector, (2, 7))])
def test_verified_component_and_atomic_selectors_reach_delivery_in_receipt_order(writes, values):
    steps = writes()
    coverage = review(steps)
    assert [slot["value"] for slot in coverage["slots"]] == list(map(int, values))
    assert all(type(slot["value"]) is int for slot in coverage["slots"])
    assert coverage["notice"].startswith("两套做好了，其中两套还没确认切换稳定")
    assert_notice_at_delivery(steps, coverage)
    for value in values:
        steps.extend([select(value), photo(value, "full", "upper", "lower"), measurement(int(value))])
    coverage = review(steps)
    assert not coverage["notice"]
    complete_review = wardrobe_coverage.visual_review(coverage)
    assert "notice" not in complete_review and "followup" not in complete_review
    assert all(slot["gmVerified"] and slot["meshChecked"] and len(slot["captures"]) == 3
               for slot in coverage["slots"])
    stale = review(steps + [step("write_animation_curve", write=True)])
    assert all(slot["stale"] and not slot["captures"] and not slot["meshChecked"]
               and not slot["gmVerified"] and not slot["viewCoverage"] for slot in stale["slots"])
    assert stale["notice"].startswith("两套做好了，其中两套还没确认切换稳定")


def test_ma_target_is_bound_to_the_correct_switch_and_avatar():
    objects, menu, parameters = ma_switch()
    assert not review([parameters, objects])
    assert not review([dict(objects, result={**objects["result"], "avatarPath": "Other"}), menu])
    steps = [parameters, menu, objects, select(True), photo(True, "full"), measurement(7)]
    active = review(steps)["slots"][1]
    assert active["gmVerified"] and not active["meshChecked"]
    assert review(steps + [measurement(1)])["slots"][1]["meshChecked"]


@pytest.mark.parametrize("flag", [dict(preview=True), dict(readbackVerified=False), dict(committed=False),
                                  dict(verified=False), dict(ok=False)])
def test_unconfirmed_writes_or_scans_never_create_selectors(flag):
    steps = ma_switch() + atomic_selector()
    for item in steps:
        item["result"].update(flag)
    steps.append(step("scan_wardrobe", avatarPath=AVATAR, wardrobes=[menu_snapshot(2, 7)]))
    assert not review(steps)


def test_ma_and_sdk_share_typed_values_without_turning_unwritten_rows_into_slots():
    objects, menu, parameters = ma_switch()
    control = menu["result"]["readback"]["fields"]["Control"]
    control.update(type="Toggle", value=0.0)
    menu["result"]["readback"]["fields"]["automaticValue"] = True
    definition = parameters["result"]["readback"]["fields"]["parameters"][0]
    definition["syncType"] = "Int"
    assert not review([parameters, objects, menu])  # No build-time allocation was read back.
    definition["syncType"] = "Bool"
    assert [s["value"] for s in review([parameters, objects, menu])["slots"]] == [0, 1]
    ensure, changed = atomic_selector()
    delete = step("manage_expression_menu", write=True, avatarPath=AVATAR, action="delete",
                  before=menu_snapshot(9, 2, 7), after=menu_snapshot(9, 2))
    assert [s["value"] for s in review([ensure, changed, delete])["slots"]] == [2]
    changed["result"].update(before=menu_snapshot(9), after=menu_snapshot(9))
    assert not review([changed])


def test_atomic_bool_and_clothing_fx_bind_only_verified_switches():
    switch = step("ensure_expression_menu_control", write=True, avatarPath=AVATAR,
                  controlType="Toggle", parameterName=PARAMETER, controlFloat=1.0, controlName="Layer")
    param = step("ensure_expression_parameter", write=True, avatarPath=AVATAR,
                 parameterName=PARAMETER, valueType="Bool")
    fx = step("apply_clothing_fx", write=True, avatarPath=AVATAR, verified=True, persistedReadback=True,
              readback={"persisted": True}, created=[
                  dict(displayName="Layer", parameterName=PARAMETER, sampleObjectPath="Item 1")])
    fx["result"].pop("readbackVerified")
    animator = step("manage_fx_animator", write=True, avatarPath=AVATAR, readback={
        "state": {"parameters": [{"name": PARAMETER, "type": "Bool"}]}})
    for actions in ([switch, param], [animator, switch], [fx]):
        slots = review(actions + [select(False), photo(False, "upper")])["slots"]
        assert [slot["value"] for slot in slots] == [0, 1]
        assert slots[0]["viewCoverage"] == ["upper"] and not slots[1]["gmVerified"]
    assert not review([param])
    switch["result"]["controlFloat"] = 0.5
    assert not review([param, switch])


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
    assert_notice_at_delivery(steps, coverage)


def assert_notice_at_delivery(steps, coverage):
    notice = coverage["notice"]
    evidence = wardrobe_coverage.visual_review(coverage)
    plan, _, _ = settle_public_reply(
        {"nextStep": "done", "steps": steps}, handoff_terminal=None, task_loop=SimpleNamespace(snapshot=lambda: {"actions": []}),
        assess_task_terminal=lambda plan: plan, native_binding=False, last_plan={}, params={},
        native_turn=SimpleNamespace(settle=lambda plan: None), turn_id="t",
        model_messages={"reply": {"id": "r", "phase": "final_answer", "text": "已完成。"}},
        iterations=1, budget_pause=None, vision_payload=None, publish_model_messages=lambda *a, **kw: None,
        visual_review=lambda: evidence,
    )
    assert plan["reply"].startswith(notice + "\n\n") and plan["publicMessages"][0]["text"].startswith(notice)
    assert plan["visualReview"] == evidence
    public = project_runtime_turn_event({"continuationSource": "foreground_completed", "turnId": "t", "plan": plan, "sessionId": "parent", "clientTurnId": "live"})
    assert public["plan"]["visualReview"] == evidence
    assert project_response(public)["plan"]["visualReview"] == evidence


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


def test_final_delivery_keeps_same_root_child_evidence_and_drops_unrelated_chat_history():
    root = "delivery-root"
    final_turn = continuation_client_turn_id(root, "question", "final")
    child_turn = "worker-7"
    unrelated_turn = "independent-task"

    def row(session, turn, when, actions):
        return {"sessionId": session, "clientTurnId": turn, "projectRoot": "Project",
                "createdAt": when, "event": "runtime_turn_completed", "steps": actions}

    events = [
        row("parent", root, "01", [step("delegate_subagent", taskId=child_turn)]),
        row("child", child_turn, "01:10", wardrobe()),
        row("parent", unrelated_turn, "02", [step("set_property", write=True)]),
        row("child", child_turn, "03", [select(2), photo(2, "full", "upper", session="child")]),
    ]

    def read_events(*, session_id, predicate, **_):
        return [event for event in events if event["sessionId"] == session_id and predicate(event)]

    owners = {child_turn: "child"}
    ledger = SimpleNamespace(read_events=read_events)
    evidence = visual_review.delivery_evidence(
        [step("progress_update")], "parent", "Project", final_turn, "chat", ledger, lambda *_: owners,
    )
    assert len(evidence["groups"]) == 4
    assert evidence["groups"][1]["captures"]
    assert evidence["notice"]

    # The owning task must not revive images invalidated by an intervening write.
    events.append(row("parent", unrelated_turn, "04", [step("set_property", write=True)]))
    stale = visual_review.delivery_evidence(
        [], "parent", "Project", final_turn, "chat", ledger, lambda *_: owners,
    )
    assert len(stale["groups"]) == 4 and stale["notice"]
    assert not any(group["captures"] for group in stale["groups"])
    unrelated = visual_review.delivery_evidence(
        [step("progress_update")], "parent", "Project", unrelated_turn, "chat", ledger, lambda *_: owners,
    )
    assert unrelated == {}
    other = atomic_selector()
    for item in other:
        item["harnessArguments"]["avatarPath"] = "Another model"
    current = visual_review.delivery_evidence(
        other, "parent", "Project", unrelated_turn, "chat", ledger, lambda *_: owners,
    )
    assert [g["label"] for g in current["groups"]] == ["Layer 2", "Layer 7"]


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


def test_visual_checkpoint_attaches_wardrobe_coverage_only_for_explicit_multi_slot_review():
    tracked = wardrobe()
    first = select(2)
    first["actionId"] = "selector-2"
    first_photo = photo(2, "full", "upper")
    first_photo["actionId"] = "capture-2"
    second = select(7)
    second["actionId"] = "selector-7"
    second_photo = photo(7, "full", "upper")
    second_photo["actionId"] = "capture-7"
    steps = [*tracked, first, first_photo, second, second_photo]
    cited_actions = [first_photo["actionId"], second_photo["actionId"]]
    cited_captures = [*_capture_ids(first_photo), *_capture_ids(second_photo)]

    evidence = reviewed_question_evidence(steps, cited_actions, cited_captures)
    assert len(evidence["visualReview"]["groups"]) == 4
    assert evidence["visualReview"]["notice"] == review(steps)["notice"]
    assert evidence["visualReview"]["followup"]

    one_slot = reviewed_question_evidence(steps, [first_photo["actionId"]], _capture_ids(first_photo))
    assert "visualReview" not in one_slot
    capture_id_for_one_slot = reviewed_question_evidence(
        steps, cited_actions, _capture_ids(first_photo),
    )
    assert "visualReview" not in capture_id_for_one_slot

    other = [step("add_wardrobe_outfit", write=True, avatarPath="Other model", parameterName="OtherSelector",
                  assignedValue=value, outfitName=f"Other layer {value}", onObjects=[f"Other item {value}"],
                  wardrobeDefaultValue=0, defaultWardrobeStateNames=["Source"], verified=True, preview=False)
             for value in (2, 7)]
    other_object = reviewed_question_evidence([*tracked, *other, first, first_photo, second, second_photo],
                                              cited_actions, cited_captures)
    assert [group["label"] for group in other_object["visualReview"]["groups"]] == [
        slot["name"] for slot in review(tracked + [first, first_photo, second, second_photo])["slots"]
    ]

    local_face_steps = []
    for value in (2, 7):
        selection = select(value)
        selection["actionId"] = f"face-selector-{value}"
        capture = photo(value, "full")
        capture["actionId"] = f"face-capture-{value}"
        capture["tool"] = "vrcforge_capture_multi_view"
        capture["result"]["readbackVerified"] = True
        local_face_steps.extend([selection, capture])
        local_face_steps[-1]["result"]["cameraEvidence"] = {"targetPath": AVATAR + "/Head"}
    local_ids = [item["actionId"] for item in local_face_steps if item["tool"] == "vrcforge_capture_views"]
    local_captures = [capture_id for item in local_face_steps if item["tool"] == "vrcforge_capture_views"
                      for capture_id in _capture_ids(item)]
    local_face = reviewed_question_evidence([*tracked, *local_face_steps], local_ids, local_captures)
    assert "visualReview" not in local_face

    missing_images = [*tracked]
    missing_actions = []
    for value in (2, 7):
        selection = select(value)
        selection["actionId"] = f"empty-selector-{value}"
        missing_actions.append(selection)
        capture = photo(value, "full")
        capture["actionId"] = f"empty-capture-{value}"
        capture["result"]["frames"] = []
        missing_actions.append(capture)
    missing_images.extend(missing_actions)
    unavailable_review = reviewed_question_evidence(
        missing_images,
        [item["actionId"] for item in missing_actions if item["tool"] == "vrcforge_capture_views"],
    )
    assert len(unavailable_review["visualReview"]["groups"]) == 4
    assert all(group["captures"] == [] for group in unavailable_review["visualReview"]["groups"])
    assert unavailable_review["visualReview"]["notice"]
    assert all(any("待完成" in detail for detail in group["details"])
               for group in unavailable_review["visualReview"]["groups"])

    untracked = photo(2, "full")
    ordinary = reviewed_question_evidence([*tracked, untracked], [untracked["actionId"]], _capture_ids(untracked))
    assert "visualReview" not in ordinary

    free_camera = photo(2, "full")
    free_camera["actionId"] = "free-camera"
    free_camera["result"].pop("avatarPath")
    free_camera["result"].pop("parameterReadback")
    assert _capture_ids(free_camera)
    unbound = reviewed_question_evidence([*tracked, free_camera], [free_camera["actionId"]],
                                         _capture_ids(free_camera))
    assert "visualReview" not in unbound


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
                          "kind": "visual_checkpoint", "_validatedVisualEvidence": {
                              "visualReview": wardrobe_coverage.visual_review(coverage)}})[
                              "question"]["questionId"]
    evidence = service.get_public(qid)["visualReview"]
    assert len(evidence["groups"]) == 4
    slot = evidence["groups"][1]
    assert len(slot["captures"]) == 3  # Show the actual image even when it does not prove coverage.
    assert "已检查视角：上半身、下半身" in slot["details"]  # A square view cannot prove full portrait coverage.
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
