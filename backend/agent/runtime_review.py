"""Join a published observation to its live start and the images actually sent to the model."""
from __future__ import annotations

import json

from backend.agent.visual_audit_review import temporary_hidden
from backend.common.values import ensure_dict, ensure_list, summarize_text
from backend.context.tool_images import MESSAGE_MARKER, MAX_SHEETS, step_succeeded
from backend.context import observation_sheets
from backend.tasks.todo_gates import CAPTURE_TOOLS
from backend.tasks.todo_wardrobe_evidence import rows
from chat_resource_image import avatar_view_previews, public_capture_previews

START = "vrcforge_start_runtime_observation"
READ = "vrcforge_get_runtime_observation"
SAMPLE_IDENTITY = ("avatarPath", "coreIdentity", "avatarInstanceId", "managerPath")


def _linked_review(steps, receipt):
    refs = {receipt.get("actionId"), receipt.get("receiptId"),
            ensure_dict(receipt.get("resultRead")).get("resultRef")} - {None, ""}
    for step in reversed(steps):
        result = ensure_dict(step.get("result"))
        progress = ensure_dict(result.get("progress"))
        if (step.get("historical") or result.get("ok") is not True
                or progress.get("schema") != "vrcforge.agent_progress.v1"):
            continue
        note = ensure_dict(progress.get("investigation"))
        attempt = ensure_dict(note.get("lastAttempt"))
        assessment = {"receiptId": step.get("actionId"), "progressId": progress.get("progressId")}
        if attempt.get("actionRef") in refs:
            assessment["lastAttempt"] = {key: summarize_text(attempt[key], 300)
                                         for key in ("expected", "effect") if attempt.get(key)}
        if refs.intersection(ensure_list(note.get("targetRefs"))):
            remaining = ensure_list(note.get("remaining"))
            assessment.update(observed=summarize_text(note.get("observed"), 600),
                              remaining=[summarize_text(item, 240) for item in remaining[:4]],
                              remainingCount=len(remaining))
        if assessment.get("observed") or assessment.get("remaining") or assessment.get("lastAttempt"):
            return assessment
    return None


def original_observation(step):
    """Only the original visual tool owns its captures, never a replay of its result."""
    if step.get("historical"):
        return False
    tool = step.get("tool")
    return tool == READ or ((tool in CAPTURE_TOOLS or tool == "vrcforge_read_local_image") and step_succeeded(step))


def observation_index(steps, receipt_id, capture_id):
    """Only a retained successful read owns frames. Delivery is not a visual judgment."""
    matches = [step for step in steps if receipt_id in (step.get("actionId"), step.get("receiptId"))
               and original_observation(step)]
    if not matches:
        raise ValueError("No original observation read for this receipt in the current session and project.")
    step = matches[0]
    result = ensure_dict(step.get("result"))
    if any(other.get("result") != result for other in matches[1:]):
        raise ValueError("Ambiguous observation action. Use the exact original receipt ID.")
    page = {"receiptObservedAt": step.get("harnessObservedAt") or step.get("observedAt"),
            "freshness": "historical", "latestLinkedAssessment": _linked_review(steps, step),
            "views": [], "imageRequested": bool(capture_id)}
    if step.get("tool") == READ:
        _runtime_views(page, steps, step, result, capture_id)
    else:
        # The published preview is the image that was shown. Its source file may have changed.
        for row in public_capture_previews(result):
            preview = row["preview"]
            if preview["schema"] != "vrcforge.scene_capture_preview.v1":
                continue
            if capture_id and capture_id != preview["captureId"]:
                continue
            page["views"].append({"captureId": preview["captureId"], "angle": row["angle"]})
            if capture_id:
                page["preview"] = {**preview, **_preview_dimensions(result, preview["resourceUri"])}
    if not page["views"] and (capture_id or "sourceStatus" not in page):
        raise ValueError("This captureId does not belong to the selected observation.")
    return page


def _preview_dimensions(result, uri):
    captures = result.get("captures")
    for capture in captures if isinstance(captures, list) else [result]:
        preview = ensure_dict(ensure_dict(capture).get("preview"))
        if preview.get("resourceUri") == uri:
            return {key: preview[key] for key in ("width", "height") if type(preview.get(key)) is int}
    return {}


def _runtime_views(page, steps, step, result, capture_id):
    if result.get("schema") != "vrcforge.runtime_observation.v1" or not result.get("jobId"):
        raise ValueError("This receipt has no runtime observation. Read its original text for details.")
    job = result["jobId"]
    start = next((s for s in steps if s.get("tool") == START
                  and ensure_dict(s.get("result")).get("jobId") == (result.get("observationRunId") or job)), {})
    page.update({key: result[key] for key in (*observation_sheets.SOURCE_FIELDS, "taskCount", "requestedFrameCount",
                 "sampledFrameCount", "undersampled", "detailPage", "detailTruncated") if key in result})
    page.update(sourceStatus=result.get("status"), sourceVerified=result.get("verified"),
                startObservedAt=start.get("harnessObservedAt") or start.get("observedAt"),
                sourceHasMore=result.get("hasMore"), sourceTruncated=result.get("truncated"),
                sourceCoverageComplete=result.get("coverageComplete"))
    if result.get("ok") is not True or result.get("verified") is not True or result.get("status") != "completed":
        if capture_id:
            raise ValueError("This receipt has no verified completed observation. Read its original text for details.")
        if result.get("error"):
            page["sourceError"] = summarize_text(result["error"], 400)
        return
    seen = _delivered_capture_ids(steps, step)
    for group in observation_sheets.groups(result, MAX_SHEETS):
        if "error" in group:
            raise ValueError(group["error"])
        for cell in group["cells"]:
            identity = f"{job}:{cell['fileIndex']}"
            if capture_id and capture_id != identity:
                continue
            page["views"].append({"captureId": identity, "deliveryRecorded": identity in seen,
                "resourcePublished": bool(cell["resourceUri"]),
                **{key: cell[key] for key in observation_sheets.POSITION_FIELDS if key in cell}})
            if capture_id:
                page["historicalFrame"] = cell


def _delivered_capture_ids(steps, step):
    seen = set(ensure_list(step.get("modelSeenCaptureIds")))
    for replay in steps:
        read = ensure_dict(replay.get("result"))
        if (replay.get("tool") == "vrcforge_read_tool_result" and read.get("source") == "observation"
                and read.get("jobId") == step["result"].get("jobId") and read.get("receiptId")
                and read["receiptId"] in (step.get("actionId"), step.get("receiptId"))):
            seen.update(ensure_list(replay.get("modelSeenCaptureIds")))
    return seen


def record_seen(steps, media):
    """Called after an actual model reply. Budget omissions have a caption but no image."""
    if not media or not media.rows:
        return
    pending = [s for s in steps if "modelSeenCaptureIds" not in s and (
        (s.get("tool") == READ and ensure_dict(s.get("result")).get("jobId"))
        or (s.get("tool") == "vrcforge_read_tool_result" and ensure_dict(s.get("result")).get("historicalFrame")))]
    if not pending:
        return
    jobs = {}
    for _, message in media.rows:
        parts = iter(message["runtimeTurnMedia"])
        for line in message["content"].split("\n"):
            source = json.loads(line.partition(": ")[2])
            if source.get("status"):
                continue
            image = next(parts, {})
            views = source.get("views")
            job = source.get("jobId")
            tool = source.get("tool")
            if (line.startswith(MESSAGE_MARKER) and tool in (READ, "vrcforge_read_tool_result")
                    and image.get("type") == "image_url" and isinstance(job, str) and isinstance(views, list)):
                file_indices = {view.get("fileIndex") for view in views
                                if isinstance(view, dict) and type(view.get("fileIndex")) is int
                                and 0 <= view["fileIndex"] < 33}
                key = (tool, job, source.get("actionId"))
                jobs.setdefault(key, set()).update(f"{job}:{index}" for index in file_indices)
    for step in pending:
        key = (step["tool"], step["result"].get("jobId"), step.get("actionId"))
        if key[2] and (ids := jobs.get(key)):
            step["modelSeenCaptureIds"] = sorted(ids)


def diagnostic(value):
    return temporary_hidden(value) or any(source.get(key) for source in (value, ensure_dict(value.get("capture")))
                                          for key in ("diagnosticOnly", "knownIssues"))


def observation_evidence(steps):
    """Keep measured findings separate from task, mesh, and image coverage."""
    starts = {ensure_dict(step.get("result")).get("jobId"): step for step in steps
              if step.get("tool") == START and ensure_dict(step.get("result")).get("jobId")}
    reads = [step for step in steps if step.get("tool") == READ
             and ensure_dict(step.get("result")).get("schema") == "vrcforge.runtime_observation.v1"]
    runs = {}
    for step in reads:
        result = ensure_dict(step.get("result"))
        run_id = result.get("observationRunId") or result.get("jobId")
        if run_id in starts:
            runs.setdefault(run_id, []).append(step)
    output = []
    for run_id, run_steps in runs.items():
        start = ensure_dict(starts[run_id].get("result"))
        start_identity = tuple(start.get(key) for key in SAMPLE_IDENTITY)
        run_tasks = {ensure_dict(step.get("result")).get("taskIndex"): step for step in run_steps}
        groups = {}
        for step in run_steps:
            result = ensure_dict(step.get("result"))
            task_index = result.get("taskIndex")
            # The Animator may have been unloaded by the time a job is polled.
            identity = tuple(result.get(key) for key in SAMPLE_IDENTITY)
            identity_verified = (all(identity) and identity == start_identity
                                 and result.get("scenePath") == start.get("scenePath"))
            receipts = [row for row in ensure_list(result.get("taskReceipts")) if isinstance(row, dict)]
            task_receipt = next((row for row in receipts if row.get("taskIndex") == task_index
                                 and row.get("jobId") == result.get("jobId")), {})
            task_states = ensure_list(task_receipt.get("stateIndices"))
            task_views = set(ensure_list(task_receipt.get("viewIndices")))
            batch = ensure_dict(result.get("stateBatch"))
            timed = (run_id == result.get("jobId") and not receipts and "stateIndices" not in batch
                     and bool(ensure_list(result.get("parameterSteps"))))
            if timed:
                task_views = set(range(1 + len(ensure_list(batch.get("additionalViews")))))
            settled = set(ensure_list(result.get("settledSampleIndices")))
            restored = {row.get("parameterName") for row in rows(result, "restoration")
                        if row.get("restored") is True and row.get("initialValue") is not None
                        and row.get("initialValue") == row.get("actualValue")}
            previews = {id(view): ensure_dict(preview.get("preview")).get("captureId")
                        for view, preview in avatar_view_previews(result)}
            seen = _delivered_capture_ids(steps, step)
            for frame in rows(result, "frames"):
                state_index = frame.get("stateIndex")
                sample_index = frame.get("sampleIndex")
                params = list(rows(frame, "parameters"))
                if type(sample_index if timed else state_index) is not int or not params:
                    continue
                parameter_state = tuple(sorted((p.get("parameterName"), p.get("expected"), p.get("actual"))
                                               for p in params))
                key = (identity, result.get("scenePath"), parameter_state, sample_index if timed else state_index)
                group = groups.setdefault(key, {
                    "observationRunId": run_id, "avatarPath": result.get("avatarPath"),
                    "stateIndex": state_index, "parameters": [dict(p) for p in params],
                    "captureIds": set(), "modelSeenCaptureIds": set(), "diagnosticCaptureIds": set(),
                    "temporaryHiddenCaptureIds": set(),
                    "confirmedFindings": {}, "transientFindings": {},
                    "unreadTaskIndices": set(), "uncoveredRegions": set(),
                    "taskIndices": set(), "validTaskIndices": set(), "expectedTaskIndices": set(),
                    "coverageComplete": True, "startedAt": (start.get("startedAt")
                        or starts[run_id].get("harnessObservedAt") or starts[run_id].get("visualObservedAt")
                        or starts[run_id].get("observedAt")), "identityVerified": identity_verified,
                })
                group["coverageComplete"] &= result.get("coverageComplete") is True
                if type(task_index) is int:
                    group["taskIndices"].add(task_index)
                group["expectedTaskIndices"].update(row["taskIndex"] for row in receipts
                    if state_index in ensure_list(row.get("stateIndices")) and type(row.get("taskIndex")) is int)
                # Visibility and restoration affect clearance, not a protrusion measured in this state.
                measurement_bound = (
                    identity_verified and (timed or (task_receipt.get("status") == "completed" and state_index in task_states))
                    and result.get("verified") is True and type(sample_index) is int and sample_index >= 0
                    and all(p.get("matches") is True and p.get("expected") is not None
                            and p.get("expected") == p.get("actual") for p in params)
                )
                measurement_valid = measurement_bound and sample_index in settled
                sample_valid = (
                    measurement_valid and result.get("status") == "completed"
                    and (timed or result.get("runStatus") == "completed")
                    and frame.get("stability") == "no_transition_observed_stability_unconfirmed"
                    and not diagnostic(result) and not diagnostic(frame)
                    and all(p.get("parameterName") in restored for p in params)
                )
                views = (frame, *rows(frame, "additionalViews"))
                valid_view_indices = set()
                for view in views:
                    capture_id = previews.get(id(view))
                    if not capture_id:
                        continue
                    group["captureIds"].add(capture_id)
                    source_index = view.get("viewIndex" if timed else "sourceViewIndex")
                    projected = (source_index in task_views and
                                 (not view.get("viewRegion") or view.get("projectionVerified") is True))
                    feet = view.get("viewRegion") != "lower" or view.get("includesFeet") is True
                    if capture_id in seen:
                        group["modelSeenCaptureIds"].add(capture_id)
                    if temporary_hidden(result) or temporary_hidden(frame) or temporary_hidden(view):
                        group["temporaryHiddenCaptureIds"].add(capture_id)
                    if not sample_valid or diagnostic(view) or not projected or not feet:
                        group["diagnosticCaptureIds"].add(capture_id)
                    else:
                        valid_view_indices.add(source_index)
                if timed:
                    group["coverageComplete"] &= (sample_valid and result.get("undersampled") is not True
                                                  and task_views.issubset(valid_view_indices))
                elif sample_valid:
                    task_complete = (result.get("undersampled") is not True and task_views
                                     and task_views.issubset(valid_view_indices))
                    if task_complete:
                        group["validTaskIndices"].add(task_index)
                    else:
                        group["uncoveredRegions"].add(f"task:{task_index}:state:{state_index}:views")
                elif sample_index in settled:
                    group["coverageComplete"] = False
                    group["uncoveredRegions"].add(f"task:{task_index}:state:{state_index}")
                if not measurement_bound:
                    continue
                # Keep measured switch-time evidence separate from delayed review findings.
                findings = group["confirmedFindings" if measurement_valid else "transientFindings"]
                regions = list(rows(frame, "regions"))
                if measurement_valid and not regions:
                    group["uncoveredRegions"].add(f"state:{state_index}")
                for region_index, region in enumerate(regions):
                    measurement = ensure_dict(region.get("measurement"))
                    mesh = ensure_dict(measurement.get("meshCoverage"))
                    region_name = str(region.get("region") or frame.get("viewRegion")
                                      or f"sample:{sample_index}:region:{region_index}")
                    if measurement_valid and (not mesh or mesh.get("complete") is not True or mesh.get("unmeasuredPairs")):
                        group["uncoveredRegions"].add(region_name)
                    for pair in rows(mesh, "pairs"):
                        count = pair.get("confirmedProtrudingCount")
                        if type(count) is not int or count <= 0:
                            continue
                        finding_key = (region_name, pair.get("innerPath"), pair.get("outerPath"))
                        finding = findings.setdefault(finding_key, {
                            "region": region_name, "innerPath": pair.get("innerPath"),
                            "outerPath": pair.get("outerPath"), "confirmedProtrudingCount": count,
                            "taskIndices": set(), "sampleIndices": set(),
                        })
                        finding["confirmedProtrudingCount"] = max(finding["confirmedProtrudingCount"], count)
                        if type(task_index) is int:
                            finding["taskIndices"].add(task_index)
                        if type(sample_index) is int:
                            finding["sampleIndices"].add(sample_index)
        for group in groups.values():
            group["unreadTaskIndices"].update(group["expectedTaskIndices"] - set(run_tasks))
            read_without_state = group["expectedTaskIndices"] & set(run_tasks) - group["taskIndices"]
            group["uncoveredRegions"].update(f"task:{index}:state:{group['stateIndex']}" for index in read_without_state)
            if not group["expectedTaskIndices"].issubset(group["validTaskIndices"]):
                group["coverageComplete"] = False
            group["coverageComplete"] &= group["identityVerified"] and not group["unreadTaskIndices"] \
                and not group["uncoveredRegions"]
            group["captureIds"] = sorted(group["captureIds"])
            group["modelSeenCaptureIds"] = sorted(group["modelSeenCaptureIds"])
            group["diagnosticCaptureIds"] = sorted(group["diagnosticCaptureIds"])
            group["temporaryHiddenCaptureIds"] = sorted(group["temporaryHiddenCaptureIds"])
            group["unreadTaskIndices"] = sorted(group["unreadTaskIndices"])
            group["uncoveredRegions"] = sorted(group["uncoveredRegions"])
            for kind in ("confirmedFindings", "transientFindings"):
                group[kind] = [{**finding, "taskIndices": sorted(finding["taskIndices"]),
                    "sampleIndices": sorted(finding["sampleIndices"])} for finding in group[kind].values()]
            for key in ("taskIndices", "validTaskIndices", "expectedTaskIndices"):
                group.pop(key)
            output.append(group)
    return output
