import re
import hashlib

import pytest
from fastapi.testclient import TestClient

from backend.transport.http import goals as goal_routes
from backend.tasks.goals import AgentGoalServiceError
from agent_handoff_graph import apply_handoff_edits, serialize_handoff_graph
from context_compaction import MODEL_HANDOFF_PREFIX
from tests.test_native_runtime_gateway import setup_gateway


def test_visual_goal_acceptance_binds_avatar_path_and_capture_digest():
    from agent_progress_evidence import goal_acceptance_checks, goal_acceptance_receipt

    avatar_path = "Assets/Avatar.prefab"
    digest = hashlib.sha256(avatar_path.encode()).hexdigest()
    check, = goal_acceptance_checks([{
        "kind": "visual_audit",
        "tool": "vrcforge_vision_audit_multi",
        "avatarPath": avatar_path,
        "arguments": {"captureReceipt": "managed-capture"},
        "result": {"angles": ["front", "back"]},
    }], tool_effect=lambda _tool: "read")
    assert check["avatarPath"] == avatar_path
    assert check["result"]["avatarDigest"] == digest
    receipt = {
        "id": "audit-a",
        "tool": "vrcforge_vision_audit_multi",
        "kind": "skill",
        "arguments": {"captureReceipt": "managed-capture"},
        "result": {"angles": ["back", "front"], "avatarDigest": digest, "visualVerified": True,
                   "coverageComplete": True, "captureEvidenceVerified": True, "captureEvidenceId": "visual-a"},
        "outcome": {"verification": {"state": "passed"}},
    }
    assert goal_acceptance_receipt(check, receipt)
    assert not goal_acceptance_receipt(check, {**receipt, "result": {**receipt["result"], "avatarDigest": "b" * 64}})
    legacy = {key: value for key, value in check.items() if key != "avatarPath"}
    assert not goal_acceptance_receipt(legacy, receipt)


def test_goal_readback_registration_uses_registered_tool_effect():
    from agent_progress_evidence import goal_acceptance_checks

    check = {"kind": "readback", "tool": "custom_read", "arguments": {"path": "a"},
             "result": {"text": "verified"}}
    registered = goal_acceptance_checks([check], tool_effect=lambda tool: "read" if tool == "custom_read" else None)
    assert registered[0]["toolEffect"] == "read"
    with pytest.raises(ValueError, match="supported"):
        goal_acceptance_checks([check], tool_effect=lambda _tool: None)
    with pytest.raises(ValueError, match="supported"):
        goal_acceptance_checks([check], tool_effect=lambda _tool: "session")


def test_registered_scan_requires_a_complete_read_of_the_same_target():
    from backend.host.composition import AGENT_GATEWAY
    from agent_progress_evidence import goal_acceptance_checks, goal_acceptance_receipt
    raw = {"kind": "readback", "tool": "vrcforge_scan_fx_animator", "arguments": {"avatarPath": "A"},
           "result": {"writeDefaultsStatus": "mixed"}}
    check, = goal_acceptance_checks([raw], tool_effect=AGENT_GATEWAY.tool_effect)
    proof = {**raw, "id": "scan", "kind": "skill", "outcome": {"status": "ok"}}
    assert goal_acceptance_receipt(check, proof)
    for change in ({"kind": "write"}, {"arguments": {"avatarPath": "B"}}, {"outcome": {"status": "partial"}},
                   {"result": {**raw["result"], "hasMore": True}}):
        assert not goal_acceptance_receipt(check, {**proof, **change})


def test_goal_acceptance_arrays_compare_as_sets_without_reordering_receipts():
    from agent_progress_evidence import matched_checks

    check = {"tool": "vrcforge_vision_audit_multi", "arguments": {},
             "result": {"angles": ["front", "back"], "blendshapeNames": ["Smile", "Blink"]}}
    receipt = {"id": "audit", "tool": check["tool"], "arguments": {},
               "result": {"angles": ["BACK", "front"], "blendshapeNames": ["Blink", "Smile"]}}
    assert matched_checks([check], {}, [receipt]) == {"0": "audit"}
    assert receipt["result"]["angles"] == ["BACK", "front"]
    assert not matched_checks([check], {}, [{**receipt, "result": {**receipt["result"], "angles": ["front"]}}])
    assert not matched_checks([check], {}, [{**receipt, "result": {**receipt["result"], "angles": ["front", "front"]}}])
    duplicate_check = {**check, "result": {**check["result"], "angles": ["front", "front"]}}
    duplicate_receipt = {**receipt, "result": {**receipt["result"], "angles": ["front", "front"]}}
    assert not matched_checks([duplicate_check], {}, [duplicate_receipt])
    ordered = {**check, "result": {"frames": [1, 2, 3]}}
    assert not matched_checks([ordered], {}, [{**receipt, "result": {"frames": [3, 2, 1]}}])


def test_complete_driver_page_chain_matches_full_array_across_pages():
    from agent_progress_evidence import matched_checks
    from tests.test_blendshape_impact_and_drivers import driver_page
    from tests.test_todo_dual_gates_and_epoch import AVATAR, RENDERER

    expected = [{"rendererPath": RENDERER, "blendshapeName": f"Fit{i}"} for i in range(3)]
    check = {"tool": "vrcforge_scan_blendshape_drivers", "arguments": {"avatarPath": AVATAR},
             "result": {"driverScanComplete": True, "fxClipDriverCount": 3, "fxClipDrivers": expected}}
    first = driver_page("first", 0, 2, True)
    last = driver_page("last", 2, 1, False)
    coverage = {}
    assert not matched_checks([check], {}, [first], page_coverage=coverage)
    assert matched_checks([check], {}, [last], page_coverage=coverage) == {"0": "last"}
    coverage = {}
    assert not matched_checks([check], {}, [first, {**last, "result": {
        **last["result"], "fxClipDrivers": [{"rendererPath": RENDERER, "blendshapeName": "Other"}]
    }}], page_coverage=coverage)


@pytest.mark.parametrize("position", [0, 2000, None])
def test_driver_member_is_a_fact_about_the_whole_scan(position):
    from agent_progress_evidence import completion_checks, matched_checks
    from tests.test_blendshape_impact_and_drivers import AVATAR, DRIVERS, driver_page

    first = driver_page("first", 0, 2000, True)
    last = driver_page("last", 2000, 1, False)
    if position is not None:
        (first if position == 0 else last)["result"]["fxClipDrivers"][0]["blendshapeName"] = "B_key"
    checks = completion_checks([{"tool": DRIVERS, "arguments": {"avatarPath": AVATAR}, "result": {
        "driverScanComplete": True, "fxClipDriverCount": 2001,
        "fxClipDrivers": {"contains": {"blendshapeName": "B_key"}}}}])
    coverage = {}
    assert not matched_checks(checks, {}, [first], page_coverage=coverage)
    assert "Fit1999" not in str(coverage)
    assert matched_checks(checks, {}, [last], page_coverage=coverage) == ({"0": "last"} if position is not None else {})


@pytest.mark.parametrize("selector", [{"contains": {}}, {"exists": "B_key"}, ["B_key"], None])
def test_driver_detail_conditions_rejected_at_registration(selector):
    from agent_progress_evidence import completion_checks, goal_acceptance_checks
    from tests.test_blendshape_impact_and_drivers import AVATAR, DRIVERS

    check = {"kind": "readback", "tool": DRIVERS, "arguments": {"avatarPath": AVATAR},
             "result": {"fxClipDrivers": selector}}
    with pytest.raises(ValueError, match="fxClipDrivers"):
        completion_checks([check], allow_milestones=True)
    with pytest.raises(ValueError, match="fxClipDrivers"):
        goal_acceptance_checks([check], tool_effect=lambda name: "read")


@pytest.mark.parametrize("existing,recheck", [
    pytest.param(None, False, id="explicit-agent-goal"),
    pytest.param("native-session", False, id="desktop-slash-goal"),
    pytest.param("", False, id="old-slash-before-first-turn"),
    pytest.param(None, True, id="native-counterevidence"),
])
def test_ordinary_goal_completes_with_real_readback_in_same_turn(tmp_path, existing, recheck, monkeypatch):
    from backend.host import composition as dashboard
    from general_agent_tools import read_text_file
    from tests.test_native_runtime_gateway import call, run

    scope = {"chatId": "owner", "sessionId": "native-session", "projectRoot": str(tmp_path)}
    path = tmp_path / "actual.txt"
    path.write_text("verified", encoding="utf-8")
    read = "vrcforge_read_text_file"
    checks = [{"kind": "readback", "tool": read, "arguments": {"path": str(path)}, "result": {"text": "verified"}}]
    objective = "Read the verification file"
    def register(request):
        if existing is not None:
            observed = next(m["content"] for m in reversed(request["messages"]) if m.get("tool_call_id") == "inspect-goal")
            match = re.search(r"goal_\d{8}_\d{6}_\d{6}_[0-9a-f]{6}", observed)
            assert match, observed
            return call("register", "vrcforge_update_goal", {"status": "register_acceptance", "goalId": match.group(),
                                                            "acceptanceChecks": checks})
        return call("create", "vrcforge_create_goal", {"objective": objective, "acceptanceChecks": checks})

    snapshots = []
    changes = iter((("read-reverted", "reverted to draft"), ("read-restored", "verified")))

    def reread(_request):
        goal, = gateway.goal.project_goals().values()
        snapshots.append(goal["acceptanceReceipts"])
        call_id, content = next(changes)
        path.write_text(content, encoding="utf-8")
        return call(call_id, read, {"path": str(path)})

    if recheck:
        checks[0]["result"]["bytes"] = path.stat().st_size
    gateway, model, _ = setup_gateway(tmp_path, [
        *([call("inspect-goal", "vrcforge_get_goal", {})] if existing is not None else []),
        register, call("read-file", read, {"path": str(path)}),
        *([reread, reread] if recheck else []),
        call("done", "vrcforge_update_goal", {"status": "complete", "reason": "Read back actual.txt"}),
        {"role": "assistant", "content": "Verified."},
    ])
    gateway.register_tool(read, "When to use: read a file. When NOT to use: write.", "read/debug",
                          lambda p: read_text_file(p["path"], allowed_roots=[tmp_path]), write=False)
    for name, handler in (("vrcforge_get_goal", gateway.goal.get_current_agent_goal),
                          ("vrcforge_create_goal", gateway.goal.create_agent_goal_from_agent),
                          ("vrcforge_update_goal", gateway.goal.update_agent_goal_from_agent)):
        gateway.register_tool(name, "When to use: manage the explicit Goal. When NOT to use: write assets.", "plan/preview", handler, write=False)
    if existing is not None:
        monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
        monkeypatch.setattr(goal_routes, "goals", gateway.goal)
        client = TestClient(dashboard.app)
        try:
            response = client.post("/api/app/agent/goals", json={**scope, "sessionId": existing, "title": objective})
            assert response.status_code == 200
            current = response.json()["goal"]
        finally:
            client.close()
        assert current.get("status") == "active" and not current.get("acceptanceChecks")
        with pytest.raises(AgentGoalServiceError):
            gateway.goal.update_agent_goal_from_agent({**scope, "projectRoot": str(tmp_path.parent), "status": "register_acceptance",
                                                      "goalId": current["goalId"], "acceptanceChecks": checks})
    run(gateway, tmp_path, chatId=scope["chatId"], message=objective, maxAgenticTurns=6, _humanUserMessageSource={
        **scope, "clientTurnId": "native-turn", "message": objective, "source": "app_user_message",
    })
    saved, = gateway.goal.project_goals().values()
    if recheck:
        assert snapshots == [{"0": "read-file"}, {}]
    assert saved["status"] == "completed", [m["content"] for m in model.requests[-1]["messages"] if m["role"] == "tool"]
    assert saved["acceptanceReceipts"] == {"0": "read-restored" if recheck else "read-file"}
    assert saved["sessionId"] == "native-session"
    if existing is None:
        assert saved["sourceMessageId"] == "native-turn"


def test_bound_goal_completion_checks_owned_graph_for_both_entry_points(tmp_path, monkeypatch):
    from backend.host import composition as dashboard

    gateway, _, _ = setup_gateway(tmp_path, [])
    gateway.register_tool("vrcforge_call_user", "When to use: ask for feedback. When NOT to use: no question.",
                          "plan/preview", lambda _params: {}, effect="session")
    monkeypatch.setattr(dashboard, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(goal_routes, "goals", gateway.goal)
    scope = {"chatId": "chat", "sessionId": "session", "projectRoot": str(tmp_path)}
    acceptance = {"kind": "subjective", "tool": "vrcforge_call_user", "result": {"question": "Meets the requested result?"}}
    goal = gateway.goal.create_agent_goal({**scope, "title": "Change the label", "sourceMessageId": "original",
                                           "acceptanceChecks": [acceptance]})["goal"]
    goal_id = goal["goalId"]
    gateway.goal.record_acceptance(goal_id, scope, {"id": "accepted", "tool": acceptance["tool"], "arguments": {},
        "source": "authenticated_question_answer", "result": {**acceptance["result"], "resolution": "pass"}})
    evidence = [{"type": "message", "id": "original"}]
    graph = apply_handoff_edits(None, {"nodes": {
        goal_id: {"kind": "goal", "goalSourceId": "original", "text": "Change the label", "evidence": evidence},
        "label": {"kind": "decision", "userRequirement": True, "text": "Change the label", "evidence": evidence},
    }}, fold=False)
    with gateway.turns.runtime_planner.turn_scope.bind({}):
        binding = gateway.turns.runtime_planner.turn_scope.native_conversation_binding(scope["projectRoot"])
    state = gateway.runtime_sessions
    state.begin_native_turn(scope["sessionId"], binding=binding, turn_id="initial", message="Change the label")
    state.append_native_assistant(scope["sessionId"], binding=binding, message={
        "role": "assistant", "content": MODEL_HANDOFF_PREFIX + serialize_handoff_graph(graph),
    })
    ledger = gateway.goal.log_path.read_bytes()
    with TestClient(dashboard.app) as client:
        response = client.post(f"/api/app/agent/goals/{goal_id}", json={**scope, "status": "completed",
                                "uncoveredRequirementIds": []})
        assert response.status_code == 409 and "label" in response.text
        with pytest.raises(AgentGoalServiceError, match="uncovered requirements") as caught:
            gateway.goal.update_agent_goal_from_agent({**scope, "status": "complete", "reason": "Accepted."})
        assert caught.value.status_code == 409
        assert gateway.goal.log_path.read_bytes() == ledger
        assert gateway.goal.project_goals()[goal_id]["status"] == "active"

        previous_plan = apply_handoff_edits(graph, {"nodes": {
            "deliver-label": {"kind": "task", "todoId": "rename-label", "text": "Set the requested label", "evidence": evidence},
        }, "edges": [["label", "constrains", "deliver-label"]]}, fold=False)
        state.append_native_assistant(scope["sessionId"], binding=binding, message={
            "role": "assistant", "content": MODEL_HANDOFF_PREFIX + serialize_handoff_graph(previous_plan),
        })
        gateway.progress_writes.replace({**scope, "items": [{"id": "rename-label", "title": "Set the requested label"}]})
        gateway.progress_writes.replace({**scope, "items": [{"id": "review-list", "title": "Review the names in the list"}]})
        response = client.post(f"/api/app/agent/goals/{goal_id}", json={**scope, "status": "completed"})
        assert response.status_code == 409 and "label" in response.text
        assert gateway.goal.log_path.read_bytes() == ledger

        unrelated = gateway.goal.create_agent_goal({**scope, "title": "Other scope", "sourceMessageId": "separate",
                                                    "acceptanceChecks": [acceptance]})["goal"]
        response = client.post(f"/api/app/agent/goals/{unrelated['goalId']}", json={**scope, "status": "completed"})
        assert response.status_code == 200 and response.json()["goal"]["status"] == "completed"
