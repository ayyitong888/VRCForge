"""Offline wardrobe replay. Only Unity, the camera and the two providers are fixtures."""
import base64
import io
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageDraw

import dashboard_server as dashboard
from tests.test_compact_narrative_requests import NarrativeReplay, section
from tests.test_native_context_compaction import runtime_contexts
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, run
from tests.test_visual_review_workflow import ASK, AUDIT, CAPTURE, _question


WRITE = "vrcforge_write_animation_curve"
SWITCH = "vrcforge_gesture_manager_set_parameter"
WORKFLOW = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe/workflows/wardrobe-authoring.json"


def test_three_outfits_keep_separate_fit_owners_through_compaction_and_visual_recheck(tmp_path, monkeypatch):
    example = json.loads(WORKFLOW.read_text(encoding="utf-8"))["fitExample"]
    project = tmp_path / "UnityProject"
    scope = {"sessionId": "native-session", "projectRoot": str(project)}
    states = ("Original", "A", "B")
    clips = {name: f"Assets/FitFixture/{name}.anim" for name in states}
    target = {"A": 65, "B": 25, "Original": 10}
    clothes = {"A": "CoatA", "B": "CoatB", "Original": "Original"}
    colors = {"A": (156, 41, 35), "B": (20, 66, 160), "Original": (161, 138, 89)}
    prop = "Body/blendShape.SleeveFit"
    references = {name: f"Assets/ReferenceFit/{name}.anim" for name in states}
    for name, reference in references.items():
        path = project / reference
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({prop: target[name]}), encoding="utf-8")
    fit = {**example["calls"]["writeStateCurves"]["arguments"], "projectPath": str(project)}
    visibility = {**fit, "clips": [{"clipPath": clips[name], "curves": [
        {"bindingPath": clothes[outfit], "propertyName": "m_IsActive", "componentType": "UnityEngine.GameObject",
         "constantFloat": int(outfit == name)} for outfit in states]} for name in states]}
    question = "三套衣服切换时，外观都正确吗？"
    recheck = "重新看这三套的全身图，每套手臂都正常了吗？"
    current = {"name": "A", "visible": (), "weight": 80}
    snapshots = []
    capture_receipt = {}

    def switch(name, stage):
        return call(f"switch-{stage}-{name}", SWITCH, {"projectPath": str(project), "avatarPath": "Avatar",
                                               "parameterName": "Outfit", "value": states.index(name)})

    def review(request, ids, previous=""):
        result = _question(request, recheck if previous else question, "Avatar", ids, previous)
        function = result["tool_calls"][0]["function"]
        args = json.loads(function["arguments"])
        args["arguments"]["reviewedTodoIds"] = list(target) if previous else []
        function["arguments"] = json.dumps(args)
        return result

    gateway, model, _ = _write_gateway_for_mode(tmp_path, [
        call("author-visibility", WRITE, visibility), switch("A", "before"), call("before", CAPTURE, {}),
        switch("B", "before"), call("before-B", CAPTURE, {}), switch("Original", "before"), call("before-original", CAPTURE, {}),
        lambda req: review(req, ["before", "before-B", "before-original"]),
        call("author-fit", WRITE, fit),
        switch("A", "after"), call("frame-A", CAPTURE, {}),
        lambda _: call("assess-A", AUDIT, {"captureReceipt": capture_receipt["captureReceipt"],
                                           "verificationQuestion": "调整后的 A 套手臂可见吗？"}),
        switch("B", "after"), call("frame-B", CAPTURE, {}),
        switch("Original", "after"), call("frame-Original", CAPTURE, {}),
        lambda req: review(req, ["frame-A", "assess-A", "frame-B", "frame-Original"], original["questionId"]),
        {"role": "assistant", "content": "三套都已验收。"},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    for src in clips.values():
        path = project / src
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")

    def unity(_settings, tool, args, **_kwargs):
        if tool == "vrc_write_animation_curve":
            files = []
            saved = []
            for clip in args["clips"]:
                path = project / clip["clipPath"]
                name = path.stem
                data = json.loads(path.read_text(encoding="utf-8"))
                files.append({"clipPath": clip["clipPath"], "assetGuid": f"{states.index(name) + 1:032x}", "exists": True})
                if not args["preview"]:
                    for curve in clip["curves"]:
                        data[curve["bindingPath"] + "/" + curve["propertyName"]] = curve["constantFloat"]
                    path.write_text(json.dumps(data), encoding="utf-8")
                    saved.append(json.loads(path.read_text(encoding="utf-8")) == data)
            result = {"ok": True, "preview": args["preview"], "committed": not args["preview"], "clipFiles": files,
                      "persistedReadback": bool(saved) and all(saved), "commitState": "complete" if saved else "preview",
                      "readback": {"files": [item["clipPath"] for item in files]}}
        else:
            assert tool == "vrc_gesture_manager_set_parameter" and args["parameterName"] == "Outfit"
            name = states[args["value"]]
            data = json.loads((project / clips[name]).read_text(encoding="utf-8"))
            current.update(name=name, visible=tuple(s for s in states if data[clothes[s] + "/m_IsActive"]),
                           weight=data.get(prop, current["weight"]))
            result = {"ok": True, "avatarPath": "Avatar", "managerPath": "Scene/GM", "parameterName": "Outfit",
                      "requestedValue": args["value"], "afterValue": states.index(name), "persistent": False, "committed": True}
        return SimpleNamespace(payload=result, exit_code=0)

    monkeypatch.setattr(dashboard, "load_dashboard_settings", lambda _request: object())
    monkeypatch.setattr(dashboard, "invoke_unity_mcp", unity)
    for tool, handler, preparer in ((WRITE, dashboard.write_animation_curve_sync, dashboard.prepare_animation_curve_request),
                                    (SWITCH, dashboard.gesture_manager_set_parameter_sync, None)):
        gateway.register_tool(tool, "Edit the local wardrobe fixture.", "write/fixture", handler, write=True)
        gateway.approval_transactions.register_write_handler(tool, tool, "medium", handler, request_preparer=preparer)
    authority = dashboard.ManagedVisualCaptureAuthority(tmp_path)
    monkeypatch.setattr(dashboard, "MANAGED_VISUAL_CAPTURE_AUTHORITY", authority)
    binding = {"taskId": "fit", "sessionId": scope["sessionId"], "approvalId": "camera", "requestedActionId": "view"}

    def capture(_args):
        frames = []
        snapshots.append((current["name"], current["visible"], current["weight"]))
        for angle in ("front", "back"):
            path = tmp_path / f"vision_{len(snapshots)}_{angle}.png"
            frame = Image.new("RGB", (64, 96), "white")
            draw = ImageDraw.Draw(frame)
            draw.ellipse((25, 5, 39, 19), fill="tan" if angle == "front" else "brown")
            draw.rectangle((23, 20, 41, 53), fill="tan")
            draw.rectangle((23, 54, 29, 87), fill="gray")
            draw.rectangle((35, 54, 41, 87), fill="gray")
            for name in current["visible"]:
                draw.rectangle((23, 20, 41, 53), fill=colors[name])
                draw.rectangle((18, 23, 22, 23 + current["weight"] // 4), fill=colors[name])
            frame.save(path)
            frames.append({"angle": angle, "captureScope": "avatar", "cameraEvidence": {"targetPath": "Avatar", "orthographicSize": 1.25},
                           "imagePath": str(path), "imageUrl": "/artifacts/" + path.name})
        capture_receipt.update(authority.issue(frames, binding=binding))
        return {"ok": True, "readbackVerified": True, "captures": frames, **capture_receipt}

    def analyze(prompt, attachments):
        pixels = base64.b64decode(attachments[0]["dataUrl"].split(",", 1)[1])
        with Image.open(io.BytesIO(pixels)) as frame:
            correct = (frame.getpixel((30, 30)) == colors["A"] and frame.getpixel((20, 39)) == colors["A"]
                       and frame.getpixel((20, 40)) == (255, 255, 255))
        assert '"captureScope": "avatar"' in prompt
        return {"status": "analyzed", "text": json.dumps({"status": "pass" if correct else "clipping",
                "targetAssessable": True, "summary": "Local image assessment", "issues": [], "annotations": []})}

    monkeypatch.setattr(dashboard.PROVIDER_VISION, "analyze_prompt", analyze)
    gateway.register_tool(CAPTURE, "Capture outfit.", "read/debug", capture, write=False)
    gateway.register_tool(AUDIT, "Inspect the shown outfit.", "read/debug", lambda p: dashboard.audit_managed_avatar_multi_screenshot_sync(
        dashboard.ManagedVisionAuditMultiRequest(captureReceipt=p["captureReceipt"], verificationQuestion=p["verificationQuestion"]),
        task_binding=binding), write=False)
    gateway.register_tool(ASK, "Review shown outfits.", "plan/preview", gateway.create_runtime_question, effect="session")
    catalog = gateway.runtime_planner._catalog
    read = catalog.read
    def with_internal_audit(*args, **kwargs):
        snapshot = read(*args, **kwargs)
        audit = replace(catalog._tool(gateway._tools[AUDIT]), block="core")
        return replace(snapshot, visible_tools=(*snapshot.visible_tools, audit))
    monkeypatch.setattr(catalog, "read", with_internal_audit)

    visible_todo = {"id": "visibility", "title": "写入各套显隐", "completionChecks": [
        {"tool": WRITE, "arguments": {"clips": visibility["clips"]}, "result": {"committed": True}}]}
    gateway.replace_agent_progress({**scope, "items": [visible_todo]})
    def pending(response):
        assert response["plan"]["nextStep"] == "needs_user_action", [(s["tool"], s["status"], s.get("error")) for s in response["steps"]]
        [q] = gateway.questions.list(session_id=scope["sessionId"], project_root=str(project))["questions"]
        return q
    def todos():
        return {row["progressId"]: row for row in gateway.list_agent_progress(session_id=scope["sessionId"], project_root=str(project))["items"]}

    first = run(gateway, tmp_path, **scope, clientTurnId="visibility", maxAgenticTurns=12,
                message="完成衣柜显隐并查看整套外观。")
    original = pending(first)
    action = next(s["actionId"] for s in first["steps"] if s["tool"] == WRITE)
    assert todos()["visibility"]["completionEvidence"] == {"0": action}
    assert snapshots == [(name, (name,), 80) for name in target]
    previous = {name: weight for name, _, weight in snapshots}
    feedback = "显隐能切，穿回来手臂又不对了。"
    gateway.questions.answer(original["questionId"], {**scope, "answer": feedback, "resolution": "fail", "settleOnly": True})
    corrections = []
    for name in target:
        baseline = json.loads((project / references[name]).read_text(encoding="utf-8"))[prop]
        corrections.append({
            "id": name, "title": name + " 适配", "status": "in_progress",
            "investigation": {"targetRefs": ["Avatar/" + clothes[name], "Avatar/Body"], "deliveryRefs": [clips[name]],
                              "desired": f"按本状态的 {references[name]} 恢复 {prop}={baseline}",
                              "observed": f"试调前读回 {prop}={previous[name]}",
                              "feedbackRefs": [original["questionId"]], "lastAttempt": {"actionRef": action},
                              "remaining": ["核对切换后的权重和整套外观"]},
            "completionChecks": [{"tool": ASK, "result": {"question": recheck, "resolution": "pass"}}],
        })
    gateway.replace_agent_progress({**scope, "items": [visible_todo, *corrections]})
    assert all(not todos()[name]["completionEvidence"] for name in target)

    second = run(gateway, tmp_path, **scope, clientTurnId="recheck", message=feedback, maxAgenticTurns=16)
    linked = pending(second)
    authored = next(s for s in second["steps"] if s["tool"] == WRITE)
    assert authored["status"] == "done" and authored["result"]["committed"] and authored["result"]["persistedReadback"]
    assert linked["rechecksQuestionId"] == original["questionId"]
    assert snapshots[3:] == [(name, (name,), weight) for name, weight in target.items()]
    captures = [s for s in second["steps"] if s["tool"] == CAPTURE]
    assert all(s["actionId"] in linked["reviewedActionIds"] for s in captures)
    assert len({s["result"]["captureEvidenceId"] for s in captures}) == 3
    assert next(s["result"] for s in second["steps"] if s["tool"] == AUDIT)["visualVerified"] is True
    expected = {}
    for (name, _, weight), capture_step in zip(snapshots[3:], captures, strict=True):
        for view in capture_step["result"]["captures"]:
            with Image.open(view["imagePath"]) as frame:
                assert frame.getpixel((30, 30)) == colors[name]
        info = dict(todos()[name]["investigation"])
        info.update(lastAttempt={"actionRef": authored["actionId"], "change": f"{clips[name]}: {prop}={weight}",
                                 "effect": f"切回后的图 {capture_step['actionId']}，权重读回 {weight}",
                                 "disposition": "保留本状态已写入的曲线"},
                    remaining=["切换读回已完成，整套外观等待用户验收"])
        expected[name] = info
        gateway.update_agent_progress(name, {**scope, "investigation": info})
        assert todos()[name]["status"] == "in_progress" and not todos()[name]["completionEvidence"]

    # Compact while the human verdict is outstanding; the live owner rows supply
    # the detailed investigation to the next provider turn after the answer.
    compactor = NarrativeReplay(["Continue the separate outfit work."] * 8)
    gateway.runtime_planner._compactor = compactor
    with gateway.runtime_planner.bind_turn(scope):
        compacted = gateway.compact_native_session(scope["sessionId"], str(project), trigger="manual", phase="standalone",
                                                   record_provider_usage=lambda _usage: None)
    assert compacted and compacted["ok"], compacted
    source = {row["id"]: row for row in section(compactor.requests[-1], "TODO_SOURCE")}
    for name, info in expected.items():
        assert source[name]["investigation"] == info
    gateway.questions.answer(linked["questionId"], {**scope, "answer": "通过", "resolution": "pass", "settleOnly": True})
    final = run(gateway, tmp_path, **scope, clientTurnId="accepted", message="总结这三套的验收结果。")
    assert final["plan"]["nextStep"] == "done"
    restored = {row["progressId"]: row for row in runtime_contexts(model.requests[-1], "activeTodo")[-1]}
    for name, info in expected.items():
        assert restored[name]["investigation"] == info
        assert todos()[name]["status"] == "completed" and todos()[name]["completionEvidence"] == {"0": linked["questionId"]}
    assert todos()["visibility"]["completionEvidence"] == {"0": action}
