"""Mechanism warnings and receipt-backed verification use the normal model and TODO paths."""

import pytest

from agent_progress_evidence import accepted_receipt
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX
from backend.agent.todo_gate_hooks import after_tool_result, check_pre_write_pointer_gate
from backend.tasks.todo_pointer import todo_pointer_read_call
from backend.agent.turns import TurnEngine
from backend.context.engram_graph import resolve_warning_slice
from backend.context.knowledge import KnowledgeContext, fresh_knowledge_steps
from backend.tasks.todo_gates import project_lean_active_todo
from backend.tools.contracts import AgentGatewayError
from backend.unity.blendshape_diagnostics import build_filtered_scan_diagnostics
from tests.test_native_context_compaction import Compactor, fixture, plan, runtime_contexts
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway
from tests.test_native_runtime_state_prefix import wire

from tests.test_todo_dual_gates_and_epoch import AVATAR, attempt, capture, progress, step
from tests.test_todo_lean_and_readonly import SCOPE, _seed


@pytest.mark.parametrize(("entity", "mechanism"), [
    ("胸型", "body_morph_exclusive_group"),
    ("貫通防止", "blendshape_shrink"),
    ("ModularAvatarShapeChanger", "ma_shape_changer"),
    ("RemoveMeshByBlendShape", "aao_mesh_removal"),
    ("MotionTime", "fx_blendshape_driver"),
    ("まばたき", "eye_look_and_viseme_protected"),
    ("Sleeve", "occluded_body_verification"),
    ("着せ替え", "multi_wardrobe_isolation"),
])
def test_warning_slice_prioritizes_direct_multilingual_mechanisms(entity, mechanism):
    cards = resolve_warning_slice([entity])
    assert cards[0]["mechanismId"] == mechanism
    assert len(cards) <= 3
    assert all(card["warning"].startswith("惯例提示，以现场实测与组件扫描为准") for card in cards)


def _knowledge(intent, steps=(), *, investigation=(), clues=(), prior=None):
    service = KnowledgeContext(lambda: (), historical_records=lambda: clues)
    return TurnEngine._runtime_related_knowledge(
        None, service, intent, investigation, steps, prior or {}, None,
    )[0]


def _warning_cards(view):
    return {row["mechanismId"]: row["warning"] for row in view["mechanismWarnings"]}


def test_occlusion_warning_reaches_live_native_tail_without_splitting_receipts():
    method = {"kind": "diagnostic_method", "memoryId": "method", "revision": "1",
              "condition": "unexpected interpolation", "check": "sample during the transition",
              "distinguishingObservation": "compare before and after", "sourceExperienceRefs": ["case"]}
    component = step("vrcforge_inspect_scene_object", "component", {
        "components": [{"type": "nadena.dev.modular_avatar.core.ModularAvatarShapeChanger"}],
    })
    view = _knowledge("手臂仍有问题", [component], investigation=[
        {"currentQuestion": "What changed?", "lastAttempt": {"effect": "unexpected interpolation"}},
    ], clues=[method])
    assert view["historicalClues"][0]["details"]["distinguishingObservation"] == method["distinguishingObservation"]

    warnings_only = _knowledge("手臂没了", [component])
    warnings = _warning_cards(warnings_only)
    assert "SetActive(false)" in warnings["ma_shape_changer"]
    assert "父物体会解除该驱动" in warnings["ma_shape_changer"]
    assert "全身远景" in warnings["occluded_body_verification"]
    state, planner, model, turn = fixture(prior=False, limit=500_000)
    plan(planner, turn)
    previous = wire(model.requests[-1])
    state.append_native_assistant("s", binding="b", message={"role": "assistant", "content": None,
        "tool_calls": [{"id": "component", "type": "function", "function": {"name": "read", "arguments": "{}"}}]})
    state.settle_native_call("s", binding="b", call_id="component", content='{"status":"ok"}')
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, {"relatedContext": warnings_only}, native_turn=turn)
    sent = wire(model.requests[-1])
    assert sent[:len(previous)] == previous
    assert [row["type"] for row in sent[-3:-1]] == ["function_call", "function_call_output"]
    assert sent[-1]["content"].startswith(NATIVE_RUNTIME_CONTEXT_PREFIX)
    assert runtime_contexts(model.requests[-1], "relatedContext")[-1]["mechanismWarnings"] == warnings_only["mechanismWarnings"]
    plan(planner, turn)
    assert all("mechanismWarnings" not in row for row in runtime_contexts(model.requests[-1], "relatedContext"))
    assert "mechanismWarnings" not in _knowledge("Inspect the file list", prior=warnings_only)


def _record(domain, issued, *, turn=None, arguments=None, steps=()):
    args = arguments or {}
    scope = SCOPE["sessionId"], SCOPE["projectRoot"]
    receipt = accepted_receipt(issued["tool"], issued["kind"], issued["actionId"], args,
                               issued["result"], issued["outcome"], status=issued["status"])
    after_tool_result(domain, turn, *scope, issued, receipt, args, issued["harnessObservedAt"],
                      domain.scoped_todos(*scope), requested_arguments=args, steps=steps)


def test_repeated_user_objection_never_mounts_guessed_checks(tmp_path):
    tool = "vrcforge_read_text_file"
    scope = {"sessionId": "repeat", "projectRoot": str(tmp_path)}
    boundaries = []

    def observe(_request):
        [todo] = gateway.progress.scoped_todos(*scope.values())
        boundaries.append({check["observedAfter"] for check in todo.get("harnessChecks", ())})

    def after_first(request):
        observe(request)
        return call("first", tool, {"path": "first"})

    def after_second(request):
        observe(request)
        return call("unchanged", tool, {"path": "unchanged"})

    def after_unchanged(request):
        observe(request)
        return finish(request)

    gateway, _, _ = setup_gateway(tmp_path, [after_first, after_second, after_unchanged])
    gateway.progress_writes.replace({**scope, "items": [
        {"id": "a", "title": "Verify arm fit", "status": "in_progress"},
    ]})

    def inspect(arguments):
        which = arguments["path"]
        submitted = gateway.turns.steering.submit_runtime_steer({
            **scope, "targetClientTurnId": "review-turn", "clientTurnId": "repeat-input", "message": "手臂没了",
        })
        assert submitted["accepted"] and bool(submitted.get("deduped")) == (which == "unchanged"), submitted
        return {"ok": True, "text": which}

    gateway.register_tool(tool, "When to use: read the fixture. When NOT to use: write.", "plan/preview", inspect, write=False)
    result = run(gateway, tmp_path, **scope, clientTurnId="review-turn", message="手臂没了", maxAgenticTurns=6)
    assert boundaries == [set(), set(), set()]
    assert result["consumedSteerInputIds"] == ["repeat-input"]


def test_approval_continuation_projects_the_new_write_receipt(tmp_path):
    tool = "vrcforge_apply_blendshapes"
    project = tmp_path / "UnityProject"
    actual_shape = "Bust_Broad"
    requested_shape = "BeforeApproval"
    change = {"rendererPath": "Avatar/Body", "blendshapeName": actual_shape, "targetWeight": 38}
    calls = []
    gateway, model, _ = _write_gateway_for_mode(tmp_path, [
        call("applied", tool, {"projectRoot": str(project), "blendshapeName": requested_shape}), finish,
    ])
    _set_mode(gateway, "approval")

    def write(arguments):
        calls.append(arguments["blendshapeName"])
        return {"ok": True, "status": "done", "committed": True, "persistedReadback": True,
                "avatarPath": "Avatar", "appliedAdjustments": [change]}

    gateway.register_tool(tool, "When to use: write the fixture. When NOT to use: read.", "write/fixture", write, write=True)
    gateway.approval_transactions.register_write_handler(tool, "Write the fixture.", "medium", write,
                                                        pre_write_checkpoint_required=False)
    first = run(gateway, tmp_path, projectRoot=str(project), message="Perform the approved fixture write.")
    approval_id = first["approval_id"]
    assert approval_id and not calls
    gateway.approval_transactions.approve(approval_id)
    execution = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
    resumed = gateway.continuations.resume_runtime_task_after_approval(execution["approval"], execution)
    assert resumed and resumed["resumedApprovalId"] == approval_id
    assert calls == [requested_shape]
    related = runtime_contexts(model.requests[-1], "relatedContext")[-1]
    assert "body_morph_exclusive_group" in _warning_cards(related)
    observed = {ref["value"] for ref in related["objects"] if ref["kind"] == "blendshapeName" and "source" not in ref}
    assert observed == {actual_shape}


def test_active_engram_warning_and_scoped_todo_survive_native_compaction(progress):
    domain, _, _ = progress
    warnings = _knowledge("手臂没了")
    compactor = Compactor()
    _, planner, model, turn = fixture(compactor)
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, {"relatedContext": warnings,
            "activeTodo": domain.scoped_todos(SCOPE["sessionId"], SCOPE["projectRoot"])}, native_turn=turn)
    assert len(compactor.calls) == 1 and turn.compaction["applied"] is True
    [delivered] = [view["mechanismWarnings"] for view in runtime_contexts(model.requests[-1], "relatedContext")
                   if "mechanismWarnings" in view]
    assert delivered == warnings["mechanismWarnings"]
    [item] = runtime_contexts(model.requests[-1], "activeTodo")[-1]
    assert item["progressId"] == "a"
    assert item["harnessChecks"] == []
    plan(planner, turn)
    assert not any("mechanismWarnings" in view for view in runtime_contexts(model.requests[-1], "relatedContext"))


def test_wardrobe_automatic_pointer_survives_compaction_and_requires_re_read(progress, monkeypatch):
    domain, owner, _ = progress
    skeleton = step("vrcforge_create_wardrobe", "create-wardrobe", {}, write=True)
    _record(domain, skeleton)
    assert not domain.find("a", SCOPE).get("pointerReadCall")
    wardrobe = step("vrcforge_add_wardrobe_outfit", "bind-outfit", {
        "parameterName": "Outfit", "wardrobeDefaultValue": 2,
    }, write=True)
    _record(domain, wardrobe)
    scope = SCOPE["sessionId"], SCOPE["projectRoot"]
    item = domain.find("a", SCOPE)
    assert "pointerReadCall" not in item
    call = todo_pointer_read_call(item)
    assert call == {"tool": "vrcforge_scan_wardrobe", "arguments": {"avatarPath": AVATAR}}
    warnings = _warning_cards(_knowledge("", [wardrobe]))
    assert all(term in warnings["multi_wardrobe_isolation"] for term in ("checkpoint", "时间线回退", "空间隔离", "FX Clip"))
    assert all(term in warnings["multi_wardrobe_isolation"] for term in ("核心通过后", "只提示"))
    assert all(term in warnings["fx_blendshape_driver"] for term in ("matchAvatarWriteDefaults", "禁止引入混用", "WD Off", "WD On"))
    with pytest.raises(AgentGatewayError, match="omits TODOs with open harnessChecks"):
        owner.replace({**SCOPE, "items": [{"id": "unrelated", "title": "Other work"}]})

    def change(ref, before, after, parameter="Outfit"):
        return step("vrcforge_gesture_manager_set_parameter", ref, {
            "parameterName": parameter, "managerPath": "manager", "beforeValue": before,
            "afterValue": after, "readbackVerified": True,
        }, write=True)

    away, switched = change("change", 2, 4), capture("switched")
    returned, restored = change("return", 4, 2), capture("restored")
    with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
        attempt(domain, owner, [wardrobe, away, returned, restored])
    with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
        attempt(domain, owner, [wardrobe, change("other-change", 2, 4, "Other"), switched,
                                change("other-return", 4, 2, "Other"), restored])
    with pytest.raises(AgentGatewayError, match="wardrobe_roundtrip_readback"):
        attempt(domain, owner, [wardrobe, change("skip-default", 4, 5), switched,
                                change("restore-other", 5, 4), restored])
    complete = attempt(domain, owner, [wardrobe, away, switched, returned, restored])
    owner.replace({**SCOPE, "items": [
        {"id": "a", "title": "Verify fit", "status": "completed"},
        {"id": "next", "title": "Configure another outfit", "status": "in_progress"},
    ]})
    observed = {"wardrobes": [{"parameterName": "Outfit", "parameterDefault": 2,
                               "outfits": [{"value": 2}, {"value": 4}]}]}
    scan = {**step(call["tool"], "observe-multiple-outfits", observed), "status": "executed"}
    second = step("vrcforge_apply_blendshapes", "shrink", {"appliedAdjustments": [{
        "rendererPath": AVATAR + "/Body", "blendshapeName": "Shrink_Waist", "targetWeight": 23.5,
    }]}, write=True)
    _record(domain, second, steps=[scan, second])
    _, planner, model, turn = fixture(Compactor(), limit=500_000)

    def gate(avatar):
        return check_pre_write_pointer_gate(domain, turn, *scope, "write", None, tool=second["tool"],
                                            arguments={"avatarPath": avatar})

    _record(domain, step(call["tool"], "read-before", observed), turn=turn, arguments=call["arguments"])
    assert gate(AVATAR) is None
    with planner.turn_scope.bind({}):
        planner.plan_agent_turn("Continue checking", {}, {"activeTodo": domain.scoped_todos(*scope)}, native_turn=turn)
        compacted, _ = planner.native_compaction.compact(model.requests[-1], turn, force=True)
    assert turn.compaction_epoch() == 1
    done, active = runtime_contexts(compacted, "activeTodo")[-1]
    assert done == project_lean_active_todo([complete])[0]
    assert active["pointerStale"] is True
    mismatch = gate("OtherAvatar")
    assert mismatch["result"]["code"] == "todo_avatar_target_mismatch"
    assert mismatch["result"]["writeAvatarPath"] == "OtherAvatar"
    assert mismatch["result"]["todoAvatarPath"] == AVATAR
    denied = gate(AVATAR)
    assert denied["result"]["pointerReadCall"] == call
    assert denied["outcome"]["mutationStarted"] is False
    _record(domain, step(call["tool"], "read-after", observed), turn=turn, arguments=call["arguments"])
    assert gate(AVATAR) is None


def test_wardrobe_pointer_follows_replacement_verified_on_the_same_todo(progress, monkeypatch):
    from types import SimpleNamespace

    from backend.agent.todo_gate_hooks import attach_pointer_warning, pre_write_pointer_decision
    from backend.tasks.progress import ProgressEvidence

    domain, _, _ = progress
    wardrobe = step("vrcforge_add_wardrobe_outfit", "old-outfit", {
        "parameterName": "Outfit", "wardrobeDefaultValue": 2,
    }, write=True)
    _record(domain, wardrobe)
    turn = SimpleNamespace(compaction_epoch=lambda: 1)
    scope = SCOPE["sessionId"], SCOPE["projectRoot"]
    replacement = AVATAR + "-Tracked"
    domain.update("a", {**SCOPE, "investigation": {"targetRefs": [replacement + "/Body", "window reference"]}},
                  ProgressEvidence())
    write = {"avatar": replacement}
    blocked, warning = pre_write_pointer_decision(domain, turn, *scope, "write", None,
        tool="vrcforge_apply_blendshapes", arguments=write, full_permission=True)
    assert blocked is None
    assert (warning["writeAvatarPath"], warning["todoAvatarPath"]) == (replacement, AVATAR)
    payload, loop_step = {"outcome": {"status": "done", "summary": "Readback verified."}}, {}
    attach_pointer_warning(payload, loop_step, warning)
    assert payload["outcome"]["status"] == "done"
    assert payload["outcome"]["data"]["todoTargetWarning"] == warning
    assert replacement in payload["outcome"]["summary"]
    assert AVATAR in payload["outcome"]["summary"]

    args = {"avatarPath": replacement, "projectPath": SCOPE["projectRoot"]}
    readback = step("vrcforge_scan_wardrobe", "replacement-read", {"avatarPath": replacement})
    _record(domain, readback, turn=turn, arguments={**args, "projectPath": "D:/Other"})
    assert todo_pointer_read_call(domain.find("a", SCOPE))["arguments"] == {"avatarPath": AVATAR}
    _record(domain, readback, turn=turn, arguments=args)
    current = domain.find("a", SCOPE)
    assert current["readEpoch"] == 1
    assert current["investigation"]["avatarPath"] == replacement
    assert "pointerReadCall" not in current
    assert len(domain.scoped_todos(*scope)) == 1
    domain.update("a", {**SCOPE, "investigation": {"observed": "Correct Avatar readback."}}, ProgressEvidence())
    assert domain.find("a", SCOPE)["investigation"]["avatarPath"] == replacement
    for key in ("avatarPath", "avatar_path", "avatar"):
        assert check_pre_write_pointer_gate(domain, turn, *scope, "write", None,
            tool="vrcforge_apply_blendshapes", arguments={key: replacement}) is None
    older_readback = step("vrcforge_scan_wardrobe", "historical-read", {"avatarPath": AVATAR})
    _record(domain, older_readback, turn=turn, arguments={"avatarPath": AVATAR})
    assert todo_pointer_read_call(domain.find("a", SCOPE))["arguments"] == {"avatarPath": replacement}
    domain.update("a", {**SCOPE, "investigation": {"avatarPath": AVATAR}}, ProgressEvidence())
    assert check_pre_write_pointer_gate(domain, turn, *scope, "write", None,
        tool="vrcforge_apply_blendshapes", arguments={"avatarPath": AVATAR})["status"] == "not_executed"


def test_readback_attaches_to_active_write_target_regardless_of_todo_title(progress):
    domain, owner, _ = progress
    _seed(domain, [{"id": "a", "title": "Adjust fit", "status": "in_progress"},
                   {"id": "verify", "title": "验证成品", "status": "pending"}])
    write = step("vrcforge_apply_blendshapes", "write", {"appliedAdjustments": [
        {"rendererPath": AVATAR + "/Bodice", "blendshapeName": "Bust_Broad", "targetWeight": 33.5},
    ]}, write=True)
    _record(domain, {**write, "outcome": {"status": "awaiting_approval"}})
    assert not domain.find("a", SCOPE).get("harnessChecks")
    _record(domain, write)
    [bound] = domain.find("a", SCOPE)["harnessChecks"]
    assert (bound["requiredEvidenceKind"], bound["rendererPath"], bound["writeRef"]) == (
        "post_write_readback", AVATAR + "/Bodice", "write")
    assert "region" not in bound and not domain.find("verify", SCOPE).get("harnessChecks")
    assert {"body_morph_exclusive_group", "fx_blendshape_driver"} <= _warning_cards(_knowledge("", [write])).keys()
    resumed = {**write, "historical": True}
    assert "mechanismWarnings" not in _knowledge("", [resumed])
    assert "body_morph_exclusive_group" in _warning_cards(_knowledge("", fresh_knowledge_steps([resumed], "write")))
    scan = step("vrcforge_scan_blendshapes", "scan", {"blendshapes": [
        {"rendererPath": AVATAR + "/Bodice", "name": "Bust_Broad", "currentWeight": 33.5}]})
    with pytest.raises(AgentGatewayError, match="post_write_readback"):
        attempt(domain, owner, [{**write, "actionId": "unrelated"}, scan])
    assert attempt(domain, owner, [write, scan])["harnessChecks"][0]["evidenceRef"] == "scan"


def test_filtered_scan_still_reports_other_active_shapes():
    shape = {"rendererPath": AVATAR + "/Body", "name": "Bust_Broad", "currentWeight": 33.5}
    sibling = {"name": "Bust_Narrow", "currentWeight": 67.5}
    export = {"avatars": [{"avatarPath": AVATAR, "renderers": [
        {"rendererPath": shape["rendererPath"], "blendshapes": [shape, sibling]}]}]}
    diagnostics = build_filtered_scan_diagnostics(export, AVATAR, returned_rows=[{**shape, "blendshapeName": shape["name"]}])
    assert diagnostics["otherActiveBlendshapes"][0]["blendshapes"] == [sibling]
