"""R9 on the supervised dispatch path, progress transactions and native history."""

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from backend.agent.todo_gate_hooks import after_tool_result, check_pre_write_pointer_gate
from backend.application.progress import ProgressWrites
from backend.common.values import utc_now_iso
from backend.tasks.progress import ProgressEvidence, ProgressTurn
from backend.tasks.todo_gates import project_lean_active_todo
from backend.tools.contracts import AgentGatewayError
from tests.test_native_context_compaction import Compactor, fixture, runtime_contexts
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, run
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _seed


POINTER = {"pointerId": "wardrobe:shrink_isolation",
           "pointerReadCall": {"tool": "vrcforge_read_text_file", "arguments": {"path": "guide.txt"}}}
AVATAR = "Avatar"
RENDERER = "Avatar/mesh"
CHANGE = {"rendererPath": RENDERER, "blendshapeName": "Fit", "targetWeight": 37.5}


def check(kind):
    return {"checkId": kind, "origin": "harness", "category": "visual_review", "summaryOneLine": kind,
            "avatarPath": AVATAR, "rendererPath": RENDERER, "requiredEvidenceKind": kind, "status": "open"}


def step(tool, ref, result, *, write=False):
    return {"tool": tool, "kind": "write" if write else "skill", "actionId": ref, "status": "done",
            "harnessObservedAt": utc_now_iso(), "outcome": {"status": "done" if write else "ok"},
            "result": {"ok": True, "avatarPath": AVATAR, **result}}


def apply(ref="write"):
    return step("vrcforge_apply_blendshapes", ref, {"appliedAdjustments": [CHANGE]}, write=True)


@pytest.mark.parametrize("bad_read", [
    {"vertexCount": 720, "bakedBounds": {"size": [1, 1, 1]}},
    {"boneRegion": "forearm_left", "regionMeasuredVertexCount": 0},
    {"boneRegion": "forearm_right"},
])
def test_generic_deformation_completion_requires_points_on_the_requested_region(progress, bad_read):
    domain, _, _ = progress
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    args = {"gameObjectPath": RENDERER, "boneRegion": "forearm_left"}
    domain.update("a", {**SCOPE, "completionChecks": [{"tool": tool, "arguments": args}]}, ProgressEvidence())
    metrics = {"ok": True, "regionVertexCount": 24, "regionFiniteVertexCount": 24, "regionMeasuredVertexCount": 23,
               "collapsedVertexRatio": 0, "bakedToRestScaleRatio": 1}
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [
        {"id": "unusable", "tool": tool, "arguments": args, "result": {**metrics, **bad_read}},
    ])
    assert not domain.find("a", SCOPE)["completionEvidence"]
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [
        {"id": "measured", "tool": tool, "arguments": args, "result": {**metrics, "boneRegion": "forearm_left"}},
    ])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "measured"}


def test_regional_readback_states_how_many_points_were_checked(monkeypatch):
    from backend.unity import skinning
    from vrchat_blendshape_agent import McpResult

    facts = {"boneRegion": "forearm_left", "regionVertexCount": 24, "regionFiniteVertexCount": 24,
             "regionMeasuredVertexCount": 23, "collapsedVertexRatio": 0, "bakedToRestScaleRatio": 1}
    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda _: None)
    monkeypatch.setattr(skinning, "invoke_unity_mcp", lambda *args, **kwargs: McpResult(
        exit_code=0, stdout="", stderr="", payload={"data": facts}))
    receipt = skinning.inspect_skinned_mesh_deformation_sync(
        {"projectPath": SCOPE["projectRoot"], "gameObjectPath": RENDERER, "boneRegion": "forearm_left"})
    assert receipt["regionMeasurementSummary"] == "forearm_left 实测 23 个点，未发现异常"


def read(ref="scan", **result):
    return step("vrcforge_scan_blendshapes", ref, {
        "blendshapes": [{**CHANGE, "currentWeight": CHANGE["targetWeight"]}], **result,
    })


def capture(ref="capture", scope="avatar", **result):
    return step("vrcforge_capture_screenshot", ref, {
        "captureId": ref, "captureScope": scope, "readbackVerified": True, **result,
    }, write=True)


def test_native_dispatch_denies_write_before_approval_and_matches_exact_read(tmp_path):
    write_args = {"projectRoot": str(tmp_path / "UnityProject"), "value": "x"}
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        call("explore", "vrcforge_read_text_file", {"path": "other.txt"}),
        call("other-slice", "vrcforge_read_text_file", {"path": "guide.txt", "offset": 32}),
        call("premature", "fixture_write", write_args),
        call("pointer", "vrcforge_read_text_file", {"path": "guide.txt"}),
        call("admitted", "fixture_write", write_args),
    ])
    gateway.register_tool("vrcforge_read_text_file", "When to use: read the fixture. When NOT to use: write.",
                          "plan/preview", lambda params: {"ok": True, "text": params["path"]}, write=False)
    _set_mode(gateway, "approval")
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path / "UnityProject")}
    gateway.progress_writes.replace({**scope, "items": [{"id": "a", "title": "Apply fit", "status": "in_progress"}]})
    gateway.progress.update("a", scope, ProgressEvidence(), harness=POINTER)
    result = run(gateway, tmp_path, projectRoot=scope["projectRoot"], message="Write the fixture", maxAgenticTurns=7)

    denied, admitted = [item for item in result["steps"] if item["tool"] == "fixture_write"]
    assert denied["result"]["toolRoutingStarted"] is False
    assert denied["outcome"]["mutationStarted"] is False
    assert not any(item.get("approvalId") for item in [denied["result"], denied["outcome"]])
    assert denied["outcome"]["summary"].splitlines()[0].endswith('vrcforge_read_text_file({"path":"guide.txt"})')
    assert "todo_pointer_read_required" in str(model.requests[3]["messages"])
    assert [item["tool"] for item in result["steps"] if item["status"] == "executed"].count("vrcforge_read_text_file") == 3
    assert gateway.progress.find("a", scope)["readEpoch"] == 0
    assert admitted["outcome"]["status"] == "awaiting_approval"
    assert len(gateway.approval_transactions.list_approvals()) == 1
    assert not invoked


@pytest.fixture
def progress(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "a", "title": "Verify fit", "status": "in_progress"}])
    stored = []
    owner = ProgressWrites(domain, domain._lock, lambda *args, **kwargs: iter(stored),
                           lambda _: [], lambda *_: {}, lambda *_: None, lambda *_: {}, None)
    return domain, owner, stored


def attach(domain, *kinds):
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [check(kind) for kind in kinds]})


def attempt(domain, owner, steps, *, replace=False, epoch=0):
    token = domain.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, tuple(steps), epoch))
    try:
        if replace:
            return owner.replace({**SCOPE, "items": [{"id": "a", "title": "Verify fit", "status": "completed"}]})["items"][0]
        return owner.update("a", {**SCOPE, "status": "completed"})["progress"]
    finally:
        domain.turn.reset(token)


@pytest.mark.parametrize("replace", [False, True])
def test_completion_requires_independent_target_read_and_unrefuted_local_capture(progress, replace):
    domain, owner, _ = progress
    attach(domain, "post_write_readback", "region_closeup_capture")
    existing = domain.find("a", SCOPE)
    write = apply()
    with pytest.raises(AgentGatewayError, match=r"Missing TODO evidence: .*post_write_readback.*region_closeup_capture"):
        attempt(domain, owner, [write], replace=replace)
    scan, full = read(), capture("full", cameraMode="framed")
    with pytest.raises(AgentGatewayError, match="region_closeup_capture"):
        attempt(domain, owner, [write, scan, full], replace=replace)
    assert domain.find("a", SCOPE) == existing
    close = capture("close", capture={"cameraMode": "free"},
                    cameraEvidence={"position": [1, 2, 3], "target": [0, 2, 3], "targetPath": AVATAR})
    item = attempt(domain, owner, [write, scan, close], replace=replace, epoch=2)
    assert item["status"] == "completed"
    assert [(row["evidenceRef"], row["verifiedAtEpoch"]) for row in item["harnessChecks"]] == [("scan", 2), ("close", 2)]


def test_rejects_prior_read_wrong_target_and_old_or_user_rejected_captures(progress):
    domain, owner, _ = progress
    attach(domain, "post_write_readback", "region_closeup_capture")
    old = read("old")
    wrong = read("wrong", avatarPath="OtherAvatar")
    write = apply()
    domain.journal.append(domain.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "rejectedVisualActionIds": ["rejected-action"],
    })
    rejected = capture("vetoed", framingKind="region_closeup")
    rejected["actionId"] = "rejected-action"
    with pytest.raises(AgentGatewayError, match=r"post_write_readback.*region_closeup_capture"):
        attempt(domain, owner, [old, write, wrong, rejected])
    close = capture("new", framingKind="region_closeup")
    new_write = apply("next-write")
    with pytest.raises(AgentGatewayError, match="region_closeup_capture"):
        attempt(domain, owner, [old, write, rejected, close, new_write, read()])


def test_persisted_sibling_evidence_is_scoped_and_requires_actual_diagnostic_rows(progress):
    domain, owner, stored = progress
    attach(domain, "sibling_and_driver_check")
    write, plain = apply(), read()
    stored.append({**SCOPE, "steps": [write, plain]})
    sibling = read("sibling", otherActiveBlendshapes=[])
    stored.append({**SCOPE, "projectRoot": "different-project", "steps": [sibling]})
    with pytest.raises(AgentGatewayError, match="sibling_and_driver_check"):
        attempt(domain, owner, [])
    stored.append({**SCOPE, "steps": [sibling]})
    assert attempt(domain, owner, [])["harnessChecks"][0]["evidenceRef"] == "sibling"


def test_failed_mutation_prevents_reusing_previous_readback(progress):
    domain, owner, _ = progress
    attach(domain, "post_write_readback")
    write, scan = apply(), read()
    failed = apply("partial")
    failed["outcome"] = {"status": "failed", "mutationStarted": True}
    with pytest.raises(AgentGatewayError, match="post_write_readback"):
        attempt(domain, owner, [write, scan, failed])


def test_user_veto_reopens_verified_harness_capture(progress):
    domain, owner, _ = progress
    attach(domain, "region_closeup_capture")
    write, close = apply(), capture("original", framingKind="region_closeup", focusRendererPath=RENDERER)
    assert attempt(domain, owner, [write, close])["status"] == "completed"
    assert domain.reopen_visual_feedback({**SCOPE, "questionId": "review", "resolution": "fail",
                                         "reviewedVisualReceiptIds": ["original"]})
    reopened = domain.find("a", SCOPE)
    assert reopened["status"] == "in_progress"
    assert reopened["harnessChecks"] == [check("region_closeup_capture")]
    with pytest.raises(AgentGatewayError, match="region_closeup_capture"):
        attempt(domain, owner, [write, close])


def test_wardrobe_requires_observed_switch_and_return(progress):
    domain, owner, _ = progress
    attach(domain, "wardrobe_roundtrip_readback")
    write = apply()

    def change(ref, before, after):
        return step("vrcforge_gesture_manager_set_parameter", ref, {
            "parameterName": "Outfit", "managerPath": "manager", "beforeValue": before,
            "afterValue": after, "readbackVerified": True,
        }, write=True)

    switched, away, returned, back = change("switch", 2, 3), capture("away"), change("return", 3, 2), capture("back")
    with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
        attempt(domain, owner, [write, switched, returned, back])
    assert attempt(domain, owner, [write, switched, away, returned, back])["harnessChecks"][0]["evidenceRef"] == "back"


@pytest.mark.parametrize("effect,reads", [
    (("active", f"{AVATAR}/Stocking", "activeSelf"),
     [[("vrcforge_get_gameobject", {"gameObjectPath": f"{AVATAR}/Stocking", "activeSelf": True})],
      [("vrcforge_get_gameobject", {"gameObjectPath": f"{AVATAR}/Stocking", "activeSelf": False})],
      [("vrcforge_get_gameobject", {"gameObjectPath": f"{AVATAR}/Stocking", "activeSelf": True})]]),
    (("blendshape", RENDERER, "Foot_heel"),
     [[("vrcforge_scan_blendshapes", {"selectedAvatar": AVATAR, "blendshapes": [{"rendererPath": RENDERER, "name": "Foot_heel", "currentWeight": 100}]}),
       ("vrcforge_get_gameobject", {"gameObjectPath": RENDERER, "activeSelf": True})],
      [("vrcforge_scan_blendshapes", {"selectedAvatar": AVATAR, "blendshapes": [{"rendererPath": RENDERER, "name": "Foot_heel", "currentWeight": 100}]}),
       ("vrcforge_get_gameobject", {"gameObjectPath": RENDERER, "activeSelf": False})],
      [("vrcforge_scan_blendshapes", {"selectedAvatar": AVATAR, "blendshapes": [{"rendererPath": RENDERER, "name": "Foot_heel", "currentWeight": 100}]}),
       ("vrcforge_get_gameobject", {"gameObjectPath": RENDERER, "activeSelf": True})]]),
])
def test_wardrobe_effect_roundtrip_requires_live_target_away_and_return_reads(progress, effect, reads):
    domain, owner, _ = progress
    item = check("wardrobe_roundtrip_readback")
    item.pop("rendererPath", None)
    item.update(wardrobeParameter="Clothes", wardrobeDefault=0,
                wardrobeEffects=[{"key": list(effect), "value": True if effect[0] == "active" else 100}])
    domain.update("a", SCOPE, ProgressEvidence(), harness={"harnessChecks": [item]})

    def change(ref, before, after):
        return step("vrcforge_gesture_manager_set_parameter", ref, {
            "parameterName": "Clothes", "managerPath": "manager", "beforeValue": before,
            "afterValue": after, "readbackVerified": True,
        }, write=True)

    if effect[0] == "active":
        write = step("vrcforge_write_animation_curve", "fx-write", {
            "verified": True, "persistedReadback": True, "bindingPath": "Stocking",
            "componentType": "GameObject", "propertyName": "m_IsActive",
        }, write=True)
        write["result"].pop("avatarPath", None)
        write["arguments"] = {"animatorRootPath": AVATAR, "bindingPath": "Stocking"}
    else:
        write = step("vrcforge_apply_blendshapes", "shape-write", {
            "appliedAdjustments": [{"rendererPath": RENDERER, "blendshapeName": "Foot_heel", "targetWeight": 100}]
        }, write=True)
    transitions = [change("enter", 0, 3), change("leave", 3, 1), change("return", 1, 3)]
    evidence = []
    for index, group in enumerate(reads):
        evidence.append([step(tool, f"effect-{index}-{row}", result) for row, (tool, result) in enumerate(group)])
    relative = effect[1].removeprefix(AVATAR + "/")
    scan = step("vrcforge_scan_wardrobe", "wardrobe", {"wardrobes": [{
        "parameterName": "Clothes", "parameterDefault": 0,
        "outfits": [{"value": 3, "onObjects": [relative]}, {"value": 1, "offObjects": [relative]}],
    }]})
    sequence = [write, scan, transitions[0], *evidence[0], transitions[1], *evidence[1], transitions[2], *evidence[2]]
    # The journal orders observations by capture time, including across turn boundaries.
    from datetime import datetime, timedelta, timezone
    from copy import deepcopy
    start = datetime.now(timezone.utc)
    for i, record in enumerate(sequence):
        record["harnessObservedAt"] = (start + timedelta(milliseconds=i)).isoformat()
        if record["tool"] == "vrcforge_get_gameobject":
            record["result"].pop("avatarPath")
            record["result"]["activeInHierarchy"] = record["result"]["activeSelf"]
        if record["tool"] == "vrcforge_scan_blendshapes":
            record["result"].pop("avatarPath")
            record["result"]["selectedAvatar"] = {"avatarPath": AVATAR}
    wrong = deepcopy(sequence)
    wrong[-1]["result"]["activeInHierarchy"] = False
    wrong_target = deepcopy(sequence)
    wrong_target[1]["result"]["wardrobes"][0]["outfits"][0]["value"] = 2
    for incomplete in (sequence[:-len(evidence[2])], [write, *sequence[2:]], wrong, wrong_target):
        with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
            attempt(domain, owner, incomplete)
    assert attempt(domain, owner, sequence)["harnessChecks"][0]["evidenceRef"] == evidence[2][-1]["actionId"]


@pytest.mark.parametrize("arguments", [
    {"projectPath": "D:/Project", "animatorRootPath": AVATAR, "clipPath": "Assets/Clothes.anim", "action": "set_curve",
     "curves": [{"bindingPath": "Stocking", "componentType": "GameObject", "propertyName": "m_IsActive",
                 "constantFloat": 1}]},
    {"projectPath": "D:/Project", "animatorRootPath": AVATAR, "action": "set_curve",
     "curveSets": [[{"bindingPaths": ["Stocking"], "componentType": "GameObject",
                      "properties": [{"propertyName": "m_IsActive", "constantFloat": 1}]}]],
     "clips": [{"clipPath": "Assets/Clothes.anim", "curveSet": 0}]},
])
def test_attach_write_checks_adds_wardrobe_effects_for_direct_fx_curves(progress, arguments):
    from backend.agent.todo_gate_hooks import attach_write_checks

    domain, _, _ = progress
    steps = [{"tool": "vrcforge_scan_wardrobe", "status": "executed", "harnessArguments": {"avatarPath": AVATAR},
              "result": {"ok": True, "avatarPath": AVATAR, "parameterName": "Clothes", "wardrobeDefaultValue": 0,
                         "wardrobes": [{"parameterName": "Clothes", "outfits": [{"value": 0}, {"value": 3}]}]}}]
    if "curveSets" in arguments:
        readback = {"clips": [{"clipPath": "Assets/Clothes.anim", "curves": [{
            "bindingPath": "Stocking", "componentType": "GameObject", "propertyName": "m_IsActive",
            "curve": {"keys": [{"time": 0, "value": 1}]},
        }]}]}
        result = {"ok": True, "verified": True, "persistedReadback": True, "readback": readback}
    else:
        result = {"ok": True, "verified": True, "persistedReadback": True, "bindingPath": "Stocking",
                  "componentType": "GameObject", "propertyName": "m_IsActive",
                  "readback": {"curve": {"keys": [{"time": 0, "value": 1}]}}}
    receipt = {"kind": "write", "tool": "vrcforge_write_animation_curve", "arguments": arguments, "result": result}
    attach_write_checks(domain, SCOPE["sessionId"], SCOPE["projectRoot"], receipt, steps)
    checks = domain.find("a", SCOPE)["harnessChecks"]
    wardrobe_checks = [row for row in checks if row["requiredEvidenceKind"] == "wardrobe_roundtrip_readback"]
    assert len(wardrobe_checks) == 1
    assert wardrobe_checks[0]["wardrobeEffects"] == [
        {"key": ["active", f"{AVATAR}/Stocking", "activeSelf"], "value": True}
    ]


def test_native_compaction_ticks_only_after_atomic_replace_and_preserves_completed_evidence(tmp_path):
    store = NativeHistoryStore(tmp_path)
    state, planner, model, turn = fixture(Compactor(), store=store, limit=500_000)
    todo = [
        {"progressId": "done", "title": "Verified", "status": "completed",
         "harnessChecks": [{**check("post_write_readback"), "status": "verified", "evidenceRef": "scan-1", "verifiedAtEpoch": 0}]},
        {"progressId": "active", "title": "Next", "status": "in_progress", **POINTER, "readEpoch": 0},
    ]
    assert turn.compaction_epoch() == 0
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "active", "title": "Next", "status": "in_progress"}])
    domain.update("active", SCOPE, ProgressEvidence(), harness={**POINTER, "readEpoch": 0})
    scope = SCOPE["sessionId"], SCOPE["projectRoot"]
    assert check_pre_write_pointer_gate(domain, turn, *scope, "write", None) is None
    before = project_lean_active_todo(todo)
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, {"activeTodo": todo}, native_turn=turn)
        request = model.requests[-1]
        updated, _ = planner.native_compaction.compact(request, turn, force=True)
        assert turn.compaction.get("applied"), turn.compaction
        assert turn.compaction_epoch() == 1
        assert runtime_contexts(updated, "activeTodo")[-1] == [before[0], {**before[1], "pointerStale": True}]
        assert check_pre_write_pointer_gate(domain, turn, *scope, "write", None)["result"]["pointerReadCall"] == POINTER["pointerReadCall"]
        read_tool = POINTER["pointerReadCall"]["tool"]
        args = POINTER["pointerReadCall"]["arguments"]
        pointer_read = step(read_tool, "read-pointer", {"text": "Guidance"})
        receipt = {"id": "read-pointer", "tool": read_tool, "kind": "skill", "arguments": args,
                   "result": pointer_read["result"], "outcome": pointer_read["outcome"]}
        after_tool_result(domain, turn, *scope, pointer_read, receipt, args, utc_now_iso(), domain.scoped_todos(*scope),
                          requested_arguments=args)
        assert domain.find("active", SCOPE)["readEpoch"] == 1
        assert check_pre_write_pointer_gate(domain, turn, *scope, "write", None) is None
        unchanged = turn.snapshot()
        planner.native_compaction.compact(updated, turn, force=True, expected_snapshot={**unchanged, "turnId": "raced"})
        assert turn.snapshot() == unchanged
    reloaded = AgentRuntimeSessionState(AgentRuntimeSessionStatePorts(state.shared_state_lock, NativeHistoryStore(tmp_path)))
    assert reloaded.native_compaction_epoch("s", binding="b") == 1
    assert todo[0]["harnessChecks"][0]["verifiedAtEpoch"] == 0
