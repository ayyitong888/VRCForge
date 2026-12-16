"""Unity scene-view capture preparation, camera evidence and screenshot inspection."""

from __future__ import annotations

import math
import mimetypes
import os
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol

from pydantic import Field, ValidationError, model_validator

from agent_visual_capture_evidence import ManagedVisualCaptureError
from approved_unity_execution import current_approved_unity_execution
from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload
from backend.unity import results as unity_results, shaders, tuning as avatar_tuning, vision_audit
from backend.unity.capture_angles import ANGLE_CAMERA_ROTATIONS, normalize_capture_angles
from backend.unity.capture_visibility import verify_temporary_hidden_renderers_readback
from backend.unity.results import UnityOperationRejected
from camera_evidence_contract import validate_camera_evidence
from dashboard_api_models import (
    AgentVisionAuditRequest, VisionAuditRequest, VisionCaptureMultiRequest, VisionCaptureRequest,
    VisionCaptureStatusRequest,
)
from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, install_prepared_calls, prepared_call
from unity_shared_input_schemas import FocusRegion
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp


class _ToolCaptureRequest(VisionCaptureRequest):
    focus_region: FocusRegion | None = Field(default=None, alias="focusRegion")
    focus_renderer_path: str | None = Field(default=None, alias="focusRendererPath", min_length=1)

    @model_validator(mode="after")
    def validate_focus(self) -> _ToolCaptureRequest:
        if (self.focus_region or self.focus_renderer_path) and (
            self.camera_mode != "framed" or self.framing == "face" or self.capture_scope == "face"
        ):
            raise ValueError("Automatic focus requires framed cameraMode and avatar captureScope.")
        if self.focus_renderer_path is not None and not self.focus_renderer_path.strip().strip("/\\"):
            raise ValueError("focusRendererPath must identify a Renderer.")
        if self.focus_renderer_path and self.hide_renderer_paths:
            focus = self.focus_renderer_path.strip().replace("\\", "/").strip("/")
            avatar = (self.avatar_path or "").strip().replace("\\", "/").strip("/")
            candidates = {focus, f"{avatar}/{focus}"} if avatar else {focus}
            if candidates & set(self.hide_renderer_paths):
                raise ValueError("hideRendererPaths cannot include focusRendererPath.")
        return self

    def focus_arguments(self) -> dict[str, str]:
        return self.model_dump(include={"focus_region", "focus_renderer_path"}, by_alias=True, exclude_none=True)


class RecordCapture(Protocol):
    def __call__(self, *, project: str, session: str, approval: str, image: bytes) -> bool: ...


@dataclass(frozen=True, slots=True)
class ApprovedCapturePorts:
    desktop_capture_lease: Callable[[], AbstractContextManager]
    resource_context_id: Callable[[], str | None]
    publish_preview: Callable[[Path, str, dict[str, Any], str], dict[str, Any]]
    record_capture: RecordCapture


APPROVED_CAPTURE_PORTS: ApprovedCapturePorts
to_artifact_url: Callable[[str, Path], str]
emit_log: Callable[[str, str, str, dict[str, Any]], None]
load_dashboard_settings: Callable[[Any], Settings]

_VISION_CAPTURE_RESERVED_ARGUMENTS = {
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    "outputPath", "output_path", "imagePath", "image_path", "capture_scope",
    "setRotation", "set_rotation", "restoreView", "restore_view",
    "statusOnly", "status_only", "preview",
}


def _reject_capture_reserved_arguments(arguments: dict[str, Any]) -> None:
    reserved = sorted(
        key
        for key in arguments
        if key in _VISION_CAPTURE_RESERVED_ARGUMENTS or key.startswith("_vrcforge_")
    )
    if reserved:
        raise RuntimeError("Screenshot capture arguments include reserved Core fields: " + ", ".join(reserved))


def _vision_capture_output_path(file_name: str) -> Path:
    dashboard_root = unity_results.DASHBOARD_ARTIFACTS_DIR.resolve()
    latest_dir = (dashboard_root / "latest").resolve()
    if latest_dir.parent != dashboard_root:
        raise RuntimeError("Dashboard latest artifact directory is outside the dashboard artifact root.")
    output_path = (latest_dir / file_name).resolve()
    if output_path.parent != latest_dir:
        raise RuntimeError("Screenshot output path is outside the dashboard artifact directory.")
    return output_path


def _scene_view_capture_call(
    request: VisionCaptureRequest | VisionCaptureMultiRequest,
    output_path: Path,
    *,
    angle: str | None = None,
) -> dict[str, Any]:
    request_pitch = getattr(request, "pitch", None)
    request_yaw = getattr(request, "yaw", None)
    request_roll = getattr(request, "roll", None)
    request_capture_scope = getattr(request, "capture_scope", None)
    focus = request.focus_arguments() if isinstance(request, _ToolCaptureRequest) else {}
    explicit_rotation = any(value is not None for value in (request_pitch, request_yaw, request_roll))
    if angle and explicit_rotation:
        raise ValueError("Screenshot angle cannot be combined with explicit pitch, yaw, or roll.")
    if request.framing and request_capture_scope and request.framing != request_capture_scope:
        raise ValueError("Screenshot framing and captureScope must match when both are supplied.")
    if angle:
        pitch, yaw, roll = ANGLE_CAMERA_ROTATIONS[angle]
    else:
        pitch = float(request_pitch or 0.0)
        yaw = float(request_yaw or 0.0)
        roll = float(request_roll or 0.0)
    capture_scope = request_capture_scope or request.framing or ("face" if angle and not focus else "avatar")
    set_rotation = bool(angle or explicit_rotation or request_capture_scope or request.framing or focus)
    call = {
        "outputPath": str(output_path),
        "width": request.width,
        "height": request.height,
        "restoreView": True,
        "avatarPath": request.avatar_path or "",
        "captureScope": "avatar" if getattr(request, "camera_mode", "framed") == "free" else capture_scope,
        "requirePlayMode": request.require_play_mode,
        "captureMode": request.capture_mode,
        "cameraMode": getattr(request, "camera_mode", "framed"),
        **focus,
        **({"hideRendererPaths": list(request.hide_renderer_paths)} if getattr(request, "hide_renderer_paths", None) else {}),
        **({
            "cameraPosition": request.camera_position.model_dump(),
            "targetPosition": request.target_position.model_dump(),
            "upVector": request.up_vector.model_dump(),
            "projection": request.projection,
            **({"orthographicSize": request.orthographic_size} if request.orthographic_size is not None else {}),
            **({"fieldOfView": request.field_of_view} if request.field_of_view is not None else {}),
        } if getattr(request, "camera_mode", "framed") == "free" else {}),
    }
    if getattr(request, "camera_mode", "framed") != "free":
        call.update({"pitch": pitch, "yaw": yaw, "roll": roll, "setRotation": set_rotation})
    return call


def _prepared_capture_base(request: VisionCaptureRequest | VisionCaptureMultiRequest) -> dict[str, Any]:
    prepared: dict[str, Any] = {
        "settings_path": request.settings_path, "unity_host": request.unity_host,
        "unity_port": request.unity_port, "unity_instance": request.unity_instance,
        "project_path": request.project_path, "avatar_path": request.avatar_path,
        "framing": request.framing, "width": request.width, "height": request.height,
        "require_play_mode": request.require_play_mode, "capture_mode": request.capture_mode,
        "camera_mode": getattr(request, "camera_mode", "framed"),
        "camera_position": getattr(request, "camera_position", None).model_dump() if getattr(request, "camera_position", None) else None,
        "target_position": getattr(request, "target_position", None).model_dump() if getattr(request, "target_position", None) else None,
        "up_vector": getattr(request, "up_vector", None).model_dump() if getattr(request, "up_vector", None) else None,
        "projection": getattr(request, "projection", None),
        "orthographic_size": getattr(request, "orthographic_size", None),
        "field_of_view": getattr(request, "field_of_view", None),
        **({"hide_renderer_paths": list(request.hide_renderer_paths)} if getattr(request, "hide_renderer_paths", None) else {}),
    }
    if isinstance(request, _ToolCaptureRequest):
        prepared.update({
            "angle": request.angle, "capture_scope": request.capture_scope,
            **request.focus_arguments(), "pitch": request.pitch, "yaw": request.yaw, "roll": request.roll,
        })
    return prepared


def _camera_vector(evidence: Mapping[str, Any], key: str, *, dimensions: int = 3) -> list[float]:
    value = evidence.get(key)
    if not isinstance(value, Mapping):
        raise RuntimeError(f"Unity camera evidence {key} must be an object.")
    fields = ("x", "y", "z", "w")[:dimensions]
    result: list[float] = []
    for field in fields:
        item = value.get(field)
        if not isinstance(item, (int, float)) or not math.isfinite(float(item)):
            raise RuntimeError(f"Unity camera evidence {key}.{field} must be finite.")
        result.append(float(item))
    return result


def _camera_values_close(observed: list[float], expected: Mapping[str, Any], label: str) -> None:
    expected_values = [float(expected[field]) for field in ("x", "y", "z")]
    if any(not math.isclose(actual, wanted, rel_tol=0.0, abs_tol=0.0001) for actual, wanted in zip(observed, expected_values, strict=True)):
        raise RuntimeError(f"Unity returned {label} outside the approved free-camera plan.")


def _free_camera_look_rotation_up(expected: Mapping[str, Any]) -> dict[str, float]:
    """Return Unity LookRotation's orthonormalized up basis for a free camera."""
    position = expected["cameraPosition"]
    target = expected["targetPosition"]
    requested_up = expected["upVector"]
    forward = [
        float(target[field]) - float(position[field])
        for field in ("x", "y", "z")
    ]
    forward_length = math.sqrt(sum(value * value for value in forward))
    right = [
        float(requested_up["y"]) * forward[2] - float(requested_up["z"]) * forward[1],
        float(requested_up["z"]) * forward[0] - float(requested_up["x"]) * forward[2],
        float(requested_up["x"]) * forward[1] - float(requested_up["y"]) * forward[0],
    ]
    right_length = math.sqrt(sum(value * value for value in right))
    if forward_length <= 1e-8 or right_length <= 1e-8:
        raise RuntimeError("Unity returned camera up vector outside the approved free-camera plan.")
    forward = [value / forward_length for value in forward]
    right = [value / right_length for value in right]
    return {
        field: value
        for field, value in zip(
            ("x", "y", "z"),
            (
                forward[1] * right[2] - forward[2] * right[1],
                forward[2] * right[0] - forward[0] * right[2],
                forward[0] * right[1] - forward[1] * right[0],
            ),
            strict=True,
        )
    }


def _require_camera_evidence(payload: Mapping[str, Any], expected: Mapping[str, Any]) -> dict[str, Any] | None:
    """Require the Core's post-capture camera snapshot for free-camera calls.

    The evidence is intentionally read back from Core rather than reconstructed
    from the request. Framed calls remain compatible with older Core payloads,
    but if they provide an evidence object it is validated just as strictly.
    """
    evidence = payload.get("cameraEvidence") or payload.get("camera")
    if evidence is None:
        if expected.get("cameraMode") == "free":
            raise RuntimeError("Unity did not return real camera evidence for free capture.")
        return None
    if not isinstance(evidence, Mapping):
        raise RuntimeError("Unity returned invalid camera evidence.")
    evidence = validate_camera_evidence(evidence, expected)
    projection = evidence["projection"]
    basis = evidence["basis"]
    if expected.get("cameraMode") == "free":
        _camera_values_close(_camera_vector(evidence, "position"), expected["cameraPosition"], "camera position")
        _camera_values_close(_camera_vector(evidence, "target"), expected["targetPosition"], "camera target")
        _camera_values_close(
            _camera_vector(basis, "up"),
            _free_camera_look_rotation_up(expected),
            "camera up vector",
        )
        if projection != expected.get("projection"):
            raise RuntimeError("Unity returned camera projection outside the approved free-camera plan.")
        optics_name = "orthographicSize" if projection == "orthographic" else "fieldOfView"
        if not math.isclose(float(evidence[optics_name]), float(expected[optics_name]), rel_tol=0.0, abs_tol=0.0001):
            raise RuntimeError(f"Unity returned {optics_name} outside the approved free-camera plan.")
        expected_aspect = float(expected["width"]) / float(expected["height"])
        if not math.isclose(float(evidence.get("aspect", 0.0)), expected_aspect, rel_tol=0.0, abs_tol=0.0001):
            raise RuntimeError("Unity returned camera aspect outside the approved free-camera plan.")
    expected_projection = expected.get("projection")
    if expected_projection and projection != expected_projection:
        raise RuntimeError("Unity returned camera projection outside the approved capture plan.")
    return dict(evidence)


def prepare_capture_screenshot_request(arguments: dict[str, Any], preview: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    _reject_capture_reserved_arguments(arguments)
    request_arguments = dict(arguments)
    execution_target = request_arguments.pop("executionTarget", None)
    request = _ToolCaptureRequest(**request_arguments)
    angle = normalize_capture_angles([request.angle])[0] if request.angle else None
    output_path = _vision_capture_output_path("vision_capture.png")
    call = _scene_view_capture_call(request, output_path, angle=angle)
    prepared_base = _prepared_capture_base(request)
    if call.get("setRotation") is False and call["avatarPath"].strip().strip("/\\"):
        # Freeze the resolved framing in the approval so execution recomputes
        # the same call and older approvals retain their original view.
        prepared_base["framing"] = call["captureScope"]
        call["setRotation"] = True
    if execution_target is not None:
        prepared_base["executionTarget"] = execution_target
    if request.camera_mode != "free":
        prepared_base["rotation"] = {key: call[key] for key in ("pitch", "yaw", "roll")}
    prepared = install_prepared_calls(
        prepared_base,
        [("vrc_capture_scene_view", call)],
        {"outputPaths": [str(output_path)], "captureKind": "single"},
    )
    return prepared, {
        "ok": True,
        "captureKind": "single",
        "angle": angle,
            "rotation": prepared_base.get("rotation", {}),
        "captureScope": call["captureScope"],
        "outputPaths": [str(output_path)],
        "calls": [call],
    }


def prepare_capture_multi_screenshot_request(arguments: dict[str, Any], preview: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    _reject_capture_reserved_arguments(arguments)
    request_arguments = dict(arguments)
    execution_target = request_arguments.pop("executionTarget", None)
    raw_angles = request_arguments.get("angles", list(ANGLE_CAMERA_ROTATIONS))
    angles = normalize_capture_angles(raw_angles)
    request = VisionCaptureMultiRequest(**{**request_arguments, "angles": angles})
    calls: list[tuple[str, dict[str, Any]]] = []
    output_paths: list[str] = []
    for angle in angles:
        output_path = _vision_capture_output_path(f"vision_{angle}.png")
        calls.append(("vrc_capture_scene_view", _scene_view_capture_call(request, output_path, angle=angle)))
        output_paths.append(str(output_path))
    prepared_base = _prepared_capture_base(request)
    if execution_target is not None:
        prepared_base["executionTarget"] = execution_target
    prepared_base["angles"] = angles
    prepared = install_prepared_calls(
        prepared_base,
        calls,
        {"outputPaths": output_paths, "angles": angles, "captureKind": "multi"},
    )
    return prepared, {"ok": True, "captureKind": "multi", "angles": angles, "outputPaths": output_paths, "calls": [call for _, call in calls]}


def read_vision_capture_status_sync(request: VisionCaptureStatusRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        payload = shaders.capture_scene_view_status_direct(
            settings=settings,
            require_play_mode=request.require_play_mode,
            capture_mode=request.capture_mode,
        )
        return {"ok": True, **payload}
    except (RuntimeError, UnityMcpError) as exc:
        vision_audit.emit_log("error", "vision", "Failed to read capture status.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def audit_avatar_screenshot_sync(request: VisionAuditRequest) -> dict[str, Any]:
    try:
        image_path = request.image_path or avatar_tuning.DASHBOARD_RUNTIME.latest_screenshot_path
        if not image_path:
            raise RuntimeError("No screenshot is available yet. Capture a screenshot before running image analysis.")

        managed_image = vision_audit.MANAGED_VISUAL_CAPTURE_AUTHORITY.read_managed_image(image_path)
        image_file = Path(str(managed_image["imagePath"]))

        result = vision_audit.run_provider_vision_audit_bytes(
            managed_image["imageBytes"],
            mime_type=mimetypes.guess_type(str(image_file))[0] or "image/png",
            image_name=image_file.name,
        )
        vision_audit.save_vision_audit_artifact("vision_audit.json", {"imagePath": str(image_file), "audit": result})
        vision_audit.emit_log("success", "vision", "Image analysis completed.", {"status": result.get("status")})
        return {
            "ok": True,
            "imagePath": str(image_file),
            "imageUrl": vision_audit.to_artifact_url(str(image_file), unity_results.DASHBOARD_ARTIFACTS_DIR),
            "audit": result,
        }
    except (RuntimeError, ManagedVisualCaptureError) as exc:
        vision_audit.emit_log("error", "vision", "Failed to run image analysis.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def audit_latest_managed_screenshot_for_agent(params: dict[str, Any]) -> dict[str, Any]:
    try:
        AgentVisionAuditRequest(**(params or {}))
    except ValidationError as exc:
        return {
            "ok": False, "errorCode": "invalid_tool_arguments", "error": str(exc),
            "failurePhase": "argument_validation", "retryable": True,
            "mutationStarted": False, "committed": False, "commitState": "not_started",
        }
    payload = audit_avatar_screenshot_sync(VisionAuditRequest())
    return {"ok": payload["ok"], "audit": payload["audit"]}


def _execute_prepared_scene_view_capture(
    arguments: dict[str, Any],
    request: VisionCaptureRequest | VisionCaptureMultiRequest,
    expected_calls: list[tuple[str, dict[str, Any]]],
    angles: list[str],
) -> dict[str, Any]:
    settings = load_dashboard_settings(request)
    captures: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    first_failure: dict[str, Any] | None = None
    active_plan = current_approved_unity_execution()
    start_index = int(getattr(active_plan, "next_index", 0) or 0) if active_plan is not None else 0
    for index, (expected_tool, expected_arguments) in enumerate(expected_calls):
        tool_name, tool_arguments = prepared_call(arguments, index)
        if tool_name != expected_tool or tool_arguments != expected_arguments:
            raise RuntimeError("Prepared screenshot Core call drifted after approval.")
        if index < start_index:
            prior_path = Path(expected_arguments["outputPath"]).resolve()
            if prior_path.is_file() and prior_path.stat().st_size > 0:
                captures.append({
                    "imagePath": str(prior_path),
                    "imageUrl": to_artifact_url(str(prior_path), unity_results.DASHBOARD_ARTIFACTS_DIR),
                    "capture": {"imagePath": str(prior_path)},
                    "rotation": {},
                    "captureScope": str(expected_arguments["captureScope"]).strip().lower(),
                    **({"angle": angles[index]} if angles else {}),
                })
            continue
        result = invoke_unity_mcp(settings, tool_name, tool_arguments, preserve_tool_error=True)
        payload = ensure_dict_payload(backend_values.extract_tool_result_payload(result), "vision capture")
        if result.exit_code != 0 or payload.get("ok") is False or payload.get("success") is False:
            payload.setdefault("ok", False)
            payload.setdefault("status", "failed")
            failure_angle = angles[index] if angles else None
            failure_record = {
                "index": index,
                **({"angle": failure_angle} if failure_angle else {}),
                "result": payload,
            }
            failures.append(failure_record)
            if first_failure is None:
                first_failure = payload
            if active_plan is not None:
                break
            continue
        image_path = str(payload.get("imagePath") or expected_arguments["outputPath"])
        approved_path = Path(expected_arguments["outputPath"]).resolve()
        returned_path = Path(image_path).resolve()
        if os.path.normcase(str(returned_path)) != os.path.normcase(str(approved_path)):
            raise RuntimeError("Unity returned a screenshot path outside the approved capture plan.")
        if not approved_path.is_file() or approved_path.stat().st_size <= 0:
            raise RuntimeError("Unity did not create the approved screenshot artifact.")
        image_path = str(approved_path)
        reported_rotation: dict[str, float] = {}
        if expected_arguments.get("cameraMode") != "free":
            for field in ("pitch", "yaw", "roll"):
                expected_value = float(expected_arguments[field])
                reported_value = float(payload.get(field, expected_value))
                if not math.isclose(reported_value, expected_value, rel_tol=0.0, abs_tol=0.0001):
                    raise RuntimeError(f"Unity returned screenshot {field} outside the approved capture plan.")
                reported_rotation[field] = reported_value
        reported_scope = str(payload.get("captureScope") or expected_arguments["captureScope"]).strip().lower()
        if reported_scope != expected_arguments["captureScope"]:
            raise RuntimeError("Unity returned a screenshot scope outside the approved capture plan.")
        camera_evidence = _require_camera_evidence(payload, expected_arguments)
        hidden_receipt = verify_temporary_hidden_renderers_readback(payload, expected_arguments)
        framing = vision_audit.capture_framing_metadata(payload)
        expected_region = expected_arguments.get("focusRegion")
        expected_renderer = expected_arguments.get("focusRendererPath")
        if expected_region or expected_renderer:
            requested_path = (expected_renderer or "").strip().replace("\\", "/").strip("/")
            observed_path = framing.get("focusRendererPath", "").strip("/")
            if (framing.get("framingKind") != "region_closeup" or not camera_evidence
                    or expected_region and framing.get("focusRegion") != expected_region
                    or requested_path and not (observed_path == requested_path or observed_path.endswith("/" + requested_path))):
                raise RuntimeError("Unity did not verify the approved close-up focus.")
        capture = {
            "imagePath": image_path, "imageUrl": to_artifact_url(image_path, unity_results.DASHBOARD_ARTIFACTS_DIR),
            "capture": payload, "rotation": reported_rotation, "captureScope": reported_scope, **framing,
        }
        if camera_evidence is not None:
            capture["cameraEvidence"] = camera_evidence
        if hidden_receipt is not None:
            capture["temporaryHiddenRenderers"] = hidden_receipt
        if angles:
            angle = angles[index]
            capture["angle"] = angle
        captures.append(capture)
        # The approved capture owner publishes immutable pixels. Native input
        # only receives the receipt, never an arbitrary filesystem path.
        execution = current_approved_unity_execution()
        binding = execution.diagnostic_context() if execution else {}
        context_id = APPROVED_CAPTURE_PORTS.resource_context_id()
        if context_id and binding.get("sessionId") and binding.get("approvalId"):
            capture["preview"] = APPROVED_CAPTURE_PORTS.publish_preview(
                approved_path,
                str(settings.unity_project_path), binding, context_id,
            )
    if first_failure is not None:
        failure = dict(first_failure)
        failure["captures"] = captures
        failure["failures"] = failures
        failure["completedCount"] = len(captures)
        failure["failedCount"] = len(failures)
        return failure
    if not captures:
        raise RuntimeError("Prepared screenshot plan contains no Core calls.")
    avatar_tuning.DASHBOARD_RUNTIME.latest_screenshot_path = captures[0]["imagePath"]
    avatar_tuning.DASHBOARD_RUNTIME.latest_screenshot_url = captures[0]["imageUrl"]
    # Retain this approved execution's bytes, never another session's latest image.
    try:
        execution = current_approved_unity_execution()
        binding = execution.diagnostic_context() if execution else {}
        session, approval = binding.get("sessionId"), binding.get("approvalId")
        image_path = Path(captures[0]["imagePath"])
        if session and approval and image_path.resolve().parent == _vision_capture_output_path("preview.png").parent:
            with image_path.open("rb") as preview_handle:
                image = preview_handle.read(8 * 1024 * 1024 + 1)
            APPROVED_CAPTURE_PORTS.record_capture(project=str(load_dashboard_settings(request).unity_project_path),
                session=str(session), approval=str(approval), image=image)
    except Exception:
        emit_log("warn", "telegram", "Approved capture could not be retained for remote preview.", {})
    return {"ok": True, "captures": captures}


def capture_avatar_screenshot_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    request_arguments = {
        key: value
        for key, value in arguments.items()
        if key not in {"rotation", "executionTarget"} and not key.startswith("_vrcforge_")
    }
    request = _ToolCaptureRequest(**request_arguments)
    angle = normalize_capture_angles([request.angle])[0] if request.angle else None
    expected = _scene_view_capture_call(
        request,
        _vision_capture_output_path("vision_capture.png"),
        angle=angle,
    )
    with APPROVED_CAPTURE_PORTS.desktop_capture_lease():
        payload = _execute_prepared_scene_view_capture(
            arguments,
            request,
            [("vrc_capture_scene_view", expected)],
            [angle] if angle else [],
        )
    if payload.get("ok") is False:
        return payload
    capture = payload["captures"][0]
    emit_log("success", "vision", "Screenshot captured through approval.", {"imagePath": capture["imagePath"]})
    return {
        "ok": True,
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
        "commitStateKnown": True,
        "readbackVerified": True,
        **capture,
    }


def capture_avatar_multi_screenshot_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    request_arguments = {
        key: value
        for key, value in arguments.items()
        if key != "executionTarget" and not key.startswith("_vrcforge_")
    }
    request = VisionCaptureMultiRequest(**request_arguments)
    angles = normalize_capture_angles(request.angles)
    expected_calls = [
        ("vrc_capture_scene_view", _scene_view_capture_call(request, _vision_capture_output_path(f"vision_{angle}.png"), angle=angle))
        for angle in angles
    ]
    payload = _execute_prepared_scene_view_capture(arguments, request, expected_calls, angles)
    if payload.get("ok") is False:
        return payload
    settings = load_dashboard_settings(request)
    execution_plan = current_approved_unity_execution()
    execution_context = execution_plan.diagnostic_context() if execution_plan else {}
    binding = {
        key: str(execution_context.get(key) or "").strip()
        for key in ("taskId", "sessionId", "approvalId", "requestedActionId")
    }
    capability = (
        vision_audit.MANAGED_VISUAL_CAPTURE_AUTHORITY.issue(
            payload["captures"],
            project_path=settings.unity_project_path,
            avatar_path=request.avatar_path,
            binding=binding,
        )
        if all(binding.values())
        else {}
    )
    emit_log("success", "vision", "Multi-angle screenshots captured through approval.", {"angles": angles, "count": len(payload["captures"])})
    return {
        "mutationStarted": True,
        "committed": True,
        "commitState": "complete",
        "commitStateKnown": True,
        "readbackVerified": True,
        **payload,
        **capability,
        "data": (
            {
                "captureReceipt": capability["captureReceipt"],
                "captureEvidenceId": capability["captureEvidenceId"],
                "angles": capability["angles"],
            }
            if capability
            else {"angles": angles}
        ),
    }
