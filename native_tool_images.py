"""Bounded, typed image transport for native tool results.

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

from backend.common.media import MAX_PREVIEW_BYTES as _MAX_IMAGE_BYTES, MAX_PREVIEW_EDGE as _MAX_IMAGE_EDGE
from backend.context import observation_sheets
from backend.context.resources import native_mcp_attachments
from backend.context.tool_images import (
    MAX_BASE64_CHARS as _MAX_BASE64_CHARS, MAX_SHEETS, MESSAGE_MARKER as _MESSAGE_MARKER,
    fit_image_batch, image_candidates, source_uri as _source_uri,
)
from native_request_composition import copy_native_request


_SUPPORTED_FORMATS = {
    "image/png": "PNG",
    "image/jpeg": "JPEG",
    "image/gif": "GIF",
    "image/webp": "WEBP",
    "image/bmp": "BMP",
}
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
    *, sheet_cache: dict | None = None, delivered_sheets=(), pending_sheets=None,
) -> list[dict[str, Any]]:
    """Resolve and validate newly arrived tool observations once, in their original scope."""
    if not isinstance(loop_state, Sequence) or isinstance(loop_state, (str, bytes)):
        return []
    media = []
    for step, source, part in native_mcp_attachments(loop_state, resource_reader, project_path):
        label = json.dumps({**_image_provenance(step), **source}, ensure_ascii=False)
        media.append({"type": "text", "text": _MEDIA_MARKER + " " + label})
        if part:
            media.append(part)
    observations = []
    for step, kind, candidate, frame, uri in image_candidates(loop_state):
        if kind == "image":
            try:
                data, mime, _ = _decode_image_content(candidate)
                content = _provider_content(step, data, mime, uri, frame)
            except ValueError as exc:
                content = _unavailable_content(step, f"MCP ImageContent rejected: {exc}", uri)
        elif kind == observation_sheets.SHEET:
            # Page cursors and call IDs can change while the published frames stay identical.
            sources = tuple(cell["resourceUri"] for cell in candidate.get("cells", ()))
            if sources and all(isinstance(uri, str) for uri in sources) and sources in delivered_sheets:
                continue
            try:
                data, mime = observation_sheets.render(candidate, resource_reader, project_path, sheet_cache, MAX_SHEETS)
                content = _provider_content(step, data, mime, "", cells=candidate["cells"])
                if pending_sheets is not None:
                    pending_sheets[content[0]["text"]] = sources
            except (ValueError, OSError) as exc:
                content = _unavailable_content(step, str(exc))
        else:
            content = _collect_preview(step, candidate, resource_reader, project_path, kind, frame)
        observations.append(content)
    return media + fit_image_batch(observations)


class ToolMediaBatch:
    """Bind fresh calls once, then replay immutable observations until native compaction."""

    def __init__(self, history, steps, reader, project, start):
        self.history = history
        fresh, self.keys = history.pending(steps, start)
        self.pending_sheets = {}
        self.content = collect_tool_images(fresh, reader, project, delivered_sheets=history.delivered_sheets,
                                           pending_sheets=self.pending_sheets)

    def bind(self, request, start):
        if self.content:
            # Old slots are already final. New unbound observations belong to
            # the new request tail, including after a successful compaction.
            if self.history.rows:
                start = max(start, self.history.rows[-1][0])
            request = bind_tool_images(request, self.content, active_turn_start=start)
        request = self.history.project(request)
        self.raw = request["messages"]
        return request

    def remember(self, request):
        retained = len(self.history.rows)
        self.history.remember(self.raw, request["messages"], self.keys)
        # A dropped image has a different caption. Leave it eligible for a new read.
        if self.pending_sheets:
            for _, message in self.history.rows[retained:]:
                for label in message["content"].split("\n"):
                    if sources := self.pending_sheets.get(label):
                        self.history.delivered_sheets.add(sources)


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
    messages = deepcopy(messages_value)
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

    existing = [m for m in messages[active_turn_start or 0:] if _is_transport_message(m)]
    projected = []
    pending_media = []
    state_position = None
    for index, message in enumerate(messages):
        role = message.get("role") if isinstance(message, Mapping) else None
        if pending_media and role != "tool":
            projected.extend(pending_media)
            pending_media.clear()
        if (role == "system" and index >= (active_turn_start or 0)
                and isinstance(message.get("content"), str) and message["content"].startswith("Current runtime state (data): ")):
            state_position = len(projected)
        projected.append(message)
        if role == "tool" and index >= (active_turn_start or 0):
            if parts := by_call.pop(message.get("tool_call_id"), None):
                image = _tool_media_message(parts)
                if image not in existing:
                    pending_media.append(image)
    if pending_media:
        projected.extend(pending_media)
    # Unbound bootstrap and post-compaction images accompany the new state.
    if unbound or by_call:
        if state_position is None:
            state_position = len(projected)
            if projected and projected[-1].get("role") == "system" and not _is_transport_message(projected[-1]):
                state_position -= 1
        remaining = [_tool_media_message(group) for group in [unbound, *by_call.values()] if group]
        projected[state_position:state_position] = [m for m in remaining if m not in existing]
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


def _provider_content(
    step: Mapping[str, Any],
    data: bytes,
    mime: str,
    uri: str,
    frame: Mapping[str, Any] | None = None,
    *, cells: Sequence[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    provenance = _image_provenance(step)
    if uri:
        provenance["sourceUri"] = uri
    if cells:
        keys = (*observation_sheets.POSITION_FIELDS, "fileIndex")
        provenance.update({key: cells[0][key] for key in observation_sheets.SOURCE_FIELDS if key in cells[0]})
        provenance["views"] = [{key: cell[key] for key in keys if key in cell}
                               for cell in cells]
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
    image_url = {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}
    if cells or frame and frame.get("preview"):
        image_url["detail"] = "high"
    return [
        {"type": "text", "text": _MESSAGE_MARKER + " " + json.dumps(provenance, ensure_ascii=False, separators=(",", ":"))},
        {"type": "image_url", "image_url": image_url},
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
