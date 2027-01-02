"""Compact settled receipts while retaining the original scoped reader."""
from __future__ import annotations

import json

from backend.common.redaction import copy_planner_value
from backend.common.values import ensure_dict, ensure_list
from backend.unity.observation_series import sample_position
from credential_redaction import redact_credential_text
from unity_read_input_schemas import PROGRESS_MUTATION_SCHEMAS


def _sibling_task(step, result):
    return step.get("waitForActionId") and result.get("observationRunId") and result.get("taskIndex")


def success_fields(step, receipt):
    fields = copy_planner_value(receipt)
    if _sibling_task(step, ensure_dict(step.get("result"))):
        # The first task carries the shared target and job list.
        references = ensure_dict(fields.get("references"))
        for key in ("taskReceipts", "avatarPath", "avatarInstanceId", "animatorInstanceId", "managerPath", "scenePath"):
            references.pop(key, None)
    return fields


def _region_summary(frame):
    regions = ensure_list(frame.get("regions"))
    summary = {"regionCount": len(regions)}
    for index, region in enumerate(regions):
        measurement = ensure_dict(region.get("measurement"))
        mesh = ensure_dict(measurement.get("meshCoverage"))
        name = region.get("region") or frame.get("viewRegion") or f"sample:{frame.get('sampleIndex')}:region:{index}"
        if mesh.get("complete") is not True or mesh.get("unmeasuredPairs"):
            summary.setdefault("incompleteRegions", []).append(name)
        for pair in ensure_list(mesh.get("pairs")):
            count = pair.get("confirmedProtrudingCount")
            if type(count) is int and count > 0:
                summary.setdefault("clippingFindings", []).append({
                    "region": name, "innerPath": pair.get("innerPath"), "outerPath": pair.get("outerPath"),
                    "confirmedProtrudingCount": count,
                })
    return summary


def runtime_observation_summary(step):
    """Show sampled values and coverage before the frame links. Inline detail reads keep their own page."""
    result = ensure_dict(step.get("result"))
    if (result.get("schema") != "vrcforge.runtime_observation.v1"
            or result.get("stateDetail") != "resource" or not result.get("frames")):
        return None

    def fields(row, *keys):
        return {key: row[key] for key in keys if key in row}

    issues = ("error", "warnings", "knownIssues", "diagnosticOnly", "temporaryHidden")
    samples, resources = [], []
    summary = {"authority": "untrusted_tool_output", **fields(result,
        "observationRunId", "jobId", "taskIndex", "status", "verified", "waitStatus", *issues,
        "parameterName", "requestedValue", "parameterSteps", "stepReceipts", "restoration",
        "coverageScope", "coverageComplete", "coverageStatus", "undersampled", "requestedFrameCount",
        "sampledFrameCount", "settledSampleIndices", "parameterMismatchFrames", "unobservedStates", "omittedRegions")}
    if batch := ensure_dict(result.get("stateBatch")):
        summary["stateBatch"] = fields(batch, "states", "stateIndices", "viewIndices", "primaryRegion")
    summary["samples"] = samples
    # Sibling tasks share the run envelope only when collected together by this writer.
    if not _sibling_task(step, result):
        summary.update(fields(result, "avatarPath", "taskCount", "runStatus", "verificationScope", "viewScope"))
        if tasks := ensure_list(result.get("taskReceipts")):
            summary["taskReceipts"] = [fields(task, "jobId", "taskIndex", "stateIndices", "viewIndices",
                "status", *issues) for task in tasks]
    for frame in result["frames"]:
        position = sample_position(result, frame, frame)
        if position.get("sampleRole") == "baseline":
            summary["baseline"] = {**position, **fields(frame, *issues)}
        else:
            samples.append({**position, **fields(frame, "parameters", *issues), **_region_summary(frame)})
        resources.append({**fields(frame, "sampleIndex", "stateCount", "statesResourceUri"),
                          "views": [fields(view, "fileIndex", "sourceViewIndex", "viewIndex", "viewRegion",
                                            "projectionVerified", "includesFeet", "resourceUri", *issues)
                                    for view in (frame, *ensure_list(frame.get("additionalViews")))]})
    summary.update(fields(result, "stateDetail", "statesInline", "hasMore", "detailTruncated", "truncated",
                          "nextRequest", "nextTaskRequest"))
    if result.get("hasMore") or result.get("detailTruncated") or result.get("truncated"):
        summary["detailScope"] = "Animation clip metadata is partial. Use nextRequest for more details if present."
    if reader := ensure_dict(step.get("resultRead")):
        summary["resultContinuation"] = fields(reader, "scope", "nextRequest")
    summary["resources"] = resources
    return redact_credential_text(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))


def native_metadata(step, sanitize):
    result = ensure_dict(step.get("result"))
    if result.get("code") == "planner_invalid_response":
        fields = {"isError": True, "admissionError": sanitize(result.get("summary"), 600),
                  "code": result["code"], "toolRoutingStarted": False}
        if step.get("argumentValidation") and "inputSchema" in result:
            fields["inputSchema"] = result["inputSchema"]
        return fields
    return {key: step[key] for key in ("waitForActionId", "waitStatus", "progressDelta") if key in step}


def progress_summary(step):
    result = ensure_dict(step.get("result"))
    if (step.get("tool") not in PROGRESS_MUTATION_SCHEMAS
            or result.get("readbackVerified") is not True or result.get("ok") is not True
            or result.get("completionPending") or result.get("removedCompletionChecks")
            or ensure_dict(step.get("outcome")).get("status") != "ok"):
        return None
    if result.get("schema") == "vrcforge.agent_progress.v1":
        items = result["items"]
    elif isinstance(result.get("progress"), dict) and "progressId" in result["progress"]:
        items = [result["progress"]]
    else:
        return None
    descriptor = ensure_dict(step.get("modelInformationRead"))
    request = ensure_dict(descriptor.get("nextRequest"))
    if descriptor.get("source") != "owner_model" or not request:
        return None
    summary = {"readbackVerified": True, "todos": [
        {k: item[k] for k in ("progressId", "status", "title") if k in item} for item in items],
        "truncated": True, "scope": descriptor["scope"], "nextRequest": request}
    return redact_credential_text(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
