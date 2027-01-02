"""A scoped runtime read settles one blocker of a compound TODO."""
import pytest

from agent_progress_evidence import accepted_receipt
from agent_receipt_facts import extract_receipt_facts
from backend.agent.todo_gate_hooks import after_tool_result
from backend.tasks.progress import ProgressEvidence, ProgressTurn
from backend.tasks.todo_gates import mark_pointer_stale_on_compaction
from backend.tools.contracts import AgentGatewayError
from backend.tools.schemas import validate_planner_tool_arguments
from context_compaction import compact_context
from tests.test_context_compaction_native_facts import _runtime_readback, _tracking_steps
from tests.test_todo_lean_and_readonly import SCOPE, _domain, _seed
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


FACE = {"subtaskId": "face", "target": "Avatar", "capability": "face_tracking"}
WARDROBE = {"subtaskId": "outfit", "target": "Avatar",
            "capability": "wardrobe_visibility"}
OLD_TEXT = "安装面捕受阻。衣柜切回待验。"
CARD = {"id": "mixed", "title": "安装面捕与衣装衣柜", "status": "blocked",
        "summary": OLD_TEXT, "completionChecks": [FACE, WARDROBE]}


def _tracking_fact():
    return next(f for f in extract_receipt_facts(_tracking_steps()) if f["capability"] == FACE["capability"])


def test_legacy_and_intermediate_tracking_receipts_cannot_close_effect_check():
    from backend.tasks import todo_milestones, todo_progress_state

    confirmed = _tracking_fact()
    legacy = {**confirmed, "source": "vrcforge_gesture_manager_status"}
    legacy.pop("evidenceStage")
    stages = extract_receipt_facts(_tracking_steps()[:-2])
    assert {fact["capability"] for fact in stages} == {"face_tracking:installed", "face_tracking:runtime_connected"}
    checks = [FACE, {**FACE, "subtaskId": "installed", "capability": "face_tracking:installed"},
              {**FACE, "subtaskId": "connected", "capability": "face_tracking:runtime_connected"}]
    evidence = {"0": legacy["receiptId"]}
    todo_milestones.settle_checks(checks, evidence, [legacy, *stages])
    assert evidence == {"1": "scan-1", "2": "scan-1"}
    previous = {"progressId": "face", "status": "completed", "milestones": [legacy], "completionChecks": [FACE],
                "completionEvidence": {"0": legacy["receiptId"]}}
    entry = {**previous, "completionEvidence": dict(previous["completionEvidence"])}
    todo_progress_state.bind_completion(entry, {}, previous, ProgressEvidence(), [])
    assert entry["status"] == "in_progress" and not entry["completionEvidence"]
    assert previous["completionEvidence"] == {"0": legacy["receiptId"]}


@pytest.mark.parametrize("scan_first", [True, False])
def test_the_receipt_joining_live_input_to_binding_owns_the_runtime_milestone(tmp_path, scan_first):
    domain = _domain(tmp_path)
    check = {**FACE, "capability": "face_tracking:runtime_connected"}
    _seed(domain, [{**CARD, "completionChecks": [check]}])
    descriptor, manager, scan = _tracking_steps()[:3]
    steps = [descriptor, scan, manager] if scan_first else [descriptor, manager, scan]
    for i, step in enumerate(steps):
        receipt = accepted_receipt(step["tool"], step["kind"], step["actionId"], {}, step["result"],
                                   step["outcome"], status=step["status"])
        after_tool_result(domain, None, *SCOPE.values(), step, receipt, {}, step["harnessObservedAt"], [],
                          requested_arguments={}, steps=steps[:i+1])
        if step["tool"] in domain.completion_tools(*SCOPE.values()):
            domain.advance(*SCOPE.values(), [receipt])
    assert domain.find("mixed", SCOPE)["completionEvidence"] == {"0": steps[-1]["actionId"]}


def test_progress_schema_supports_independent_blockers_without_weakening_tool_checks():
    for operation, values in (("replace", {"items": [CARD]}), ("create", CARD), ("update", CARD)):
        schema = canonical_unity_read_tool_input_schema("vrcforge_progress_" + operation)
        assert validate_planner_tool_arguments(schema, values)["ok"]
    for invalid in ({"subtaskId": "face", "target": "Avatar"}, {"tool": "read"},
                    {**FACE, "tool": "read", "result": {"ok": True}}):
        assert not validate_planner_tool_arguments(schema, {"id": "mixed", "completionChecks": [invalid]})["ok"]


def test_compound_replay_retains_wardrobe_across_two_compactions_and_reordering(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [CARD, {"id": "legacy", "title": CARD["title"], "summary": OLD_TEXT, "status": "blocked"}])
    steps = []
    for step in [_runtime_readback(), *_tracking_steps()]:
        if not steps:
            step["actionId"] = "menu-only"
        steps.append(step)
        receipt = accepted_receipt(step["tool"], step["kind"], step["actionId"], {}, step["result"],
                                   step["outcome"], status=step["status"])
        after_tool_result(domain, None, *SCOPE.values(), step, receipt, {}, step["harnessObservedAt"], [],
                          requested_arguments={}, steps=steps)
        if step["tool"] in domain.completion_tools(*SCOPE.values()):
            domain.advance(*SCOPE.values(), [receipt])
        if step["actionId"] != "read-manager":
            assert not domain.find("mixed", SCOPE)["completionEvidence"]
    row = domain.find("mixed", SCOPE)
    assert row["completionEvidence"] == {"0": step["actionId"]}
    assert row["milestones"] == [_tracking_fact()]
    assert row["status"] == "blocked" and row["summary"] == OLD_TEXT
    assert domain.find("legacy", SCOPE)["summary"] == OLD_TEXT
    assert domain.find("legacy", SCOPE)["status"] == "blocked"
    _seed(domain, [{"id": "mixed", "title": CARD["title"], "completionChecks": [WARDROBE, FACE]}])
    prior = None
    for epoch in (1, 2):
        row = _domain(tmp_path).find("mixed", SCOPE)
        assert row["completionEvidence"] == {"1": step["actionId"]}
        [view] = mark_pointer_stale_on_compaction([row], [], epoch)
        assert view["status"] == "blocked" and view["openChecksCount"] == 1
        assert view["completionChecks"] == [WARDROBE]
        prior = compact_context([{"role": "user", "text": "请继续"}], handoff=True, native_narrative=True,
                                todo_items=[row], prior_handoff=prior and prior["machineHandoff"],
                                summarizer=lambda _: "继续验收衣柜。")
        assert prior["completionFactCount"] == 1 and step["actionId"] in prior["summary"]
    fact = {**row["milestones"][0], "capability": WARDROBE["capability"],
            "property": "capability:wardrobe_visibility", "receiptId": "wardrobe-review"}
    final = domain.update("mixed", {**SCOPE, "status": "completed",
                          "investigation": {"deliveryRefs": [fact["receiptId"]]}},
                          ProgressEvidence(receipt_facts=[fact]))["progress"]
    assert final["status"] == "completed"
    assert final["completionEvidence"] == {"0": fact["receiptId"], "1": step["actionId"]}
    assert fact in final["milestones"]
    assert final["summary"] == OLD_TEXT


def test_cited_milestone_is_exact_and_revocable_and_never_substitutes_for_a_tool_check(tmp_path):
    domain = _domain(tmp_path)
    tool = {"tool": "verify", "arguments": {"path": "outfit.asset"}}
    _seed(domain, [{**CARD, "completionChecks": [FACE, WARDROBE, tool]}])
    fact = _tracking_fact()
    def cite(candidate):
        return domain.update("mixed", {**SCOPE, "investigation": {"deliveryRefs": [candidate["receiptId"]]}},
                             ProgressEvidence(receipt_facts=[candidate]))["progress"]
    assert not cite({**fact, "target": "Other", "receiptId": "wrong-target"})["completionEvidence"]
    assert not cite({**fact, "capability": "other", "receiptId": "wrong-capability"})["completionEvidence"]
    assert cite(fact)["completionEvidence"] == {"0": fact["receiptId"]}
    revoked = {**fact, "status": "invalidated", "receiptId": "removed", "observedAt": "2026-12-11T11:00:00Z"}
    assert not cite(revoked)["completionEvidence"]
    assert not cite({**fact, "receiptId": "stale"})["completionEvidence"]
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        domain.update("mixed", {**SCOPE, "status": "completed"}, ProgressEvidence())
    with pytest.raises(AgentGatewayError, match="subtaskId"):
        domain.update("mixed", {**SCOPE, "completionChecks": [FACE, {**WARDROBE, "subtaskId": "face"}]},
                      ProgressEvidence())


def test_partial_receipt_survives_a_premature_close_without_claiming_focus(tmp_path):
    domain = _domain(tmp_path)
    _seed(domain, [CARD, {"id": "review", "title": "验收", "status": "in_progress"}])
    fact = _tracking_fact()
    result = domain.update("mixed", {**SCOPE, "status": "completed",
                           "investigation": {"deliveryRefs": [fact["receiptId"]]}},
                           ProgressEvidence(receipt_facts=[fact]))
    assert result["progress"]["status"] == "blocked"
    assert result["progress"]["completionEvidence"] == {"0": fact["receiptId"]}
    assert "outfit" in result["completionPending"][0]["reason"]
    assert domain.find("review", SCOPE)["status"] == "in_progress"


def test_created_card_uses_only_cited_facts_and_keeps_matching_tool_evidence_after_reorder(tmp_path):
    domain = _domain(tmp_path)
    fact = _tracking_fact()
    tool = {"tool": "verify", "arguments": {"path": "outfit.asset"}}
    row = domain.create({**SCOPE, "title": CARD["title"], "status": "blocked",
                         "completionChecks": [FACE, WARDROBE, tool],
                         "investigation": {"deliveryRefs": [fact["receiptId"]]}},
                        ProgressEvidence(receipt_facts=[fact, {**fact, "receiptId": "uncited",
                                                              "capability": WARDROBE["capability"]}]))["progress"]
    assert row["completionEvidence"] == {"0": fact["receiptId"]}
    domain.advance(*SCOPE.values(), [{**tool, "id": "readback", "result": {}}])
    reordered = domain.update(row["progressId"], {**SCOPE, "completionChecks": [tool, WARDROBE, FACE]},
                              ProgressEvidence())["progress"]
    assert reordered["completionEvidence"] == {"0": "readback", "2": fact["receiptId"]}
    assert reordered["status"] == "blocked"


@pytest.mark.parametrize("kind", ["read", "skill"])
def test_paged_observation_proves_job_completion_without_claiming_all_frames(tmp_path, kind):
    from agent_tool_result_contract import normalize_agent_tool_result
    from agent_progress_evidence import matched_checks

    tool = "vrcforge_get_runtime_observation"
    args = {"avatarPath": "Avatar", "jobId": "a" * 32}
    result = {**args, "schema": "vrcforge.runtime_observation.v1", "coreIdentity": "editor",
              "ok": True, "verified": True, "readback": {"sampledFrameCount": 2}, "status": "completed",
              "frames": [{"index": 0}], "truncated": True, "hasMore": True,
              "nextRequest": {"tool": tool, "arguments": {**args, "detailPage": 2}}}
    outcome = normalize_agent_tool_result(result, fallback_summary="Observed", write=False)
    assert outcome["status"] == "truncated"

    def observed(**changes):
        return accepted_receipt(tool, kind, "observed", args, {**result, **changes}, outcome, status="executed")

    check = {"tool": tool, "arguments": args, "result": {"status": "completed"}}
    domain = _domain(tmp_path)
    _seed(domain, [{"id": "watch", "title": "Observe", "completionChecks": [check]}])
    receipt = observed()
    assert receipt is not None
    domain.advance(*SCOPE.values(), [receipt])
    assert domain.find("watch", SCOPE)["completionEvidence"] == {"0": "observed"}
    assert not matched_checks([{**check, "result": expected} for expected in (
        {}, {"truncated": False}, {"status": "completed", "frames": result["frames"]},
    )], {}, [receipt])
    assert observed(avatarPath="Other") is observed(jobId="b" * 32) is None
    assert observed(verified=False) is observed(readback=None) is observed(status="running") is None


def test_lean_projection_exposes_open_tool_checks_and_409_reports_index_and_quote_origin(tmp_path):
    from backend.tasks.todo_gates import project_lean_active_todo

    domain = _domain(tmp_path)
    user_tool = {"tool": "capture_screenshot", "arguments": {"angle": "front"}, "userQuote": "正面截图"}
    self_tool = {"tool": "capture_multi_screenshot", "arguments": {"requirePlayMode": True}}
    turn = domain.turn.set(ProgressTurn(*SCOPE.values(), "", None, (), user_inputs=(("msg-1", "请提供正面截图"),)))
    try:
        _seed(domain, [
            {"id": "blocked-tools", "title": "Inspect captures", "status": "blocked",
             "completionChecks": [user_tool, self_tool]},
            {"id": "pending-tools", "title": "Pending check", "status": "pending",
             "completionChecks": [self_tool]},
            {"id": "active-tools", "title": "Active check", "status": "in_progress",
             "completionChecks": [self_tool]},
        ])
    finally:
        domain.turn.reset(turn)

    rows = domain.scoped_todos(SCOPE["sessionId"], SCOPE["projectRoot"])
    projected = {row["progressId"]: row for row in project_lean_active_todo(rows)}
    assert projected["blocked-tools"]["openChecksCount"] == 2
    assert len(projected["blocked-tools"]["completionChecks"]) == 2
    assert projected["pending-tools"]["openChecksCount"] == 1
    assert projected["pending-tools"]["completionChecks"] == [{**self_tool, "result": {}}]
    assert projected["active-tools"]["completionChecks"] == [{**self_tool, "result": {}}]

    domain.advance(*SCOPE.values(), [{"id": "shot-1", "tool": "capture_screenshot",
                                     "arguments": {"angle": "front"}, "result": {}}])
    updated_rows = {row["progressId"]: row for row in project_lean_active_todo(
        domain.scoped_todos(SCOPE["sessionId"], SCOPE["projectRoot"])
    )}
    assert updated_rows["blocked-tools"]["openChecksCount"] == 1
    assert updated_rows["blocked-tools"]["completionChecks"] == [{**self_tool, "result": {}}]

    with pytest.raises(AgentGatewayError) as exc_info:
        domain.update("blocked-tools", {**SCOPE, "status": "completed"}, ProgressEvidence())
    exc = exc_info.value
    assert exc.status_code == 409
    assert "[1]" in str(exc) and "capture_multi_screenshot" in str(exc) and "revisable" in str(exc)
    missing = exc.external_error["details"]["unverifiedCompletionChecks"]
    assert missing == [{
        "checkIndex": 1, "check": {**self_tool, "result": {}},
        "userSourced": False, "revisableWithoutUserQuote": True,
    }]

    with pytest.raises(AgentGatewayError) as user_exc_info:
        domain.create({**SCOPE, "title": "New user card", "status": "completed",
                       "completionChecks": [self_tool]}, ProgressEvidence())
    assert user_exc_info.value.status_code == 409

    # User-sourced check reports userSourced=True and revisableWithoutUserQuote=False.
    turn2 = domain.turn.set(ProgressTurn(*SCOPE.values(), "", None, (), user_inputs=(("msg-2", "请提供正面截图"),)))
    try:
        domain.update("pending-tools", {**SCOPE, "completionChecks": [user_tool]}, ProgressEvidence())
    finally:
        domain.turn.reset(turn2)
    with pytest.raises(AgentGatewayError) as quoted_exc:
        domain.update("pending-tools", {**SCOPE, "status": "completed"}, ProgressEvidence())
    assert "[0]" in str(quoted_exc.value) and "user-sourced" in str(quoted_exc.value)
    assert quoted_exc.value.external_error["details"]["unverifiedCompletionChecks"][0]["userSourced"] is True
    assert quoted_exc.value.external_error["details"]["unverifiedCompletionChecks"][0]["revisableWithoutUserQuote"] is False


def test_lean_projection_keeps_a_blocked_todo_summary():
    from backend.tasks.todo_gates import project_lean_active_todo

    [projected] = project_lean_active_todo([{
        "progressId": "blocked", "title": "Import outfit", "status": "blocked",
        "summary": "Package validation stopped because the manifest is missing.",
    }])
    assert projected["summary"] == "Package validation stopped because the manifest is missing."


def test_evidence_contains_supports_numeric_and_windows_path_equivalence_without_relaxing_strings():
    from agent_progress_evidence import _contains

    assert _contains({"weight": 1, "zero": 0.0}, {"weight": 1.0, "zero": 0})
    assert not _contains({"flag": True}, {"flag": 1})
    assert not _contains({"flag": False}, {"flag": 0})
    assert not _contains({"text": "1"}, {"text": 1})

    assert _contains({"projectPath": r"E:\unity\test"}, {"projectPath": "E:/unity/test"})
    assert _contains({"projectPath": "E:/unity/test/"}, {"projectPath": r"e:\Unity\Test"})
    assert _contains({"projectPath": r"\\server\share\Proj"}, {"projectPath": "//SERVER/share/Proj"})
    assert _contains({"assetPath": r"Assets\Scenes\Main.unity"}, {"assetPath": "Assets/Scenes/Main.unity"})

    assert not _contains({"avatarPath": "Avatar/Body"}, {"avatarPath": "avatar/body"})
    assert not _contains({"resolution": "pass"}, {"resolution": "PASS"})
