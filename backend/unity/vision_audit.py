"""Reference images, managed screenshot evidence and provider vision audits."""

from __future__ import annotations

import base64
import hashlib
import json
import math
import mimetypes
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from typing import Any, Callable, Mapping

from agent_visual_capture_evidence import ManagedVisualCaptureAuthority, ManagedVisualCaptureError
from backend.common.paths import strip_url_query_fragment
from backend.common.values import ensure_dict, resolve_local_path, try_parse_json
from backend.unity import results as unity_results
from backend.unity.capture_angles import normalize_capture_angles
from backend.unity.results import UnityOperationRejected
from dashboard_api_models import DashboardRequest, ManagedVisionAuditMultiRequest, VisionAuditMultiRequest
from provider_vision_service import ProviderVisionService
from unity_mcp_core_client import _RUNTIME_CORE_DISPATCH


# Narrow host ports. The host binds these to its already-constructed singletons.
MANAGED_VISUAL_CAPTURE_AUTHORITY: ManagedVisualCaptureAuthority
PROVIDER_VISION: ProviderVisionService
to_artifact_url: Callable[[str, Path], str]
emit_log: Callable[[str, str, str, dict[str, Any]], None]


def save_vision_audit_artifact(file_name: str, payload: dict[str, Any]) -> Path:
    latest_dir = unity_results.DASHBOARD_ARTIFACTS_DIR / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)
    audit_path = latest_dir / file_name
    audit_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return audit_path


REFERENCE_GROUP_LABELS = {
    "source": "原图 / 当前脸",
    "target": "目标参考图",
}


def build_reference_image_context(request: DashboardRequest) -> dict[str, Any] | None:
    source_images = resolve_reference_image_entries(
        role="source",
        path_values=request.source_reference_image_paths,
        data_urls=request.source_reference_image_data_urls,
    )
    target_paths = list(request.target_reference_image_paths)
    target_data_urls = list(request.target_reference_image_data_urls)
    if request.reference_image_path:
        target_paths.append(request.reference_image_path)
    if request.reference_image_data_url:
        target_data_urls.append(request.reference_image_data_url)
    target_images = resolve_reference_image_entries(
        role="target",
        path_values=target_paths,
        data_urls=target_data_urls,
    )
    images = [*source_images, *target_images]
    if not images:
        return None

    groups = []
    if source_images:
        groups.append({"role": "source", "label": REFERENCE_GROUP_LABELS["source"], "images": source_images})
    if target_images:
        groups.append({"role": "target", "label": REFERENCE_GROUP_LABELS["target"], "images": target_images})

    context = {
        "imagePath": images[0]["imagePath"],
        "imageUrl": images[0]["imageUrl"],
        "mimeType": images[0]["mimeType"],
        "imagePaths": [image["imagePath"] for image in images],
        "imageLabels": [image["label"] for image in images],
        "images": images,
        "groups": groups,
        "count": len(images),
        "mode": "text_images_same_request",
    }
    save_vision_audit_artifact("reference_face_context.json", context)
    emit_log("info", "pipeline", "Reference images attached to blendshape planning request.", {"count": len(images)})
    return context


def resolve_reference_image_entries(
    role: str,
    path_values: list[str] | None = None,
    data_urls: list[str] | None = None,
) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for data_url in data_urls or []:
        image_path = save_reference_image_data_url(data_url, role=role, index=len(entries) + 1)
        entries.append(build_reference_image_entry(image_path, role, len(entries) + 1))
    for path_value in path_values or []:
        image_path = resolve_reference_image_path_value(path_value)
        if image_path is None:
            continue
        entries.append(build_reference_image_entry(image_path, role, len(entries) + 1))
    return entries


def build_reference_image_entry(image_path: Path, role: str, index: int) -> dict[str, Any]:
    mime_type = mimetypes.guess_type(str(image_path))[0] or "image/png"
    role_label = REFERENCE_GROUP_LABELS.get(role, role)
    image_url = to_artifact_url(str(image_path), unity_results.DASHBOARD_ARTIFACTS_DIR)
    return {
        "role": role,
        "label": f"{role_label} {index}",
        "imagePath": str(image_path),
        "imageUrl": image_url,
        "mimeType": mime_type,
    }


def resolve_reference_image_path_value(path_value: str | None) -> Path | None:
    path_value = (path_value or "").strip()
    if not path_value:
        return None
    if path_value.startswith("/artifacts/"):
        clean_path = strip_url_query_fragment(path_value)
        image_path = resolve_under(unity_results.DASHBOARD_ARTIFACTS_DIR, clean_path[len("/artifacts/"):])
    else:
        image_path = resolve_local_path(path_value)
    if not image_path.exists() or not image_path.is_file():
        raise RuntimeError(f"Reference image file does not exist: {image_path}")
    validate_reference_image_file(image_path)
    return image_path


def resolve_under(root: Path, value: str) -> Path:
    root_path = root.resolve()
    candidate = (root_path / value).resolve()
    try:
        candidate.relative_to(root_path)
    except ValueError as exc:
        raise RuntimeError(f"Path escapes allowed root: {value}") from exc
    return candidate


def validate_reference_image_file(image_path: Path) -> None:
    suffix = image_path.suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        raise RuntimeError(f"Reference file is not a supported image type: {image_path}")
    with image_path.open("rb") as handle:
        header = handle.read(16)
    known_magic = (
        header.startswith(b"\x89PNG\r\n\x1a\n")
        or header.startswith(b"\xff\xd8\xff")
        or header.startswith(b"GIF87a")
        or header.startswith(b"GIF89a")
        or (header.startswith(b"RIFF") and header[8:12] == b"WEBP")
    )
    if not known_magic:
        raise RuntimeError(f"Reference file content is not a supported image: {image_path}")


def save_reference_image_data_url(data_url: str, role: str = "target", index: int = 1) -> Path:
    if "," not in data_url or not data_url.lower().startswith("data:"):
        raise RuntimeError("Uploaded reference image must be a browser data URL.")
    header, encoded = data_url.split(",", 1)
    mime_type = header[5:].split(";", 1)[0].strip().lower() or "image/png"
    if not mime_type.startswith("image/"):
        raise RuntimeError(f"Uploaded reference file is not an image: {mime_type}")
    try:
        image_bytes = base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise RuntimeError("Uploaded reference image could not be decoded.") from exc
    max_bytes = 8 * 1024 * 1024
    if len(image_bytes) > max_bytes:
        raise RuntimeError("Uploaded reference image is larger than 8 MB.")
    suffix = mimetypes.guess_extension(mime_type) or ".png"
    if suffix == ".jpe":
        suffix = ".jpg"
    latest_dir = unity_results.DASHBOARD_ARTIFACTS_DIR / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)
    safe_role = "".join(char for char in role.lower() if char.isalnum() or char in {"_", "-"}) or "target"
    output_path = (latest_dir / f"reference_{safe_role}_{index:02d}{suffix}").resolve()
    output_path.write_bytes(image_bytes)
    return output_path


def clamp01(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return min(1.0, max(0.0, number))


def clamp_blendshape_weight(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(number):
        return 0.0
    return min(100.0, max(0.0, number))


def capture_framing_metadata(capture: Mapping[str, Any]) -> dict[str, str]:
    return {key: value for key in ("framingKind", "focusRegion", "focusRendererPath")
            if isinstance(value := capture.get(key), str) and value}


def _retain_review_images(images: list[dict[str, Any]], angles: tuple[str, ...]) -> dict[str, Any]:
    # Only direct children of the capture root qualify as fresh evidence.
    # A review copy cannot be issued a receipt, even after latest is overwritten.
    root = Path(images[0]["imagePath"]).parent
    saved = []
    try:
        directory = Path(tempfile.mkdtemp(prefix="vision-review-", dir=root))
        for index, image in enumerate(images):
            path = directory / f"{index + 1}.png"
            path.write_bytes(image["imageBytes"])
            saved.append({"angle": angles[index], "artifact": path.relative_to(root.parent).as_posix()})
    except OSError:
        return {"reviewImages": saved, "reviewError": "Could not save all original images for review."}
    return {"reviewImages": saved}


def _audit_verified_avatar_images(
    verified_images: list[dict[str, Any]],
    angles: tuple[str, ...],
    *,
    include_paths: bool,
    verification_question: str | None = None,
    review_mode: str = "whole_group",
) -> dict[str, Any]:
    digest_angles: dict[str, list[str]] = {}
    for angle, image in zip(angles, verified_images, strict=True):
        digest = hashlib.sha256(bytes(image["imageBytes"])).hexdigest()
        digest_angles.setdefault(digest, []).append(angle)
    duplicate_angle_groups = [
        group for group in digest_angles.values() if len(group) > 1
    ]
    if duplicate_angle_groups:
        duplicate_angles = sorted(
            {angle for group in duplicate_angle_groups for angle in group}
        )
        error = (
            "Multi-angle capture contains byte-identical frames for angles "
            f"{', '.join(duplicate_angles)}; distinct viewpoints were not proven."
        )
        results: list[dict[str, Any]] = []
        for angle, image in zip(angles, verified_images, strict=True):
            result = {"angle": angle, "status": "failed", "error": error}
            if include_paths:
                image_path = str(image.get("imagePath") or "")
                result.update(
                    {
                        "imagePath": image_path,
                        "imageUrl": to_artifact_url(image_path, unity_results.DASHBOARD_ARTIFACTS_DIR),
                    }
                )
            results.append(result)
        emit_log(
            "error",
            "vision",
            "Multi-image analysis rejected byte-identical angle captures.",
            {
                "imageCount": len(verified_images),
                "angleCount": len(angles),
                "duplicateAngleCount": len(duplicate_angles),
            },
        )
        return {
            "ok": False,
            "overallStatus": "failed", "groupStatus": "failed", "reviewMode": review_mode,
            "assessableAngles": [], "uncoveredAngles": list(angles), "confirmedFindings": [],
            **_retain_review_images(verified_images, angles),
            "angles": list(angles),
            "coverageComplete": False,
            "visualVerified": False,
            "visualVerification": {
                "profile": "multi_angle_visual",
                "status": "failed",
                "summary": (
                    "Distinct multi-angle coverage was not proven because two or more "
                    "frozen captures were byte-identical."
                ),
            },
            "results": results,
        }

    def audit_one(angle: str, image: dict[str, Any]) -> dict[str, Any]:
        image_path = str(image.get("imagePath") or "")
        framing = {key: image[key] for key in ("captureScope", "cameraEvidence") if key in image}
        base_result = {"angle": angle, **framing}
        if include_paths:
            base_result.update(
                {
                    "imagePath": image_path,
                    "imageUrl": to_artifact_url(image_path, unity_results.DASHBOARD_ARTIFACTS_DIR),
                }
            )
        try:
            admit = _RUNTIME_CORE_DISPATCH.get()
            if admit is not None and not admit(write=False, settlement_read=False):
                return {**base_result, "status": "failed", "error": "Runtime stopped before image audit."}
            audit = run_provider_vision_audit_bytes(
                image["imageBytes"],
                mime_type=mimetypes.guess_type(image_path)[0] or "image/png",
                image_name=f"{angle}{Path(image_path).suffix or '.png'}",
                **({"verification_question": verification_question, "review_mode": review_mode, "framing": framing}
                   if verification_question else {}),
            )
        except VisionProviderRequestError as exc:
            return {
                **base_result,
                "status": "failed",
                "error": f"Image audit failed: {exc}",
                "providerError": dict(exc.details),
            }
        except Exception as exc:  # noqa: BLE001 - every Provider/image failure must fail this bounded audit closed.
            return {**base_result, "status": "failed", "error": f"Image audit failed: {exc}"}
        audit_error = validate_multi_vision_audit_result(audit, targeted=bool(verification_question))
        if audit_error:
            return {
                **base_result,
                "status": "failed",
                "error": audit_error,
                "audit": audit if isinstance(audit, dict) else {},
            }
        status = str(audit["status"])
        if verification_question and status == "pass" and audit.get("targetAssessable") is not True:
            status = "inconclusive"
            audit = {**audit, "status": status, "issues": [], "annotations": [],
                     "summary": "The audit could not establish that the requested target is directly assessable."}
        return {**base_result, "status": status, "audit": audit}

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="vision-audit") as pool:
        pending = [
            pool.submit(copy_context().run, audit_one, angle, image)
            for angle, image in zip(angles, verified_images, strict=True)
        ]
        results = [future.result() for future in pending]

    targeted = review_mode == "targeted_question"
    inconclusive = next((row for row in results if row["status"] == "inconclusive"), None)
    findings = [row for row in results if row["status"] == "clipping"]
    failed = any(row["status"] == "failed" for row in results)
    group_status = "clipping" if findings else "failed" if failed else "inconclusive" if inconclusive else "pass"
    assessable = [row for row in results if row["status"] in {"pass", "clipping"} and
                  (not verification_question or ensure_dict(row.get("audit")).get("targetAssessable") is True)]
    coverage_complete = len(assessable) == len(angles)
    assessable_angles = [str(row.get("angle") or "") for row in assessable]
    uncovered_angles = [str(row.get("angle") or "") for row in results if row not in assessable]
    target_status = None
    if targeted:
        target_status = ("clipping" if any(row["status"] == "clipping" for row in assessable)
                         else "pass" if assessable else "inconclusive")
    overall_status = target_status if targeted and assessable and not findings else group_status
    ok = not failed
    if findings:
        summary = "Confirmed clipping in " + ", ".join(row["angle"] for row in findings) + "."
    elif targeted and assessable:
        summary = "The requested visual issue was not seen in assessable views."
    elif overall_status == "inconclusive" or targeted:
        reason_row = inconclusive or next((row for row in results if row["status"] == "failed"), {})
        audit = ensure_dict(reason_row.get("audit"))
        reason = reason_row.get("summary") or audit.get("summary") or reason_row.get("error") or "No view directly establishes the requested detail."
        summary = str(reason)[:400] + " Use an unobstructed or closer view, or compare the same part with its baseline."
    elif overall_status == "pass":
        summary = "Every frozen angle passed the visual audit."
    else:
        summary = "The frozen multi-angle visual audit did not pass completely."
    if uncovered_angles:
        summary += " Uncovered angles: " + ", ".join(uncovered_angles) + "."
    emit_log(
        "success" if ok else "error",
        "vision",
        "Multi-image analysis completed." if ok else "Multi-image analysis failed closed.",
        {"imageCount": len(results), "angleCount": len(angles), "overallStatus": overall_status},
    )
    return {
        "ok": ok,
        "overallStatus": overall_status,
        "reviewMode": review_mode,
        "groupStatus": group_status,
        "assessableAngles": assessable_angles,
        "uncoveredAngles": uncovered_angles,
        "confirmedFindings": [{"angle": row.get("angle"), **ensure_dict(row.get("audit"))} for row in findings],
        **({"targetAssessment": {"status": target_status, "targetAssessable": bool(assessable),
            "assessableAngles": assessable_angles, "uncoveredAngles": uncovered_angles}}
           if targeted else {}),
        **(_retain_review_images(verified_images, angles) if overall_status != "pass" else {}),
        **({"verificationQuestion": verification_question} if verification_question else {}),
        "angles": list(angles),
        "coverageComplete": coverage_complete,
        "visualVerified": bool(not targeted and coverage_complete and overall_status == "pass"),
        "visualVerification": {
            "profile": "multi_angle_visual",
            "status": "passed" if overall_status == "pass" else "inconclusive" if overall_status == "inconclusive" else "failed",
            "summary": summary,
        },
        "results": results,
    }


def audit_avatar_multi_screenshot_sync(request: VisionAuditMultiRequest) -> dict[str, Any]:
    try:
        image_paths = tuple(str(path).strip() for path in request.image_paths)
        if not image_paths:
            raise RuntimeError("No image paths provided for multi-image audit.")
        if any(not path for path in image_paths):
            raise RuntimeError("Multi-image audit paths must be non-empty strings.")
        if len(image_paths) > 5:
            raise RuntimeError("Multi-image audit supports at most five frozen image paths.")
        raw_angles = list(request.angles)
        angles = tuple(normalize_capture_angles(raw_angles))
        if len(angles) != len(raw_angles):
            raise RuntimeError("Multi-image audit angles must be unique.")
        if len(image_paths) != len(angles):
            raise RuntimeError("Multi-image audit requires exactly one frozen image path per angle.")
        verified_images = [
            MANAGED_VISUAL_CAPTURE_AUTHORITY.read_managed_image(path)
            for path in image_paths
        ]
        normalized_paths = [
            os.path.normcase(str(item["imagePath"])) for item in verified_images
        ]
        if len(set(normalized_paths)) != len(normalized_paths):
            raise RuntimeError("Multi-image audit requires a distinct frozen image for every angle.")
        return _audit_verified_avatar_images(verified_images, angles, include_paths=True)
    except (RuntimeError, ManagedVisualCaptureError) as exc:
        emit_log("error", "vision", "Failed to run multi-image analysis.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def audit_managed_avatar_multi_screenshot_sync(
    request: ManagedVisionAuditMultiRequest,
    *,
    task_binding: Mapping[str, Any],
) -> dict[str, Any]:
    """Audit exactly one task-owned managed capture capability."""

    try:
        evidence = MANAGED_VISUAL_CAPTURE_AUTHORITY.consume(
            request.capture_receipt,
            binding=task_binding,
        )
        images = list(evidence["images"])
        payload = _audit_verified_avatar_images(
            images,
            tuple(str(item["angle"]) for item in images),
            include_paths=False,
            verification_question=request.verification_question,
            review_mode=request.review_mode,
        )
        failed_results = [
            item
            for item in list(payload.get("results") or [])
            if str(item.get("status") or "") == "failed"
        ]
        transient_provider_failure = bool(failed_results) and all(
            isinstance(item.get("providerError"), Mapping)
            and item["providerError"].get("retryable") is True
            and item["providerError"].get("retainImages") is True
            for item in failed_results
        )
        retry_capability = (
            MANAGED_VISUAL_CAPTURE_AUTHORITY.reissue_verified(
                evidence,
                binding=task_binding,
            )
            if transient_provider_failure
            else {}
        )
        failure_projection = (
            _managed_visual_failure_projection(
                failed_results,
                retryable=transient_provider_failure,
                retain_images=transient_provider_failure,
            )
            if failed_results
            else {}
        )
        return {
            **payload,
            **failure_projection,
            "captureEvidenceVerified": True,
            "captureEvidenceId": evidence["captureEvidenceId"],
            "avatarDigest": evidence["avatarDigest"],
            "evidence": evidence["evidence"],
            "retryable": transient_provider_failure,
            "retainImages": transient_provider_failure,
            **retry_capability,
        }
    except (RuntimeError, ManagedVisualCaptureError) as exc:
        emit_log(
            "error",
            "vision",
            "Managed multi-image analysis was rejected.",
            {},
        )
        raise UnityOperationRejected(exc) from exc


def _managed_visual_failure_projection(
    failed_results: list[dict[str, Any]],
    *,
    retryable: bool,
    retain_images: bool,
) -> dict[str, Any]:
    """Project one bounded Provider failure without retaining image payloads."""

    first = next((row for row in failed_results if row.get("providerError")), failed_results[0])
    provider_error = (
        dict(first.get("providerError"))
        if isinstance(first.get("providerError"), Mapping)
        else {}
    )
    provider = str(provider_error.get("provider") or "").strip()[:80]
    provider_label = str(
        provider_error.get("providerLabel") or provider
    ).strip()[:120]
    model = str(provider_error.get("model") or "").strip()[:180]
    source = str(provider_error.get("source") or "").strip()[:40]
    error_type = str(
        provider_error.get("errorType") or "visual_audit_failed"
    ).strip()[:80]
    error_text = " ".join(
        str(
            provider_error.get("error")
            or first.get("error")
            or "Visual provider request failed."
        ).split()
    )[:500]
    route = " · ".join(
        item for item in (provider_label or provider, model) if item
    )
    route_context = ", ".join(
        item
        for item in (
            f"source={source}" if source else "",
            f"errorType={error_type}",
        )
        if item
    )
    disposition = "retained_for_bounded_retry" if retryable and retain_images else "discarded"
    disposition_text = (
        "The managed images were retained for one bounded retry."
        if disposition == "retained_for_bounded_retry"
        else "The managed retry receipt was discarded."
    )
    prefix = f"{route} " if route else ""
    if route_context:
        prefix += f"({route_context}): "
    summary = f"{prefix}{error_text}. {disposition_text}"[:600]
    next_actions = (
        ["Retry once with the reissued managed capture receipt."]
        if disposition == "retained_for_bounded_retry"
        else ["Reattach images, or approve a fresh managed capture before retrying."]
    )
    planner_evidence = {
        "schema": "vrcforge.visual_provider_failure.v1",
        "provider": provider,
        "providerLabel": provider_label,
        "model": model,
        "source": source,
        "errorType": error_type,
        "error": error_text,
        "retryable": bool(retryable),
        "retainImages": bool(retain_images),
        "disposition": disposition,
    }
    return {
        "status": "failed" if retryable else "needs_user_action",
        "summary": summary,
        "error": {
            "type": error_type,
            "code": error_type,
            "summary": summary,
            "likelyCauses": [],
            "nextActions": next_actions,
            "retryable": bool(retryable),
            "provider": provider,
            "providerLabel": provider_label,
            "model": model,
            "source": source,
            "retainImages": bool(retain_images),
            "disposition": disposition,
        },
        "plannerEvidence": planner_evidence,
    }


def resolve_reference_image_path(request: DashboardRequest) -> Path | None:
    data_url = (request.reference_image_data_url or "").strip()
    if data_url:
        return save_reference_image_data_url(data_url)

    return resolve_reference_image_path_value(request.reference_image_path)


def normalize_vision_box(raw_box: Any) -> dict[str, float] | None:
    if not raw_box:
        return None

    x = y = width = height = None
    x2 = y2 = None

    if isinstance(raw_box, dict):
        lowered = {str(key).lower().replace("-", "_"): value for key, value in raw_box.items()}
        if {"x", "y", "width", "height"}.issubset(lowered):
            x = lowered.get("x")
            y = lowered.get("y")
            width = lowered.get("width")
            height = lowered.get("height")
        elif {"x_min", "y_min", "x_max", "y_max"}.issubset(lowered):
            x = lowered.get("x_min")
            y = lowered.get("y_min")
            x2 = lowered.get("x_max")
            y2 = lowered.get("y_max")
        elif {"xmin", "ymin", "xmax", "ymax"}.issubset(lowered):
            x = lowered.get("xmin")
            y = lowered.get("ymin")
            x2 = lowered.get("xmax")
            y2 = lowered.get("ymax")
        elif {"left", "top", "right", "bottom"}.issubset(lowered):
            x = lowered.get("left")
            y = lowered.get("top")
            x2 = lowered.get("right")
            y2 = lowered.get("bottom")
    elif isinstance(raw_box, (list, tuple)) and len(raw_box) >= 4:
        x, y, width, height = raw_box[:4]

    if x is None or y is None:
        return None
    if x2 is None and y2 is None and (width is None or height is None):
        return None
    if (x2 is None) != (y2 is None):
        return None

    values = [value for value in [x, y, width, height, x2, y2] if value is not None]
    try:
        numeric_values = [abs(float(value)) for value in values]
    except (TypeError, ValueError):
        return None

    scale = 1.0
    if numeric_values:
        max_value = max(numeric_values)
        if max_value > 100:
            scale = 1000.0
        elif max_value > 1:
            scale = 100.0

    def scaled(value: Any) -> float:
        return clamp01(float(value) / scale)

    if x2 is not None and y2 is not None:
        left = scaled(x)
        top = scaled(y)
        right = scaled(x2)
        bottom = scaled(y2)
        x = min(left, right)
        y = min(top, bottom)
        width = abs(right - left)
        height = abs(bottom - top)
    else:
        x = scaled(x)
        y = scaled(y)
        width = clamp01(float(width) / scale)
        height = clamp01(float(height) / scale)

    if width <= 0 or height <= 0:
        return None

    return {
        "x": clamp01(x),
        "y": clamp01(y),
        "width": min(width, 1.0 - clamp01(x)),
        "height": min(height, 1.0 - clamp01(y)),
    }


def normalize_vision_audit_payload(payload: dict[str, Any], *, targeted: bool = False) -> dict[str, Any]:
    normalized = dict(payload)
    status = str(normalized.get("status") or "").strip().lower()
    raw_summary = normalized.get("summary")
    raw_issues = normalized.get("issues")
    raw_annotations = next(
        (
            normalized.get(key)
            for key in ("annotations", "regions", "boxes")
            if key in normalized
        ),
        None,
    )
    valid_statuses = {"pass", "clipping", "inconclusive"}
    contract_complete = (
        status in valid_statuses
        and isinstance(raw_summary, str)
        and bool(raw_summary.strip())
        and isinstance(raw_issues, list)
        and isinstance(raw_annotations, list)
    )
    issues_raw = raw_issues or []
    issues = [str(item.get("summary") or item.get("label") or item) if isinstance(item, dict) else str(item) for item in issues_raw]
    annotations_raw = raw_annotations or []

    annotations: list[dict[str, Any]] = []
    if isinstance(annotations_raw, list):
        for item in annotations_raw:
            if not isinstance(item, dict):
                continue
            box = normalize_vision_box(item.get("box") or item.get("bbox") or item.get("boundingBox") or item.get("bounding_box"))
            if not box:
                continue
            annotations.append(
                {
                    "label": str(item.get("label") or item.get("title") or "风险区域"),
                    "reason": str(item.get("reason") or item.get("summary") or ""),
                    "severity": str(item.get("severity") or item.get("risk") or "medium"),
                    "box": box,
                }
            )

    if status not in valid_statuses:
        status = "unknown"

    normalized["status"] = status
    normalized["summary"] = str(
        normalized.get("summary")
        or (
            "Visual clipping risk was detected."
            if status == "clipping"
            else "No obvious visual clipping risk was detected."
            if status == "pass"
            else "The image audit returned an unknown or incomplete status."
        )
    )
    normalized["issues"] = issues
    normalized["annotations"] = annotations
    normalized["contractComplete"] = contract_complete
    return normalized


def validate_multi_vision_audit_result(value: Any, *, targeted: bool = False) -> str:
    if not isinstance(value, dict):
        return "Image audit returned a non-object result."
    if value.get("contractComplete") is not True:
        return "Image audit returned an incomplete result contract."
    status = str(value.get("status") or "").strip().lower()
    if status not in {"pass", "clipping", "inconclusive"}:
        return f"Image audit returned an unknown status: {status or '<empty>'}."
    if not isinstance(value.get("summary"), str) or not str(value.get("summary") or "").strip():
        return "Image audit did not return a summary."
    if not isinstance(value.get("issues"), list) or not isinstance(value.get("annotations"), list):
        return "Image audit did not return complete issue and annotation lists."
    return ""


class VisionProviderRequestError(RuntimeError):
    """Bounded selected-route failure safe to expose to the Runtime loop."""

    def __init__(self, analysis: Mapping[str, Any]) -> None:
        provider = str(analysis.get("provider") or "").strip()[:80]
        provider_label = str(analysis.get("providerLabel") or provider).strip()[:120]
        model = str(analysis.get("model") or "").strip()[:180]
        source = str(analysis.get("source") or "").strip()[:40]
        error_type = str(analysis.get("errorType") or "provider_failure").strip()[:80]
        retryable = bool(analysis.get("retryable")) and error_type == "transient_provider_failure"
        retain_images = retryable and bool(analysis.get("retainImages"))
        error = " ".join(
            str(analysis.get("error") or analysis.get("reason") or "Visual provider request failed.").split()
        )[:500]
        self.details = {
            "provider": provider,
            "providerLabel": provider_label,
            "model": model,
            "source": source,
            "errorType": error_type,
            "retryable": retryable,
            "retainImages": retain_images,
            "error": error,
            **({"usage": analysis["usage"]} if analysis.get("usage") else {}),
        }
        route = " · ".join(item for item in (provider_label or provider, model) if item)
        super().__init__(f"{route + ': ' if route else ''}{error}")


def run_provider_vision_audit_bytes(
    image_bytes: bytes,
    *,
    mime_type: str = "image/png",
    image_name: str = "avatar.png",
    verification_question: str | None = None,
    review_mode: str = "whole_group",
    framing: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Send managed bytes through the selected provider-neutral visual lane."""

    if not isinstance(image_bytes, bytes) or not image_bytes:
        raise RuntimeError("Managed image bytes are unavailable.")
    if not isinstance(mime_type, str) or not mime_type.startswith("image/"):
        raise RuntimeError("Managed image MIME type is invalid.")

    if verification_question:
        context = json.dumps({"verificationQuestion": verification_question, "framing": dict(framing or {})}, ensure_ascii=False)
        guidance = ("只判断截图能否核验以下具体问题。以目标部位的直接像素证据判断；遮挡、过小、出画或缺对照时返回 inconclusive。"
                    if review_mode == "targeted_question" else
                    "逐张独立判断这项问题；每个角度都必须分别可判定，不能由其它角代答。不可判定的角度返回 inconclusive。")
        prompt = "你是 VRChat Avatar 视觉质检助手。" + guidance + context + "\n"
        status_fields = '{"status":"pass|clipping|inconclusive","targetAssessable":false,'
    else:
        prompt = ("你是 VRChat Avatar 视觉质检助手。检查这张 Avatar 截图是否存在明显穿模、衣物穿插、头发穿插或严重视觉问题。"
                  "目标被遮挡、未充分显示或无法直接判断时返回 inconclusive，不得以其他角度替代。")
        status_fields = '{"status":"pass|clipping|inconclusive",'
    prompt += (
        "如果发现问题，请给出可定位区域，坐标使用相对图片宽高的 0 到 1 小数。"
        "只输出 JSON，不要 Markdown。格式为："
        + status_fields
        + '"summary":"一句话结论","issues":["问题1","问题2"],'
        '"annotations":[{"label":"区域名","reason":"原因","severity":"low|medium|high",'
        '"box":{"x":0.1,"y":0.2,"width":0.3,"height":0.2}}]}'
    )
    safe_name = Path(str(image_name or "avatar.png")).name[:160] or "avatar.png"
    analysis = PROVIDER_VISION.analyze_prompt(
        prompt,
        [
            {
                "name": safe_name,
                "dataUrl": (
                    f"data:{mime_type};base64,"
                    f"{base64.b64encode(image_bytes).decode('ascii')}"
                ),
            }
        ],
    )
    if str(analysis.get("status") or "") != "analyzed":
        raise VisionProviderRequestError(analysis)
    payload = try_parse_json(str(analysis.get("text") or ""))
    if not isinstance(payload, dict):
        raise VisionProviderRequestError({
            **analysis, "errorType": "invalid_json", "error": "Image analysis did not return valid JSON.",
        })
    audit = normalize_vision_audit_payload(payload, targeted=bool(verification_question))
    if analysis.get("usage"):
        audit["usage"] = analysis["usage"]
    return audit
