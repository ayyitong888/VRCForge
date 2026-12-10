"""Exact receipt reconciliation and owned-input release for package imports.

Only the owning approval service may finish a recovery. Verification opens
short-lived local read handles under its project lock. After durable verified
resolution it may release only the original sealed owned temporary inputs;
it performs no Core writes, restores, or approval transitions.
"""
from __future__ import annotations

import json
import copy
import hashlib
import re
import stat
import tarfile
import zipfile
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from approved_unity_execution import build_approved_unity_execution_plan, validate_approved_unity_execution_plan
from prepared_file_imports import capture_directory, capture_regular_file, verify_regular_file, verify_directory
from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, build_prepared_execution_plan, prepared_evidence
from prepared_outfit_import_workflow_service import (
    COMPLETED_IMPORT_READBACK_FAILED, PreparedOutfitImportApprovedWriteService, verify_unitypackage_asset_content,
)


IMPORT_OPERATION_SCHEMA = "vrcforge.import-operation.v1"


def completed_import_readback_job(result: Any) -> str:
    """Identify an existing import job whose completed callback preceded failed verification."""
    if not isinstance(result, dict) or result.get("error") != COMPLETED_IMPORT_READBACK_FAILED:
        return ""
    job = result.get("jobId")
    if (result.get("failureLayer") == "unity_core_job_polling" and result.get("mutationStarted") is True
            and result.get("commitState") == "unknown" and isinstance(job, str) and re.fullmatch(r"[0-9a-f]{32}", job)):
        return job
    return ""


def import_readback_job_unavailable(recovery: Any) -> bool:
    """True when an interrupted import job is already known to be absent from Unity SessionState."""
    if not isinstance(recovery, dict):
        return False
    if recovery.get("importJobUnavailable") is True:
        return True
    if str(recovery.get("autoReconcileStatus") or "").strip().casefold() == "job_unavailable":
        return True
    if str(recovery.get("autoReconcileReason") or "").strip().casefold() == "unitypackage_import_job_not_found":
        return True
    readback = recovery.get("readback")
    return isinstance(readback, dict) and str(readback.get("reason") or "").strip().casefold() == "unitypackage_import_job_not_found"


def _action_context(context: dict) -> dict:
    return {key: context[key] for key in ("sessionId", "turnId", "actionId", "tool") if key in context}


def import_operation_evidence(arguments: dict) -> dict | None:
    """Recognize sealed package semantics, independently of the facade name."""
    if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY not in arguments:
        return None
    calls = build_prepared_execution_plan(arguments)
    if not any(name == "vrc_import_unitypackage" for name, _ in calls):
        return None
    evidence = prepared_evidence(arguments)
    _require(isinstance(evidence, dict), "Import evidence is missing.")
    if evidence.get("branch") == "unitypackage":
        outer = evidence
        evidence = outer.get("outfitEvidence")
        _require(isinstance(evidence, dict), "Attachment package evidence is missing.")
        targets = [item.get("identity", {}).get("sha256") for item in evidence.get("queue", []) if item.get("role") == "target"]
        _require(targets == [outer.get("payloadHash")] and bool(outer.get("payloadHash")), "Attachment payload differs from its sealed package.")
    _require(evidence.get("kind") in {"unitypackage_import", "unitypackage_import_sequence"}
             and isinstance(evidence.get("queue"), list) and bool(evidence["queue"]), "Unsupported sealed import semantics.")
    return evidence


def make_import_operation_journal(recovery: dict, approval: dict, arguments: dict) -> dict | None:
    evidence = import_operation_evidence(arguments)
    if evidence is None:
        return None
    _require(recovery.get("approvalId") == approval.get("id") == recovery.get("operationId"), "Import owner differs from its approval.")
    calls = validate_approved_unity_execution_plan(approval.get("approvedUnityExecutionPlan"))
    normalized_plan = build_approved_unity_execution_plan(calls)
    _require(build_approved_unity_execution_plan(build_prepared_execution_plan(arguments)) == normalized_plan, "Import journal plan differs from approval.")
    return {"schema": IMPORT_OPERATION_SCHEMA, "recoveryId": recovery["id"], "approvalId": approval["id"],
            "operationId": recovery["operationId"], "targetTool": approval["targetTool"],
            "projectRoot": recovery["projectRoot"], "taskContext": _action_context(approval.get("taskContext") or {}),
            "preparedSeal": copy.deepcopy(arguments[PREPARED_UNITY_EXECUTION_ARGUMENT_KEY]),
            "approvedUnityExecutionPlan": normalized_plan, "materializations": [],
            "executionLane": approval.get("executionLane", "approved_write"),
            "authorizedAt": approval.get("authorizedAt") or approval.get("approvedAt", "")}


def import_operation_journal_path(approval_id: str, audit_path: Path) -> Path:
    return audit_path.parent / "import-operations" / (hashlib.sha256(approval_id.encode()).hexdigest() + ".json")


def load_import_operation_journal(recovery: dict, audit_path: Path) -> dict | None:
    journal, _ = _load_import_operation_journal(recovery, audit_path)
    return journal


def _load_import_operation_journal(recovery: dict, audit_path: Path) -> tuple[dict | None, dict | None]:
    reference = recovery.get("importOperation")
    if reference is None:
        return None, None
    _require(isinstance(reference, dict) and reference.get("schema") == IMPORT_OPERATION_SCHEMA, "Invalid import operation reference.")
    path = import_operation_journal_path(str(recovery.get("approvalId") or ""), audit_path)
    _require(reference.get("journalFile") == path.name, "Import journal selector differs from its owner.")
    journal = json.loads(path.read_text(encoding="utf8"))
    _require(journal.get("schema") == IMPORT_OPERATION_SCHEMA and all(journal.get(key) == recovery.get(key)
             for key in ("approvalId", "operationId", "targetTool", "projectRoot"))
             and journal.get("recoveryId") == recovery.get("id"), "Import journal owner drifted.")
    evidence = import_operation_evidence({PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: journal["preparedSeal"]})
    return journal, evidence


def _verify_operation_sources(
    journal: dict, package: str, *, require_source_binding: bool = True,
) -> list[dict]:
    """Revalidate original container identity/manifest and exact owned inputs."""
    evidence = import_operation_evidence({PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: journal["preparedSeal"]})
    queue = evidence["queue"]
    _require(len(queue) == 1 and _same_path(queue[0].get("identity", {}).get("path"), package), "Recovery source queue is not the exact single package.")
    item = queue[0]
    facts = evidence.get("materializations") or []
    receipts = journal.get("materializations") or []
    index = item.get("materializationIndex")
    if index is None:
        _require(not facts and not receipts, "Direct import unexpectedly owns temporary sources.")
        if item.get("folderRootIdentity") is not None:
            verify_directory(item["folderRootIdentity"], label="Recovery source folder")
        if require_source_binding:
            identity = item.get("identity")
            _require(isinstance(identity, dict)
                     and re.fullmatch(r"[0-9a-f]{64}", str(identity.get("sha256") or "")) is not None
                     and type(identity.get("size")) is int and identity["size"] >= 0,
                     "Recovery source bytes are not bound to approval.")
            # The package is hashed by verify_interrupted_package_import below;
            # avoid a second full read here before the content/GUID checks.
        return []
    _require(type(index) is int and index == 0 and len(facts) == len(receipts) == 1, "Materialization ownership is incomplete.")
    fact, receipt = facts[0], receipts[0]
    source = Path(fact["sourceIdentity"]["path"])
    parent = verify_directory(fact["tempParent"], label="Recovery materialization parent")
    selected = fact["selected"]
    _require(len(selected) == 1 and receipt.get("schema") == "vrcforge.zip-materialization-receipt.v1"
             and len(receipt.get("ownedFiles", [])) == 1, "Materialization receipt is incomplete.")
    member, owned = selected[0], receipt["ownedFiles"][0]
    identity = item.get("identity")
    _require(isinstance(identity, dict)
             and (not require_source_binding
                  or (member.get("sha256") == identity.get("sha256")
                      and member.get("size") == identity.get("size")))
             and _same_path(parent / member["targetName"], package)
             and _same_path(owned.get("path"), package)
             and (not require_source_binding
                  or (owned.get("sha256") == identity.get("sha256")
                      and owned.get("size") == identity.get("size"))),
             "Owned source differs from its selected archive member.")
    verify_regular_file({k: v for k, v in owned.items() if k != "sha256"}, owned["sha256"], label="Recovery owned package", require_digest=True)
    return receipts


def release_verified_import_sources(recovery: dict, audit_path: Path) -> dict:
    """Release only the original approved owned inputs after durable resolution.

    A changed source or cleanup failure retains files. Original user sources
    never appear in ownedFiles and are never cleanup candidates.
    """
    from prepared_archive_imports import cleanup_owned_zip_materialization
    _require(recovery.get("status") in {"resolved", "partial"} and recovery.get("resolution") == "verified_partial_import"
             and (recovery.get("resultSummary") or {}).get("verified") is True, "Source owner has not finished verification.")
    journal = load_import_operation_journal(recovery, audit_path)
    if journal is None:
        return {"performed": False, "required": False}
    call = build_prepared_execution_plan({PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: journal["preparedSeal"]})[0][1]
    receipts = _verify_operation_sources(journal, call["unityPackagePath"])
    errors = [error for receipt in reversed(receipts) if (error := cleanup_owned_zip_materialization(receipt))]
    return {"performed": bool(receipts) and not errors, "required": bool(errors), "errors": errors}


def release_settled_outfit_sources(recovery: dict, audit_path: Path) -> dict | None:
    """Release journal-owned staging files once their transaction has settled."""
    from prepared_archive_imports import cleanup_owned_zip_materialization

    journal, evidence = _load_import_operation_journal(recovery, audit_path)
    receipts = journal.get("materializations") if journal else None
    if not receipts or evidence is None:
        return None
    if recovery["status"] == "restored" and journal.get("importDispatched"):
        job = journal.get("jobReceipt") or {}
        if job.get("status") != "completed" or job.get("pending") is not False:
            return None

    errors = []
    removed = False
    for facts, receipt in zip(evidence["materializations"], receipts):
        expected_parent = Path(facts["tempParent"]["path"])
        if expected_parent.name != "temp" or expected_parent.parent.name != "outfit-imports":
            continue
        try:
            parent = verify_directory(facts["tempParent"], label="Outfit staging directory")
            selected = {str(parent / item["targetName"]): item for item in facts["selected"]}
            _require(receipt.get("schema") == "vrcforge.zip-materialization-receipt.v1",
                     "Invalid outfit staging ownership receipt.")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            errors.append(str(exc)[:400])
            continue
        for owned in receipt["ownedFiles"]:
            try:
                path = Path(owned["path"])
                member = selected.get(str(path))
                _require(bool(member) and re.fullmatch(r"prepared-[0-9a-f]{32}-[0-9]{4,}\.unitypackage", path.name)
                         and member["sha256"] == owned.get("sha256") and member["size"] == owned.get("size"),
                         "Outfit staging file differs from the approved name or content.")
                info = path.lstat()
                _require(stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400,
                         "Outfit staging file is no longer a regular file.")
                error = cleanup_owned_zip_materialization({**receipt, "ownedFiles": [owned]})
            except FileNotFoundError:
                continue
            except (OSError, ValueError, TypeError, KeyError) as exc:
                error = str(exc)[:400]
            if error:
                errors.append(error)
            else:
                removed = True
    return {"performed": removed, "required": bool(errors), "errors": errors} if removed or errors else None


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _same_path(left: Any, right: Any) -> bool:
    return bool(left and right) and Path(str(left)).resolve() == Path(str(right)).resolve()


def _host_entries(path: Path, contains: str):
    from atomic_file_replace import iter_jsonl_generations
    for candidate in iter_jsonl_generations(path):
        if not candidate.exists():
            continue
        with candidate.open(encoding="utf-8") as source:
            for line in source:
                if contains in line:
                    yield json.loads(line)


def _time(value: Any) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _partial_import_runtime_witness(runtime_path: Path, approval_id: str, context: dict, job_id: str) -> tuple[str, str]:
    """Use exact host approval and action events when the detailed audit generation has rotated."""
    approved_at = set()
    dispatches = set()
    partials = set()
    steps = []
    for entry in _host_entries(runtime_path, approval_id):
        if entry.get("approvalId") == approval_id:
            _require(entry.get("targetTool") == context["tool"],
                     "Runtime approval belongs to another tool.")
            event = entry.get("event")
            if event == "approval_approved":
                approved_at.add(entry["createdAt"])
            elif event == "approval_applying":
                dispatches.add((entry.get("toolCallId"), entry.get("executionId"),
                                entry.get("startedAt") or entry["createdAt"]))
            elif event == "approval_partial":
                partials.add((entry.get("toolCallId"), entry.get("startedAt"),
                              entry.get("endedAt") or entry["createdAt"]))
            else:
                raise ValueError("Runtime approval evidence is no longer current.")
        if (entry.get("event") == "runtime_turn_completed" and approval_id in (entry.get("approvalIds") or [])
                and entry.get("sessionId") == context.get("sessionId") and entry.get("turnId") == context.get("turnId")):
            steps.extend(step for step in entry.get("steps", []) if isinstance(step, dict)
                         and step.get("actionId") == context.get("actionId"))
    _require(bool(approved_at) and len(dispatches) == len(partials) == 1,
             "Runtime approval evidence is missing, ambiguous or no longer current.")
    (call_id, _, started_at), = dispatches
    (partial_call_id, partial_started_at, ended_at), = partials
    authorized_at = max(approved_at, key=_time)
    _require(bool(call_id) and call_id == partial_call_id
             and (partial_started_at is None or started_at == partial_started_at)
             and _time(authorized_at) <= _time(started_at) <= _time(ended_at)
             and bool(steps) and all(step.get("tool") == context["tool"] and step.get("status") == "partial"
                                     and completed_import_readback_job(step.get("result")) == job_id for step in steps),
             "Runtime action does not witness the same partial import job.")
    return authorized_at, ended_at


def verify_interrupted_package_import(recovery: dict, status: dict, *, audit_path: Path, runtime_path: Path) -> dict:
    """Raise on absent/ambiguous evidence; return proof of a known partial commit.

    Audit arguments may be deliberately abbreviated. Reconstruct Core arguments
    from its full receipt and require the original frozen plan hash to match,
    rather than interpreting a truncated source path as an approved path.
    """
    journal = load_import_operation_journal(recovery, audit_path)
    # Old direct-import incidents keep their exact host receipt contract. New
    # facade callers enter by their host-sealed operation, never a tool allowlist.
    _require(journal is not None or recovery.get("targetTool") == "vrcforge_import_outfit_package", "Not a sealed package-import recovery.")
    partial_job = completed_import_readback_job(recovery.get("resultSummary"))
    partial_readback = (journal is not None and journal.get("executionLane") == "approved_write" and partial_job
                        and recovery.get("status") == "partial" and recovery.get("resolution") == "partial_step_stopped_resumable")
    _require((partial_readback or (recovery.get("status") in {"unknown", "pending", "needs_recovery"}
             and recovery.get("resolution") in {"write_failed_after_checkpoint", "write_pending"}))
             and not recovery.get("restoreAttemptCount") and not recovery.get("restoreSafetyCheckpointId")
             and not recovery.get("restoreSafetyCheckpointIds"), "Recovery already entered another recovery or restore flow.")
    approval_id = recovery.get("approvalId")
    _require(bool(approval_id) and recovery.get("operationId") == approval_id, "Recovery operation differs from its approval.")
    _require(status.get("ok") is True and status.get("pending") is False
             and status.get("status") == "completed" and status.get("committed") is True
             and status.get("commitState") == "complete" and status.get("checkpointRecoveryRequired") is False
             and not status.get("error") and not status.get("errorCode"), "Import has no successful terminal receipt.")
    job_id = status.get("jobId")
    _require(isinstance(job_id, str) and re.fullmatch(r"[0-9a-f]{32}", job_id) is not None, "Invalid import job identity.")
    if partial_readback:
        _require(job_id == partial_job, "Readback belongs to another import job.")
    _require(_same_path(status.get("projectPath"), recovery.get("projectRoot")), "Receipt belongs to another project.")
    external = journal is not None and journal.get("executionLane") == "external_mcp_write"
    if external:
        records = [entry for entry in _host_entries(audit_path, str(approval_id))
                   if entry.get("event") in {"external_mcp_write_failed", "external_mcp_write_completed"}
                   and entry.get("operationId") == approval_id]
        _require(len(records) == 1 and records[0].get("event") == "external_mcp_write_failed",
                 "External import failure is missing, ambiguous or no longer current.")
        failure = records[0]
        _require(failure.get("targetTool") == recovery["targetTool"]
                 and _same_path(failure.get("projectRoot"), recovery["projectRoot"]), "External import scope differs from recovery.")
        context = journal.get("taskContext") or {}
        approved_plan = journal.get("approvedUnityExecutionPlan")
        authorized_at, failed_at = journal.get("authorizedAt"), journal.get("handlerFinishedAt")
    else:
        records = [entry for entry in _host_entries(audit_path, str(approval_id))
                   if isinstance(entry.get("approval"), dict) and entry["approval"].get("id") == approval_id]
    if not external and partial_readback and not records:
        context = journal.get("taskContext") or {}
        _require(all(context.get(key) for key in ("sessionId", "turnId", "actionId"))
                 and context.get("tool") == recovery["targetTool"], "Journal action identity is incomplete.")
        approved_plan = journal.get("approvedUnityExecutionPlan")
        authorized_at, failed_at = _partial_import_runtime_witness(runtime_path, approval_id, context, job_id)
    elif not external:
        _require(bool(records), "Host approval audit is missing.")
        terminal_status = "partial" if partial_readback else "failed"
        terminal_event = f"approval_{terminal_status}"
        failed = [entry["approval"] for entry in records if entry.get("event") == terminal_event]
        _require(len(failed) == 1 and records[-1].get("event") == terminal_event, "Approval failure is ambiguous or no longer current.")
        approval = failed[0]
        _require(approval.get("status") == terminal_status and approval.get("targetTool") == recovery["targetTool"]
                 and _same_path(approval.get("projectRoot"), recovery["projectRoot"]), "Approval scope differs from recovery.")
        context = approval.get("taskContext") or {}
        if journal is None:
            _require(all(isinstance(context.get(key), str) and context[key] for key in ("sessionId", "turnId", "actionId"))
                     and context.get("tool") == recovery["targetTool"], "Host action identity is incomplete.")
        else:
            _require(journal.get("taskContext") == _action_context(context), "Journal host action differs from approval.")
        approved = [entry["approval"] for entry in records if entry.get("event") in {"approval_approved", "approval_applying"}]
        _require({"approval_approved", "approval_applying"}.issubset({entry.get("event") for entry in records})
                 and all(item.get("approvedUnityExecutionPlan") == approval.get("approvedUnityExecutionPlan")
                 and all((item.get("taskContext") or {}).get(key) == context.get(key) for key in ("sessionId", "turnId", "actionId", "tool"))
                 for item in approved), "Approved plan or host action drifted.")
        _require((approval.get("resultSummary") or {}).get("jobId") == job_id, "Failed approval did not witness this job.")
        approved_plan = approval.get("approvedUnityExecutionPlan")
        authorized_at, failed_at = approval.get("approvedAt"), approval.get(f"{terminal_status}At")
    calls = validate_approved_unity_execution_plan(approved_plan)
    normalized_plan = build_approved_unity_execution_plan(calls)
    _require([call.tool_name for call in calls] == ["vrc_import_unitypackage", "vrc_refresh_asset_database"],
             "Recovery requires exactly one import and its known refresh tail.")
    paths = status.get("expectedAssetPaths")
    _require(isinstance(paths, list) and 0 < len(paths) <= 4096 and len(set(paths)) == len(paths), "Expected asset scope is incomplete.")
    for name in paths:
        _require(isinstance(name, str) and name.startswith("Assets/") and "\\" not in name and ":" not in name
                 and "\x00" not in name and all(part not in {"", ".", ".."} for part in name.split("/"))
                 and PurePosixPath(name).as_posix() == name, "Asset scope escaped canonical Assets paths.")
    project = str(Path(status["projectPath"]))
    package = str(Path(status["unityPackagePath"]))
    expected_sha256 = str(status.get("expectedSha256") or "").strip().lower()
    raw_expected_size = status.get("expectedSize")
    try:
        expected_size = int(raw_expected_size) if raw_expected_size is not None else -1
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Import source byte size is not bound to approval.") from exc
    approved_call = calls[0].arguments
    approved_sha256 = str(approved_call.get("expectedSha256") or "").strip().lower()
    approved_size = approved_call.get("expectedSize")
    approved_has_binding = bool(approved_sha256) or approved_size not in (None, 0)
    # The frozen approved call determines whether this is a legacy recovery;
    # status evidence must never upgrade or downgrade that decision.
    legacy_source_binding = not approved_has_binding
    if legacy_source_binding:
        _require(not expected_sha256 and expected_size in {-1, 0},
                 "Approved import source binding differs from the persisted job.")
    else:
        _require(re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is not None and expected_size >= 0,
                 "Import source bytes are not bound to approval.")
    call = {"projectPath": project, "unityPackagePath": package,
            "expectedAssetPaths": paths, "interactive": False}
    if not legacy_source_binding:
        call.update({"expectedSha256": expected_sha256, "expectedSize": expected_size})
    refresh = {"projectPath": project, "resolvePackages": False, "packageResolveTimeoutSeconds": 120}
    _require(all(calls[0].arguments.get(key) == value for key, value in call.items())
             and calls[1].arguments == refresh, "Terminal receipt differs from the approved targets.")
    if journal is None:
        host_steps = []
        for event in _host_entries(runtime_path, context["actionId"]):
            if event.get("event") not in {"runtime_turn_completed", "runtime_turn_parked", "runtime_turn_waiting_user", "runtime_turn_failed",
                                          "runtime_turn_cancelled", "runtime_turn_interrupted"}:
                continue
            if event.get("sessionId") != context["sessionId"] or event.get("turnId") != context["turnId"]:
                continue
            host_steps.extend(step for step in event.get("steps", []) if isinstance(step, dict) and step.get("actionId") == context["actionId"])
        _require(len(host_steps) == 1, "Host import action receipt is missing or ambiguous.")
        step = host_steps[0]
        result = step.get("result") or {}
        state = result.get("unityJobState") or {}
        _require(step.get("tool") == recovery["targetTool"] and step.get("status") == "failed"
                 and result.get("jobId") == job_id and state.get("jobId") == job_id
                 and state.get("startedForThisJob") is True and result.get("failureLayer") == "unity_core_job_polling"
                 and not result.get("unityImports"), "Host receipt is not this interrupted single import.")
    else:
        _require(journal.get("approvedUnityExecutionPlan") == normalized_plan
                 and build_approved_unity_execution_plan(build_prepared_execution_plan(
                     {PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: journal["preparedSeal"]})) == normalized_plan, "Persisted import plan drifted.")
        initial = journal.get("jobReceipt") or {}
        result = journal.get("handlerResult") or {}
        _require(journal.get("activeImportIndex") == 0 and journal.get("importDispatched") is True
                 and initial.get("jobId") == job_id and result.get("jobId") == job_id
                 and result.get("ok") is False and result.get("failureLayer") == "unity_core_job_polling"
                 and not result.get("unityImports"), "Journal does not witness this interrupted single import.")
        if partial_readback:
            state = result.get("unityJobState") or {}
            _require(completed_import_readback_job(result) == job_id and initial.get("startedForThisJob") is True
                     and state.get("jobId") == job_id and state.get("startedForThisJob") is True
                     and _time(initial.get("createdUtc")) == _time(status.get("createdUtc")),
                     "The recovered receipt does not match the journaled import.")
        PreparedOutfitImportApprovedWriteService._job_receipt(initial, {"projectPath": status["projectPath"]},
            {"path": status["unityPackagePath"], "sha256": expected_sha256, "size": expected_size}, paths)
        _verify_operation_sources(journal, package, require_source_binding=not legacy_source_binding)
    _require(_time(authorized_at) <= _time(status["createdUtc"]) <= _time(failed_at)
             and _time(status["createdUtc"]) <= _time(status["completedUtc"]), "Import job time does not belong to this approval.")
    identity = {"path": package, "sha256": expected_sha256, "size": expected_size}
    PreparedOutfitImportApprovedWriteService._job_receipt(status, {"projectPath": status["projectPath"]},
                                                        {**identity, "path": status["unityPackagePath"]}, paths)
    assets = PreparedOutfitImportApprovedWriteService._asset_receipts(status, paths)
    before, digest = capture_regular_file(Path(package), label="Recovery import source")
    # Verify receipt GUIDs against both the package and the persisted metadata.
    source_guids = {}
    try:
        content = verify_unitypackage_asset_content(package, project, paths,
            lambda path, label: capture_regular_file(path, label=label),
            lambda path, label: capture_directory(path, label=label))
        source_archive = tarfile.open(package, "r:*")
    except tarfile.TarError as exc:
        raise ValueError(f"Import recovery could not read the UnityPackage: {exc}") from exc
    with source_archive as archive:
        for member in archive.getmembers():
            if member.isfile() and member.name.endswith("/pathname"):
                name = archive.extractfile(member).read(32769).decode("utf-8").strip()
                _require(name not in source_guids, "Duplicate package asset paths.")
                meta = archive.extractfile(member.name.rsplit("/", 1)[0] + "/asset.meta").read(32769)
                match = re.search(rb"(?m)^guid: ([0-9a-f]{32})\s*$", meta)
                _require(match is not None, "Source asset GUID is missing.")
                source_guids[name] = match.group(1).decode("ascii")
    _require(set(source_guids) == set(paths), "The expected paths do not cover the complete imported package.")
    for asset in assets:
        meta_path = Path(project) / (asset["assetPath"] + ".meta")
        capture_regular_file(meta_path, label="Recovery asset metadata")
        match = re.search(rb"(?m)^guid: ([0-9a-f]{32})\s*$", meta_path.read_bytes())
        _require(match is not None and match.group(1).decode("ascii") == asset["guid"] == source_guids.get(asset["assetPath"]),
                 "Persisted asset GUID differs from its source or Core receipt.")
    after, final_digest = capture_regular_file(Path(package), label="Recovery import source")
    _require(before == after and digest == final_digest
             and (legacy_source_binding
                  or (digest == expected_sha256 and before.get("size") == expected_size))
             and content.get("verified") is True,
             "Source changed during recovery verification.")
    return {"schema": "vrcforge.verified_partial_import.v1", "jobId": job_id, "operationId": approval_id,
            "approvalId": approval_id, "sessionId": context.get("sessionId", ""), "turnId": context.get("turnId", ""), "actionId": context.get("actionId", ""),
            "verified": True, "workflowComplete": False,
            **({"originalOperationStatus": "failed"} if external else
               {"originalApprovalStatus": "partial" if partial_readback else "failed"}),
            "assetCount": len(assets), "contentReadback": {"verified": True, "checked": content["checked"]},
            "remainingPostImportSteps": ["asset_database_refresh", "temporary_materialization_cleanup_if_present"],
            "sourceCleanupPerformed": False}
