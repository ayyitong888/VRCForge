"""Supervised, bounded GM observation arguments and artifact readback."""
from pathlib import Path
import math
import re
import uuid
import struct
import os
import stat
from runtime_frame_resources import _checked_bytes

PUBLIC_KEYS = ("avatarPath", "parameterName", "value", "durationSeconds", "frameCount", "width", "height", "cameraPosition", "targetPosition", "upVector", "fieldOfView")
OPTIONAL_KEYS = ("parameterSteps", "rendererProbes", "stateBatch", "observationTasks")


def core_artifact_root():
    """The Core's per-user spool contract, independent of the App profile."""
    local = os.environ.get("LOCALAPPDATA", "").strip()
    if not local:
        raise ValueError("The Core observation spool requires LocalApplicationData.")
    return Path(local).absolute() / "VRCForge/agentic-app/artifacts/dashboard/latest"


def publish_artifact_copies(receipt, source_root, artifact_root, *, read_png=_checked_bytes):
    """Publish checked job PNGs without moving originals or replacing user files.

    The backend owns these durable evidence files under its configured profile;
    normal artifact retention owns their lifetime. File access uses the running
    user's permissions. Neither directory is taken from Agent arguments.
    """
    if receipt.get("status") != "completed" or receipt.get("verified") is not True or not isinstance(receipt.get("readback"), dict):
        raise ValueError("Only verified observation evidence may be published.")
    destination = Path(artifact_root).absolute() / receipt["jobId"]

    def reject_links(path):
        for part in (path, *path.parents):
            try:
                info = part.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 1024):
                raise ValueError("Observation artifact destination cannot traverse links.")

    checked = []
    for index, frame in enumerate(receipt["frames"]):
        content = read_png({"mimeType": "image/png", "jobId": receipt["jobId"], "fileIndex": index,
            "artifactRoot": str(source_root), "imagePath": frame["imagePath"], "sha256": frame["sha256"],
            "width": receipt["width"], "height": receipt["height"]})
        path = destination / f"{index:03d}.png"
        if path != Path(frame["imagePath"]):
            reject_links(path)
            if path.exists() and (not path.is_file() or path.read_bytes() != content):
                raise ValueError("Existing observation artifact differs; it will not be overwritten.")
        checked.append((frame, path, content))
    destination.mkdir(parents=True, exist_ok=True)
    published = []
    for frame, path, content in checked:
        if path == Path(frame["imagePath"]):
            published.append({**frame, "sourceImagePath": frame["imagePath"], "artifactImagePath": str(path)})
            continue
        reject_links(path)
        try:
            with path.open("xb") as target:
                target.write(content)
        except FileExistsError:
            pass
        reject_links(path)
        if path.read_bytes() != content:
            raise ValueError("Observation artifact changed during publication.")
        published.append({**frame, "sourceImagePath": frame["imagePath"], "artifactImagePath": str(path)})
    return published


def state_selection(arguments):
    """Validate the optional post-readback layer selector.

    This is Gateway projection metadata only.  It must never be forwarded to
    Unity/Core, where the complete observation receipt is validated first.
    """
    value = arguments.get("stateSelection")
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"layerName"}:
        raise ValueError("stateSelection requires exactly layerName.")
    layer_name = value.get("layerName")
    if not isinstance(layer_name, str) or not layer_name.strip() or len(layer_name) > 128:
        raise ValueError("stateSelection.layerName must be a non-empty string of at most 128 characters.")
    return {"layerName": layer_name}


def validate_renderer_probes(probes, avatar_path):
    if not isinstance(probes, list):
        raise ValueError("rendererProbes must be an array of probes.")
    for probe in probes:
        required = {"rendererPath", "materialIndex", "propertyNames"}
        if not isinstance(probe, dict) or not required <= set(probe) or set(probe) - required - {"rendererComponentIndex", "blendShapeNames"}:
            raise ValueError("rendererProbes require rendererPath, materialIndex, propertyNames and optional rendererComponentIndex.")
        path = probe["rendererPath"]
        if not isinstance(path, str) or len(path) > 2048 or not (path == avatar_path or path.startswith(avatar_path + "/")) or any(part in ("", ".", "..") for part in path.split("/")):
            raise ValueError("rendererProbes require an exact Avatar descendant rendererPath.")
        for key in ("materialIndex", "rendererComponentIndex"):
            value = probe.get(key, 0)
            if type(value) is not int or value < 0:
                raise ValueError("rendererProbes indices must be nonnegative integers.")
        names = probe["propertyNames"]
        if not isinstance(names, list) or not names or any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) for name in names) or len(set(names)) != len(names):
            raise ValueError("rendererProbes require 1–8 distinct shader property names.")
        blend_names = probe.get("blendShapeNames", [])
        if "blendShapeNames" in probe and (not isinstance(blend_names, list) or not blend_names or any(not isinstance(name, str) or not name.strip() or len(name) > 128 for name in blend_names) or len(set(blend_names)) != len(blend_names)):
            raise ValueError("rendererProbes blendShapeNames must contain distinct non-empty names.")
    return probes


def _validate_probe_frames(payload, request, require_frames=False):
    probes = request.get("rendererProbes", [])
    if payload.get("rendererProbes", []) != probes:
        raise ValueError("Observation renderer probe request mismatch.")
    if not probes:
        return
    validate_renderer_probes(probes, request["avatarPath"])
    frames = payload.get("frames", [])
    if require_frames and not frames:
        raise ValueError("Observation renderer probe frames missing.")
    for frame in frames:
        rows = frame.get("rendererProbes")
        if not isinstance(rows, list) or len(rows) != len(probes):
            raise ValueError("Observation renderer probe coverage missing.")
        for probe, row in zip(probes, rows):
            if not isinstance(row, dict) or any(row.get(key) != probe.get(key, 0) for key in ("rendererPath", "materialIndex", "rendererComponentIndex")):
                raise ValueError("Observation renderer probe identity mismatch.")
            properties = row.get("properties")
            if not isinstance(properties, list) or any(not isinstance(value, dict) for value in properties) or [value.get("name") for value in properties] != probe["propertyNames"] or any(value.get("valueSource") not in ("material", "material_texture_scale_offset", "renderer_property_block", "material_property_block") or "value" not in value for value in properties):
                raise ValueError("Observation renderer probe property evidence missing.")
            blend_names = probe.get("blendShapeNames", [])
            blend_shapes = row.get("blendShapes")
            if blend_names:
                if not isinstance(blend_shapes, list) or len(blend_shapes) != len(blend_names):
                    raise ValueError("Observation renderer probe blendshape evidence missing or invalid.")
                for expected_name, value in zip(blend_names, blend_shapes):
                    if (not isinstance(value, dict) or value.get("name") != expected_name
                            or type(value.get("index")) is not int or value["index"] < 0
                            or type(value.get("weight")) not in (int, float)
                            or not math.isfinite(value["weight"])):
                        raise ValueError("Observation renderer probe blendshape evidence missing or invalid.")

def _steps_match(actual, expected):
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False
    for left, right in zip(actual, expected):
        if not isinstance(left, dict) or left.get("timeSeconds") != right["timeSeconds"] or left.get("parameterName") != right["parameterName"]:
            return False
        try:
            if struct.pack("!f", left.get("value")) != struct.pack("!f", right["value"]):
                return False
        except (TypeError, struct.error):
            return False
    return True


def validate_start_result(payload, request):
    """Validate the Core start acknowledgement before exposing a pending job."""
    if not isinstance(payload, dict) or str(payload.get("status") or "").casefold() != "pending":
        return payload
    if payload.get("schema") != "vrcforge.runtime_observation.v1":
        raise ValueError("Runtime observation start schema mismatch.")
    if payload.get("jobId") != request["jobId"] or payload.get("avatarPath") != request["avatarPath"]:
        raise ValueError("Runtime observation start identity mismatch.")
    if payload.get("parameterName") != request["parameterName"]:
        raise ValueError("Runtime observation start parameter mismatch.")
    if not _steps_match(payload.get("parameterSteps", []), request.get("parameterSteps", [])):
        raise ValueError("Runtime observation start parameter steps mismatch.")
    if payload.get("stateBatch") != request.get("stateBatch"):
        raise ValueError("Runtime observation start batch mismatch.")
    _validate_probe_frames(payload, request)
    actual = payload.get("requestedValue")
    if type(actual) not in (int, float) or not math.isfinite(actual) or struct.pack("!f", actual) != struct.pack("!f", request["value"]):
        raise ValueError("Runtime observation start requested value mismatch.")
    for key in ("durationSeconds", "width", "height", "requestedFrameCount"):
        expected = request["durationSeconds"] if key == "durationSeconds" else request[key.replace("requestedFrameCount", "frameCount")]
        actual = payload.get(key)
        if actual != expected:
            raise ValueError("Runtime observation start " + key + " mismatch.")
    if payload.get("ok") is False or payload.get("success") is False or payload.get("isError") is True:
        raise ValueError("Runtime observation start acknowledgement reports failure.")
    if payload.get("mutationStarted") is not True or payload.get("verified") is not False or payload.get("commitState") != "pending":
        raise ValueError("Runtime observation start acknowledgement is not pending.")
    if payload.get("error") or payload.get("failureLayer") or payload.get("coreIdentity") in (None, ""):
        raise ValueError("Runtime observation start acknowledgement contains failure or missing Core identity.")
    if type(payload.get("avatarInstanceId")) is not int or payload["avatarInstanceId"] == 0 or type(payload.get("animatorInstanceId")) is not int or payload["animatorInstanceId"] == 0:
        raise ValueError("Runtime observation start Core object identity is missing.")
    return payload

def state_detail(arguments):
    selecting = arguments.get("stateSelection") is not None
    value = arguments.get("stateDetail", "inline" if selecting else "resource")
    if selecting and value == "resource":
        from runtime_state_resources import StateSelectionError
        raise StateSelectionError("state_selection_requires_inline", "stateSelection requires stateDetail=inline or omitted.")
    if value not in ("inline", "resource"):
        raise ValueError("stateDetail must be inline or resource.")
    return value


def prepare_request(arguments, artifact_root):
    if any(key in arguments for key in ("jobId", "outputDirectory", "observationTasks")):
        raise ValueError("Observation job identity and artifacts are App-owned.")
    detail = state_detail(arguments)
    batch = arguments.get("stateBatch")
    if isinstance(batch, dict) and set(batch) - {"states", "additionalViews", "regions"}:
        raise ValueError("Unexpected stateBatch fields.")
    if isinstance(batch, dict) and "states" in batch:
        from backend.unity.observation_series import prepare_series
        avatar = arguments.get("avatarPath")
        if not isinstance(avatar, str) or not avatar.strip():
            raise ValueError("Exact Avatar path required.")
        validate_renderer_probes(arguments.get("rendererProbes", []), avatar)
        return prepare_series(arguments, artifact_root, detail)
    values = {key: arguments[key] for key in PUBLIC_KEYS if key in arguments}
    values["parameterSteps"] = arguments.get("parameterSteps", [])
    for key in PUBLIC_KEYS:
        if key not in values and not (key == "frameCount" and "stateBatch" in arguments):
            raise ValueError(key + " is required.")
    if not all(isinstance(values[key], str) and values[key].strip() for key in ("avatarPath", "parameterName")):
        raise ValueError("Exact Avatar and parameter names are required.")
    for key in ("value", "durationSeconds", "fieldOfView"):
        if type(values[key]) not in (int, float) or not math.isfinite(values[key]):
            raise ValueError(key + " must be finite.")
    if not .1 <= values["durationSeconds"] <= 10 or not 1 <= values["fieldOfView"] <= 179:
        raise ValueError("Duration/FOV outside bounded range.")
    steps = values.get("parameterSteps", [])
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
        if type(time_seconds) not in (int, float) or not math.isfinite(time_seconds) or not 0 <= time_seconds <= values["durationSeconds"] or time_seconds <= previous_time:
            raise ValueError("parameterSteps must be finite, in range, and strictly increasing.")
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Each parameter step requires an exact parameter name.")
        if type(step_value) not in (int, float) or not math.isfinite(step_value):
            raise ValueError("Each parameter step value must be finite.")
        normalized_steps.append({"timeSeconds": time_seconds, "parameterName": name, "value": step_value})
        previous_time = time_seconds
    values["parameterSteps"] = normalized_steps
    if "rendererProbes" in arguments:
        values["rendererProbes"] = validate_renderer_probes(arguments["rendererProbes"], values["avatarPath"])
    if "stateBatch" in arguments:
        if not isinstance(batch, dict):
            raise ValueError("stateBatch must be an object.")
        values.update(stateBatch=batch, frameCount=len(normalized_steps) + 1)
    for key, low, high in (("frameCount", 1 if batch is not None else 2, 32), ("width", 128, 2048), ("height", 128, 2048)):
        if type(values[key]) is not int or not low <= values[key] <= high:
            raise ValueError(key + " outside bounded range.")
    images = (values["frameCount"] + 1) * (1 + len((batch or {}).get("additionalViews", [])))
    if images > 33 or images * values["width"] * values["height"] * 3 > 24 * 1024 * 1024:
        raise ValueError("Observation including all baseline views exceeds 33 images or 24 MiB raw.")
    for key in ("cameraPosition", "targetPosition", "upVector"):
        vector = values[key]
        if not isinstance(vector, dict) or set(vector) != {"x", "y", "z"} or any(type(v) not in (int, float) or not math.isfinite(v) for v in vector.values()):
            raise ValueError("Finite exact x/y/z vectors are required.")
    job = uuid.uuid4().hex
    values.update(stateDetail=detail, jobId=job, outputDirectory=str(Path(artifact_root).resolve() / "runtime-observations" / job))
    return values


def frame_images(frames):
    for frame in frames:
        yield frame
        for view in frame.get("additionalViews", []):
            yield {**{k: frame[k] for k in ("sampleIndex", "unityFrame", "actualElapsedSeconds")}, **view}


def validate_result(payload, request, *, read_png=_checked_bytes):
    if payload.get("schema") != "vrcforge.runtime_observation.v1" or payload.get("jobId") != request["jobId"] or payload.get("avatarPath") != request["avatarPath"]:
        raise ValueError("Observation receipt identity mismatch.")
    requested_steps = request.get("parameterSteps", [])
    receipts = payload.get("stepReceipts", [])
    if not isinstance(receipts, list) or len(receipts) > len(requested_steps):
        raise ValueError("Observation parameter step receipt coverage is invalid.")
    last_actual, last_frame = -1.0, -1
    for index, receipt in enumerate(receipts):
        if not isinstance(receipt, dict) or receipt.get("parameterName") != requested_steps[index]["parameterName"] or receipt.get("timeSeconds") != requested_steps[index]["timeSeconds"]:
            raise ValueError("Observation parameter step identity differs from the request.")
        if receipt.get("status") == "not_applied":
            continue
        actual_time = receipt.get("actualElapsedSeconds")
        unity_frame = receipt.get("unityFrame")
        if type(actual_time) not in (int, float) or not math.isfinite(actual_time) or actual_time < requested_steps[index]["timeSeconds"] or actual_time < last_actual:
            raise ValueError("Observation parameter step timing is invalid.")
        if type(unity_frame) is not int or unity_frame < last_frame:
            raise ValueError("Observation parameter step Unity frame ordering is invalid.")
        last_actual, last_frame = actual_time, unity_frame
        if receipt.get("status") == "applied":
            actual = receipt.get("requestedValue")
            after = receipt.get("afterValue")
            before = receipt.get("beforeValue")
            if type(actual) not in (int, float) or type(before) not in (int, float) or type(after) not in (int, float) or struct.pack("!f", actual) != struct.pack("!f", requested_steps[index]["value"]) or struct.pack("!f", after) != struct.pack("!f", actual):
                raise ValueError("Observation parameter step readback differs from the request.")
        elif receipt.get("status") not in ("failed", "not_applied"):
            raise ValueError("Observation parameter step status is invalid.")
    if payload.get("status") != "completed" or payload.get("verified") is not True:
        return {**payload, "ok": False, "verified": False}
    _validate_probe_frames(payload, request, require_frames=True)
    if "parameterName" in request and payload.get("parameterName") != request["parameterName"]:
        raise ValueError("Observation parameter identity mismatch.")
    if "value" in request:
        actual = payload.get("requestedValue")
        if type(actual) not in (int, float) or not math.isfinite(actual) or struct.pack("!f", actual) != struct.pack("!f", request["value"]):
            raise ValueError("Observation requested parameter value mismatch.")
    if payload.get("requestedFrameCount") != request["frameCount"]:
        raise ValueError("Observation requested frame count mismatch.")
    if len(receipts) != len(requested_steps):
        raise ValueError("Observation parameter step receipt coverage differs from the request.")
    if any(receipt["status"] != "applied" for receipt in receipts):
        raise ValueError("Observation parameter step status differs from the request.")
    frames = payload.get("frames")
    if not isinstance(frames, list) or not 2 <= len(frames) <= request["frameCount"] + 1:
        raise ValueError("Observation frame evidence missing or unbounded.")
    batch = request.get("stateBatch")
    if payload.get("stateBatch") != batch:
        raise ValueError("Observation batch identity mismatch.")
    if batch is not None:
        paired = "stateIndices" in batch
        if len(frames) != request["frameCount"] + 1 or request["frameCount"] != (len(requested_steps) + 1) * (2 if paired else 1):
            raise ValueError("Observation batch state coverage is incomplete.")
        if paired:
            from backend.unity.observation_series import validate_pairs
            validate_pairs(payload)
        names = {payload["parameterName"], *(step["parameterName"] for step in requested_steps)}
        restored = payload.get("restoration", [])
        if {row["parameterName"] for row in restored if row.get("restored") is True and row["initialValue"] == row["actualValue"]} != names:
            raise ValueError("Observation batch restoration is incomplete.")
    total = 0
    hashes = []
    last_time = -1.
    last_index = -2
    last_frame = -1
    for index, frame in enumerate(frames):
        if not isinstance(frame, dict) or not frame.get("states"):
            raise ValueError("Observation Animator state evidence missing.")
        sample = frame.get("sampleIndex")
        unity_frame = frame.get("unityFrame")
        if type(sample) is not int or (index == 0 and sample != -1) or sample <= last_index or sample >= request["frameCount"]:
            raise ValueError("Missing baseline or duplicate/unordered sample index.")
        if type(unity_frame) is not int or unity_frame < last_frame or (index > 1 and unity_frame == last_frame):
            raise ValueError("Observation frames are not distinct advancing Unity frames.")
        last_index, last_frame = sample, unity_frame
        elapsed = frame.get("actualElapsedSeconds")
        if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < last_time:
            raise ValueError("Invalid actual frame cadence.")
        last_time = elapsed
        if len(frame.get("additionalViews", [])) != len((batch or {}).get("additionalViews", [])):
            raise ValueError("Observation view coverage differs from the request.")
        if batch is not None:
            if [image.get("viewIndex") for image in (frame, *frame.get("additionalViews", []))] != list(range(1 + len(batch.get("additionalViews", [])))):
                raise ValueError("Observation view order differs from the request.")
            regions = frame.get("regions", [])
            if [row.get("requestIndex") for row in regions] != list(range(len(batch.get("regions", [])))) or any(
                    not row.get("measurement") and not row.get("omitted") for row in regions):
                raise ValueError("Observation regional evidence missing.")
            if {p["parameterName"] for p in frame.get("parameters", []) if "actual" in p and "expected" in p} != names:
                raise ValueError("Observation parameter readback missing.")
    for index, image in enumerate(frame_images(frames)):
        content = read_png({"jobId": request["jobId"], "fileIndex": index, "mimeType": "image/png",
            "artifactRoot": str(Path(request["outputDirectory"]).parent), "imagePath": image.get("imagePath", ""),
            "sha256": image.get("sha256"), "width": request["width"], "height": request["height"]})
        total += len(content)
        if total > 32 * 1024 * 1024:
            raise ValueError("Observation artifacts exceed bound.")
        hashes.append(image["sha256"])
    if last_index != request["frameCount"] - 1 or payload.get("sampledFrameCount") != len(frames) - 1 or payload.get("undersampled") is not (len(frames) - 1 < request["frameCount"]):
        raise ValueError("Observation coverage receipt differs from actual frames.")
    final_unity_frame = frames[-1]["unityFrame"]
    for receipt in receipts:
        if receipt.get("status") == "applied" and (receipt["actualElapsedSeconds"] > last_time or receipt["unityFrame"] > final_unity_frame):
            raise ValueError("Observation parameter step occurs after the final observed frame.")
    return {**payload, "ok": True, "readback": {"jobId": request["jobId"], "avatarPath": request["avatarPath"], "frameCount": len(frames), "artifactHashes": hashes}}
