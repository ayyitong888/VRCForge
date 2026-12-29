"""An ambiguous package or job never grants ownership of persisted changes."""
import json
from copy import deepcopy

import pytest

from approved_unity_execution import build_approved_unity_execution_plan
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, build_prepared_execution_plan, install_prepared_calls, prepared_evidence,
)
from tests.test_import_operation_lifecycle import _install_journal
from tests.test_unity_import_recovery import receipt, verify
from unity_import_recovery import make_import_operation_journal, release_settled_outfit_sources


@pytest.mark.parametrize("wrapped", [False, True])
def test_journal_blocks_unrecoverable_sequence_before_dispatch(receipt, wrapped):
    journal, _ = _install_journal(receipt)
    arguments = {PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: journal["preparedSeal"]}
    outer = prepared_evidence(arguments)
    evidence = outer["outfitEvidence"]
    calls = build_prepared_execution_plan(arguments)
    other = str(receipt.root / "other.unitypackage")
    calls.insert(0, (calls[0][0], {**calls[0][1], "unityPackagePath": other}))
    evidence.update(kind="unitypackage_import_sequence", targetIndex=1)
    evidence["queue"].insert(0, {"identity": {"path": other}, "role": "dependency"})
    receipt.approval["approvedUnityExecutionPlan"] = build_approved_unity_execution_plan(calls)
    with pytest.raises(ValueError, match="Multi-package"):
        make_import_operation_journal(receipt.recovery, receipt.approval,
                                      install_prepared_calls({}, calls, outer if wrapped else evidence))


@pytest.mark.parametrize("fault", ["state", "created", "scope", "callback", "terminal", "source", "index"])
def test_reloaded_job_requires_matching_witnesses(receipt, fault):
    journal, path = _install_journal(receipt)
    state = journal["handlerResult"]["unityJobState"]
    state["restoredAfterDomainReload"] = True
    if fault == "state":
        state["jobId"] = "b" * 32
    elif fault == "created":
        journal["jobReceipt"]["createdUtc"] = "2026-10-23T08:18:02+00:00"
    elif fault == "scope":
        state["readbackFailurePath"] = "Assets/Foreign.prefab"
    elif fault == "callback":
        receipt.status.update(importCompletedObserved=False, importCompletionEvidence="",
                              completionSource="restored_expected_asset_readback")
    elif fault == "terminal":
        journal["jobTerminal"] = {**receipt.status, "jobId": "b" * 32}
    elif fault == "index":
        journal["activeImportIndex"] = False
    elif fault == "source":
        for plan in (receipt.approval["approvedUnityExecutionPlan"], journal["approvedUnityExecutionPlan"], journal["preparedSeal"]):
            plan["calls"][0]["arguments"].pop("expectedSha256")
        evidence = journal["preparedSeal"]["evidence"]["outfitEvidence"]
        evidence["queue"][0]["identity"].pop("sha256")
        journal["preparedSeal"]["evidence"] = evidence
    path.write_text(json.dumps(journal), encoding="utf8")
    with pytest.raises((ValueError, RuntimeError)):
        verify(receipt)


@pytest.mark.parametrize("fault", ["different_job", "other_path", "other_assets", "missing_callback", "other_index", "pending", None])
def test_source_release_requires_same_completed_consumer_after_reload(receipt, fault):
    journal, path = _install_journal(receipt, nested=True, outfit_temp=True)
    terminal = deepcopy(receipt.status)
    journal["jobReceipt"].update(pending=True, status="running")
    journal["jobTerminal"] = terminal
    if fault == "different_job":
        terminal["jobId"] = "b" * 32
    elif fault == "other_path":
        terminal["unityPackagePath"] += ".other"
    elif fault == "other_assets":
        terminal["expectedAssets"][0]["assetPath"] = "Assets/Unapproved.prefab"
    elif fault == "missing_callback":
        terminal["importCompletedObserved"] = False
    elif fault == "other_index":
        journal["activeImportIndex"] = 1
    elif fault == "pending":
        terminal["pending"] = True
    path.write_text(json.dumps(journal), encoding="utf8")
    result = release_settled_outfit_sources({**receipt.recovery, "status": "restored"}, receipt.root / "approvals.jsonl")
    if fault:
        assert receipt.package.exists() and not (result or {}).get("performed")
    else:
        assert result["performed"] and not receipt.package.exists()


def test_unrelated_initial_receipt_cannot_release_owned_source(receipt):
    journal, path = _install_journal(receipt, nested=True, outfit_temp=True)
    journal["jobReceipt"]["jobId"] = "b" * 32
    path.write_text(json.dumps(journal), encoding="utf8")
    result = release_settled_outfit_sources({**receipt.recovery, "status": "restored"}, receipt.root / "approvals.jsonl")
    assert receipt.package.exists() and not (result or {}).get("performed")


@pytest.mark.parametrize("observation", ["complete", "foreign", "drift", "missing", "transport", "lost_start", "error"])
def test_submitted_import_keeps_initial_job_and_only_its_terminal(tmp_path, monkeypatch, observation):
    from types import SimpleNamespace
    from backend.host import composition
    from backend.common import values
    from backend.approval.checkpoints import import_progress_writer
    from prepared_outfit_import_workflow_service import bind_import_operation_journal
    from tests.test_prepared_outfit_import_writes import (
        _approved, _prepare, _project, _plan, _pending_import, _completed_import, JOB_ID,
    )

    project, package = _project(tmp_path), tmp_path / "source.unitypackage"
    package.write_bytes(b"package")
    args, _ = _prepare(tmp_path, _plan(project, package), {"packagePath": str(package), "projectPath": str(project)})
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    starts, polls, refreshes = [], [], []

    def invoke(_settings, tool, arguments, **_kw):
        if tool == "vrc_refresh_asset_database":
            refreshes.append(tool)
            return values.McpResult(0, "", "", {"ok": True})
        if "unityPackagePath" in arguments:
            starts.append(arguments)
            if observation == "lost_start":
                raise RuntimeError("lost dispatch receipt")
            return _pending_import(arguments)
        polls.append(arguments["jobId"])
        if observation == "transport":
            raise RuntimeError("lost poll")
        if observation == "missing":
            return values.McpResult(0, "", "", {"ok": False, "pending": False, "status": "unavailable",
                "reason": "unitypackage_import_job_not_found", "jobId": JOB_ID})
        overrides = {}
        if observation == "drift":
            overrides["unityPackagePath"] = "foreign.unitypackage"
        if observation == "error":
            overrides.update(ok=False, status="error", committed=False, commitState="unknown", error="readback failed")
        return _completed_import(starts[0], "b" * 32 if observation == "foreign" else JOB_ID, overrides)

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    path = tmp_path / "journal.json"
    with bind_import_operation_journal(import_progress_writer(path, {}, None, {}, None)):
        result = _approved(poll_seconds=0).execute(args)
    journal = json.loads(path.read_text(encoding="utf8"))
    assert len(starts) == 1 and polls == ([] if observation == "lost_start" else [JOB_ID])
    assert bool(refreshes) is (observation == "complete")
    if observation == "lost_start":
        assert "jobReceipt" not in journal and result["commitState"] == "unknown"
        assert result["safeToRetry"] is False and result["committed"] is None and result["mutationStarted"] is None
        return
    assert journal["jobReceipt"]["pending"] is True
    if observation in {"complete", "error"}:
        assert journal["jobTerminal"]["jobId"] == JOB_ID
        assert journal["jobTerminal"]["status"] == ("completed" if observation == "complete" else "error")
        assert result["ok"] is (observation == "complete")
    else:
        assert "jobTerminal" not in journal and result["commitState"] == "unknown"
        assert result["jobId"] == JOB_ID and result["safeToRetry"] is False
        assert result["nextAction"]["arguments"]["jobId"] == JOB_ID
