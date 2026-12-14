"""R9 on the supervised dispatch path, progress transactions and native history."""

import pytest

from agent_native_history_store import NativeHistoryStore
from agent_runtime_session_state import AgentRuntimeSessionState, AgentRuntimeSessionStatePorts
from backend.agent.todo_gate_hooks import after_tool_result, check_pre_write_pointer_gate
from backend.application.progress import ProgressWrites
from backend.common.values import utc_now_iso
from backend.tasks.progress import ProgressEvidence, ProgressTurn
from backend.tasks.todo_gates import project_lean_active_todo
from tests.test_native_context_compaction import Compactor, fixture, runtime_contexts
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, run
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _restore_pointer, _seed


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
    assert receipt["regionMeasurementSummary"] == "forearm_left 实测 23 个点"


def test_stale_pointer_allows_dispatch_but_does_not_bypass_approval(tmp_path):
    write_args = {"projectRoot": str(tmp_path / "UnityProject"), "value": "x"}
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [call("write", "fixture_write", write_args)])
    _set_mode(gateway, "approval")
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path / "UnityProject")}
    gateway.progress_writes.replace({**scope, "items": [{"id": "a", "title": "Apply fit", "status": "in_progress"}]})
    _restore_pointer(gateway.progress, scope, "a", POINTER)
    result = run(gateway, tmp_path, projectRoot=scope["projectRoot"], message="Write the fixture", maxAgenticTurns=7)

    [admitted] = [item for item in result["steps"] if item["tool"] == "fixture_write"]
    assert not any(item["tool"] == "vrcforge_read_text_file" for item in result["steps"])
    assert len(model.requests) == 1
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


def attempt(domain, owner, steps, *, replace=False, epoch=0):
    token = domain.turn.set(ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, tuple(steps), epoch))
    try:
        if replace:
            return owner.replace({**SCOPE, "items": [{"id": "a", "title": "Verify fit", "status": "completed"}]})["items"][0]
        return owner.update("a", {**SCOPE, "status": "completed"})["progress"]
    finally:
        domain.turn.reset(token)


@pytest.mark.parametrize("replace", [False, True])
@pytest.mark.parametrize("kind", ["post_write_readback", "wardrobe_roundtrip_readback"])
def test_archived_automatic_checks_do_not_reopen_after_reload(progress, kind, replace):
    domain, owner, _ = progress
    domain.journal.append(domain.log_path, "vrcforge.agent_progress.v1", {
        **SCOPE, "event": "progress_updated", "progressId": "a", "harnessChecks": [check(kind)]})
    assert not domain.find("a", SCOPE).get("harnessChecks")
    assert attempt(domain, owner, [], replace=replace)["status"] == "completed"


def test_whole_mesh_measurement_can_satisfy_a_whole_mesh_check(progress):
    domain, _, _ = progress
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    args = {"gameObjectPath": RENDERER}
    domain.update("a", {**SCOPE, "completionChecks": [{"tool": tool, "arguments": args}]}, ProgressEvidence())
    counts = {"vertexCount": 720, "finiteVertexCount": 720}
    domain.advance(*SCOPE.values(), [{"id": "mesh", "tool": tool, "arguments": args,
                                     "result": {"ok": True, "rest": counts, "play": counts}}])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "mesh"}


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
    _restore_pointer(domain, SCOPE, "active", {**POINTER, "readEpoch": 0})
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
        assert check_pre_write_pointer_gate(domain, turn, *scope, "write", None) is None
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


def test_progress_reload_projects_retained_cards_and_evidence_once(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "a", "title": "Verify"}, {"id": "gone", "title": "Old"}])
    path = domain.log_path
    path.rename(path.with_name(path.name + ".2"))
    _restore_pointer(domain, SCOPE, "a", {"completionEvidence": {"check": "receipt"}})
    domain.delete("gone", SCOPE)
    path.rename(path.with_name(path.name + ".1"))
    for other in ({"sessionId": "other"}, {"projectRoot": "other"}):
        domain.replace({**SCOPE, **other, "items": [{"id": "a", "title": "Other"}]}, ProgressEvidence())
    cold = _domain(tmp_path)
    scope = (SCOPE["sessionId"], SCOPE["projectRoot"])
    cards = cold.model_context(*scope)["activeTodo"]
    assert [card["title"] for card in cards] == ["Verify"]
    assert cards[0]["completionEvidence"] == {"check": "receipt"}
    assert cold.list(session_id=scope[0], project_root=scope[1])["items"] == cards
    assert cold.scoped_todos(*scope)[0]["instanceId"] == cards[0]["instanceId"]
    _seed(cold, [{"id": "b", "title": "Replacement"}])
    assert [card["id"] for card in _domain(tmp_path).model_context(*scope)["activeTodo"]] == ["b"]
