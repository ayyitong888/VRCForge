"""Join a published observation to its live start and the images actually sent to the model."""
from __future__ import annotations

import json

from backend.common.values import ensure_dict, ensure_list
from backend.context.tool_images import MESSAGE_MARKER
from backend.tasks.todo_wardrobe_evidence import rows
from chat_resource_image import avatar_view_previews

START = "vrcforge_start_runtime_observation"
READ = "vrcforge_get_runtime_observation"
IDENTITY = ("avatarPath", "coreIdentity", "avatarInstanceId", "animatorInstanceId", "managerPath")


def record_seen(steps, media):
    """Called after an actual model reply. Budget omissions have a caption but no image."""
    if not media or not media.rows:
        return
    pending = [s for s in steps if s.get("tool") == READ and "modelSeenCaptureIds" not in s
               and ensure_dict(s.get("result")).get("observationRunId")]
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
            if (line.startswith(MESSAGE_MARKER) and source.get("tool") == READ
                    and image.get("type") == "image_url" and (job := source.get("jobId"))):
                jobs.setdefault(job, set()).update(f"{job}:{view['fileIndex']}" for view in source["views"])
    for step in pending:
        if ids := jobs.get(step["result"].get("jobId")):
            step["modelSeenCaptureIds"] = sorted(ids)


def diagnostic(value):
    return any(source.get(key) for source in (value, ensure_dict(value.get("capture")))
               for key in ("temporaryHiddenRenderers", "hideRendererPaths", "temporaryHidden", "diagnosticOnly", "knownIssues"))


def samples(step, start):
    """The Core verifies timing, paired Animator states and coverage before projecting candidates."""
    result = step["result"]
    if (not start or result.get("schema") != "vrcforge.runtime_observation.v1"
            or result.get("verified") is not True or result.get("status") != "completed"
            or result.get("runStatus") != "completed" or result.get("coverageComplete") is not True
            or diagnostic(result) or result.get("undersampled")
            or any(not result.get(k) or result[k] != start.get(k) for k in IDENTITY)
            or result.get("scenePath") != start.get("scenePath")):
        return
    task = next((row for row in rows(result, "taskReceipts") if row.get("jobId") == result.get("jobId")
                 and row.get("taskIndex") == result.get("taskIndex") and row.get("status") == "completed"), None)
    if not task:
        return
    restored = {item.get("parameterName") for item in rows(result, "restoration")
                if item.get("restored") is True and item.get("initialValue") is not None
                and item["initialValue"] == item.get("actualValue")}
    clipping = ensure_dict(result.get("outfitClipping"))
    seen = set(ensure_list(step.get("modelSeenCaptureIds")))
    previews = {id(view): preview for view, preview in avatar_view_previews(result)
                if preview["preview"]["captureId"] in seen}
    for sample in rows(result, "frames"):
        index = sample.get("sampleIndex")
        if (index not in ensure_list(clipping.get("confirm_settled_target_first"))
                or index in ensure_list(clipping.get("diagnostic_only"))
                or sample.get("stateIndex") not in ensure_list(task.get("stateIndices"))
                or sample.get("stability") != "no_transition_observed_stability_unconfirmed" or diagnostic(sample)):
            continue
        parameters = list(rows(sample, "parameters"))
        if not parameters or any(p.get("parameterName") not in restored or p.get("matches") is not True
                                 or p.get("expected") is None or p["expected"] != p.get("actual") for p in parameters):
            continue
        views = [(view, previews[id(view)]) for view in (sample, *rows(sample, "additionalViews"))
                 if id(view) in previews and view.get("sourceViewIndex") in ensure_list(task.get("viewIndices"))
                 and not diagnostic(view) and (not view.get("viewRegion") or view.get("projectionVerified") is True)
                 and (view.get("viewRegion") != "lower" or view.get("includesFeet") is True)]
        # Known mesh findings apply to this state even if its image did not fit the model budget.
        yield sample, views
