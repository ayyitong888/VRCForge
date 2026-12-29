"""An import job that did not mutate cannot settle a different or larger operation."""
import json
from types import SimpleNamespace

import pytest

from approved_unity_execution import build_approved_unity_execution_plan
from backend.approval.recovery import RecoveryReadback
from backend.unity import job_status
from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, build_prepared_execution_plan
from tests.test_import_asset_checkpoint_scope import _package_fixture, _project, _unitypackage
from unity_import_recovery import IMPORT_OPERATION_SCHEMA, import_operation_journal_path


@pytest.mark.parametrize("case", ["single", "multiple", "foreign", "missing", "committed"])
def test_interrupted_import_non_execution_requires_its_own_single_job(tmp_path, monkeypatch, case):
    project = _project(tmp_path)
    packages = [_unitypackage(tmp_path / f"{i}.unitypackage", [f"Assets/File{i}.mat"])
                for i in range(2 if case == "multiple" else 1)]
    args = _package_fixture(project, packages, kind="unitypackage_import_sequence")
    calls = build_prepared_execution_plan(args)
    audit = SimpleNamespace(path=tmp_path / "approvals.jsonl")
    path = import_operation_journal_path("approval", audit.path)
    shared = {"targetTool": "vrcforge_import_outfit_package", "approvalId": "approval",
              "operationId": "approval", "projectRoot": str(project)}
    job = {"jobId": "a" * 32, **calls[0][1], "createdUtc": "2026-01-01T00:00:00Z"}
    recovery = {**shared, "id": "recovery", "jobId": job["jobId"]}
    if case != "missing":
        journal = {**shared, "schema": IMPORT_OPERATION_SCHEMA, "recoveryId": recovery["id"],
                   "activeImportIndex": 0, "importDispatched": True, "jobReceipt": job,
                   "preparedSeal": args[PREPARED_UNITY_EXECUTION_ARGUMENT_KEY],
                   "approvedUnityExecutionPlan": build_approved_unity_execution_plan(calls)}
        path.parent.mkdir()
        path.write_text(json.dumps(journal), encoding="utf8")
        recovery["importOperation"] = {"schema": IMPORT_OPERATION_SCHEMA, "journalFile": path.name}
    observed = {**job, "status": "cancelled", "pending": False, "mutationStarted": False,
                "committed": case == "committed"}
    if case == "foreign":
        observed["jobId"] = "b" * 32
    monkeypatch.setattr(job_status, "_read_unitypackage_import_status_sync", lambda _: observed)
    result = RecoveryReadback(audit, None, None).probe_interrupted_import_readback(recovery)
    assert result["status"] == ("not_executed" if case == "single" else "unknown")
