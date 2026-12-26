import json
from threading import Barrier

import pytest

from agent_handoff_operations import lookup_native_handoff_receipt
from backend.context import native, prompt
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from tests.test_native_multi_call_admission import _receipt
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_continuations import _binding
from tests.test_runtime_planner_service import service
from tests.test_scene_receipt_handoff import _compress, _native_entry


READ = "vrcforge_inspect_skinned_mesh_deformation"
CAPTURE = "vrcforge_capture_multi_screenshot"


def projection(tool, args, data):
    step = {"tool": tool, "kind": "read" if tool == READ else "write", "arguments": args,
            "status": "executed", "result": data, "actionId": "inspect"}
    return service().projection.observe_result(step)["handoffReceipt"]["inspectionScope"]


def test_first_model_measurement_and_exact_archive_read(tmp_path):
    args = {"gameObjectPath": "Avatar/Body", "boneRegion": "forearm_left"}
    data = {**args, "ok": True, "boneRegion": "forearm_right", "componentIndex": 0,
            "regionVertexCount": 12, "regionMeasuredVertexCount": 7,
            "layerFit": {"activeLayerPairs": [{"indeterminateCount": 3, "indeterminateSamplesTruncated": True}],
                         "unmeasuredDeclaredPairs": [{"innerPath": "Avatar/Body", "outerPath": "Avatar/Sleeve"}]}}
    gateway, model, _ = setup_gateway(tmp_path, [call("inspect", READ, args), finish])
    gateway.register_tool(READ, "Inspect.", "plan/preview", lambda _: data, write=False)
    run(gateway, tmp_path, message="Inspect the left forearm.")
    reply, = [m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "inspect"]
    observation, = json.loads(reply["content"])["observations"]
    scope = observation["handoffReceipt"]["inspectionScope"]
    assert scope["requested"]["boneRegion"] == "forearm_left"
    assert scope["requestedBoneObserved"] is False
    assert scope["status"] == "measured" and scope["observed"]["boneRegion"] == "forearm_right"
    assert scope["counts"] == {"regionVertexCount": 12, "regionMeasuredVertexCount": 7}
    assert scope["reportedLayerPairs"] == [{"indeterminateCount": 3, "indeterminateSamplesTruncated": True}]
    assert scope["explicitlyUnmeasuredPairs"] == data["layerFit"]["unmeasuredDeclaredPairs"]
    archive = _compress([_native_entry("inspect", {"tool": READ, "arguments": args}, observation)])["recovery"]
    snapshot = {"compactionRecovery": [archive]}
    assert lookup_native_handoff_receipt(snapshot, "inspect")["handoffReceipt"]["inspectionScope"] == scope
    assert lookup_native_handoff_receipt(snapshot, "unrelated-card") is None


@pytest.mark.parametrize("data", [{}, {"ok": False}, {"ok": True, "regionMeasuredVertexCount": None},
                                  {"ok": True, "regionMeasuredVertexCount": 0}])
def test_missing_or_empty_measurement_keeps_requested_scope_unconfirmed(data):
    scope = projection(READ, {"boneRegion": "chest"}, {**data, "gameObjectPath": "Avatar/Body", "boneRegion": "chest"})
    assert scope["status"] == "unconfirmed"
    assert scope["counts"] == {k: v for k, v in data.items() if k == "regionMeasuredVertexCount"}
    assert "explicitlyUnmeasuredPairs" not in scope


def test_partial_capture_and_omitted_frames_preserve_counts():
    frames = [{"imagePath": "frame.png", "focusRegion": "chest"}] * 5
    scope = projection(CAPTURE, {"focusRegion": "chest"}, {
        "ok": False, "captures": frames, "completedCount": 5, "failedCount": 2})
    assert scope["viewsOmittedCount"] == 1 and len(scope["views"]) == 4
    assert scope["completedCount"] == 5 and scope["failedCount"] == 2
    assert all(view == {"status": "capturedOnly", "focusRegion": "chest"} for view in scope["views"])
    assert projection(CAPTURE, {"focusRegion": "chest"}, {})["status"] == "unconfirmed"


@pytest.mark.parametrize("mode", ["approval", "roslyn_full_auto"])
def test_first_model_screenshot_is_capture_evidence(tmp_path, mode):
    tool = "vrcforge_capture_screenshot"
    args = {"avatarPath": "Avatar", "focusRegion": "chest", "angle": "front"}
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [call("photo", tool, args), finish])
    _set_mode(gateway, mode)
    data = {"ok": True, "committed": True, "readbackVerified": True, "imagePath": "front.png",
            "focusRegion": "chest", "focusRendererPath": "Avatar/Bodice", "angle": "front"}
    gateway.register_tool(tool, "Capture.", "write/fixture", lambda _: data, write=True)
    gateway.approval_transactions.register_write_handler(tool, "Capture.", "medium", lambda _: data)
    turn = run(gateway, tmp_path / "UnityProject", message="Capture the chest from the front.")
    if mode == "approval":
        approval_id = turn["approval_id"]
        gateway.approval_transactions.approve(approval_id)
        execution = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        gateway.continuations.resume_runtime_task_after_approval(execution["approval"], execution)
    reply, = [m for m in model.requests[1]["messages"] if m.get("tool_call_id") == "photo"]
    observation, = json.loads(reply["content"])["observations"]
    scope = observation["handoffReceipt"]["inspectionScope"]
    assert scope["requested"]["focusRegion"] == "chest"
    assert scope["views"] == [{"angle": "front", "focusRegion": "chest",
                              "focusRendererPath": "Avatar/Bodice", "status": "capturedOnly"}]


def test_both_planner_formats_request_appearance_accounting():
    projection = service().projection
    legacy = prompt.build_llm_plan_prompt(projection, "Inspect appearance", [])
    wire, _ = native.build_native_plan_request(projection, [], observe={}, exposure_layer="execution",
        project_context_active=True, project_path="", internal_tool_blocks=None, global_instructions="", project_instructions="")
    for instruction in (legacy, wire["instructions"]):
        assert "objects you hid, and changes left unrestored" in instruction


def test_started_parallel_read_retains_its_own_request_when_group_stops(tmp_path):
    outer = call("first", "fixture_read", {})
    sibling = call("second", READ, {"gameObjectPath": "Avatar/Body", "boneRegion": "calf_left"})
    gateway, _, _ = setup_gateway(tmp_path, [_receipt(outer, sibling)])
    started = Barrier(2)

    def first(_):
        started.wait(timeout=3)
        gateway.turns.cancellation.request_runtime_cancel({"sessionId": "native-session"})
        return {"ok": True}

    def second(args):
        started.wait(timeout=3)
        return {"ok": True, "gameObjectPath": args["gameObjectPath"], "boneRegion": "calf_right",
                "regionMeasuredVertexCount": 4}

    gateway.register_tool("fixture_read", "Read.", "read/debug", first, effect="read")
    gateway.register_tool(READ, "Measure.", "read/debug", second, effect="read")
    run(gateway, tmp_path)
    snapshot = gateway.runtime_sessions.native_conversation("native-session", binding=_binding(tmp_path))
    scope = lookup_native_handoff_receipt(snapshot, "second")["handoffReceipt"]["inspectionScope"]
    assert scope["requested"]["boneRegion"] == "calf_left"
    assert scope["observed"]["boneRegion"] == "calf_right" and scope["status"] == "measured"
