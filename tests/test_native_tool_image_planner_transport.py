import base64
import io
import json
from copy import deepcopy

from PIL import Image
from responses_native_protocol import build_responses_input
from backend.agent.planner import RuntimePlannerService
from backend.agent.contracts import PlannerTurnMetadata
from tests.native_planner_fixture import make_native_planner_turn
from test_native_context_compaction import Compactor, fixture as compaction_fixture
from test_native_context_guard import _Catalog, _Desktop, _NativeModel, _Turn


def _encoded_png(red=9):
    output = io.BytesIO()
    Image.new("RGB", (16, 8), (red, 120, 240)).save(output, format="PNG")
    return base64.b64encode(output.getvalue()).decode()


def test_tool_pixels_reach_native_model_and_responses_without_entering_history():
    encoded = _encoded_png()
    step = {"tool": "image_reader", "kind": "skill", "status": "executed", "actionId": "image-read",
            "result": {"ok": True, "content": [{"type": "image", "mimeType": "image/png", "data": encoded}]}}
    original = deepcopy(step)
    model = _NativeModel()
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model,
                                    turn=_Turn(PlannerTurnMetadata(verified_context_limit=100000)))
    native = make_native_planner_turn(planner, "Describe the tool image.")
    usage = {}
    with planner.turn_scope.bind({"provider": "fixture", "model": "native"}):
        planner.plan_agent_turn("Describe the tool image.", {}, {}, loop_state=[step],
                                context_usage=usage, native_turn=native)
    assert len(model.requests) == 1
    request = model.requests[0]
    assert request["messages"][-1]["role"] == "system"
    [image_message] = [item for item in request["messages"] if item.get("runtimeToolMedia")]
    assert image_message["role"] == "system"
    assert image_message["runtimeTurnMedia"][0]["image_url"]["url"] == "data:image/png;base64," + encoded
    assert encoded in json.dumps(build_responses_input(request["messages"]))
    assert "input_image" in json.dumps(build_responses_input(request["messages"]))
    assert encoded not in json.dumps(native.messages())
    assert usage["nativeContextGuard"]["imageCount"] == 1
    assert step == original


def test_small_batch_uses_actual_request_budget_and_marks_the_exact_omitted_frame():
    frames = [{"type": "image", "mimeType": "image/png", "data": _encoded_png(i),
               "uri": f"vrcforge://preview/{i}"} for i in range(5)]
    steps = [{"tool": "capture", "status": "executed", "toolCallId": "multi", "result": {"content": frames}}]

    def run(limit):
        model = _NativeModel()
        planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model,
                                        turn=_Turn(PlannerTurnMetadata(verified_context_limit=limit)))
        native = make_native_planner_turn(planner, "Compare frames")
        usage = {}
        with planner.turn_scope.bind({}):
            planner.plan_agent_turn("Compare frames", {}, {}, loop_state=steps, context_usage=usage, native_turn=native)
        [request] = model.requests
        assert "data:image" not in json.dumps(native.messages())
        [media] = [m for m in request["messages"] if m.get("runtimeToolMedia")]
        wire = build_responses_input([media])
        images = [p["image_url"].split(",")[1] for p in wire[-1]["content"] if p["type"] == "input_image"]
        assert usage["nativeContextGuard"]["imageCount"] == len(images)
        return images, media["content"], usage["nativeContextGuard"]["beforeTokens"]

    images, _, tokens = run(100_000)
    assert images == [frame["data"] for frame in frames]
    images, caption, _ = run(tokens * 100 // 85)
    assert images == [frame["data"] for frame in frames[1:]]
    first = json.loads(caption.split("\n")[0].split(": ", 1)[1])
    assert first["sourceUri"] == frames[0]["uri"] and "input budget" in first["reason"]


def test_screenshot_keeps_its_wire_position_after_parallel_and_later_tool_receipts():
    encoded = _encoded_png()
    message = "Inspect the screenshot and verify the avatar."
    screenshot = {"tool": "vrcforge_capture_screenshot", "status": "executed", "actionId": "capture-a", "toolCallId": "capture",
                  "result": {"ok": True, "content": [{"type": "image", "mimeType": "image/png", "data": encoded}]}}

    def call(call_id):
        return {"id": call_id, "type": "function", "function": {"name": "call_tool", "arguments": "{}"}}

    model = _NativeModel()
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model,
                                    turn=_Turn(PlannerTurnMetadata(verified_context_limit=100000)))
    native = make_native_planner_turn(planner, message)

    def record_batch(*pairs):
        native._state.append_native_assistant("session", binding="binding", message={
            "role": "assistant", "content": None, "tool_calls": [call(cid) for cid, _ in pairs]})
        native._state.settle_native_calls("session", binding="binding", results={
            cid: json.dumps({"observations": [{"actionId": action}]}) for cid, action in pairs})

    record_batch(("capture", "capture-a"), ("parallel-read", "read-a"))
    usage = {}
    with planner.turn_scope.bind({"provider": "fixture", "model": "native"}):
        planner.plan_agent_turn(message, {}, {}, loop_state=[screenshot], context_usage=usage, native_turn=native)
        record_batch(("later-read", "read-b"))
        planner.plan_agent_turn(message, {}, {}, loop_state=[screenshot], context_usage=usage, native_turn=native)

    first, second = [build_responses_input(request["messages"]) for request in model.requests]
    assert second[:len(first)] == first
    image_index = next(i for i, item in enumerate(first) if "input_image" in json.dumps(item))
    assert [(first[image_index - 3]["type"], first[image_index - 3]["call_id"]),
            (first[image_index - 2]["type"], first[image_index - 2]["call_id"])] == [
        ("function_call_output", "capture"),
        ("function_call_output", "parallel-read"),
    ]
    assert "VRCForge tool image observation" in json.dumps(first[image_index - 1])
    assert first[image_index]["content"][1]["image_url"] == "data:image/png;base64," + encoded
    assert encoded not in json.dumps(native.messages())


def test_tool_image_prefix_survives_more_than_one_batch_and_followup_turns(tmp_path):
    from agent_native_history_store import NativeHistoryStore
    from agent_runtime_native_turn import NativeRuntimeTurn

    model = _NativeModel()
    planner = RuntimePlannerService(catalog=_Catalog(), desktop=_Desktop(), model=model,
                                    turn=_Turn(PlannerTurnMetadata(verified_context_limit=100000)))
    native = make_native_planner_turn(planner, "Compare captures", store=NativeHistoryStore(tmp_path))
    state = native._state
    steps = []
    expected = []
    previous = []

    def project(turn, message, observations):
        usage = {}
        with planner.turn_scope.bind({}):
            planner.plan_agent_turn(message, {}, {}, loop_state=observations, context_usage=usage, native_turn=turn)
        wire = build_responses_input(model.requests[-1]["messages"])
        images = [part["image_url"].split(",")[1] for item in wire if isinstance(item.get("content"), list)
                  for part in item["content"] if part.get("type") == "input_image"]
        assert images == expected
        assert usage["nativeContextGuard"].get("imageCount", 0) == len(expected)
        assert wire[:len(previous)] == previous
        return wire

    for i in range(8):
        cid = f"capture-{i}"
        expected.append(_encoded_png(i))
        state.append_native_assistant("session", binding="binding", message={
            "role": "assistant", "content": None, "tool_calls": [
                {"id": cid, "type": "function", "function": {"name": "capture", "arguments": "{}"}}]})
        state.settle_native_call("session", binding="binding", call_id=cid, content="captured")
        steps.append({"tool": "capture", "turnId": "turn", "toolCallId": cid, "status": "executed",
                      "result": {"content": [{"type": "image", "mimeType": "image/png", "data": expected[-1]}]}})
        previous = project(native, "Compare captures", steps)
    for i, observations in enumerate(([], steps)):
        followup = NativeRuntimeTurn(state, planner.projection.observe_result, "session", f"follow-{i}",
                                     "binding", "Carry on", [], None, None, None)
        previous = project(followup, "Carry on", observations)
    assert not any("data:image/" in path.read_text(encoding="utf8") for path in tmp_path.glob("*.json"))
    assert "runtimeToolMedia" not in json.dumps(followup.messages())
    previous = []
    expected = []
    other = NativeRuntimeTurn(state, planner.projection.observe_result, "session", "new-project", "other",
                              "New project", [], None, None, None)
    project(other, "New project", [])


def test_compacted_screenshot_stays_at_the_first_post_compaction_state():
    encoded = _encoded_png()
    step = {"tool": "vrcforge_capture_screenshot", "status": "executed", "actionId": "capture-a", "toolCallId": "capture",
            "result": {"ok": True, "content": [{"type": "image", "mimeType": "image/png", "data": encoded}]}}
    compactor = Compactor()
    state, planner, model, turn = compaction_fixture(compactor, limit=12_000)
    state.append_native_assistant("s", binding="b", message={
        "role": "assistant", "content": None, "tool_calls": [{
            "id": "capture", "type": "function", "function": {"name": "call_tool", "arguments": "{}"},
        }],
    })
    state.settle_native_call("s", binding="b", call_id="capture", content='{"observations":[{"actionId":"capture-a"}]}')
    usage = {}
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, {}, loop_state=[step], context_usage=usage, native_turn=turn)
        assert turn.compaction["applied"] is True
        state.append_native_user("s", binding="b", message="Now verify the original selection")
        planner.plan_agent_turn("Continue checking", {}, {}, loop_state=[step], context_usage=usage, native_turn=turn)

    first, second = [build_responses_input(request["messages"]) for request in model.requests]
    assert second[:len(first)] == first
    assert first[-2]["content"][1]["image_url"] == "data:image/png;base64," + encoded
    assert encoded not in json.dumps(turn.messages())
    assert encoded not in json.dumps(compactor.calls[0][0])
