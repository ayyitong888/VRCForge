from __future__ import annotations
from backend.context import assembly as context_assembly

import pytest

from agent_task_loop import (
    AgentTaskLoop,
    TASK_APPROVAL_CONTEXT_SCHEMA,
    approval_completion,
    approval_task_context,
    canonical_action_id,
    merge_provider_usage,
    prepare_approval_task_continuation,
    prepare_sub_agent_task_continuation,
    rejected_approval_completion,
    reportable_pre_mutation_write_failure,
)


@pytest.mark.parametrize("receipt_status", ["pending", "partial", "unknown"])
def test_terminal_claim_preserves_unfinished_write_receipt(receipt_status):
    from agent_tool_result_contract import normalize_agent_tool_result

    loop = AgentTaskLoop("Finish the write")
    receipt = {"status": receipt_status, "assetPath": "Assets/Mat.mat"}
    outcome = normalize_agent_tool_result(receipt, fallback_summary="update material", write=True)
    action = loop.record_action(kind="write", tool="update_material", arguments={}, raw_result=receipt, outcome=outcome)
    plan = loop.gate_terminal({"nextStep": "done", "reply": "Done",
                               "completionClaim": {"satisfied": True, "evidenceActionIds": [action["actionId"]]}})
    assert plan["task"]["actions"][0]["status"] == receipt_status
    assert not loop.completed_action_ids()
    if receipt_status == "partial":
        assert plan["nextStep"] == "tool_failed"
        assert plan["task"]["status"] == "failed"
    else:
        assert plan["nextStep"] == "done"
        assert not plan["completionClaim"]["evidenceActionIds"]


@pytest.mark.parametrize("claim", [None, False, True])
def test_unconfirmed_receipts_are_reported_without_verifying_or_replaying_them(claim):
    from backend.sessions.runs import AgentRuntimeRunLedger

    loop = AgentTaskLoop("Report the results")
    import_action = {"actionId": "import", "tool": "vrcforge_import_outfit_package", "kind": "write",
                     "status": "partial", "outcome": {"status": "partial", "importProgress": {"jobId": "job"},
                                                       "why": "unitypackage_completed_readback_failed"}}
    launch = {"actionId": "launch", "tool": "shell", "kind": "shell", "status": "running",
              "runtimeStatus": "polling", "outcome": {"status": "pending", "nextAction": {
                  "tool": "vrcforge_shell_process", "arguments": {"action": "poll", "sessionId": "process"}}}}
    loop.resume_pending_task({"receipts": [import_action, launch]})
    request = {"nextStep": "done", "reply": "Report"}
    if claim is not None:
        request["completionClaim"] = {"satisfied": claim}
    result = loop.gate_terminal(request)
    assert result["nextStep"] == "done"
    assert result.get("completionClaim") == request.get("completionClaim")
    assert not loop.completed_action_ids()
    assert len(loop.pending_receipts()) == 2
    assert AgentRuntimeRunLedger.turn_run_status(
        top_plan=result, shell_payload=launch, skill_payload=None, write_payload=import_action, approval_id=""
    ) == "completed"
    if claim is False:
        assert result["taskCompletion"] == {"taskId": result["task"]["taskId"], "status": "incomplete"}
        assert result["task"]["status"] == "incomplete"


@pytest.mark.parametrize("status", ["rollback_failed", "partial"])
def test_reporting_uncertainty_does_not_hide_execution_failure(status):
    loop = AgentTaskLoop("Report")
    loop.resume_pending_task({"receipts": [
        {"actionId": "failure", "tool": "vrcforge_import_outfit_package", "kind": "write",
         "status": status, "outcome": {"status": status, "why": "failed to import", "importProgress": {"jobId": "job"}}},
    ]})
    result = loop.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})
    assert result["nextStep"] == "tool_failed"
    assert result["completionGate"]["status"] == status


@pytest.mark.parametrize("profile", ["", "persisted_scene_write", "persisted_scene_write_console"])
def test_an_edit_is_not_persistence_without_a_later_verified_save_of_its_scene(profile):
    target = {"projectPath": "D:/Project", "scenePath": "Assets/Main.unity"}
    edit = {**target, "sceneGuid": "c" * 32, "inMemoryReadback": True, "readbackVerified": True,
            "committed": True, "sceneSaved": False, "persistedReadback": False}
    saved = {**target, "schema": "vrcforge.scene_save.v1", "operation": "scene_save_save",
             "sceneSaved": True, "sceneVerified": True, "readbackVerified": True, "savedAssets": [],
             "remainingDirtyAssets": [], "assetSaveErrors": [], "unattemptedAssets": [],
             "readback": {"path": target["scenePath"], "guid": edit["sceneGuid"]}}
    loop = AgentTaskLoop("Edit and persist")
    def save(key, **change):
        receipt = {**saved, **change}
        loop.record_action(kind="write", tool="vrcforge_scene_save", action_id=key,
                           arguments={name: receipt[name] for name in target}, raw_result=receipt,
                           outcome={"status": "done", "committed": True, "persistenceState": "persisted"})
    save("before")
    write = dict(kind="write", tool="vrcforge_create_gameobject", action_id="edit", arguments=target)
    loop.require_action(**write, verification_profile=profile)
    action = loop.record_action(**write, raw_result=edit, outcome={"status": "done", "committed": True})
    assert action["status"] == "completed"
    if not profile:
        assert not loop.has_unmet_requirements() and not loop.pending_receipts()
        return
    assert loop.has_unmet_requirements()
    resume = AgentTaskLoop("Still needs persistence")
    resume.resume_pending_task({"receipts": loop.pending_receipts(), "obligations": loop.pending_obligations()})
    loop = resume
    save("wrong-project", projectPath="D:/Other")
    save("wrong-guid", readback={**saved["readback"], "guid": "d" * 32})
    save("wrong-scene", scenePath="Assets/Other.unity", readback={**saved["readback"], "path": "Assets/Other.unity"})
    save("incomplete", readbackVerified=False)
    assert loop.has_unmet_requirements()
    save("after")
    assert not loop.has_unmet_requirements() and not loop.pending_receipts()
    original = loop.snapshot()["actions"][0]
    assert original["completionReadActionId"] == "after"
    assert original["outcome"]["persistenceState"] == "in_memory"


def test_scene_save_settlement_requires_the_same_scene_and_all_outstanding_assets():
    target = {"projectPath": "D:/Project", "scenePath": "Assets/Main.unity"}
    failed = {"path": "Assets/A.mat", "guid": "a" * 32}
    skipped = {"path": "Assets/B.mat", "guid": "b" * 32}
    receipt = {**target, "schema": "vrcforge.scene_save.v1", "operation": "scene_save_save",
               "sceneSaved": True, "sceneVerified": True,
               "readback": {"path": target["scenePath"], "guid": "c" * 32}}
    loop = AgentTaskLoop("save")
    tool = "vrcforge_scene_save"
    loop.record_action(kind="write", tool=tool, action_id="old", arguments=target,
                       raw_result={**receipt, "assetSaveErrors": [failed], "unattemptedAssets": [skipped]},
                       outcome={"status": "partial", "errorCode": "asset_save_unverified", "checkpointId": "original"})
    resumed = AgentTaskLoop("save")
    resumed.resume_pending_task({"receipts": loop.pending_receipts()})
    saved = [dict(row, dirty=False, bytes=120) for row in [failed, skipped]]
    success = {**receipt, "readbackVerified": True, "savedAssets": saved, "remainingDirtyAssets": [],
               "assetSaveErrors": [], "unattemptedAssets": []}
    for i, change in enumerate([{"savedAssets": [], "remainingDirtyAssets": [failed]},
                                {"savedAssets": saved[:1]}, {"projectPath": "D:/Other"},
                                {"readback": {}}, {"readback": dict(receipt["readback"], guid="d" * 32)},
                                {"sceneSaved": False}, {"readbackVerified": False}, {}]):
        raw = {**success, **change}
        result = resumed.record_action(kind="write", tool=tool, action_id=f"save-{i}",
                                       arguments=dict(target, projectPath=raw["projectPath"]), raw_result=raw,
                                       outcome={"status": "done", "committed": True, "persistenceState": "persisted"})
        if change:
            assert resumed.pending_receipts()[0]["actionId"] == "old"
    assert resumed.pending_receipts() == []
    assert result["correctedActionIds"] == ["old"]
    original = resumed.snapshot()["actions"][0]
    assert original["status"] == "superseded" and original["outcome"]["status"] == "partial"
    assert original["outcome"]["checkpointId"] == "original"


@pytest.mark.parametrize("continue_after", [True, False])
def test_successful_approval_distinguishes_action_from_parent_continuation(continue_after):
    from backend.application.approvals import public_approval_http_payload

    context = {"schema": TASK_APPROVAL_CONTEXT_SCHEMA, "kind": "write", "tool": "fixture_write",
               "actionId": "write", "taskId": "parent", "continueAfterApproval": continue_after}
    receipt = {"ok": True, "committed": True}
    task = approval_completion(context, raw_result=receipt, outcome={"status": "ok"})
    execution = {"status": "applied", "outcome": task["outcome"], "taskCompletion": task}
    payload = {"approval": {"id": "approved", "taskContext": context}, "execution": execution}
    public = public_approval_http_payload(payload)["execution"]
    assert public["taskCompletion"]["status"] == ("running" if continue_after else "completed")
    assert public["outcome"]["status"] == "ok"
    continued = prepare_approval_task_continuation(payload["approval"], execution)["taskContinuation"]
    assert (continued["terminalPlan"] is None) == continue_after
    restored = AgentTaskLoop.from_approval_context(context, continued["completion"])
    assert restored.completed_action_ids() == ["write"]
    payload["continuation"] = {"task": {"taskId": "parent", "status": "completed"}}
    assert public_approval_http_payload(payload)["execution"]["taskCompletion"]["status"] == "completed"


@pytest.mark.parametrize("remaining", ["in_progress", "running", "failed"])
def test_reported_incomplete_write_leaves_parent_work_in_control(remaining):
    from backend.agent.action_policy import native_incomplete_reply_reason

    loop = AgentTaskLoop("Import the outfit and inspect its materials")
    loop.record_action(kind="write", tool="import", arguments={}, raw_result={"status": "unknown"},
                       outcome={"status": "unknown", "summary": "Import persistence unconfirmed"})
    if remaining != "in_progress":
        loop.record_action(kind="skill", tool="inspect", arguments={}, raw_result={"status": remaining},
                           outcome={"status": "ok" if remaining == "running" else "failed"})
    plan = {"nextStep": "done", "completionClaim": {"satisfied": False}}
    assessed = loop.gate_terminal(plan)
    assert assessed["task"]["actions"][0]["outcome"]["status"] == "unknown"
    if remaining == "in_progress":
        reason = native_incomplete_reply_reason(plan, assessed, active_todo=[{"status": remaining}],
            native_binding=True, child_read_only=False, task_loop=loop)
        assert not reason and assessed["nextStep"] == "paused"
        assert assessed["completionGate"]["reason"] == "unresolved_write"
    else:
        if remaining == "running":
            assert assessed["nextStep"] == "waiting_for_tool"
            assert assessed["completionGate"]["status"] == remaining
        else:
            assert assessed["nextStep"] == "paused"
            assert assessed["completionGate"]["reason"] == "unresolved_write"



def test_declared_action_needs_a_matching_receipt_before_native_success():
    from backend.agent.action_policy import native_incomplete_reply_reason

    loop = AgentTaskLoop("Read the requested file")
    loop.require_action(kind="skill", tool="read_file", arguments={"path": "required.txt"})
    plan = {"nextStep": "done", "completionClaim": {"satisfied": True}}
    for path in ("other.txt", "required.txt"):
        loop.record_action(kind="skill", tool="read_file", arguments={"path": path},
                           raw_result={"ok": True}, outcome={"status": "ok"})
        reason = native_incomplete_reply_reason(plan, loop.gate_terminal(plan), active_todo=[],
            native_binding=True, child_read_only=False, task_loop=loop)
        assert bool(reason) == (path == "other.txt")


def test_tool_call_telemetry_is_preserved_past_legacy_256_boundary() -> None:
    loop = AgentTaskLoop("long read-only task", tool_calls_used=257)
    assert loop.tool_calls_used == 257
    assert loop.approval_seed()["toolCallsUsed"] == 257


def test_subagent_task_seed_backreference_is_removed_before_action_identity() -> None:
    from agent_task_loop import AgentTaskLoop

    seed: dict = {
        "schema": "vrcforge.agent_task_loop.v1",
        "actions": [{"actionId": "first"}, {"actionId": "second"}],
    }
    requested = {
        "params": {
            "requestedArguments": {"_taskSeed": seed, "userValue": "preserve-me"}
        }
    }
    seed["actions"].append({"actionId": "third", "params": requested})
    loop = AgentTaskLoop("continue delegated inspection")

    # Reproduce the persisted stack path: params -> requestedArguments ->
    # _taskSeed -> actions[2] -> params, which points back into the request.
    requested["params"]["requestedArguments"]["_taskSeed"] = seed
    action_id = canonical_action_id("skill", "vrcforge_delegate_subagent", requested)
    loop.require_action(
        kind="skill", tool="vrcforge_delegate_subagent", arguments=requested
    )
    approval_seed = loop.approval_seed(
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments=requested,
    )

    assert approval_seed["requestedActionId"] == action_id
    assert "_taskSeed" not in approval_seed["requestedArguments"]["params"]["requestedArguments"]
    assert approval_seed["requestedArguments"]["params"]["requestedArguments"]["userValue"] == "preserve-me"


def test_unrelated_circular_action_argument_is_rejected_explicitly() -> None:
    args: dict = {"userValue": "preserve"}
    args["self"] = args

    with pytest.raises(ValueError, match="Action arguments contain a circular reference"):
        canonical_action_id("skill", "vrcforge_read_text_file", args)


def ok_outcome(summary: str = "done") -> dict:
    return {
        "status": "ok",
        "summary": summary,
        "verification": {"state": "not_required", "checks": []},
    }


def test_core_health_after_open_requires_the_launched_process_without_compile_snapshot():
    from agent_tool_result_contract import normalize_agent_tool_result
    from core_upgrade_readiness import editor_process_receipt

    project = {"projectPath": "Example"}
    loop = AgentTaskLoop("Open and connect to the project")
    launch = editor_process_receipt({**project, "ok": True, "status": "launched", "processId": 91})
    loop.record_action(kind="write", tool="vrcforge_open_unity_project", arguments=project, raw_result=launch,
                       outcome=normalize_agent_tool_result(launch, fallback_summary="Opened", write=True),
                       action_id="opened")

    def observe(process_id, action_id):
        receipt = {**project, "ok": True, "schema": "vrcforge.core_upgrade_status.v1", "installedAt": "",
                   "runtimeCoreInfo": {"processId": process_id}, "ready": True, "compileSnapshotFresh": False,
                   "runtimeIdentityMatchesTarget": True, "consoleErrorCount": 0}
        loop.record_action(kind="skill", tool="vrcforge_core_upgrade_status", arguments=project, raw_result=receipt,
                           outcome=ok_outcome(), action_id=action_id)

    observe(92, "wrong")
    assert [obligation["target"]["processId"] for obligation in loop.pending_obligations()] == [91]
    observe(91, "ready")
    assert not loop.pending_obligations()
    assert loop.planner_projection()["actions"][0]["completionReadActionId"] == "ready"


@pytest.mark.parametrize("after_approval", [False, True])
@pytest.mark.parametrize("read_job", ["job-1", "different-job"])
def test_running_job_keeps_the_bound_observation_route(after_approval, read_job):
    from agent_tool_result_contract import normalize_agent_tool_result

    tool = "start_fixture_job"
    arguments = {"projectPath": "Example"}
    route = {"tool": "read_fixture_job", "arguments": {"jobId": read_job, "scope": {"folder": "Example"}}}
    receipt = {"ok": True, "status": "queued", "jobId": "job-1", "nextAction": route}
    outcome = normalize_agent_tool_result(receipt, fallback_summary="Started", write=True)
    loop = AgentTaskLoop("Start a job and read its outcome")
    if after_approval:
        seed = loop.approval_seed(requested_kind="write", requested_tool=tool, requested_arguments=arguments)
        context = approval_task_context(seed, tool=tool, arguments=arguments)
        completed = approval_completion(context, raw_result=receipt, outcome=outcome)
        loop = AgentTaskLoop.from_approval_context(context, completed)
    else:
        loop.record_action(kind="write", tool=tool, arguments=arguments, raw_result=receipt, outcome=outcome)

    gated = loop.gate_terminal({"nextStep": "done"})
    assert gated["nextStep"] == "paused"
    assert gated["completionGate"] == {
        "status": "pending", "reason": "tool_poll_required",
        "pollTarget": route if read_job == "job-1" else "job-1",
    }
    assert loop.snapshot()["actions"][0]["runtimeStatus"] == "polling"


@pytest.mark.parametrize("paged", [False, True])
def test_runtime_observation_restores_approved_job_identity_for_terminal_read(paged):
    from agent_tool_result_contract import normalize_agent_tool_result

    start = "vrcforge_start_runtime_observation"
    poll = "vrcforge_get_runtime_observation"
    scope = {"avatarPath": "Avatar", "projectPath": "Example"}
    identity = {"jobId": "a" * 32, "coreIdentity": "Example|91", "avatarPath": scope["avatarPath"]}
    job = {"schema": "vrcforge.runtime_observation.v1", "status": "pending", "ok": True, **identity}
    loop = AgentTaskLoop("Observe the approved Avatar once")
    seed = loop.approval_seed(requested_kind="write", requested_tool=start, requested_arguments=scope)
    context = approval_task_context(seed, tool=start, arguments=scope)
    completion = approval_completion(context, raw_result=job,
                                     outcome=normalize_agent_tool_result(job, fallback_summary="Started", write=True))
    loop = AgentTaskLoop.from_approval_context(context, completion)

    route = {"tool": poll, "arguments": {**scope, "jobId": job["jobId"], "detailPage": 1}}

    def read(core_identity, **receipt_overrides):
        receipt = {**job, "status": "completed", "verified": True, "readback": identity,
                   "coreIdentity": core_identity,
                   **({"hasMore": True, "truncated": True, "nextRequest": route} if paged else {}),
                   **receipt_overrides}
        return loop.record_action(kind="skill", tool=poll, arguments={**scope, "jobId": job["jobId"]},
                                  raw_result=receipt,
                                  outcome=normalize_agent_tool_result(receipt, fallback_summary="Observed", write=False))

    read("Example|92")
    read(identity["coreIdentity"], avatarPath="Other Avatar")
    read(identity["coreIdentity"], jobId="b" * 32)
    read(identity["coreIdentity"], verified=False)
    read(identity["coreIdentity"], readback=None)
    assert completion["actionId"] not in loop.completed_action_ids()
    observed = read(identity["coreIdentity"])
    assert completion["actionId"] in loop.completed_action_ids()
    original = loop.planner_projection()["actions"][0]
    assert original["completionReadActionId"] == observed["actionId"]
    assert original["status"] == "completed"
    if paged:
        assert observed["outcome"]["status"] == "truncated"
        assert loop.unfinished_pagination_info()["nextRequest"] == route
        assert "hasMore" not in original["outcome"]


def test_expired_job_read_preserves_expiry_as_an_unsuccessful_job():
    from agent_tool_result_contract import normalize_agent_tool_result

    loop = AgentTaskLoop("Start a finite job and verify its result")
    job_id = "a" * 32
    start, poll = "start_fixture_job", "read_fixture_job"
    running = {"ok": True, "status": "queued", "job_id": job_id}
    initial = loop.record_action(kind="write", tool=start, arguments={}, raw_result=running,
                                 outcome=normalize_agent_tool_result(running, fallback_summary="Started", write=True))
    # Mirrors a successful vrc_poll_job transport response whose job expired
    # and produced no result, as returned by UnityAsyncJobRegistry.
    expired = {"ok": True, "status": "ok", "result": {
        "status": "expired", "job_id": job_id, "after": None,
        "error": {"code": "job_expired", "message": "Async job exceeded its bounded execution window."},
    }}
    observed = loop.record_action(kind="skill", tool=poll, arguments={"job_id": job_id}, raw_result=expired,
                                  outcome=normalize_agent_tool_result(expired, fallback_summary="Read the job", write=False))
    completed = next(action for action in loop.planner_projection()["actions"] if action["actionId"] == initial["actionId"])
    assert completed["status"] == "failed"
    assert completed["outcome"]["jobStatus"] == "expired"
    assert completed["outcome"]["error"]["code"] == "job_expired"
    assert completed["completionReadActionId"] == observed["actionId"]
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "tool_failed"


@pytest.mark.parametrize("tool,code,status", [
    ("vrcforge_write_asset", "internal_tool_selection_invalid", "failed"),
    ("vrcforge_load_internal_tool_block", "connection_failed", "failed"),
    ("vrcforge_write_asset", "approval_required", "needs_user_action"),
])
def test_successful_loader_does_not_erase_execution_obligations(tool, code, status):
    loop = AgentTaskLoop("repair")
    loop.require_action(kind="skill", tool=tool, arguments={})
    failed = loop.record_action(kind="skill", tool=tool, arguments={}, raw_result={},
        outcome={"status": status, "summary": "must remain", "error": {"code": code}})
    loop.record_action(kind="skill", tool="vrcforge_load_internal_tool_block",
        arguments={"block": "core"}, raw_result={"ok": True}, outcome=ok_outcome())
    assert loop.planner_projection()["actions"][0]["status"] == status
    assert loop.gate_terminal({"nextStep": "done", "reply": "done"})["nextStep"] != "done"


def test_corrected_loader_receipt_survives_approval_continuation():
    loop = AgentTaskLoop("repair", session_id="loader-resume")
    tool = "vrcforge_load_internal_tool_block"
    args = {"block": "core", "tools": ["bad"]}
    loop.require_action(kind="skill", tool=tool, arguments=args)
    failed = loop.record_action(kind="skill", tool=tool, arguments=args, raw_result={},
        outcome={"status": "failed", "summary": "bad selection", "error": {"code": "internal_tool_selection_invalid"}})
    fixed = loop.record_action(kind="skill", tool=tool, arguments={"block": "other"},
        raw_result={"ok": True}, outcome=ok_outcome())
    assert failed["actionId"] in fixed["correctedActionIds"]
    context = approval_task_context(loop.approval_seed(requested_tool="install", requested_arguments={}), tool="install", arguments={})
    completion = approval_completion(context, raw_result={"ok": True}, outcome=ok_outcome())
    resumed = AgentTaskLoop.from_approval_context(context, completion)
    old = next(a for a in resumed.planner_projection()["actions"] if a["actionId"] == failed["actionId"])
    assert old["status"] == "superseded"
    assert old["outcome"]["status"] == "failed"
    gated = resumed.gate_terminal({"nextStep": "done", "reply": "done", "completionClaim": {
        "satisfied": True, "evidenceActionIds": [fixed["actionId"], completion["actionId"]]}})
    assert gated["nextStep"] == "done"
    assert gated["task"]["status"] == "completed"


def test_skill_exit_preserves_approval_snapshot_and_failed_action_evidence():
    import copy
    import pytest

    loop = AgentTaskLoop("Repair then continue", session_id="scope-session")
    loop.activate_skill_policy(name="guide", recommended_tools=["install"], disallowed_tools=["inspect"])
    context = approval_task_context(loop.approval_seed(requested_tool="install", requested_arguments={"projectPath": "project"}), tool="install", arguments={"projectPath": "project"})
    frozen = copy.deepcopy(context)
    completion = approval_completion(context, raw_result={"ok": False, "error": "install failed"}, outcome={"status": "failed", "summary": "install failed"})
    resumed = AgentTaskLoop.from_approval_context(context, completion)
    assert resumed.skill_policy_block_reason("inspect") == "skill_tool_disallowed"
    before = copy.deepcopy(resumed.planner_projection()["actions"])
    with pytest.raises(ValueError, match="active"):
        resumed.exit_skill(name="different-guide", reason="wrong")
    receipt = resumed.exit_skill(name="guide", reason="Stop this failed attempt and return to the task.")
    assert receipt["completionVerified"] is False
    assert resumed.planner_projection()["actions"] == before
    assert any(action["status"] == "failed" for action in before)
    assert context == frozen
    next_context = approval_task_context(resumed.approval_seed(requested_tool="other", requested_arguments={}), tool="other", arguments={})
    next_completion = approval_completion(next_context, raw_result={"ok": True}, outcome=ok_outcome())
    after_restart = AgentTaskLoop.from_approval_context(next_context, next_completion)
    assert after_restart.skill_policy_block_reason("inspect") == ""


def test_skill_exit_refuses_pending_action_without_changing_policy():
    import pytest

    loop = AgentTaskLoop("repair")
    loop.activate_skill_policy(name="guide", recommended_tools=["install"], disallowed_tools=["inspect"])
    loop.record_action(kind="write", tool="install", arguments={}, raw_result={"ok": True, "status": "pending"},
                       outcome={"status": "needs_user_action", "summary": "approval required"})
    with pytest.raises(ValueError, match="pending"):
        loop.exit_skill(name="guide", reason="leave")
    assert loop.skill_policy_block_reason("inspect") == "skill_tool_disallowed"


def test_skill_exit_cannot_rewrite_persisted_pending_approval(tmp_path):
    import copy
    import pytest
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_create_gameobject", "Create fixture.", "medium", lambda _args: {"ok": True},
        request_preparer=lambda arguments, _preview: ({**arguments, "prepared": {"sourcePackage": "untrusted.fixture", "sourceDigest": "a" * 64}}, {"scope": "fixture"}),
    )
    loop = AgentTaskLoop("create then inspect", project_root=str(tmp_path), session_id="pending-skill")
    loop.activate_skill_policy(name="guide", recommended_tools=["vrcforge_create_gameobject"], disallowed_tools=["inspect"])
    arguments = {"projectPath": str(tmp_path), "name": "Probe"}
    request = gateway.approval_transactions.create_apply_request(
        {"target_tool": "vrcforge_create_gameobject", "arguments": arguments},
        task_context=loop.approval_seed(requested_tool="vrcforge_create_gameobject", requested_arguments=arguments),
    )
    assert request["status"] == "pending"
    before = copy.deepcopy(gateway._approvals)
    loop.record_action(kind="write", tool="vrcforge_create_gameobject", arguments=arguments, raw_result=request,
                       outcome={"status": "needs_user_action", "summary": "approval required"})
    with pytest.raises(ValueError, match="pending"):
        loop.exit_skill(name="guide", reason="leave")
    assert gateway._approvals == before
    approval = before[request["approval"]["id"]]
    assert approval["arguments"]["prepared"]["sourcePackage"] == "untrusted.fixture"
    assert approval["taskContext"]["skillPolicy"]["name"] == "guide"


def test_failed_sub_agent_terminal_result_returns_to_exact_required_action() -> None:
    arguments = {
        "role": "project_index_review",
        "task": "find relevant prefabs",
        "displayName": "Manuka",
    }
    loop = AgentTaskLoop(
        "delegate the project review",
        session_id="owner-session",
        client_turn_id="owner-turn",
    )
    requirement = loop.require_action(
        kind="skill",
        tool="vrcforge_delegate_subagent",
        arguments=arguments,
    )
    seed = loop.approval_seed(
        tool_calls_used=1,
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments=arguments,
        continue_after_approval=True,
    )

    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "subAgentTaskId": "sub-task-failed",
            "status": "failed",
            "error": "specialist failed",
        },
    )

    assert prepared is not None
    continuation = prepared["taskContinuation"]
    completion = continuation["completion"]
    assert completion["status"] == "failed"
    assert completion["actionId"] == requirement["actionId"]
    assert continuation["terminalPlan"] is None
    resumed = AgentTaskLoop.from_approval_context(continuation["context"], completion)
    gated = resumed.gate_terminal(
        {"planner": "llm", "nextStep": "done", "reply": "finished"}
    )
    assert gated["nextStep"] == "tool_failed"
    assert gated["task"]["actions"][0]["actionId"] == requirement["actionId"]


def test_sub_agent_terminal_continuation_keeps_host_owned_parent_chat() -> None:
    arguments = {"role": "project_index_review", "task": "inspect the project"}
    loop = AgentTaskLoop(
        "delegate the project review",
        session_id="owner-session",
        client_turn_id="owner-turn",
    )
    seed = loop.approval_seed(
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments=arguments,
    )
    seed["parentChatId"] = "host-owned-chat"

    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "subAgentTaskId": "sub-task-owner",
            "status": "completed",
            "parentSessionId": "owner-session",
            "result": {"ok": True},
        },
    )

    assert prepared is not None
    assert prepared["params"]["chatId"] == "host-owned-chat"
    assert prepared["taskContinuation"]["context"]["parentChatId"] == "host-owned-chat"


def test_cancelled_sub_agent_is_an_honest_terminal_not_a_tool_failure() -> None:
    arguments = {"role": "validation_triage", "task": "inspect the avatar"}
    loop = AgentTaskLoop("delegate validation", session_id="session", client_turn_id="turn")
    seed = loop.approval_seed(
        tool_calls_used=1,
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments=arguments,
        continue_after_approval=True,
    )

    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "subAgentTaskId": "sub-task-cancelled",
            "status": "cancelled",
            "error": "Cancelled by the user.",
        },
    )

    assert prepared is not None
    continuation = prepared["taskContinuation"]
    assert continuation["completion"]["status"] == "cancelled"
    assert continuation["terminalPlan"]["nextStep"] == "cancelled"
    resumed = AgentTaskLoop.from_approval_context(
        continuation["context"],
        continuation["completion"],
    )
    gated = resumed.gate_terminal(continuation["terminalPlan"])
    assert gated["nextStep"] == "cancelled"
    assert gated["task"]["status"] == "cancelled"


def test_completed_sub_agent_with_failed_result_is_not_completion_evidence() -> None:
    arguments = {"role": "project_index_review", "task": "inspect the project"}
    loop = AgentTaskLoop("delegate review", session_id="session", client_turn_id="turn")
    seed = loop.approval_seed(
        tool_calls_used=1,
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments=arguments,
        continue_after_approval=True,
    )

    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "subAgentTaskId": "sub-task-false-success",
            "status": "completed",
            "summary": "worker returned an error envelope",
            "result": {"ok": False, "error": "index failed"},
        },
    )

    assert prepared is not None
    continuation = prepared["taskContinuation"]
    assert continuation["completion"]["status"] == "failed"
    assert continuation["terminalPlan"] is None


def test_failed_approved_write_returns_to_planner_with_failure_diagnosis() -> None:
    arguments = {"projectRoot": "D:/Unity/Avatar", "packagePath": "Sapphy.unitypackage"}
    loop = AgentTaskLoop(
        "import Sapphy and continue the avatar build",
        session_id="session-approval-failure",
        client_turn_id="turn-approval-failure",
    )
    context = approval_task_context(
        loop.approval_seed(
            requested_tool="vrcforge_import_prepared_outfit",
            requested_arguments=arguments,
            continue_after_approval=True,
        ),
        tool="vrcforge_import_prepared_outfit",
        arguments=arguments,
    )
    assert context is not None
    write_failure = {
        "schema": "vrcforge.write_failure.v1",
        "failureLayer": "write_handler",
        "mutationStarted": True,
        "committed": True,
        "commitState": "unknown",
        "commitStateKnown": False,
        "checkpointRecoveryRequired": True,
        "temporaryCleanupRequired": False,
        "console": {
            "before": {"warningCount": 1, "diagnostics": [{"message": "existing"}]},
            "after": {"code": "unity_console_unstable", "newErrors": []},
        },
    }
    raw_result = {
        "ok": False,
        "committed": True,
        "commitState": "unknown",
        "checkpointRecoveryRequired": True,
        "error": "Unity receipt readback was interrupted.",
    }
    completion = approval_completion(
        context,
        raw_result=raw_result,
        outcome={
            "status": "failed",
            "summary": raw_result["error"],
            "verification": {"state": "failed", "checks": []},
            "diagnostics": {
                "schema": "vrcforge.internal_tool_diagnostics.v1",
                "sourceError": {
                    "schema": "vrcforge.external_tool_error.v1",
                    "errorCode": "unity_receipt_interrupted",
                    "error": raw_result["error"],
                    "failureLayer": "unity_core_receipt",
                    "failurePhase": "receipt_readback",
                    "toolRoutingStarted": True,
                    "mutationStarted": True,
                    "committed": None,
                    "commitState": "unknown",
                    "checkpointRecoveryRequired": True,
                    "temporaryCleanupRequired": False,
                    "rawResult": {"privateDump": "must-not-enter-planner-observation"},
                },
            },
        },
    )
    assert completion is not None

    prepared = prepare_approval_task_continuation(
        {"id": "approval-failed", "taskContext": context},
        {
            "status": "failed",
            "taskCompletion": completion,
            "result": raw_result,
            "error": raw_result["error"],
            "writeFailure": write_failure,
            "checkpoint": {"id": "checkpoint-before-import"},
        },
    )

    assert prepared is not None
    continuation = prepared["taskContinuation"]
    assert continuation["terminalPlan"]["nextStep"] == "tool_failed"
    assert continuation["terminalPlan"]["completionGate"]["status"] == "failed"
    observation = continuation["plannerObservation"]
    assert observation["kind"] == "write_failure_diagnosis"
    assert observation["status"] == "failed"
    assert observation["result"]["error"] == raw_result["error"]
    assert "commitState" not in observation["result"]
    assert observation["writeFailure"] == write_failure
    assert observation["checkpointId"] == "checkpoint-before-import"
    source_error = observation["outcome"]["diagnostics"]["sourceError"]
    assert source_error["failureLayer"] == "unity_core_receipt"
    assert source_error["failurePhase"] == "receipt_readback"
    assert source_error["mutationStarted"] is True
    assert "commitState" not in source_error
    assert "privateDump" not in str(observation)
    assert continuation["arguments"] == arguments


def test_explicit_prewrite_approval_failure_has_no_terminal_plan_but_keeps_failed_facts() -> None:
    arguments = {"projectRoot": "D:/Unity/Avatar", "value": "fixture"}
    loop = AgentTaskLoop("write then continue", session_id="s-prewrite", client_turn_id="t-prewrite")
    context = approval_task_context(loop.approval_seed(
        requested_tool="fixture_write", requested_arguments=arguments, continue_after_approval=True,
    ), tool="fixture_write", arguments=arguments)
    assert context is not None
    failure = {
        "status": "failed", "error": "preflight rejected", "mutationStarted": False,
        "saved": False, "safeToRetry": True, "committed": False, "commitState": "not_started",
    }
    completion = approval_completion(context, raw_result=failure, outcome={
        "status": "failed", "summary": "preflight rejected", **failure,
    })
    assert completion is not None
    prepared = prepare_approval_task_continuation({"id": "approval-prewrite", "taskContext": context}, {
        "status": "failed", "taskCompletion": completion, "result": failure,
        "error": failure["error"], "writeFailure": failure,
    })
    assert prepared is not None
    continuation = prepared["taskContinuation"]
    assert continuation["terminalPlan"] is None
    assert continuation["completion"]["status"] == "failed"
    assert continuation["plannerObservation"]["result"]["mutationStarted"] is False
    assert continuation["plannerObservation"]["result"]["saved"] is False
    assert continuation["plannerObservation"]["result"]["safeToRetry"] is True


def test_safe_recoverable_failure_requires_unconflicted_explicit_facts() -> None:
    clean = {"mutationStarted": False, "safeToRetry": True, "committed": False, "commitState": "not_started"}
    assert reportable_pre_mutation_write_failure(clean)
    assert not reportable_pre_mutation_write_failure(clean, {"mutationStarted": True})
    assert not reportable_pre_mutation_write_failure(clean, {"commitState": "unknown"})
    assert not reportable_pre_mutation_write_failure({"mutationStarted": False, "safeToRetry": True})


def test_settled_approved_shell_failure_returns_changes_and_output_to_the_planner() -> None:
    arguments = {"command": "fixture", "projectRoot": "D:/Unity/Avatar"}
    loop = AgentTaskLoop("modify the fixture", session_id="s-shell", client_turn_id="t-shell")
    context = approval_task_context(loop.approval_seed(
        requested_kind="shell", requested_tool="unity_shell", requested_arguments=arguments,
        continue_after_approval=True,
    ), tool="unity_shell", arguments=arguments)
    failure = {"status": "failed", "ok": False, "processTreeIdle": True, "commitState": "committed",
               "exitCode": 7, "stderr": "fixture error", "changedFiles": ["Assets/Probe.asset"],
               "checkpointId": "ckpt_fixture"}
    outcome = {"status": "failed", "summary": "fixture error"}
    completion = approval_completion(context, raw_result=failure, outcome=outcome)
    prepared = prepare_approval_task_continuation({"id": "appr_fixture", "taskContext": context}, {
        "status": "failed", "taskCompletion": completion, "result": failure,
    })
    continuation = prepared["taskContinuation"]
    assert continuation["terminalPlan"] is None
    result = continuation["plannerObservation"]["result"]
    assert (result["exitCode"], result["checkpointId"]) == (7, "ckpt_fixture")
    assert result["changedFiles"] == ["Assets/Probe.asset"] and "fixture error" in result["stderrSummary"]


def test_async_task_seed_preserves_bounded_parent_history_for_resampling() -> None:
    loop = AgentTaskLoop(
        "continue the referenced task",
        session_id="session",
        client_turn_id="turn",
        history=[
            {"role": "user", "text": "Use the avatar discussed above."},
            {"role": "agent", "text": "I will inspect the selected avatar."},
        ],
    )
    seed = loop.approval_seed(
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments={"role": "validation_triage", "task": "inspect it"},
    )

    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "subAgentTaskId": "history-task",
            "status": "completed",
            "result": {"ok": True},
            "summary": "inspection completed",
        },
    )

    assert prepared is not None
    assert prepared["params"]["history"] == [
        {"role": "user", "text": "Use the avatar discussed above."},
        {"role": "agent", "text": "I will inspect the selected avatar."},
    ]


def test_redacted_durable_shell_seed_preserves_the_pre_execution_action_identity() -> None:
    arguments = {
        "command": "Write-Output ok",
        "env": {"API_KEY": "secret-value"},
        "background": True,
    }
    loop = AgentTaskLoop("run the host check", session_id="session", client_turn_id="turn")
    requirement = loop.require_action(kind="shell", tool="shell", arguments=arguments)
    seed = loop.approval_seed(
        requested_kind="shell",
        requested_tool="shell",
        requested_arguments=arguments,
    )
    assert seed["requestedActionId"] == requirement["actionId"]

    redacted_seed = {
        **seed,
        "requestedArguments": {
            **arguments,
            "env": {"API_KEY": "<redacted>"},
        },
    }
    context = approval_task_context(
        redacted_seed,
        tool="shell",
        arguments=redacted_seed["requestedArguments"],
    )

    assert context is not None
    assert context["requestedActionId"] == requirement["actionId"]
    assert context["priorRequirements"][0]["actionId"] == requirement["actionId"]


def test_sub_agent_continuation_rejects_a_seed_for_a_different_parent_session() -> None:
    loop = AgentTaskLoop(
        "delegate review",
        session_id="victim-session",
        client_turn_id="victim-turn",
    )
    seed = loop.approval_seed(
        requested_kind="skill",
        requested_tool="vrcforge_delegate_subagent",
        requested_arguments={"role": "project_index_review", "task": "inspect"},
    )

    prepared = prepare_sub_agent_task_continuation(
        seed,
        {
            "subAgentTaskId": "foreign-task",
            "parentSessionId": "attacker-session",
            "status": "completed",
            "result": {"ok": True},
        },
    )

    assert prepared is None


@pytest.mark.parametrize('reference', ['omitted', 'empty', 'subset', 'all'])
def test_llm_completion_binds_only_cited_actions_without_rewriting_model_claim(reference) -> None:
    loop = AgentTaskLoop('inspect', session_id='current')
    ids = [loop.record_action(kind='skill', tool='read', arguments={'path': str(n)},
        raw_result={'ok': True}, outcome=ok_outcome())['actionId'] for n in range(2)]
    claim = {'satisfied': True}
    if reference != 'omitted':
        claim['evidenceActionIds'] = ids if reference == 'all' else ids[:1] if reference == 'subset' else []
    result = loop.gate_terminal({'planner': 'llm', 'nextStep': 'done', 'completionClaim': claim})
    assert result['nextStep'] == 'done'
    assert result['task']['status'] == 'reported'
    assert result['task'].get('evidenceActionIds', []) == claim.get('evidenceActionIds', [])
    assert 'taskCompletion' not in result
    assert result['completionClaim'] == claim


def test_llm_completion_never_credits_other_task_evidence_or_a_partial_report() -> None:
    loops = [AgentTaskLoop('inspect', session_id=session) for session in ('current', 'other')]
    ids = [loop.record_action(kind='skill', tool='read', arguments={'path': str(n)},
        raw_result={'ok': True}, outcome=ok_outcome())['actionId'] for n, loop in enumerate(loops)]
    assert ids[0] != ids[1]
    for claim in ({'satisfied': True, 'evidenceActionIds': [ids[1]]}, {'satisfied': False}, {}):
        result = loops[0].gate_terminal({'planner': 'llm', 'nextStep': 'done', 'completionClaim': claim})
        assert result['nextStep'] == 'done'
        if claim.get('satisfied') is False:
            assert result['taskCompletion'] == {'taskId': result['task']['taskId'], 'status': 'incomplete'}
            assert result['task']['status'] == 'incomplete'
        else:
            assert 'taskCompletion' not in result


@pytest.mark.parametrize('state', ['running', 'unverified'])
def test_native_final_does_not_complete_an_unfinished_write(state) -> None:
    loop = AgentTaskLoop('write then verify')
    loop.require_action(kind='write', tool='write', arguments={}, verification_profile='persisted_scene_write')
    raw = {'ok': True, 'persistedReadback': True, 'sceneSaved': state == 'running'}
    if state == 'running':
        raw['status'] = 'running'
    action = loop.record_action(kind='write', tool='write', arguments={}, raw_result=raw, outcome=ok_outcome())
    result = loop.gate_terminal({'planner': 'llm', 'nextStep': 'done', 'reply': 'Stopped',
                                'completionClaim': {'satisfied': False}})
    assert action['status'] != 'completed'
    assert result['nextStep'] != 'done'
    assert 'taskCompletion' not in result


def test_only_unresolved_citations_flag_an_otherwise_normal_report() -> None:
    loop = AgentTaskLoop("inspect materials")
    action = loop.record_action(
        kind="skill",
        tool="vrcforge_scan_materials",
        arguments={"avatarPath": "Avatar"},
        raw_result={"ok": True, "status": "executed"},
        outcome=ok_outcome("materials scanned"),
    )

    missing = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "done"})
    unknown = loop.gate_terminal(
        {
            "planner": "llm",
            "nextStep": "done",
            "reply": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": ["action_not_executed"],
            },
        }
    )
    accepted = loop.gate_terminal(
        {
            "planner": "llm",
            "nextStep": "done",
            "reply": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": [action["actionId"]],
            },
        }
    )

    # Without terminal re-judging, gate_terminal lets replies pass without minting taskCompletion.
    assert missing["nextStep"] == "done"
    assert "taskCompletion" not in missing
    assert unknown["nextStep"] == "done"
    assert "taskCompletion" not in unknown
    assert missing["task"]["status"] == accepted["task"]["status"] == "reported"
    assert unknown["task"]["status"] == "unconfirmed"
    assert unknown["task"]["unresolvedEvidenceActionIds"] == ["action_not_executed"]
    assert not unknown["task"]["evidenceActionIds"]
    assert accepted["task"]["evidenceActionIds"] == [action["actionId"]]
    assert accepted["nextStep"] == "done"
    assert "taskCompletion" not in accepted


def test_background_shell_running_cannot_be_claimed_complete() -> None:
    loop = AgentTaskLoop("run the worker")
    action = loop.record_action(
        kind="shell",
        tool="shell",
        arguments={"command": "python worker.py"},
        raw_result={
            "ok": True,
            "status": "running",
            "session": {"sessionId": "shell-1", "status": "running"},
        },
        outcome=ok_outcome("process started"),
    )

    gated = loop.gate_terminal(
        {
            "planner": "llm",
            "nextStep": "done",
            "reply": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": [action["actionId"]],
            },
        }
    )

    assert action["status"] == "running"
    assert gated["nextStep"] == "waiting_for_tool"
    assert gated["reply"] == "done"
    assert gated["businessStatus"]["code"] == "action_not_terminal"
    assert gated["completionGate"] == {
        "status": "running",
        "reason": "action_not_terminal",
    }


@pytest.mark.parametrize("tool", ["vrcforge_delegate_subagent", "vrcforge_resume_subagent", "shell"])
def test_running_action_takes_precedence_over_prior_visual_failure_without_erasing_it(tool) -> None:
    loop = AgentTaskLoop("correct clipping and verify again")
    audit = loop.record_action(
        kind="skill", tool="vrcforge_vision_audit_multi", arguments={"captureReceipt": "capture"},
        raw_result={"ok": True, "visualVerified": False, "coverageComplete": True, "captureEvidenceVerified": True},
        outcome=ok_outcome("clipping found"),
    )
    running = loop.record_action(
        kind="shell" if tool == "shell" else "skill", tool=tool, arguments={"task": "inspect correction"},
        raw_result={"ok": True, "status": "running", "taskId": "child"},
        outcome=ok_outcome("running"),
    )
    plan = {"nextStep": "done", "completionClaim": {"satisfied": True}, "reply": "done"}
    gated = loop.gate_terminal(plan)
    assert gated["nextStep"] == "waiting_for_tool"
    assert gated["task"]["status"] == "running"
    assert audit["status"] == "failed"
    assert audit["outcome"]["verification"]["state"] == "failed"

    loop.record_action(
        kind=running["kind"], tool=tool, arguments={"task": "inspect correction"},
        raw_result={"ok": True, "status": "completed"}, outcome=ok_outcome("inspection complete"),
    )
    assert loop.gate_terminal(plan)["nextStep"] == "tool_failed"
    assert loop.gate_terminal(plan)["completionGate"]["reason"] == "verification_failed"


def test_same_background_action_can_finish_before_the_completion_claim() -> None:
    loop = AgentTaskLoop("run the worker", session_id="session-shell")
    arguments = {"command": "python worker.py"}
    running = loop.record_action(
        kind="shell",
        tool="shell",
        arguments=arguments,
        raw_result={
            "ok": True,
            "status": "running",
            "session": {"sessionId": "shell-1", "status": "running"},
        },
        outcome=ok_outcome("worker started"),
    )
    finished = loop.record_action(
        kind="shell",
        tool="shell",
        arguments=arguments,
        raw_result={
            "ok": True,
            "status": "finished",
            "result": {"exitCode": 0, "stdout": "done", "stderr": ""},
        },
        outcome=ok_outcome("worker completed"),
    )

    gated = loop.gate_terminal(
        {
            "planner": "llm",
            "reply": "done",
            "nextStep": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": [finished["actionId"]],
            },
        }
    )

    assert finished["actionId"] == running["actionId"]
    assert finished["attempts"] == 2
    assert gated["nextStep"] == "done"
    assert gated["task"]["status"] == "reported"
    assert finished["status"] == "completed"
    assert gated["task"]["evidenceActionIds"] == [finished["actionId"]]


def test_shell_completion_requires_the_runtime_owned_zero_exit_verifier() -> None:
    loop = AgentTaskLoop("run the host check")
    arguments = {"command": "Write-Output ok"}
    requirement = loop.require_action(kind="shell", tool="shell", arguments=arguments)

    loop.record_action(
        kind="shell", tool="shell", arguments={"command": "Write-Output other"},
        raw_result={"ok": True, "status": "finished", "result": {"exitCode": 0}},
        outcome=ok_outcome("other command completed"),
    )
    assert loop.has_unmet_requirements()

    passed = loop.record_action(
        kind="shell",
        tool="shell",
        arguments=arguments,
        raw_result={"ok": True, "status": "finished", "result": {"exitCode": 0}},
        outcome=ok_outcome("host check completed"),
    )

    assert not loop.has_unmet_requirements()
    assert requirement["verificationProfile"] == "shell_exit_zero"
    assert passed["status"] == "completed"
    assert passed["outcome"]["verification"] == {
        "state": "passed",
        "checks": [{"kind": "exitCode", "state": "passed"}],
    }


def test_shell_zero_exit_verifier_does_not_turn_a_running_process_terminal() -> None:
    loop = AgentTaskLoop("run the worker")
    arguments = {"command": "python worker.py"}
    loop.require_action(kind="shell", tool="shell", arguments=arguments)

    running = loop.record_action(
        kind="shell",
        tool="shell",
        arguments=arguments,
        raw_result={
            "ok": True,
            "status": "running",
            "session": {"sessionId": "shell-1", "status": "running"},
        },
        outcome=ok_outcome("worker started"),
    )

    assert running["status"] == "running"


def test_corrected_action_supersedes_the_failed_branch_and_keeps_the_requirement() -> None:
    loop = AgentTaskLoop("inspect the selected avatar")
    bad_args = {"avatarPath": "AvatarRoot", "offset": -1}
    good_args = {"avatarPath": "AvatarRoot", "offset": 0}
    loop.require_action(kind="skill", tool="vrcforge_scan_materials", arguments=bad_args)
    failed = loop.record_action(
        kind="skill",
        tool="vrcforge_scan_materials",
        arguments=bad_args,
        raw_result={"ok": False, "status": "failed", "error": "invalid offset"},
        outcome={"status": "failed", "summary": "invalid offset"},
    )
    corrected = loop.record_action(
        kind="skill",
        tool="vrcforge_scan_materials",
        arguments=good_args,
        raw_result={"ok": True, "status": "executed", "result": {"materials": []}},
        outcome=ok_outcome("materials scanned"),
        correction_for_action_id=failed["actionId"],
    )

    gated = loop.gate_terminal(
        {
            "planner": "llm",
            "nextStep": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": [corrected["actionId"]],
            },
        }
    )

    assert gated["nextStep"] == "done"
    actions = gated["task"]["actions"]
    assert actions[0]["status"] == "superseded"
    assert actions[0]["supersededBy"] == corrected["actionId"]
    assert gated["task"]["requirements"][0]["actionId"] == corrected["actionId"]


def test_unrelated_diagnostic_action_cannot_supersede_a_failed_requirement() -> None:
    loop = AgentTaskLoop("inspect the selected avatar")
    bad_args = {"avatarPath": "Missing"}
    loop.require_action(kind="skill", tool="vrcforge_scan_materials", arguments=bad_args)
    failed = loop.record_action(
        kind="skill",
        tool="vrcforge_scan_materials",
        arguments=bad_args,
        raw_result={"ok": False, "status": "failed", "error": "missing avatar"},
        outcome={"status": "failed", "summary": "missing avatar"},
    )
    diagnostic = loop.record_action(
        kind="skill",
        tool="vrcforge_health",
        arguments={},
        raw_result={"ok": True, "status": "executed"},
        outcome=ok_outcome("runtime healthy"),
        correction_for_action_id=failed["actionId"],
    )

    snapshot = loop.snapshot()
    assert snapshot["actions"][0]["status"] == "failed"
    assert "correctedActionId" not in diagnostic
    assert snapshot["requirements"][0]["actionId"] == failed["actionId"]
    gated = loop.gate_terminal(
        {
            "planner": "llm",
            "nextStep": "done",
            "completionClaim": {
                "satisfied": True,
                "evidenceActionIds": [diagnostic["actionId"]],
            },
        }
    )
    assert gated["nextStep"] == "tool_failed"


def test_explicit_failed_completion_reply_survives_earlier_exploration_failure() -> None:
    loop = AgentTaskLoop("diagnose the runtime from retained logs")
    failed = loop.record_action(
        kind="shell",
        tool="shell",
        arguments={"command": "inspect logs"},
        raw_result={"ok": False, "status": "failed", "error": "project path is protected"},
        outcome={"status": "failed", "summary": "project path is protected"},
    )
    loop.record_action(
        kind="skill",
        tool="vrcforge_read_recent_logs",
        arguments={"source": "disk", "file": "startup.log"},
        raw_result={"ok": True, "status": "executed"},
        outcome={"status": "ok", "summary": "Logs show backend startup completed."},
    )
    gated = loop.gate_terminal(
        {
            "planner": "llm",
            "nextStep": "done",
            "reply": "已读取日志：后端实际启动成功；原 Shell 路径被保护，不能据此判断产品启动失败。",
            "completionClaim": {"satisfied": False},
        }
    )
    assert gated["nextStep"] == "tool_failed"
    assert gated["reply"].startswith("已读取日志")
    assert gated["completionGate"]["status"] == "failed"
    assert failed["status"] == "failed"


def test_structured_failure_survives_the_task_projection_for_the_next_plan() -> None:
    loop = AgentTaskLoop("inspect materials")
    loop.record_action(
        kind="skill",
        tool="vrcforge_scan_materials",
        arguments={},
        raw_result={"ok": False, "status": "failed"},
        outcome={
            "status": "failed",
            "summary": "Unity Core is still starting.",
            "error": {
                "type": "unity_core",
                "code": "unity_core_not_ready",
                "likelyCauses": ["Unity is compiling"],
                "nextActions": ["Wait for compilation"],
                "retryable": True,
            },
        },
    )

    observation = loop.planner_observations()[0]

    assert observation["outcome"]["error"] == {
        "type": "unity_core",
        "code": "unity_core_not_ready",
        "likelyCauses": ["Unity is compiling"],
        "nextActions": ["Wait for compilation"],
        "retryable": True,
    }


def test_create_gameobject_requires_persisted_scene_readback_and_ignores_console_verified_gate() -> None:
    loop = AgentTaskLoop("create one object")
    failed = loop.record_action(
        kind="write",
        tool="vrcforge_create_gameobject",
        arguments={"name": "Probe"},
        raw_result={"ok": True, "status": "applied", "gameObjectPath": "Probe"},
        outcome=ok_outcome("created"),
    )

    assert failed["status"] == "needs_user_action"
    assert failed["outcome"]["verification"]["state"] == "needs_user_action"
    assert loop.gate_terminal({"planner": "runtime", "nextStep": "done"})["nextStep"] == "needs_user_action"

    console_unverified_loop = AgentTaskLoop("create one object")
    console_unverified = console_unverified_loop.record_action(
        kind="write",
        tool="vrcforge_create_gameobject",
        arguments={"name": "Probe"},
        raw_result={
            "ok": True,
            "status": "applied",
            "persistedReadback": True,
            "sceneSaved": True,
            "consoleVerified": False,
        },
        outcome=ok_outcome("created"),
    )
    assert console_unverified["status"] == "completed"

    verified_loop = AgentTaskLoop("create one object")
    verified = verified_loop.record_action(
        kind="write",
        tool="vrcforge_create_gameobject",
        arguments={"name": "Probe"},
        raw_result={
            "ok": True,
            "status": "applied",
            "gameObjectPath": "Probe",
            "persistedReadback": True,
            "sceneSaved": True,
            "consoleVerified": True,
        },
        outcome=ok_outcome("created"),
    )

    assert verified["status"] == "completed"
    assert verified["outcome"]["verification"]["state"] == "passed"


def test_declared_verification_profile_is_executed_for_the_required_action() -> None:
    loop = AgentTaskLoop("apply a persisted Unity change")
    arguments = {"target": "Avatar"}
    loop.require_action(
        kind="write",
        tool="fixture_unity_write",
        arguments=arguments,
        verification_profile="persisted_scene_write",
    )

    failed = loop.record_action(
        kind="write",
        tool="fixture_unity_write",
        arguments=arguments,
        raw_result={"ok": True, "persistedReadback": True, "sceneSaved": False},
        outcome=ok_outcome("applied"),
    )

    assert failed["status"] == "needs_user_action"
    assert failed["outcome"]["verification"]["checks"] == [
        {"kind": "persistedReadback", "state": "passed"},
        {"kind": "sceneSaved", "state": "failed"},
    ]


def test_multi_angle_visual_requires_managed_capture_evidence_verification() -> None:
    loop = AgentTaskLoop("visually verify the managed capture")
    arguments = {"captureReceipt": "opaque-receipt"}
    loop.require_action(
        kind="skill",
        tool="vrcforge_vision_audit_multi",
        arguments=arguments,
        verification_profile="multi_angle_visual",
    )
    missing = loop.record_action(
        kind="skill",
        tool="vrcforge_vision_audit_multi",
        arguments=arguments,
        raw_result={"ok": True, "visualVerified": True, "coverageComplete": True},
        outcome=ok_outcome("visual audit passed"),
    )

    assert missing["status"] == "failed"
    assert missing["outcome"]["verification"]["checks"][-1] == {
        "kind": "captureEvidenceVerified",
        "state": "failed",
    }


def test_unknown_declared_verification_profile_fails_closed() -> None:
    loop = AgentTaskLoop("verify the requested action")
    loop.require_action(
        kind="skill",
        tool="vrcforge_health",
        arguments={},
        verification_profile="typo_profile",
    )
    action = loop.record_action(
        kind="skill",
        tool="vrcforge_health",
        arguments={},
        raw_result={"ok": True, "status": "executed"},
        outcome=ok_outcome("health checked"),
    )

    assert action["status"] == "needs_user_action"
    assert action["outcome"]["error"]["code"] == "verification_profile_unknown"
    gated = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "done"})
    assert gated["nextStep"] == "needs_user_action"


def test_failed_visual_verification_is_not_reported_as_a_unity_write_failure() -> None:
    loop = AgentTaskLoop("inspect the managed views")
    result = loop.record_action(
        kind="skill", tool="vrcforge_vision_audit_multi", arguments={"captureReceipt": "managed"},
        raw_result={"ok": True, "visualVerified": False, "coverageComplete": True,
                    "captureEvidenceVerified": True},
        outcome=ok_outcome("visual findings"),
    )
    assert result["status"] == "failed"
    assert "visual audit" in result["outcome"]["summary"]
    assert "Unity write" not in result["outcome"]["summary"]
    assert result["outcome"]["verification"]["checks"][0] == {"kind": "visualVerified", "state": "failed"}
    assert loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "done"})["nextStep"] != "done"


def test_approval_context_binds_identity_and_verifies_terminal_result() -> None:
    loop = AgentTaskLoop(
        "create one object",
        session_id="session-1",
        turn_id="turn-1",
        client_turn_id="client-1",
        project_root="D:/Unity/Project",
    )
    arguments = {"name": "Probe", "projectRoot": "D:/Unity/Project"}
    context = approval_task_context(
        loop.approval_seed(),
        tool="vrcforge_create_gameobject",
        arguments=arguments,
    )

    assert context is not None
    assert context["schema"] == TASK_APPROVAL_CONTEXT_SCHEMA
    assert context["actionId"] == canonical_action_id(
        "write", "vrcforge_create_gameobject", arguments
    )
    assert context["sessionId"] == "session-1"

    incomplete = approval_completion(
        context,
        raw_result={"ok": True, "gameObjectPath": "Probe"},
        outcome=ok_outcome("created"),
    )
    complete = approval_completion(
        context,
        raw_result={
            "ok": True,
            "gameObjectPath": "Probe",
            "persistedReadback": True,
            "sceneSaved": True,
            "consoleVerified": True,
        },
        outcome=ok_outcome("created"),
    )

    assert incomplete is not None and incomplete["status"] == "needs_user_action"
    assert complete is not None and complete["status"] == "running"
    assert AgentTaskLoop.from_approval_context(context, complete).completed_action_ids() == [context["actionId"]]


def test_approval_continuation_restores_prior_actions_budget_and_identity() -> None:
    loop = AgentTaskLoop(
        "inspect then create",
        session_id="session-1",
        turn_id="turn-1",
        client_turn_id="client-1",
        project_root="D:/Unity/Project",
        agent_name="desktop-agent",
        provider="deepseek",
        model="deepseek-v4-flash",
    )
    prior = loop.record_action(
        kind="skill",
        tool="vrcforge_scan_materials",
        arguments={"avatarPath": "Avatar"},
        raw_result={"ok": True, "status": "executed"},
        outcome=ok_outcome("materials scanned"),
    )
    loop.activate_skill_policy(
        name="fixture-skill",
        scope="Create the requested object.",
        allowed_tools=["vrcforge_create_gameobject"],
        disallowed_tools=["vrcforge_shell_execute"],
    )
    requested = {"name": "Probe", "projectRoot": "D:/Unity/Project"}
    context = approval_task_context(
        loop.approval_seed(
            tool_calls_used=2,
            exposure_layer="execution",
            requested_tool="vrcforge_create_gameobject",
            requested_arguments=requested,
        ),
        tool="vrcforge_create_gameobject",
        arguments={**requested, "prepared": True},
    )
    assert context is not None
    completion = approval_completion(
        context,
        raw_result={"ok": True, "persistedReadback": True, "sceneSaved": True},
        outcome=ok_outcome("created"),
    )
    assert completion is not None

    resumed = AgentTaskLoop.from_approval_context(context, completion)
    observations = resumed.planner_observations()

    assert resumed.task_id == loop.task_id
    assert resumed.tool_calls_used == 2
    assert resumed.exposure_layer == "execution"
    assert [item["actionId"] for item in observations if item.get("actionId")] == [
        prior["actionId"],
        completion["actionId"],
    ]
    assert observations[0] == {
        "kind": "skill_context",
        "status": "loaded",
        "synthetic": True,
        "skillContext": {
            "status": "active",
            "name": "fixture-skill",
            "source": {},
            "scope": "Create the requested object.",
        },
        "skillPolicy": {
            "name": "fixture-skill",
            "allowedTools": [],
            "recommendedTools": ["vrcforge_create_gameobject"],
            "permissionMode": "",
            "disallowedTools": ["vrcforge_shell_execute"],
            "activeGuards": [{"name": "fixture-skill", "permissionMode": "",
                              "disallowedTools": ["vrcforge_shell_execute"]}],
        },
    }
    assert context["requestedArguments"] == requested
    assert resumed.skill_policy_block_reason("vrcforge_create_gameobject") == ""
    assert resumed.skill_policy_block_reason("vrcforge_shell_execute") == "skill_tool_disallowed"


def test_capture_approval_continuation_returns_only_bounded_receipt_to_planner() -> None:
    loop = AgentTaskLoop(
        "capture and visually verify",
        session_id="session-visual",
        client_turn_id="turn-visual",
    )
    arguments = {"angles": ["front", "back"]}
    context = approval_task_context(
        loop.approval_seed(
            requested_tool="vrcforge_capture_multi_screenshot",
            requested_arguments=arguments,
        ),
        tool="vrcforge_capture_multi_screenshot",
        arguments=arguments,
    )
    assert context is not None
    completion = approval_completion(
        context,
        raw_result={
            "ok": True,
            "evidence": [{"ref": "visual_123", "kind": "managed_visual_capture"}],
        },
        outcome=ok_outcome("captured"),
    )
    assert completion is not None
    prepared = prepare_approval_task_continuation(
        {"id": "approval-visual", "taskContext": context},
        {
            "status": "applied",
            "taskCompletion": completion,
            "result": {
                "data": {
                    "captureReceipt": "opaque-capability",
                    "captureEvidenceId": "visual_123",
                    "angles": ["front", "back"],
                },
                "privatePath": "D:/private/vision_front.png",
            },
        },
    )

    assert prepared is not None
    assert prepared["taskContinuation"]["source"] == "approval_finished"
    observation = prepared["taskContinuation"]["plannerObservation"]
    assert observation["result"] == {
        "captureReceipt": "opaque-capability",
        "captureEvidenceId": "visual_123",
        "angles": ["front", "back"],
    }
    assert "privatePath" not in str(observation)


def test_legacy_skill_excerpts_expire_and_all_tool_rules_survive_approval() -> None:
    loop = AgentTaskLoop("follow the loaded skill", session_id="session-1")
    loop.activate_skill_policy(
        name="n" * 200,
        scope="Apply the selected guide.",
        allowed_tools=["allowed", "allowed", *(f"allow-{index}" for index in range(40))],
        disallowed_tools=["denied", "denied", *(f"deny-{index}" for index in range(40))],
    )

    seed = loop.approval_seed(
        requested_tool="vrcforge_create_gameobject",
        requested_arguments={"name": "Probe"},
    )
    # A suspended task may predate the separate scope and policy projection.
    policy = seed.pop("skillPolicy")
    seed["skillContext"].update(policy, instructions="Historical guide preview",
                                constraints=["Old positional sample"], coverage={"complete": False})
    context = approval_task_context(
        seed,
        tool="vrcforge_create_gameobject",
        arguments={"name": "Probe"},
    )

    assert context is not None
    skill_context = context["skillContext"]
    assert skill_context == {"name": "n" * 160, "scope": "Apply the selected guide.", "source": {}, "status": "active"}
    assert context["skillPolicy"] == policy
    assert len(policy["recommendedTools"]) == len(policy["disallowedTools"]) == 41

    completion = approval_completion(
        context,
        raw_result={"ok": True, "persistedReadback": True, "sceneSaved": True},
        outcome=ok_outcome("created"),
    )
    assert completion is not None
    resumed = AgentTaskLoop.from_approval_context(context, completion)
    synthetic = resumed.planner_observations()[0]

    assert synthetic["synthetic"] is True
    assert synthetic["skillContext"] == skill_context
    assert "result" not in synthetic
    assert resumed.skill_policy_block_reason("allowed") == ""
    assert resumed.skill_policy_block_reason("denied") == "skill_tool_disallowed"
    assert resumed.skill_policy_block_reason("allow-39") == ""
    assert resumed.skill_policy_block_reason("deny-39") == "skill_tool_disallowed"


def test_rejected_approval_is_a_terminal_needs_user_action_outcome() -> None:
    loop = AgentTaskLoop("create one object", session_id="session-1")
    context = approval_task_context(
        loop.approval_seed(
            tool_calls_used=1,
            exposure_layer="execution",
            requested_tool="vrcforge_create_gameobject",
            requested_arguments={"name": "Probe"},
        ),
        tool="vrcforge_create_gameobject",
        arguments={"name": "Probe"},
    )

    completion = rejected_approval_completion(context)

    assert completion is not None
    assert completion["status"] == "needs_user_action"
    assert completion["outcome"]["status"] == "denied"


def test_requested_approval_revision_resumes_same_task_once() -> None:
    loop = AgentTaskLoop(
        "create one object",
        session_id="session-1",
        client_turn_id="turn-1",
    )
    requested_arguments = {"name": "Probe", "projectRoot": "D:/Unity/Project"}
    context = approval_task_context(
        loop.approval_seed(
            tool_calls_used=1,
            exposure_layer="execution",
            requested_tool="vrcforge_create_gameobject",
            requested_arguments=requested_arguments,
        ),
        tool="vrcforge_create_gameobject",
        arguments=requested_arguments,
    )

    prepared = prepare_approval_task_continuation(
        {
            "id": "approval-1",
            "taskContext": context,
            "revisionReason": "Use a different object name.",
            "revisionNote": "Keep the same parent.",
            "denyReasonCode": "wrong_arguments",
        },
        revision_requested=True,
    )

    assert prepared is not None
    assert prepared["params"]["clientTurnId"] == "turn-1:revision:approval-1"
    continuation = prepared["taskContinuation"]
    assert continuation["source"] == "approval_revision_requested"
    assert continuation["terminalPlan"] is None
    assert continuation["context"]["approvalRevisionUsed"] is True
    assert continuation["plannerObservation"]["result"] == {
        "reasonCode": "wrong_arguments",
        "reason": "Use a different object name.",
        "note": "Keep the same parent.",
    }

    resumed = AgentTaskLoop.from_approval_context(
        continuation["context"],
        continuation["completion"],
    )
    assert resumed.approval_seed()["approvalRevisionUsed"] is True


def test_read_only_skill_requirement_defaults_to_canonical_verification() -> None:
    loop = AgentTaskLoop("inspect the desktop", session_id="session-1")

    requirement = loop.require_action(
        kind="skill",
        tool="vrcforge_agent_desktop_action",
        arguments={"action": "list_windows"},
    )

    assert requirement["verificationProfile"] == "canonical_tool_result"


def test_resumed_task_projects_bounded_historical_action_identity() -> None:
    loop = AgentTaskLoop("inspect then continue", session_id="session-1")
    arguments = {"action": "computer_use"}
    requirement = loop.require_action(
        kind="skill",
        tool="vrcforge_agent_desktop_action",
        arguments=arguments,
    )
    loop.record_action(
        kind="skill",
        tool="vrcforge_agent_desktop_action",
        arguments=arguments,
        raw_result={"ok": True},
        outcome=ok_outcome("desktop ready"),
        action_id=requirement["actionId"],
        pre_provider=True,
    )

    steps = loop.historical_steps()

    assert steps == [
        {
            "index": 0,
            "kind": "skill",
            "tool": "vrcforge_agent_desktop_action",
            "status": "completed",
            "actionId": requirement["actionId"],
            "historical": True,
            "preProvider": True,
        }
    ]


def test_provider_request_count_survives_an_async_task_boundary() -> None:
    loop = AgentTaskLoop("continue after approval", session_id="session-1", model_turns_used=4097)
    seed = loop.approval_seed(
        requested_tool="vrcforge_capture_multi_screenshot",
        requested_arguments={"angles": ["front", "back"]},
        provider_request_count=150,
    )
    context = approval_task_context(
        seed,
        tool="vrcforge_capture_multi_screenshot",
        arguments={"angles": ["front", "back"]},
    )
    assert context is not None
    completion = approval_completion(
        context,
        raw_result={"ok": True},
        outcome=ok_outcome("captured"),
    )
    assert completion is not None

    resumed = AgentTaskLoop.from_approval_context(context, completion)

    assert resumed.model_turns_used == 4097
    assert resumed.provider_request_count == 150
    assert resumed.approval_seed()["providerRequestCount"] == 150


def test_usage_seed_preserves_turn_identity_and_binds_separate_runtime_parent() -> None:
    loop = AgentTaskLoop("continue after approval", session_id="session-seed", turn_id="turn-original")
    parent_usage = {
        "exact": True,
        "inputTokens": 11,
        "outputTokens": 5,
        "totalTokens": 16,
    }
    seed = loop.approval_seed(
        requested_tool="vrcforge_capture_multi_screenshot",
        requested_arguments={"angles": ["front"]},
        provider_request_count=2,
        provider_usage=parent_usage,
        usage_parent_turn_id="turn-parent",
    )
    context = approval_task_context(
        seed,
        tool="vrcforge_capture_multi_screenshot",
        arguments={"angles": ["front"]},
    )
    assert context is not None
    assert seed["turnId"] == "turn-original"
    assert seed["usageParentTurnId"] == "turn-parent"
    assert context["turnId"] == "turn-original"
    assert context["usageParentTurnId"] == "turn-parent"
    assert len(context["providerUsageSnapshotSha256"]) == 64

    resumed = AgentTaskLoop.from_approval_context(
        context,
        approval_completion(context, raw_result={"ok": True}, outcome=ok_outcome()),
    )
    next_seed = resumed.approval_seed(
        requested_tool="vrcforge_capture_multi_screenshot",
        requested_arguments={"angles": ["back"]},
        provider_request_count=3,
        provider_usage={
            "exact": True,
            "inputTokens": 14,
            "outputTokens": 6,
            "totalTokens": 20,
        },
        usage_parent_turn_id="turn-current",
    )
    assert next_seed["turnId"] == "turn-original"
    assert next_seed["usageParentTurnId"] == "turn-current"
    assert next_seed["providerUsageSnapshotSha256"] != seed["providerUsageSnapshotSha256"]


def test_malformed_usage_seed_digest_is_preserved_as_unknown_marker() -> None:
    from request_usage_reconciliation import reconcile_request_usage

    loop = AgentTaskLoop("continue after approval", session_id="session-seed-invalid")
    seed = loop.approval_seed(provider_request_count=2, provider_usage={
        "exact": True, "inputTokens": 2, "outputTokens": 1, "totalTokens": 3,
    }, usage_parent_turn_id="turn-parent")
    seed["providerUsageSnapshotSha256"] = "not-a-digest"
    context = approval_task_context(seed, tool="shell", arguments={})
    assert context is not None
    assert context["providerUsageSnapshotSha256"] == ""
    result = reconcile_request_usage(
        chain_id=context["taskId"],
        expected_chain_id=context["taskId"],
        parent_turn_id=context["usageParentTurnId"],
        expected_parent_turn_id=context["usageParentTurnId"],
        turn_id="turn-next",
        parent_request_count=context["providerRequestCount"],
        parent_usage=context["providerUsage"],
        observed_delta={
            "exact": True,
            "requestCount": 1,
            "inputTokens": 1,
            "outputTokens": 1,
            "totalTokens": 2,
        },
        cumulative_usage={
            "exact": True,
            "requestCount": 3,
            "inputTokens": 3,
            "outputTokens": 2,
            "totalTokens": 5,
        },
        expected_parent_snapshot_sha256=context["providerUsageSnapshotSha256"],
    )
    assert result["status"] == "unknown"
    assert result["reason"] == "parent_snapshot_missing"


def test_provider_usage_survives_an_async_task_boundary_without_readding() -> None:
    loop = AgentTaskLoop(
        "continue after approval",
        session_id="session-usage",
        provider_usage={
            "exact": True,
            "inputTokens": 11,
            "outputTokens": 5,
            "totalTokens": 16,
            "cacheReadTokens": 3,
        },
    )
    seed = loop.approval_seed(
        requested_tool="vrcforge_capture_multi_screenshot",
        requested_arguments={"angles": ["front"]},
        provider_request_count=2,
    )
    assert seed["providerUsage"]["totalTokens"] == 16
    assert merge_provider_usage(
        seed["providerUsage"],
        {"exact": True, "inputTokens": 7, "outputTokens": 2, "totalTokens": 9, "cacheReadTokens": 1},
    ) == {
        "exact": True,
        "inputTokens": 18,
        "outputTokens": 7,
        "totalTokens": 25,
        "cacheReadTokens": 4,
    }
    assert merge_provider_usage(
        merge_provider_usage(
            seed["providerUsage"],
            {"exact": True, "inputTokens": 7, "outputTokens": 2, "totalTokens": 9, "cacheReadTokens": 1},
        ),
        {"exact": True, "inputTokens": 3, "outputTokens": 1, "totalTokens": 4, "cacheReadTokens": 0},
    )["totalTokens"] == 29
    context = approval_task_context(
        seed,
        tool="vrcforge_capture_multi_screenshot",
        arguments={"angles": ["front"]},
    )
    assert context is not None
    completion = approval_completion(
        context,
        raw_result={"ok": True},
        outcome=ok_outcome("captured"),
    )
    assert completion is not None
    resumed = AgentTaskLoop.from_approval_context(context, completion)
    assert resumed.provider_usage["totalTokens"] == 16


def test_provider_usage_becomes_inexact_when_resumed_response_has_no_usage() -> None:
    assert merge_provider_usage(
        {"exact": True, "inputTokens": 11, "outputTokens": 5, "totalTokens": 16},
        {},
    ) == {
        "exact": False,
        "inputTokens": 11,
        "outputTokens": 5,
        "totalTokens": 16,
        "unavailableReason": "provider_usage_missing",
    }


def test_provider_usage_with_one_missing_primary_field_is_inexact() -> None:
    merged = merge_provider_usage(
        {"exact": True, "inputTokens": 11, "outputTokens": 5, "totalTokens": 16},
        {"exact": True, "inputTokens": 7, "outputTokens": 2},
    )
    assert merged["exact"] is False
    assert merged["unavailableReason"] == "provider_usage_incomplete"


def test_cache_usage_is_omitted_when_only_one_response_reports_it() -> None:
    merged = merge_provider_usage(
        {"exact": True, "inputTokens": 11, "outputTokens": 5, "totalTokens": 16, "cacheReadTokens": 3},
        {"exact": True, "inputTokens": 7, "outputTokens": 2, "totalTokens": 9},
    )
    assert merged["exact"] is True
    assert "cacheReadTokens" not in merged


def test_tool_call_count_survives_an_async_task_boundary_beyond_three() -> None:
    loop = AgentTaskLoop("continue after approval", session_id="session-1")
    seed = loop.approval_seed(
        requested_tool="vrcforge_apply_shader_tuning",
        requested_arguments={"avatarPath": "Avatar"},
        tool_calls_used=7,
    )
    context = approval_task_context(
        seed,
        tool="vrcforge_apply_shader_tuning",
        arguments={"avatarPath": "Avatar"},
    )
    assert context is not None
    completion = approval_completion(
        context,
        raw_result={"ok": True},
        outcome=ok_outcome("applied"),
    )
    assert completion is not None

    resumed = AgentTaskLoop.from_approval_context(context, completion)

    assert resumed.tool_calls_used == 7
    assert resumed.approval_seed()["toolCallsUsed"] == 7


def test_managed_capture_identity_survives_approval_with_full_action_history() -> None:
    loop = AgentTaskLoop("capture, inspect, then audit", session_id="session-visual")
    capture_arguments = {"angles": ["front", "back"]}
    capture_requirement = loop.require_action(
        kind="write",
        tool="vrcforge_capture_multi_screenshot",
        arguments=capture_arguments,
    )
    capture = loop.record_action(
        kind="write",
        tool="vrcforge_capture_multi_screenshot",
        arguments=capture_arguments,
        raw_result={"ok": True},
        outcome={
            **ok_outcome("captured"),
            "evidence": [{"ref": "visual-1", "kind": "managed_visual_capture"}],
        },
        action_id=capture_requirement["actionId"],
    )
    for index in range(3):
        arguments = {"probe": index}
        requirement = loop.require_action(
            kind="skill",
            tool=f"vrcforge_read_probe_{index}",
            arguments=arguments,
        )
        loop.record_action(
            kind="skill",
            tool=f"vrcforge_read_probe_{index}",
            arguments=arguments,
            raw_result={"ok": True},
            outcome=ok_outcome(f"probe {index}"),
            action_id=requirement["actionId"],
        )

    seed = loop.approval_seed()
    context = approval_task_context(
        seed,
        tool="vrcforge_vision_audit_multi",
        arguments={"captureReceipt": "opaque"},
    )

    assert capture["actionId"] in {
        item["actionId"] for item in seed["actions"]
    }
    assert seed["managedVisualCaptureActionIds"] == [capture["actionId"]]
    assert context is not None
    assert context["managedVisualCaptureActionIds"] == [capture["actionId"]]


def test_visual_capture_and_audit_use_registered_completion_verifiers() -> None:
    loop = AgentTaskLoop("capture and visually audit", session_id="session-visual")
    capture = loop.require_action(
        kind="write",
        tool="vrcforge_capture_multi_screenshot",
        arguments={"angles": ["front", "back"]},
    )
    visual = loop.require_action(
        kind="skill",
        tool="vrcforge_vision_audit_multi",
        arguments={"captureReceipt": "opaque"},
    )

    assert capture["verificationProfile"] == "canonical_tool_result"
    assert visual["verificationProfile"] == "multi_angle_visual"

    incomplete = loop.record_action(
        kind="skill",
        tool="vrcforge_vision_audit_multi",
        arguments={"captureReceipt": "opaque"},
        raw_result={
            "ok": True,
            "visualVerified": True,
            "coverageComplete": True,
        },
        outcome=ok_outcome("partial audit"),
        action_id=visual["actionId"],
    )
    assert incomplete["status"] == "failed"
    assert incomplete["outcome"]["verification"]["state"] == "failed"


@pytest.mark.parametrize(
    "blocked_kind,expected_step",
    [
        ("failed", "tool_failed"),
        ("pending", "needs_user_action"),
        ("unverified", "needs_user_action"),
        ("missing_requirement", "done"),
    ],
)
def test_approval_resume_preserves_older_unresolved_completion_evidence(
    blocked_kind: str, expected_step: str,
) -> None:
    loop = AgentTaskLoop(
        "Complete the required operation, inspect diagnostics, then apply the approved change",
        session_id="older-unresolved-approval",
    )
    required = loop.require_action(
        kind="skill", tool="required_operation", arguments={"target": "original"},
        verification_profile="persisted_scene_write" if blocked_kind == "unverified" else "",
    )
    if blocked_kind != "missing_requirement":
        raw = {"ok": blocked_kind != "failed"}
        outcome = ok_outcome("required operation returned")
        if blocked_kind == "failed":
            raw.update(status="failed", error="required inspection failed")
            outcome = {"status": "failed", "summary": "required inspection failed"}
        elif blocked_kind == "pending":
            raw["status"] = "pending"
            outcome = {"status": "needs_user_action", "summary": "required operation is pending"}
        # The unverified branch really lacks persistedReadback/sceneSaved;
        # use the existing verifier rather than manufacturing its verdict.
        loop.record_action(
            kind="skill", tool="required_operation", arguments={"target": "original"},
            action_id=required["actionId"], raw_result=raw, outcome=outcome,
        )

    for index in range(4):
        arguments = {"probe": index}
        loop.require_action(kind="skill", tool="diagnostic_read", arguments=arguments)
        loop.record_action(
            kind="skill", tool="diagnostic_read", arguments=arguments,
            raw_result={"ok": True}, outcome=ok_outcome("diagnostic read complete"),
        )

    def terminal_claim(owner: AgentTaskLoop) -> dict:
        return {
            "planner": "llm", "nextStep": "done", "reply": "All required work is complete.",
            "completionClaim": {"satisfied": True, "evidenceActionIds": owner.completed_action_ids()},
        }

    before = loop.gate_terminal(terminal_claim(loop))
    assert before["nextStep"] == expected_step
    seed = loop.approval_seed(
        requested_tool="approved_change", requested_arguments={"target": "second"},
    )
    context = approval_task_context(seed, tool="approved_change", arguments={"target": "second"})
    assert context is not None
    completion = approval_completion(
        context, raw_result={"ok": True}, outcome=ok_outcome("approved change complete"),
    )
    assert completion is not None and completion["status"] == "running"
    resumed = AgentTaskLoop.from_approval_context(context, completion)
    assert context["actionId"] in resumed.completed_action_ids()
    after = resumed.gate_terminal(terminal_claim(resumed))

    assert after["nextStep"] == expected_step, (
        f"Approval continuation erased {blocked_kind}: "
        f"before={before['nextStep']}, after={after['nextStep']}"
    )
    assert any(
        item["actionId"] == required["actionId"]
        for item in resumed.snapshot()["requirements"]
    )
    if blocked_kind != "missing_requirement":
        assert any(
            item["actionId"] == required["actionId"]
            for item in resumed.snapshot()["actions"]
        )


def test_current_question_wait_precedes_older_failed_action_without_erasing_it() -> None:
    loop = AgentTaskLoop("repair and ask before continuing", session_id="question-priority")
    loop.record_action(
        kind="skill",
        tool="vrcforge_load_internal_tool_block",
        arguments={"block": "core"},
        raw_result={"status": "failed"},
        outcome={"status": "failed", "summary": "old loader failure"},
    )
    loop.record_action(
        kind="skill",
        tool="vrcforge_ask_user",
        arguments={"question": "Continue after the correction?"},
        raw_result={"status": "needs_user_action"},
        outcome={
            "status": "needs_user_action",
            "summary": "Continue after the correction?",
        },
    )

    gated = loop.gate_terminal({"planner": "llm", "nextStep": "done", "reply": "done"})

    assert gated["nextStep"] == "needs_user_action"
    assert gated["reply"] == "done"
    assert gated["businessStatus"] == {"code": "question_pending", "message": "Continue after the correction?"}
    assert gated["task"]["status"] == "needs_user_action"
    actions = gated["task"]["actions"]
    assert any(item["status"] == "failed" for item in actions)
    assert any(item["status"] == "needs_user_action" for item in actions)


@pytest.mark.parametrize("tool", ["vrcforge_delegate_subagent", "vrcforge_resume_subagent"])
def test_running_child_waits_before_a_prior_unverified_write_but_does_not_verify_it(tool):
    from agent_runtime_event_projection import is_sub_agent_wait
    from backend.sessions.runs import AgentRuntimeRunLedger

    loop = AgentTaskLoop("Inspect the menu result", session_id="owner")
    loop.record_action(kind="write", tool="vrcforge_execute_unity_editor_menu", arguments={},
                       raw_result={"status": "pending"}, outcome={"status": "pending", "safeToRetry": False})
    child = loop.record_action(kind="skill", tool=tool, arguments={"task": "Inspect the window"},
                               raw_result={"status": "running"}, outcome={"status": "ok"})
    plan = {"nextStep": "done", "completionClaim": {"satisfied": True}}
    waiting = loop.gate_terminal(plan)
    assert is_sub_agent_wait(waiting)
    assert AgentRuntimeRunLedger.turn_run_status(
        top_plan=waiting, shell_payload=None, skill_payload=None, write_payload=None, approval_id=""
    ) == "parked"
    assert loop.gate_terminal({"nextStep": "cancelled"})["nextStep"] == "cancelled"
    loop.record_action(kind="skill", tool=tool, action_id=child["actionId"], arguments={},
                       raw_result={"status": "completed"}, outcome={"status": "done"})
    after = loop.gate_terminal(plan)
    assert after["nextStep"] == "paused"
    assert after["completionGate"]["reason"] == "write_readback_pending"


def test_cited_pending_write_keeps_model_reply_and_offers_receipt_read():
    from agent_tool_result_contract import normalize_agent_tool_result

    loop = AgentTaskLoop("Perform and inspect the write")
    route = {"tool": "read_receipt", "arguments": {"executionId": "existing-write"}}
    raw = {"status": "pending", "committed": True, "nextAction": route}
    action = loop.record_action(kind="write", tool="update", arguments={}, raw_result=raw,
                                outcome=normalize_agent_tool_result(raw, write=True, fallback_summary="Update"))
    plan = {"planner": "llm", "nextStep": "done", "reply": "已发起写入，等待读回。",
            "completionClaim": {"satisfied": True, "evidenceActionIds": [action["actionId"]]}}

    gated = loop.gate_terminal(plan)

    assert gated["nextStep"] == "done"
    assert gated["reply"] == plan["reply"]
    assert gated["completionClaim"]["evidenceActionIds"] == []
    assert gated["task"]["actions"][0]["outcome"]["nextAction"] == route
    assert gated["task"]["actions"][0]["status"] == "pending"
    assert not loop.completed_action_ids()


def test_inconclusive_write_points_to_receipt_read_and_does_not_block_later_work():
    from agent_tool_result_contract import normalize_agent_tool_result

    loop = AgentTaskLoop("Perform and inspect the write")
    request = {"tool": "read_receipt", "arguments": {"executionId": "existing-write"}}
    raw = {"operationStatus": "unknown", "completionKnown": False, "nextAction": request,
           "executionId": "existing-write"}
    loop.record_action(kind="write", tool="update", arguments={}, raw_result=raw,
                       outcome=normalize_agent_tool_result(raw, write=True, fallback_summary="Update"))
    plan = {"planner": "llm", "nextStep": "done", "reply": "done"}
    gated = loop.gate_terminal(plan)
    assert gated["nextStep"] == "done"
    assert gated["task"]["actions"][0]["outcome"]["nextAction"] == request
    assert gated["task"]["actions"][0]["outcome"]["safeToRetry"] is False
    assert not loop.completed_action_ids()
    final = {"ok": True, "readbackVerified": True, "executionId": "existing-write", "status": "completed"}
    loop.record_action(kind="skill", tool="read_receipt", arguments=request["arguments"], raw_result=final,
                       outcome=normalize_agent_tool_result(final, write=False, fallback_summary="Read receipt"))
    assert loop.gate_terminal(plan)["task"]["actions"][0]["status"] == "unknown"
    assert loop.reconcile_write_notice({"executionId": "existing-write", "targetTool": "update",
                                        "status": "done", "autoReconcileStatus": "done", "readback": {"value": 3}})
    assert loop.gate_terminal(plan)["task"]["actions"][0]["status"] == "completed"

def test_checkpoint_from_applied_write_is_inline_after_approval_continuation() -> None:

    tool = "vrcforge_duplicate_project_asset"
    loop = AgentTaskLoop("Duplicate a temporary asset", session_id="session", project_root="D:/Unity")
    args = {"destinationAssetPath": "Assets/Temporary.mat"}
    action = loop.record_action(
        kind="write", tool=tool, arguments=args,
        raw_result={
            "status": "applied",
            "approval": {"id": "appr_copy", "status": "applied", "targetTool": tool},
            "checkpoint": {"id": "ckpt_copy", "ok": True},
        },
        outcome={"status": "ok", "summary": "Copy complete"},
    )
    assert action["writeTransaction"]["checkpointId"] == "ckpt_copy"

    next_tool = "vrcforge_set_material_shader"
    seed = loop.approval_seed(requested_kind="write", requested_tool=next_tool)
    context = approval_task_context(seed, tool=next_tool, arguments=args)
    assert context is not None
    continued = AgentTaskLoop.from_approval_context(
        context,
        {"status": "completed", "tool": next_tool, "outcome": {"status": "ok"}},
        execution={
            "status": "applied",
            "approval": {"id": "appr_edit", "status": "applied", "targetTool": next_tool},
            "checkpoint": {"id": "ckpt_edit", "ok": True},
        },
    )
    observations = {item["tool"]: item for item in continued.planner_observations()}
    for name, checkpoint in ((tool, "ckpt_copy"), (next_tool, "ckpt_edit")):
        step = observations[name]
        assert step["checkpointId"] == checkpoint
        text = context_assembly.complete_model_information(None, step, native_contract=True)
        assert "checkpointId=" + checkpoint in text

    pending = loop.record_action(
        kind="write", tool=next_tool, arguments=args,
        raw_result={
            "status": "pending",
            "approval": {"id": "appr_pending", "status": "pending"},
            "checkpoint": {"id": "ckpt_pending", "ok": True},
        },
        outcome={"status": "needs_user_action"},
    )
    assert "writeTransaction" not in pending


def test_report_of_rejected_preview_keeps_the_action_failed() -> None:
    from backend.sessions.runs import AgentRuntimeRunLedger
    from background_goal_runtime import classify_runtime_plan_outcome

    loop = AgentTaskLoop("Report the rejection of a read-only preview")
    action = loop.record_action(
        kind="skill", tool="vrcforge_preview_scene_object_duplicate", arguments={},
        raw_result={"ok": False},
        outcome={"status": "failed", "failureLayer": "unity_core_preview",
                 "failurePhase": "preview_rejected", "commitState": "not_started",
                 "mutationStarted": False},
    )
    plan = {"planner": "llm", "nextStep": "done", "reply": "The preview rejected the missing object.",
            "completionClaim": {"satisfied": False, "evidence_action_ids": [action["actionId"]]}}
    reported = loop.gate_terminal(plan)
    assert reported["nextStep"] == "done"
    assert reported["taskCompletion"]["status"] == "incomplete"
    assert reported["task"]["actions"][0]["status"] == "failed"
    assert classify_runtime_plan_outcome(reported) == ("parked", "incomplete")
    assert reported["task"]["status"] == "incomplete"
    assert not reported["task"]["evidenceActionIds"]
    assert "unresolvedEvidenceActionIds" not in reported["task"]
    reported_preview_plan = {
        **reported,
        "completionGate": {"status": "reported", "reason": "preview_rejection_reported", "actionId": action["actionId"]},
    }
    ledger_args = {"top_plan": reported_preview_plan, "shell_payload": None, "write_payload": None, "approval_id": ""}
    assert AgentRuntimeRunLedger.turn_run_status(
        **ledger_args, skill_payload={"actionId": action["actionId"], "status": "failed", "ok": False},
    ) == "completed"
    assert AgentRuntimeRunLedger.turn_run_status(
        **ledger_args, skill_payload={"actionId": "other", "status": "failed", "ok": False},
    ) == "failed"
    assert loop.gate_terminal({**plan, "completionClaim": {
        "satisfied": True, "evidence_action_ids": [action["actionId"]],
    }})["nextStep"] == "done"
    loop.require_action(kind="write", tool="vrcforge_duplicate_scene_object")
    assert loop.gate_terminal(plan)["nextStep"] == "done"

def test_observation_failure_without_requirement_is_history_across_all_gates():
    loop = AgentTaskLoop("inspect the available files")
    failed = loop.record_action(kind="skill", tool="inspect", arguments={"path": "missing"},
                                raw_result={"ok": False}, outcome={"status": "failed"})
    loop.record_action(kind="skill", tool="inspect", arguments={"path": "found"},
                       raw_result={"ok": True}, outcome={"status": "ok"})
    assert not loop.action_blocks_completion(failed["actionId"])
    assert not loop.pending_obligations()
    assert loop.snapshot()["status"] == "unconfirmed"
    report = loop.gate_terminal({"nextStep": "done", "reply": "The inspection results."})
    assert report["nextStep"] == "done" and report["task"]["status"] == "reported"
    assert not report.get("completionGate")
    assert [a["status"] for a in report["task"]["actions"]] == ["failed", "completed"]
    loop.require_action(kind="skill", tool="inspect", arguments={"path": "missing"})
    assert loop.action_blocks_completion(failed["actionId"])
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "tool_failed"


def test_optional_shell_failure_stays_in_history_without_blocking_a_supported_claim():
    from backend.agent.settlement import apply_completion_gates

    receipt = {"processTreeIdle": True, "exitCode": 1, "timedOut": False,
               "cancelled": False, "terminationFailed": False}
    outcome = {"status": "failed", "summary": "Shell command returned exit code 1.",
               "verification": {"state": "not_required", "checks": []}}

    optional = AgentTaskLoop("inspect the project")
    failed = optional.record_action(kind="shell", tool="shell", arguments={"command": "Get-Content file"},
                                    raw_result=receipt, outcome=outcome)
    assert failed["outcome"]["exitCode"] == 1
    assert optional.action_blocks_completion(failed["actionId"])
    assert optional.gate_terminal({"nextStep": "done"})["nextStep"] == "tool_failed"
    assert optional.pending_obligations() == []

    progress = optional.record_action(
        kind="skill", tool="vrcforge_progress_update", arguments={"status": "completed"},
        raw_result={"ok": True, "readbackVerified": True}, outcome={"status": "ok"},
    )
    cited = [progress["actionId"]]
    claim = {"nextStep": "done", "completionClaim": {"satisfied": True, "evidence_action_ids": cited}}
    assert optional.gate_terminal(claim)["nextStep"] == "tool_failed"
    read = optional.record_action(
        kind="skill", tool="vrcforge_read_text_file", arguments={"path": "file"},
        raw_result={"text": "contents"}, outcome={"status": "ok"},
    )
    report = optional.gate_terminal({"nextStep": "done", "reply": "Read via the alternative."})
    assert report["nextStep"] == "done" and report["task"]["status"] == "reported"
    assert not optional.pending_obligations() and not report.get("completionGate")
    assert report["task"]["actions"][0]["status"] == "failed"
    cited.append(read["actionId"])
    declared = optional.gate_terminal(claim)
    assert declared["task"]["status"] == report["task"]["status"]
    assert declared["task"]["evidenceActionIds"] == cited

    recovered = AgentTaskLoop("inspect the project")
    failed = recovered.record_action(kind="shell", tool="shell", arguments={"command": "Get-Content file"},
                                     raw_result=receipt, outcome=outcome, action_id="failed-probe")
    success = recovered.record_action(
        kind="shell", tool="shell", arguments={"command": "Get-Content file", "cwd": "project"}, action_id="later-read",
        raw_result={**receipt, "exitCode": 0}, outcome={"status": "done", "persistenceState": "not_applicable"},
    )
    proposal = {"nextStep": "done", "completionClaim": {
        "satisfied": True, "evidence_action_ids": [success["actionId"]],
    }}
    gated = apply_completion_gates(
        proposal, pending_question=None, unresolved_completion_outcomes={failed["actionId"]: failed["outcome"]},
        task_loop=recovered, pending_approval_outcome=None, native_binding=True, loop_state=[],
    )
    terminal = recovered.gate_terminal(gated)
    assert terminal["nextStep"] == "done" and terminal["task"]["status"] == "reported"
    assert terminal["task"]["evidenceActionIds"] == [success["actionId"]]
    failed_snapshot = next(item for item in terminal["task"]["actions"] if item["actionId"] == failed["actionId"])
    assert failed_snapshot["status"] == "failed"

    required = AgentTaskLoop("inspect the required file")
    required.require_action(kind="shell", tool="shell", verification_profile="shell_exit_zero")
    failed = required.record_action(kind="shell", tool="shell", arguments={"command": "Get-Content file"},
                                    raw_result=receipt, outcome=outcome, action_id="failed-shell")
    assert required.action_blocks_completion(failed["actionId"])
    assert required.pending_obligations()
    success = required.record_action(
        kind="shell", tool="shell", arguments={"command": "Get-Content file"}, action_id="verified-shell",
        raw_result={**receipt, "exitCode": 0}, outcome={"status": "done", "persistenceState": "not_applicable"},
    )
    assert not required.has_unmet_requirements()
    assert not required.action_blocks_completion(failed["actionId"])
    assert required.pending_obligations() == []
    settled = required.gate_terminal({"nextStep": "done", "completionClaim": {
        "satisfied": True, "evidenceActionIds": [success["actionId"]],
    }})
    assert settled["task"]["status"] == "completed"


def test_repeated_required_read_is_resolved_only_by_a_new_successful_receipt():
    loop = AgentTaskLoop("verify the selected item")
    args = {"path": "item"}
    loop.require_action(kind="skill", tool="inspect", arguments=args, action_id="first")
    def read(key, ok, correction=""):
        return loop.record_action(kind="skill", tool="inspect", arguments=args, action_id=key,
                                  correction_for_action_id=correction, native_read_identity=("item-read", key),
                                  raw_result={"ok": ok}, outcome={"status": "ok" if ok else "failed"})
    read("first", False)
    retry = read("second", False, "first")
    assert not retry.get("correctedActionIds")
    assert loop.action_blocks_completion("first") and loop.pending_obligations()
    final = read("third", True)
    assert set(final["correctedActionIds"]) == {"first", "second"}
    assert not loop.pending_obligations()
    assert loop.snapshot()["status"] == "completed"


@pytest.mark.parametrize("status", ["unknown", "rollback_failed", "failed"])
def test_correction_cannot_replace_different_assignment_or_uncertain_write(status):
    loop = AgentTaskLoop("set the requested value")
    args = {"path": "same", "value": 1}
    loop.require_action(kind="write", tool="set", arguments=args)
    first = loop.record_action(kind="write", tool="set", arguments=args,
                               raw_result={"ok": False}, outcome={"status": status})
    later = loop.record_action(kind="write", tool="set", arguments={**args, "value": 2},
                               raw_result={"ok": True}, outcome={"status": "done"},
                               correction_for_action_id=first["actionId"])
    assert not later.get("correctedActionIds")
    assert loop.pending_obligations()
    assert loop.gate_terminal({"nextStep": "done", "completionClaim": {"satisfied": True}})["nextStep"] != "done"

def test_named_correction_cannot_move_a_required_read_to_another_target():
    loop = AgentTaskLoop("inspect the requested file")
    args = {"path": "required"}
    requirement = loop.require_action(kind="skill", tool="inspect", arguments=args)
    first = loop.record_action(kind="skill", tool="inspect", arguments=args,
                               raw_result={"ok": False}, outcome={"status": "failed"})
    later = loop.record_action(kind="skill", tool="inspect", arguments={"path": "other"},
                               raw_result={"ok": True}, outcome={"status": "ok"},
                               correction_for_action_id=first["actionId"])
    assert not later.get("correctedActionIds")
    assert loop.snapshot()["requirements"] == [requirement]
    assert loop.pending_obligations()[0]["target"] == args
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "tool_failed"


@pytest.mark.parametrize("shared", [{}, {"projectPath": "project"}, {"path": "same.txt"}])
def test_required_native_read_correction_uses_semantics_even_when_targets_match(shared):
    loop = AgentTaskLoop("read job A")
    tool = "inspect"
    loop.require_action(kind="skill", tool=tool, action_id="first", arguments={**shared, "jobId": "A"})

    def read(job, key, ok):
        return loop.record_action(kind="skill", tool=tool, arguments={**shared, "jobId": job},
                                  action_id=key, native_read_identity=("job-" + job, key),
                                  correction_for_action_id="first" if ok else "",
                                  raw_result={"ok": ok}, outcome={"status": "ok" if ok else "failed"})

    read("A", "first", False)
    assert not read("B", "other", True).get("correctedActionIds")
    assert loop.pending_obligations()[0]["actionId"] == "job-A"
    assert loop.gate_terminal({"nextStep": "done"})["nextStep"] == "tool_failed"
    assert read("A", "retry", True)["correctedActionIds"] == ["first"]
    assert not loop.pending_obligations()
    assert loop.gate_terminal({"nextStep": "done"})["task"]["status"] == "completed"
