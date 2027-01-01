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
CORE_SETTLE_DELAY_SECONDS = 1.1
SAMPLE_SCHEDULING_MARGIN_SECONDS = 0.25


def timed_steps(steps, duration_seconds):
    """Validate the explicit write timeline independently of generated state pairs."""
    if steps is None:
        steps = []
    if not isinstance(steps, list):
        raise ValueError("parameterSteps must be an array of steps.")
    previous_time = -1.0
    normalized_steps = []
    for step in steps:
        if not isinstance(step, dict) or set(step) != {"timeSeconds", "parameterName", "value"}:
            raise ValueError("Each parameter step requires exactly timeSeconds, parameterName, and value.")
        time_seconds, name, step_value = step["timeSeconds"], step["parameterName"], step["value"]
        if type(time_seconds) not in (int, float) or not math.isfinite(time_seconds) or not 0 <= time_seconds <= duration_seconds or time_seconds <= previous_time:
            raise ValueError("parameterSteps must be finite, in range, and strictly increasing.")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Each parameter step requires an exact parameter name.")
        if type(step_value) not in (int, float) or not math.isfinite(step_value):
            raise ValueError("Each parameter step value must be finite.")
        normalized_steps.append({"timeSeconds": time_seconds, "parameterName": name, "value": step_value})
        previous_time = time_seconds
    return normalized_steps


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
    width, height = args.get("width", 512), args.get("height", 768)
    settle_delay = args.get("settleDelaySeconds", CORE_SETTLE_DELAY_SECONDS)
    if (type(settle_delay) not in (int, float) or not math.isfinite(settle_delay)
            or not 0 < settle_delay <= 10):
        raise ValueError("settleDelaySeconds must be finite and in (0, 10].")
    if any(type(x) is not int or not 128 <= x <= 2048 for x in (width, height)):
        raise ValueError("Observation dimensions must be 128–2048 pixels.")
    # Include baseline, RGB24 and the native planner's four non-resampled sheets.
    capacity = min(33, (24 * 1024**2) // (3 * width * height),
                   4 * (MAX_PREVIEW_EDGE // width) * (MAX_PREVIEW_EDGE // height))
    if capacity < 3:
        raise ValueError("A baseline and two native samples exceed one task. Choose smaller dimensions.")
    # The Core measures each paired delay from the actual write, so capture
    # and scheduling time accumulate between states in the same job.
    pair_budget = settle_delay + SAMPLE_SCHEDULING_MARGIN_SECONDS
    duration_rows = max(1, math.floor(10 / pair_budget + 1e-9))
    tasks = []
    for name, group in groupby(range(len(states)), key=lambda i: states[i]["parameterName"]):
        indices = list(group)
        choices = []
        for columns in range(1, min(len(views), capacity // 3) + 1):
            rows = min(duration_rows, (capacity // columns - 1) // 2)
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
                task = dict(avatarPath=args["avatarPath"], width=width, height=height,
                            settleDelaySeconds=settle_delay, durationSeconds=min(10, round(len(selected) * pair_budget, 3)),
                            frameCount=len(selected) * 2, jobId=job, parameterName=name,
                            value=states[selected[0]]["value"],
                            parameterSteps=[dict(timeSeconds=i * settle_delay, **states[index])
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


def sample_position(result, frame, view):
    """Describe the recorded position without treating a delayed sample as proof of stability."""
    position = {key: frame[key] for key in ("sampleIndex", "stateIndex", "actualElapsedSeconds",
                "triggerElapsedSeconds", "stability", "parameterValue") if key in frame}
    position.update({key: view[key] for key in ("viewIndex", "sourceViewIndex", "viewRegion") if key in view})
    position.setdefault("viewIndex", 0)
    sample = frame.get("sampleIndex")
    if sample == -1:
        position["sampleRole"] = "baseline"
    elif type(sample) is int and "stateIndices" in (result.get("stateBatch") or {}):
        position["sampleRole"] = "follow_up" if sample % 2 else "switch"
    return position


def settled_sample_indices(result):
    """Return sample indices with complete delayed state evidence."""
    if "stateIndices" in (result.get("stateBatch") or {}):
        return review_pairs(result)
    steps = result.get("stepReceipts", [])
    batch = result.get("stateBatch") is not None
    expected = result.get("requestedValue")
    cursor, changed_at, previous = 0, 0.0, None
    settled = set()
    frames = result.get("frames", [])
    for frame in frames:
        sample = frame["sampleIndex"]
        if sample < 0:
            continue
        # Batch sample i precedes write i, sometimes within the same Unity frame.
        # Timed sampling instead consumes every due write before capture.
        while cursor < len(steps):
            step = steps[cursor]
            applied = cursor < sample if batch else step["unityFrame"] <= frame["unityFrame"]
            if not applied:
                break
            if step["parameterName"] == result["parameterName"]:
                expected = step["afterValue"]
            if step["beforeValue"] != step["afterValue"]:
                changed_at, previous = step["actualElapsedSeconds"], None
            cursor += 1
        if previous is not None:
            # Only the last sample of this uninterrupted setting can be reviewed.
            # The review delay and Animator flags cannot prove the target clip has settled.
            settled.discard(previous)
            if (frame["actualElapsedSeconds"] - changed_at >= CORE_SETTLE_DELAY_SECONDS
                    and expected is not None and frame.get("parameterValue") == expected
                    and frame.get("stability") not in ("parameter_mismatch", "in_transition")
                    and frame.get("states") and all(s.get("inTransition") is False for s in frame["states"])):
                settled.add(sample)
        previous = sample
    return sorted(settled)


def review_pairs(result):
    """Return delayed sample indices whose paired runtime state stayed consistent."""
    def pose(frame):
        return [(s["controllerIndex"], s["layerIndex"], s["stateHash"], s.get("layerWeight"),
                 s.get("currentClips")) for s in frame["states"]]

    frames = result["frames"]
    candidates = []
    state_indices = (result.get("stateBatch") or {}).get("stateIndices")
    if not isinstance(state_indices, list):
        return []
    for index, state_index in enumerate(state_indices):
        offset = 1 + 2 * index
        if offset + 1 >= len(frames):
            continue
        first, later = frames[offset:offset + 2]
        if (result.get("runStatus") != "completed"
                or later["actualElapsedSeconds"] - later["triggerElapsedSeconds"] < result.get("settleDelaySeconds", CORE_SETTLE_DELAY_SECONDS)
                or first.get("stateIndex") != state_index or later.get("stateIndex") != state_index
                or first.get("triggerElapsedSeconds") != later.get("triggerElapsedSeconds")
                or first.get("sampleIndex") == later.get("sampleIndex")):
            continue
        if (all(f.get("stability") == "no_transition_observed_stability_unconfirmed"
                and all(p["matches"] for p in f["parameters"])
                and all(s.get("inTransition") is False for s in f["states"]) for f in (first, later))
                and pose(first) == pose(later)):
            candidates.append(later["sampleIndex"])
    return candidates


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
