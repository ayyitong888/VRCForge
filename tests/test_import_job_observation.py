"""Status observations do not resubmit or reclassify an already accepted import."""
import pytest
import vrchat_blendshape_agent as agent
from test_approved_unity_execution import _descriptor, _settings
from test_prepared_outfit_import_writes import _approved
from types import SimpleNamespace


@pytest.mark.parametrize("lane,tool,key", [
    ("app_unitypackage_import_poll", "vrc_import_unitypackage", "jobId"),
    ("app_setup_outfit_poll", "vrc_setup_outfit", "jobId"),
    ("app_build_test_poll", "vrc_build_test_avatar", "jobId"),
    ("app_avatar_upload_poll", "vrc_build_and_upload_avatar", "jobId"),
    (None, "vrc_poll_job", "job_id"),
])
def test_exact_readonly_job_poll_does_not_depend_on_native_window_probe(tmp_path, monkeypatch, lane, tool, key):
    _descriptor(tmp_path)
    calls = []
    class Core:
        def __init__(self, *_args, **_kwargs): pass
        def call_tool(self, name, params, **kwargs):
            calls.append((name, params, kwargs))
            return {"isError": False, "structuredContent": {"success": True, "data": {"jobId": "a"*32, "status": "completed"}}}
    monkeypatch.setattr(agent, "UnityMcpCoreClient", Core)
    monkeypatch.setattr(agent, "probe_unity_reload_dialog", lambda _: pytest.fail("A cached read-only job poll must not depend on UI Automation"))
    context = {"lane": lane} if lane else None
    result = agent.invoke_unity_mcp(_settings(tmp_path), tool, {key: "a"*32}, execution_context=context)
    assert result.exit_code == 0
    assert calls == [(tool, {key: "a"*32}, {"execution_context": context} if context else {})]


@pytest.mark.parametrize("arguments", [
    {"job_id": "a" * 32, "unityPackagePath": "unexpected"},
    {"job_id": "a" * 32, "action": "start"},
    {"jobId": "a" * 32},
    {"job_id": "not-a-job"},
    {"job_id": None},
])
def test_unified_poll_invalid_or_extra_arguments_do_not_skip_probe(tmp_path, monkeypatch, arguments):
    _descriptor(tmp_path)
    monkeypatch.setattr(agent, "UnityMcpCoreClient", lambda *_a, **_kw: pytest.fail("Invalid poll must not dispatch"))
    monkeypatch.setattr(agent, "probe_unity_reload_dialog", lambda _: {"probeError": {"code": "unity_editor_window_probe_failed"}})
    with pytest.raises(agent.UnityMcpError, match="inspect"):
        agent.invoke_unity_mcp(_settings(tmp_path), "vrc_poll_job", arguments)


def test_poll_lane_cannot_hide_mutating_arguments_from_probe(tmp_path, monkeypatch):
    _descriptor(tmp_path)
    monkeypatch.setattr(agent,"UnityMcpCoreClient",lambda *_a, **_kw: pytest.fail("invalid poll must not dispatch"))
    monkeypatch.setattr(agent,"probe_unity_reload_dialog",lambda _: {"probeError":{"code":"unity_editor_window_probe_failed"}})
    with pytest.raises(agent.UnityMcpError,match="inspect"):
        agent.invoke_unity_mcp(_settings(tmp_path),"vrc_import_unitypackage",{"jobId":"a"*32,"unityPackagePath":"malformed"},execution_context={"lane":"app_unitypackage_import_poll"})


def test_poll_observation_failure_explains_existing_submission_and_exact_next_read(monkeypatch):
    service = _approved(poll_seconds=0.0)
    def lost(_settings, _job):
        raise agent.UnityMcpError("No Core tool was called.", cause_code="unity_editor_window_probe_failed", core_tool="vrc_import_unitypackage")
    from dataclasses import replace
    service._ports = replace(service._ports, poll_import=lost)
    result = service._wait_for_job(SimpleNamespace(unity_mcp_timeout_seconds=30),
        {"ok":True,"pending":True,"status":"pending","jobId":"a"*32,"mutationStarted":True,"projectPath":"Project"})
    assert result["commitState"] == "unknown"
    assert "already submitted" in result["error"]
    assert result["nextAction"] == {"tool": "vrcforge_get_unitypackage_import_status",
                                    "arguments": {"projectPath": "Project", "jobId": "a"*32}}
    assert result["pending"] is True
    assert result["what"] and result["why"] and result["next"] == {"action": "call_tool", **result["nextAction"]}
    assert result["safeToRetry"] is False
    from agent_tool_result_contract import normalize_agent_tool_result
    from backend.host.gateway import AgentGateway
    internal = normalize_agent_tool_result(result, fallback_summary="Import observation failed", write=True)
    external = AgentGateway._external_mcp_write_result(AgentGateway.__new__(AgentGateway),
        "vrcforge_import_outfit_package", {"ok":False,"result":result})["outcome"]
    for outcome in (internal, external):
        assert "already submitted" in outcome["summary"]
        assert outcome["error"]["code"] == "unity_editor_window_probe_failed"
        assert outcome["nextAction"] == result["nextAction"]
        assert outcome["status"] == "partial" and outcome["safeToRetry"] is False



@pytest.mark.parametrize("poll_status,last_status", [("transport_error", "running"), ("timeout", "readback_pending")])
def test_task_observes_only_the_existing_import_job(tmp_path, poll_status, last_status):
    from agent_task_loop import AgentTaskLoop, approval_completion, TASK_APPROVAL_CONTEXT_SCHEMA
    from agent_tool_result_contract import normalize_agent_tool_result

    project, job_id = str(tmp_path / "Project"), "a" * 32
    write = "vrcforge_import_outfit_package"
    route = {"tool": "vrcforge_get_unitypackage_import_status", "arguments": {"projectPath": project, "jobId": job_id}}
    receipt = {
        "ok": False, "kind": "unitypackage_import", "status": poll_status, "failureLayer": "unity_core_job_polling",
        "jobId": job_id, "unityJobState": {"jobId": job_id, "status": last_status}, "commitState": "unknown",
        "requestMayHaveCommitted": True, "safeToRetry": False, "checkpointRecoveryRequired": True,
        "nextAction": "Observe the previously submitted import." if poll_status == "transport_error" else route,
    }
    outcome = normalize_agent_tool_result(receipt, write=True, fallback_summary="Import observation failed")
    assert outcome["status"] == "unknown"
    args = {"projectPath": project}
    loop = AgentTaskLoop("Import package", project_root=project)
    action = loop.record_action(kind="write", tool=write, arguments=args, raw_result={"result": receipt}, outcome=outcome)
    assert action["status"] == "running"
    assert loop.gate_terminal({"nextStep": "done"})["completionGate"]["pollTarget"] == route
    assert action["outcome"]["safeToRetry"] is False
    assert action["outcome"]["checkpointRecoveryRequired"] is True
    restored = approval_completion({"schema": TASK_APPROVAL_CONTEXT_SCHEMA, "projectRoot": project, "tool": write},
                                   raw_result=receipt, outcome=outcome)
    assert restored["status"] == "running"
    assert restored["outcome"]["nextAction"] == route

    final = {"ok": True, "pending": False, "status": "completed", "jobId": job_id, "projectPath": project,
             "committed": True, "commitState": "complete"}
    read_outcome = normalize_agent_tool_result(final, write=False, fallback_summary="Package job completed")
    for read_tool, read_args, raw in (
        ("other_tool", route["arguments"], final),
        (route["tool"], {**route["arguments"], "projectPath": str(tmp_path / "Other")}, final),
        (route["tool"], route["arguments"], {**final, "jobId": "b" * 32}),
        (route["tool"], route["arguments"], {**final, "projectPath": str(tmp_path / "Other")}),
    ):
        loop.record_action(kind="skill", tool=read_tool, arguments=read_args, raw_result=raw, outcome=read_outcome)
        assert loop.gate_terminal({"nextStep": "done"})["completionGate"]["pollTarget"] == route
    observed = loop.record_action(kind="skill", tool=route["tool"], arguments=route["arguments"],
                                  raw_result=final, outcome=read_outcome)
    original = next(row for row in loop.snapshot()["actions"] if row["actionId"] == action["actionId"])
    assert original["status"] == "partial"
    assert original["outcome"]["jobStatus"] == "completed"
    assert original["outcome"]["status"] == "partial"
    assert original["outcome"].get("readback") is None
    assert original["completionReadActionId"] == observed["actionId"]

    # Core omits projectPath from terminal error receipts. The status call still
    # owns the exact project and job, so the ledger can stop polling.
    loop.record_action(kind="write", tool=write, arguments=args, raw_result=receipt, outcome=outcome)
    error = {"ok": False, "status": "error", "jobId": job_id, "pending": False}
    loop.record_action(kind="skill", tool=route["tool"], arguments=route["arguments"], raw_result=error,
                       outcome=normalize_agent_tool_result(error, write=False, fallback_summary="Import failed"))
    original = next(row for row in loop.snapshot()["actions"] if row["actionId"] == action["actionId"])
    assert original["status"] == "failed"
    assert original["outcome"]["jobStatus"] == "error"

    for change in ({"failureLayer": "unity_core_transport"}, {"jobId": "malformed"},
                   {"unityJobState": {"jobId": "b" * 32, "status": "running"}},
                   {"unityJobState": {"jobId": job_id, "status": "completed"}}):
        failed = loop.record_action(kind="write", tool=write, arguments=args, raw_result={**receipt, **change}, outcome=outcome)
        assert failed["status"] == "unknown"


@pytest.mark.parametrize("failure", ["refresh", "assets"])
def test_import_obligation_needs_exact_job_and_subsequent_refresh(tmp_path, failure):
    from agent_task_loop import AgentTaskLoop

    project, job = str(tmp_path), "a" * 32
    write, query = "vrcforge_import_outfit_package", "vrcforge_get_unitypackage_import_status"
    args = {"projectPath": project, "jobId": job}
    loop = AgentTaskLoop("Import", project_root=project)
    final = {**args, "status": "completed", "pending": False, "ok": True, "committed": True,
             "commitState": "complete", "checkpointRecoveryRequired": False,
             "expectedAssetPaths": ["Assets/A"], "expectedAssets": [{"assetPath": "Assets/A", "guid": "b" * 32,
                                                                      "assetType": "Texture"}]}
    partial = {"kind": "unitypackage_import", "mutationStarted": True, "checkpointRecoveryRequired": True}
    outcome = {"status": "partial", "checkpointId": "checkpoint", "executionId": "execution"}
    if failure == "refresh":
        partial.update(failureLayer="unity_asset_database_refresh", committed=True, commitState="partial",
                       completedImportJobIds=[job], unityImports=[{"ok": True, "unityImport": final}],
                       remainingRefresh={"projectPath": project, "importCount": 1, "materializationCount": 0},
                       diagnostics={"sourceError": {"tool": "vrc_refresh_asset_database",
                                                    "toolRoutingStarted": False, "mutationStarted": False}})
    else:
        partial.update(failureLayer="unity_core_job_polling", jobId=job, commitState="unknown",
                       error="unitypackage_completed_readback_failed", unityJobState={"importCompletedObserved": True,
                                                                                   "jobId": job})
        outcome["jobId"] = job
    loop.record_action(kind="write", tool=write, arguments={"projectPath": project}, action_id="import",
                       raw_result=partial, outcome=outcome)
    if failure == "refresh":
        for name, change in (("missing", {"importCount": 2}), ("cleanup", {"materializationCount": 1})):
            raw = {**partial, "remainingRefresh": {**partial["remainingRefresh"], **change}}
            loop.record_action(kind="write", tool=write, arguments={"projectPath": project}, action_id=name,
                               raw_result=raw, outcome=outcome)
    if failure == "assets":
        loop.record_action(kind="skill", tool=query, arguments=args, action_id="old", raw_result=args,
                           native_read_identity=("same", "old"), outcome={"status": "failed", "jobId": job,
                           "mutationStarted": True, "checkpointRecoveryRequired": True})

    def refresh(path):
        raw = {"tool": "vrc_refresh_asset_database", "status": "done", "ok": True,
               "completionKnown": True, "readbackState": "complete", "projectPath": path}
        loop.record_action(kind="write", tool="vrcforge_refresh_asset_database", arguments={"projectPath": path},
                           raw_result=raw, outcome={"status": "done"})

    refresh(str(tmp_path / "other"))
    assert loop.action_blocks_completion("import")
    refresh(project)
    if failure == "assets":
        assert loop.action_blocks_completion("import")
        restored = AgentTaskLoop("Import", project_root=project)
        restored.resume_pending_task({"receipts": loop.pending_receipts()})
        loop = restored

        def poll(name):
            loop.record_action(kind="skill", tool=query, arguments=args, action_id=name, raw_result=final,
                               native_read_identity=("same", name), outcome={"status": "ok", "jobId": job})

        final["expectedAssets"], assets = [], final["expectedAssets"]
        poll("missing")
        assert loop.action_blocks_completion("old")
        final["expectedAssets"] = assets
        final["jobId"] = "c" * 32
        poll("different")
        assert loop.action_blocks_completion("old")
        final["jobId"] = job
        poll("new")
        assert not loop.action_blocks_completion("old")
        assert loop.action_blocks_completion("import")
        recovery = {"resolution": "verified_partial_import", "projectRoot": project, "executionId": "execution",
                    "jobId": job, "checkpointId": "checkpoint", "blockingWrites": False, "resolvedAt": "now",
                    "sourceCleanup": {"required": False, "errors": []},
                    "resultSummary": {"schema": "vrcforge.verified_partial_import.v1", "verified": True,
                                      "actionId": "import", "jobId": job, "assetCount": 1,
                                      "contentReadback": {"checked": 1, "verified": True}, "workflowComplete": False}}
        final["reconciledRecoveries"] = [{**recovery, "executionId": "other"}]
        poll("other")
        assert loop.action_blocks_completion("import")
        final["reconciledRecoveries"] = [{**recovery, "sourceCleanup": {"required": True}}]
        poll("cleanup")
        assert loop.action_blocks_completion("import")
        final["reconciledRecoveries"] = [recovery]
        poll("verified")
    else:
        assert loop.action_blocks_completion("missing")
        assert loop.action_blocks_completion("cleanup")
    assert not loop.action_blocks_completion("import")
    loop.require_action(kind="write", tool=write, action_id="import")
    assert loop.has_unmet_requirements()
    assert loop._actions["import"]["outcome"]["status"] == "partial"
    assert loop._actions["import"]["outcome"]["checkpointId"] == "checkpoint"


def test_import_callback_after_dependency_refresh(tmp_path):
    from agent_task_loop import AgentTaskLoop
    from backend.agent.import_receipts import IMPORT, REFRESH, STATUS

    project = str(tmp_path)
    job = "a" * 32
    args = {"projectPath": project, "jobId": job}
    loop = AgentTaskLoop("Import", project_root=project)
    raw = {"kind": "unitypackage_import", "mutationStarted": True, "commitState": "unknown",
           "failureLayer": "unity_core_job_polling", "jobId": job, "error": "unitypackage_completed_readback_failed",
           "unityJobState": {"importCompletedObserved": True, "jobId": job, "expectedAssetCount": 1,
                             "readbackFailurePath": "Assets/A.asset"}}
    loop.record_action(kind="write", tool=IMPORT, arguments={"projectPath": project}, action_id="import",
                       raw_result=raw, outcome={"status": "partial", "executionId": "execution"})
    plan = {"nextStep": "done", "completionClaim": {"satisfied": True}}
    assert not loop.gate_terminal(plan).get("completionGate", {}).get("pollTarget")
    refresh = {"tool": "vrc_refresh_asset_database", "status": "done", "ok": True,
               "completionKnown": True, "readbackState": "complete", "projectPath": project}
    loop.record_action(kind="write", tool=REFRESH, arguments={"projectPath": project}, raw_result=refresh,
                       outcome={"status": "done"})
    from backend.agent.import_receipts import pending_readback

    delivered = loop.gate_terminal(plan)
    assert delivered["nextStep"] == "done"
    assert delivered["task"]["unconfirmedActions"] == {"import": "import"}
    target = pending_readback(loop._actions["import"], project)
    assert target["tool"] == STATUS and target["arguments"] == args
    for path in ("Assets/Other.asset", "Assets/A.asset"):
        final = {**args, "status": "completed", "pending": False, "ok": True, "committed": True,
                 "commitState": "complete", "checkpointRecoveryRequired": False,
                 "completionSource": "retried_completed_import_readback", "expectedAssetPaths": [path],
                 "expectedAssets": [{"assetPath": path, "guid": "b" * 32, "assetType": "ScriptableObject"}]}
        loop.record_action(kind="skill", tool=STATUS, arguments=args, raw_result=final,
                           outcome={"status": "ok", "jobId": job})
        assert loop.action_blocks_completion("import") == (path != "Assets/A.asset")
        assert not loop.gate_terminal(plan).get("completionGate", {}).get("pollTarget")
