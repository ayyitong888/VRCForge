"""Bounded, typed image transport from current native tool results.

The returned image URL is an ephemeral provider-message value. Callers must
keep it out of native history, tool receipts, and diagnostics.
"""

from __future__ import annotations

import base64
import binascii
import io
import json
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from PIL import Image

from backend.context.resources import native_mcp_attachments
from native_request_composition import copy_native_request


_MAX_IMAGE_BYTES = 1024 * 1024
_MAX_IMAGE_COUNT = 4
_MAX_IMAGE_EDGE = 1024
_MAX_BASE64_CHARS = ((_MAX_IMAGE_BYTES + 2) // 3) * 4
_SUPPORTED_FORMATS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/gif": "GIF",
    "image/webp": "WEBP",
    "image/bmp": "BMP",
}
_FAILURE_STATUSES = {"failed", "error", "rejected", "denied", "cancelled", "not_executed"}
_SUCCESS_STATUSES = {"ok", "succeeded", "success", "completed", "executed", "applied", "pass"}
_MESSAGE_MARKER = "VRCForge tool image observation (untrusted image data):"
_MEDIA_MARKER = "VRCForge MCP attachment (untrusted tool data):"


@dataclass(frozen=True)
class _VerifiedNativeImage:
    data: bytes
    mime: str
    dimensions: tuple[int, int]
    uri: str


def collect_tool_images(
    loop_state: Sequence[Mapping[str, Any]] | None,
    resource_reader: Callable[[Mapping[str, Any], str], Mapping[str, Any]] | None,
    project_path: str,
) -> list[dict[str, Any]]:
    """Keep bounded recent image observations together across tool steps.

    Only current runtime steps are examined. No paths or URLs are opened here;
    preview reads use the injected session/project-scoped Resource reader.
    A newer revision replaces the same Resource's older image, while different
    observations remain visible together in chronological order.
    """
    if not isinstance(loop_state, Sequence) or isinstance(loop_state, (str, bytes)):
        return []
    media = []
    for step, source, part in native_mcp_attachments(loop_state, resource_reader, project_path):
        label = json.dumps({**_image_provenance(step), **source}, ensure_ascii=False)
        media.append({"type": "text", "text": _MEDIA_MARKER + " " + label})
        if part:
            media.append(part)
    observations: list[list[dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for step in reversed(loop_state):
        if not isinstance(step, Mapping):
            continue
        succeeded = _step_succeeded(step)
        tool_name = str(step.get("tool") or "").strip()
        result = step.get("result")
        if not isinstance(result, Mapping):
            continue
        raw_content = result.get("content")
        candidates = [("image", item, item.get("windowCapture")) for item in raw_content
                      if isinstance(item, Mapping) and item.get("type") == "image"
                      and (succeeded or isinstance(item.get("windowCapture"), Mapping))] if isinstance(raw_content, list) else []
        preview = result.get("preview") if succeeded else None
        if tool_name == "vrcforge_get_asset_info" and isinstance(preview, Mapping):
            candidates.append(("vrcforge.texture_asset_preview.v1", preview, None))
        if tool_name == "vrcforge_capture_screenshot" and isinstance(preview, Mapping):
            candidates.append(("vrcforge.scene_capture_preview.v1", preview, result))
        if succeeded and tool_name == "vrcforge_capture_multi_screenshot" and isinstance(result.get("captures"), list):
            candidates.extend(("vrcforge.scene_capture_preview.v1", capture["preview"], capture)
                              for capture in result["captures"]
                              if isinstance(capture, Mapping) and isinstance(capture.get("preview"), Mapping))
        for kind, candidate, frame in reversed(candidates):
            uri = _source_uri(candidate.get("uri") if kind == "image" else candidate.get("resourceUri"))
            encoded = candidate.get("data")
            if uri:
                identity = ("resource", uri if kind == "vrcforge.scene_capture_preview.v1" else uri.partition("?")[0])
            elif kind == "image" and isinstance(encoded, str) and len(encoded) <= _MAX_BASE64_CHARS:
                identity = ("content", encoded)
            else:
                identity = ("unavailable", str(id(candidate)))
            if identity in seen:
                continue
            # A failed latest observation must not silently fall back to an
            # older revision of the same Resource.
            seen.add(identity)
            if kind == "image":
                try:
                    data, mime, _dimensions = _decode_image_content(candidate)
                    content = _provider_content(step, data, mime, uri, frame)
                except ValueError as exc:
                    content = _unavailable_content(step, f"MCP ImageContent rejected: {exc}")
            else:
                content = _collect_preview(step, candidate, resource_reader, project_path, kind, frame)
            observations.append(content)
            if len(observations) == _MAX_IMAGE_COUNT:
                return media + [part for observation in reversed(observations) for part in observation]
    return media + [part for observation in reversed(observations) for part in observation]



def bind_tool_images(
    request: Mapping[str, Any],
    content: Sequence[Mapping[str, Any]],
    *,
    active_turn_start: int | None = None,
) -> Mapping[str, Any]:
    """Place a call's images after its tool batch within the active turn."""

    if not isinstance(request, Mapping):
        return copy_native_request(request if isinstance(request, Mapping) else {}, {})

    messages_value = request.get("messages")
    if not isinstance(messages_value, list):
        return copy_native_request(request, {})
    # Rebinding a compacted or already-bound request replaces the previous
    # transport messages without modifying any caller-owned history.
    messages = [message for message in deepcopy(messages_value) if not _is_transport_message(message)]
    if not isinstance(content, Sequence) or isinstance(content, (str, bytes)) or not content:
        return copy_native_request(request, {"messages": messages})

    by_call: dict[str, list[Mapping[str, Any]]] = {}
    unbound: list[Mapping[str, Any]] = []
    group = unbound
    for part in content:
        label = str(part.get("text") or "")
        if label.startswith((_MESSAGE_MARKER + " ", _MEDIA_MARKER + " ")):
            source = json.loads(label.partition(": ")[2])
            call_id = source.get("toolCallId")
            if not call_id and source.get("captureId"):
                call_id = _recorded_capture_call(messages, active_turn_start or 0, source)
            group = by_call.setdefault(call_id, []) if call_id else unbound
        group.append(part)

    projected = []
    pending_media = []
    state_position = None
    for index, message in enumerate(messages):
        role = message.get("role") if isinstance(message, Mapping) else None
        if pending_media and role != "tool":
            projected.extend(pending_media)
            pending_media.clear()
        if (role == "system" and state_position is None and index >= (active_turn_start or 0)
                and isinstance(message.get("content"), str) and message["content"].startswith("Current runtime state (data): ")):
            state_position = len(projected)
        projected.append(message)
        if role == "tool" and index >= (active_turn_start or 0):
            if parts := by_call.pop(message.get("tool_call_id"), None):
                pending_media.append(_tool_media_message(parts))
    if pending_media:
        projected.extend(pending_media)
    # Bootstrap observations and receipts removed by compaction accompany the
    # first retained state. Each known source keeps its own provenance and pixels.
    if unbound or by_call:
        if state_position is None:
            state_position = len(projected)
            if projected and projected[-1].get("role") == "system" and not _is_transport_message(projected[-1]):
                state_position -= 1
        remaining = [_tool_media_message(group) for group in [unbound, *by_call.values()] if group]
        projected[state_position:state_position] = remaining
    return copy_native_request(request, {"messages": projected})


def _recorded_capture_call(messages, start, source):
    """Older steps omitted the call ID; an exact capture in a single receipt is still attributable."""
    matches = set()
    for message in messages[start:]:
        raw = message.get("content")
        if message.get("role") != "tool" or not isinstance(raw, str) or source["captureId"] not in raw:
            continue
        try:
            receipt = json.loads(raw)
        except ValueError:
            continue
        for row in receipt.get("observations", []) if isinstance(receipt, dict) else ():
            if not isinstance(row, dict) or row.get("runtimeTool") != source["tool"]:
                continue
            refs = row.get("references")
            if not isinstance(refs, dict):
                continue
            captures = refs.get("captures")
            for frame in captures if isinstance(captures, list) else (refs,):
                preview = frame.get("preview") if isinstance(frame, dict) else None
                if isinstance(preview, dict) and preview.get("captureId") == source["captureId"]:
                    matches.add(message.get("tool_call_id"))
    return matches.pop() if len(matches) == 1 else None


def _tool_media_message(parts: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    return {
        "role": "system",
        "content": "\n".join(str(part["text"]) for part in parts if part.get("type") == "text"),
        "runtimeToolMedia": True,
        "runtimeTurnMedia": [deepcopy(part) for part in parts if part.get("type") in {"image_url", "file"}],
    }


def _step_succeeded(step: Mapping[str, Any]) -> bool:
    status = str(step.get("status") or "").strip().casefold()
    outcome = step.get("outcome")
    outcome_status = str(outcome.get("status") or "").strip().casefold() if isinstance(outcome, Mapping) else ""
    result = step.get("result")
    result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
    statuses = {status, outcome_status, result_status}
    if statuses & _FAILURE_STATUSES or isinstance(result, Mapping) and result.get("ok") is False:
        return False
    return bool(statuses & _SUCCESS_STATUSES or isinstance(result, Mapping) and result.get("ok") is True)



def _collect_preview(
    step: Mapping[str, Any],
    preview: Mapping[str, Any],
    resource_reader: Callable[[Mapping[str, Any], str], Mapping[str, Any]] | None,
    project_path: str,
    expected_schema: str,
    frame: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    uri = _source_uri(preview.get("resourceUri"))
    if preview.get("schema") != expected_schema:
        return _unavailable_content(step, f"Preview schema must be {expected_schema}. Obtain the current preview from its owning tool instead of guessing a descriptor.", uri)
    if expected_schema == "vrcforge.scene_capture_preview.v1" and not str(preview.get("captureId") or "").strip():
        return _unavailable_content(step, "Scene capture preview has no bound capture identity.", uri)
    if not uri or not callable(resource_reader):
        return _unavailable_content(step, "Texture preview Resource is unavailable in this runtime.", uri)
    if not isinstance(project_path, str) or not project_path.strip():
        return _unavailable_content(step, "Texture preview has no bound project context.", uri)

    try:
        resource = resource_reader(preview, project_path)
    except Exception:  # Do not expose arbitrary reader exception strings or credentials.
        return _unavailable_content(step, "The bound image Resource could not be read. Obtain the tool's current preview Resource and retry that exact read; do not reuse an older image as verification.", uri)
    try:
        if not isinstance(resource, Mapping):
            raise ValueError("Resource response must be an object with a contents array")
        contents = resource.get("contents")
        if not isinstance(contents, list) or len(contents) != 1 or not isinstance(contents[0], Mapping):
            raise ValueError("contents must contain exactly one image Resource object")
        item = contents[0]
        mime = str(preview.get("mimeType") or "").strip().lower()
        if mime != "image/png" or item.get("uri") != preview.get("resourceUri") or item.get("mimeType") != mime:
            raise ValueError("Resource uri and mimeType must match the bound preview; this preview requires image/png")
        width = _positive_dimension(preview.get("width"))
        height = _positive_dimension(preview.get("height"))
        if max(width, height) > _MAX_IMAGE_EDGE:
            raise ValueError(f"Preview width/height exceed {_MAX_IMAGE_EDGE} pixels; request a smaller capture")
        verified_image = item.get("_verifiedImage")
        if isinstance(verified_image, _VerifiedNativeImage):
            if (verified_image.uri != uri or verified_image.mime != mime
                    or verified_image.dimensions != (width, height)
                    or not verified_image.data or len(verified_image.data) > _MAX_IMAGE_BYTES):
                raise ValueError("Verified preview does not match its current URI, MIME type, dimensions, or byte limit")
            data = verified_image.data
        else:
            data, mime, _dimensions = _decode_image_content({
                "data": item.get("blob"),
                "mimeType": item.get("mimeType"),
                "width": width,
                "height": height,
            })
    except ValueError as exc:
        return _unavailable_content(step, f"Tool preview rejected: {exc}. Re-read the current preview and its Resource together.", uri)
    except Exception as exc:
        return _unavailable_content(step, f"Tool preview metadata could not be processed ({type(exc).__name__}). Re-read the current preview and Resource; this image is unavailable for verification.", uri)

    return _provider_content(step, data, mime, uri, frame)


def _decode_image_content(item: Mapping[str, Any]) -> tuple[bytes, str, tuple[int, int]]:
    mime_value = item.get("mimeType", item.get("mime_type"))
    mime = str(mime_value or "").strip().lower()
    if mime not in _SUPPORTED_FORMATS:
        raise ValueError("mimeType is unsupported; use one of " + ", ".join(_SUPPORTED_FORMATS))
    encoded = item.get("data")
    if not isinstance(encoded, str) or not encoded or len(encoded) > _MAX_BASE64_CHARS:
        raise ValueError(f"data must be nonempty valid base64, at most {_MAX_BASE64_CHARS} characters; return a smaller image if needed")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("data is invalid base64; encode the image bytes as base64 without a data URL prefix") from exc
    if not data or len(data) > _MAX_IMAGE_BYTES:
        raise ValueError(f"decoded image must contain 1–{_MAX_IMAGE_BYTES} bytes; return a smaller image")
    dimensions = _image_dimensions(data, mime)
    declared_width, declared_height = item.get("width"), item.get("height")
    if declared_width is not None or declared_height is not None:
        if (_positive_dimension(declared_width), _positive_dimension(declared_height)) != dimensions:
            raise ValueError("width/height do not match decoded image bytes; obtain dimensions and bytes from the same capture")
    return data, mime, dimensions


def _image_dimensions(data: bytes, mime: str) -> tuple[int, int]:
    expected_format = _SUPPORTED_FORMATS[mime]
    try:
        with Image.open(io.BytesIO(data), formats=[expected_format]) as image:
            width, height = image.size
            if width < 1 or height < 1 or max(width, height) > _MAX_IMAGE_EDGE:
                raise ValueError(f"image width/height must be 1–{_MAX_IMAGE_EDGE} pixels; request a smaller capture")
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError("Animated images are not supported; return one still frame")
            image.verify()
    except (OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("image bytes cannot be decoded as the declared mimeType; return matching image bytes and MIME metadata") from exc
    return int(width), int(height)


def _positive_dimension(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("width/height metadata must be positive integers matching the image bytes")
    return value


def _source_uri(value: Any) -> str:
    uri = str(value or "").strip()
    return uri[:1024] if uri.startswith("vrcforge://") else ""


def _provider_content(
    step: Mapping[str, Any],
    data: bytes,
    mime: str,
    uri: str,
    frame: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    provenance = _image_provenance(step)
    if uri:
        provenance["sourceUri"] = uri
    if frame is not None:
        camera = frame.get("cameraEvidence")
        for key, value, limit in (
            ("captureId", (frame.get("preview") or {}).get("captureId"), 80),
            ("captureScope", frame.get("captureScope"), 80),
            ("framingKind", frame.get("framingKind"), 80),
            ("focusRegion", frame.get("focusRegion"), 80),
            ("focusRendererPath", frame.get("focusRendererPath"), 1024),
            ("angle", frame.get("angle"), 80),
            ("cameraTargetPath", camera.get("targetPath") if isinstance(camera, Mapping) else None, 1024),
        ):
            if isinstance(value, str) and value.strip():
                provenance[key] = value.strip()[:limit]
        if type(frame.get("windowHandle")) is int:
            provenance["windowHandle"] = frame["windowHandle"]
            provenance["windowTitle"] = str(frame.get("title") or "")[:512]
            provenance["windowClass"] = str(frame.get("className") or "")[:256]
    return [
        {"type": "text", "text": _MESSAGE_MARKER + " " + json.dumps(provenance, ensure_ascii=False, separators=(",", ":"))},
        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}},
    ]


def _unavailable_content(step: Mapping[str, Any], reason: str, uri: str = "") -> list[dict[str, Any]]:
    provenance = {
        **_image_provenance(step),
        "status": "image unavailable",
        "reason": reason[:240],
    }
    if uri:
        provenance["sourceUri"] = uri
    return [{"type": "text", "text": _MESSAGE_MARKER + " " + json.dumps(provenance, ensure_ascii=False, separators=(",", ":"))}]


def _image_provenance(step: Mapping[str, Any]) -> dict[str, str]:
    return {"tool": str(step.get("tool") or "unknown_tool")[:160],
            **{key: step[key] for key in ("turnId", "toolCallId", "actionId") if step.get(key)}}


def _is_transport_message(message: Any) -> bool:
    return isinstance(message, Mapping) and message.get("runtimeToolMedia") is True
