"""Plan independent GM states without resizing views or separating paired samples."""
from itertools import groupby
import math
from pathlib import Path
import uuid

from backend.common.media import MAX_PREVIEW_EDGE


CAMERA = ("cameraPosition", "targetPosition", "upVector", "fieldOfView")
REGIONS = ("full", "upper", "lower")
# Same live job window as RuntimeObservation.Jobs. Never evict a member mid-run.
MAX_TASKS = 8


def prepare_series(args, root, detail):
    probes = args.get("rendererProbes")
    batch = args["stateBatch"]
    states = batch["states"]
    if (not isinstance(states, list) or not states
            or any(key in args for key in ("parameterName", "value", "durationSeconds", "frameCount", "parameterSteps"))):
        raise ValueError("stateBatch.states requires independent states without timed or step arguments.")
    for state in states:
        if (not isinstance(state, dict) or set(state) != {"parameterName", "value"}
                or not isinstance(state["parameterName"], str) or not state["parameterName"].strip()
                or type(state["value"]) not in (int, float) or not math.isfinite(state["value"])):
            raise ValueError("Each state requires an exact parameterName and finite numeric value.")
    auto = not any(k in args for k in CAMERA)
    if (auto and "additionalViews" in batch) or (not auto and not all(k in args for k in CAMERA)):
        raise ValueError("Supply a complete primary camera for manual views, or omit all views for automatic framing.")
    views = ([{"viewRegion": region} for region in REGIONS] if auto else
             [{k: args[k] for k in CAMERA}, *batch.get("additionalViews", [])])
    width, height = args.get("width", 960), args.get("height", 1280)
    if any(type(x) is not int or not 128 <= x <= 2048 for x in (width, height)):
        raise ValueError("Observation dimensions must be 128–2048 pixels.")
    # Include baseline, RGB24 and the native planner's four non-resampled sheets.
    capacity = min(33, (24 * 1024**2) // (3 * width * height),
                   4 * (MAX_PREVIEW_EDGE // width) * (MAX_PREVIEW_EDGE // height))
    if capacity < 3:
        raise ValueError("A baseline and two native samples exceed one task. Choose smaller dimensions.")
    tasks = []
    for name, group in groupby(range(len(states)), key=lambda i: states[i]["parameterName"]):
        indices = list(group)
        # Prefer keeping all views together on ties. Each pair needs >=1.1s after its own write.
        choices = []
        for columns in range(1, min(len(views), capacity // 3) + 1):
            rows = min(math.floor(10 / 1.1), (capacity // columns - 1) // 2)
            cost = math.ceil(len(indices) / rows) * math.ceil(len(views) / columns)
            choices.append((cost, -columns, rows))
        cost, neg_columns, rows = min(choices)
        if len(tasks) + cost > MAX_TASKS:
            raise ValueError("More than eight live tasks required. Submit fewer states or views per run in this Play.")
        columns = -neg_columns
        for start in range(0, len(indices), rows):
            selected = indices[start:start + rows]
            for left in range(0, len(views), columns):
                cameras = views[left:left + columns]
                job = uuid.uuid4().hex
                task = dict(avatarPath=args["avatarPath"], width=width, height=height, durationSeconds=10,
                            frameCount=len(selected) * 2, jobId=job, parameterName=name,
                            value=states[selected[0]]["value"],
                            parameterSteps=[dict(timeSeconds=i * 1.1, **states[index])
                                            for i, index in enumerate(selected[1:], 1)],
                            outputDirectory=str(Path(root).resolve() / "runtime-observations" / job),
                            stateBatch=dict(stateIndices=selected, viewIndices=list(range(left, left + len(cameras))),
                                            additionalViews=cameras[1:]))
                if auto:
                    task["stateBatch"]["primaryRegion"] = cameras[0]["viewRegion"]
                else:
                    task.update(cameras[0])
                if "regions" in batch:
                    task["stateBatch"]["regions"] = batch["regions"]
                if probes and not tasks:
                    task["rendererProbes"] = probes
                tasks.append(task)
    return dict(tasks[0], stateDetail=detail, observationTasks=tasks[1:])


def review_pairs(result):
    """Delayed samples are candidates only. A model still needs to inspect the pose."""
    def pose(frame):
        return [(s["controllerIndex"], s["layerIndex"], s["stateHash"], s.get("layerWeight"),
                 s.get("currentClips")) for s in frame["states"]]

    frames = result["frames"]
    candidates = []
    for first, later in zip(frames[1::2], frames[2::2]):
        if (result.get("runStatus") != "completed" or not result.get("coverageComplete")
                or later["actualElapsedSeconds"] - later["triggerElapsedSeconds"] < 1.1
                or first["stateIndex"] != later["stateIndex"] or result.get("truncated")):
            continue
        if (all(f.get("stability") == "no_transition_observed_stability_unconfirmed"
                and all(p["matches"] for p in f["parameters"])
                and all(s.get("inTransition") is False for s in f["states"]) for f in (first, later))
                and pose(first) == pose(later)):
            candidates.append(later["sampleIndex"])
    return {"diagnostic_only": [f["sampleIndex"] for f in frames if f["sampleIndex"] not in candidates],
            "confirm_settled_target_first": candidates}


def validate_pairs(result):
    """Bind each image to its task, real write and original state/view position."""
    tasks, batch = result["taskReceipts"], result["stateBatch"]
    index = result["taskIndex"]
    if (not tasks or len(tasks) != result["taskCount"] or result.get("runStatus") != "completed"
            or tasks[0]["jobId"] != result["observationRunId"] or tasks[index]["jobId"] != result["jobId"]
            or any(row["taskIndex"] != i or row["status"] != "completed" for i, row in enumerate(tasks))
            or any(tasks[index][key] != batch[key] for key in ("stateIndices", "viewIndices"))
            or not all(result.get(key) for key in ("coreIdentity", "avatarInstanceId", "animatorInstanceId", "managerPath"))):
        raise ValueError("Observation run identity or task coverage differs.")
    states = batch["stateIndices"]
    if len(states) * 2 != result["requestedFrameCount"]:
        raise ValueError("Missing observation state pair.")
    frames = result["frames"]
    writes = [result["requestedValue"], *(step["afterValue"] for step in result["stepReceipts"])]
    for frame in frames:
        if [v.get("sourceViewIndex") for v in (frame, *frame.get("additionalViews", []))] != batch["viewIndices"]:
            raise ValueError("Observation source view mismatch.")
    for i, (first, later) in enumerate(zip(frames[1::2], frames[2::2])):
        trigger = first["triggerElapsedSeconds"]
        if (not 0 <= trigger <= first["actualElapsedSeconds"] or trigger != later["triggerElapsedSeconds"]
                or i and (trigger < result["stepReceipts"][i - 1]["actualElapsedSeconds"]
                          or first["unityFrame"] <= result["stepReceipts"][i - 1]["unityFrame"])):
            raise ValueError("Observation trigger timing differs.")
        for frame in (first, later):
            params = frame["parameters"]
            if (frame["stateIndex"] != states[i] or len(params) != 1
                    or params[0]["parameterName"] != result["parameterName"]
                    or params[0]["expected"] != writes[i] or params[0]["actual"] != frame["parameterValue"]
                    or params[0]["matches"] is not (writes[i] == frame["parameterValue"])):
                raise ValueError("Observation state anchor mismatch.")
