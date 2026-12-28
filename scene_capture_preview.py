"""Bounded image Resources for approved scene captures and authorized local reads."""
from __future__ import annotations

import base64
import hashlib
import io
import os
import re
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from PIL import Image

from prepared_file_imports import capture_directory, verify_directory
from backend.common.media import MAX_PREVIEW_BYTES, MAX_PREVIEW_EDGE, make_image_content, read_image_source

RESOURCE_TYPE = "scene_capture_preview"
SCHEMA = "vrcforge.scene_capture_preview.v1"


def _publish_png_preview_record(
    registry, *, image: Mapping[str, Any], source_hash: str | None, project_path: str, session_id: str,
    approval_id: str, context_id: str, name: str, source_mode: str, refresh_rule: str, description: str,
) -> dict[str, Any]:
    capture_id = str(uuid.uuid4())
    project_root = os.path.abspath(project_path)
    identity = {
        "projectRoot": project_root,
        "captureId": capture_id,
        "sessionId": session_id,
        "approvalId": approval_id,
    }
    data = {
        "schema": SCHEMA,
        **({"sourceSha256": source_hash} if source_hash else {}),
        "sha256": image["sha256"],
        "width": image["width"],
        "height": image["height"],
        "mimeType": "image/png",
        "captureId": capture_id,
        "sourceWidth": image["sourceWidth"], "sourceHeight": image["sourceHeight"],
        "downscaled": image["downscaled"], "truncated": image["downscaled"],
        "pngBase64": image["data"],
    }
    record = registry.publish(
        base_uri=f"vrcforge://scene-capture-preview/{capture_id}",
        name=name,
        resource_type=RESOURCE_TYPE,
        data=data,
        identity=identity,
        source_mode=source_mode,
        refresh_rule=refresh_rule,
        description=description,
        context_id=context_id,
    )
    return {key: value for key, value in data.items() if key != "pngBase64"} | {
        "resourceUri": record["uri"],
        "revision": record["revision"],
        "contentHash": record["contentHash"],
    }


def publish_local_image_preview(registry, image_content, *, project_path: str, session_id: str, context_id: str):
    """Publish one bounded PNG preview from an authorized vrcforge_read_local_image read."""
    if not isinstance(project_path, str) or not project_path or not Path(project_path).is_absolute():
        raise ValueError("Local image preview requires an absolute project path.")
    session = str(session_id or "").strip()
    context = str(context_id or "").strip()
    if not session or not context:
        raise ValueError("Local image preview requires session and Resource context identity.")
    if not isinstance(image_content, Mapping) or image_content.get("mimeType") != "image/png":
        raise ValueError("Local image preview requires PNG image content.")
    return _publish_png_preview_record(
        registry, image=image_content, source_hash=None,
        project_path=project_path, session_id=session, approval_id="local_image_read", context_id=context,
        name="Local image preview", source_mode="local_image_read",
        refresh_rule="Immutable preview from one local image read.",
        description="Bounded PNG preview from one authorized local image read.",
    )


def publish_scene_capture_preview(registry, image_path, project_path, binding, context_id):
    """Publish one bounded PNG at the exact already-approved capture path."""
    source = Path(image_path)
    if not source.is_absolute():
        raise ValueError("Approved scene capture path must be absolute.")
    if not isinstance(project_path, str) or not project_path or not Path(project_path).is_absolute():
        raise ValueError("Scene capture preview requires an absolute project path.")
    if not isinstance(binding, Mapping):
        raise ValueError("Scene capture preview requires the approved capture binding.")
    session_id = str(binding.get("sessionId") or "").strip()
    approval_id = str(binding.get("approvalId") or "").strip()
    context = str(context_id or "").strip()
    if not session_id or not approval_id or not context:
        raise ValueError("Scene capture preview requires session, approval, and Resource context identity.")

    ancestors = [capture_directory(parent, label="Approved scene capture ancestor") for parent in source.parents]
    raw = read_image_source(source)
    for identity in ancestors:
        verify_directory(identity, label="Approved scene capture ancestor")
    source_hash = hashlib.sha256(raw).hexdigest()
    image, mime, _, _ = make_image_content(raw, MAX_PREVIEW_EDGE, source_sha256=source_hash)
    if mime != "image/png":
        raise ValueError("Approved scene capture requires PNG image data.")

    return _publish_png_preview_record(
        registry, image=image, source_hash=source_hash,
        project_path=project_path, session_id=session_id, approval_id=approval_id, context_id=context,
        name="Approved scene capture preview", source_mode="approved_scene_capture",
        refresh_rule="Immutable approved capture; recapture through the supervised screenshot tool for new evidence.",
        description="Bounded PNG preview from one approved scene capture.",
    )


def read_scene_capture_preview(envelope, *, include_verified_image=False):
    if not isinstance(envelope, Mapping):
        raise ValueError("Invalid stored scene capture preview envelope.")
    data = envelope.get("data")
    identity = envelope.get("identity")
    if not isinstance(data, Mapping) or not isinstance(identity, Mapping):
        raise ValueError("Invalid stored scene capture preview envelope.")
    capture_id = str(data.get("captureId") or "")
    try:
        uuid.UUID(capture_id)
    except (ValueError, AttributeError) as exc:
        raise ValueError("Invalid stored scene capture preview identity.") from exc
    if (
        envelope.get("resourceType") != RESOURCE_TYPE
        or
        data.get("schema") != SCHEMA
        or data.get("mimeType") != "image/png"
        or not re.fullmatch(r"[0-9a-f]{64}", str(data.get("sha256") or ""))
        or not capture_id
        or identity.get("captureId") != capture_id
        or not isinstance(identity.get("projectRoot"), str)
        or not Path(identity.get("projectRoot", "")).is_absolute()
        or not identity.get("sessionId")
        or not identity.get("approvalId")
    ):
        raise ValueError("Invalid stored scene capture preview identity or metadata.")
    encoded = data.get("pngBase64")
    if not isinstance(encoded, str) or len(encoded) > ((MAX_PREVIEW_BYTES + 2) // 3) * 4:
        raise ValueError("Stored scene capture preview exceeds its byte limit.")
    try:
        png = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("Stored scene capture preview is not valid base64.") from exc
    if len(png) > MAX_PREVIEW_BYTES or hashlib.sha256(png).hexdigest() != data.get("sha256"):
        raise ValueError("Stored scene capture preview hash mismatch.")
    try:
        with Image.open(io.BytesIO(png), formats=["PNG"]) as image:
            width, height = image.size
            if (
                type(data.get("width")) is not int
                or type(data.get("height")) is not int
                or width != data.get("width")
                or height != data.get("height")
                or not 1 <= max(width, height) <= MAX_PREVIEW_EDGE
                or getattr(image, "n_frames", 1) != 1
            ):
                raise ValueError("Stored scene capture preview dimensions are invalid or the PNG is animated.")
            image.verify()
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Stored scene capture preview is not a valid PNG.") from exc
    content = {
        "uri": str(envelope.get("uri") or ""),
        "mimeType": "image/png",
        "blob": encoded,
        "_meta": {
            "identity": dict(identity),
            "sha256": data["sha256"],
            "revision": envelope.get("revision"),
            "contentHash": envelope.get("contentHash"),
            "capturedAt": envelope.get("capturedAt"),
            "historical": True,
        },
    }
    if "sourceSha256" in data:
        content["_meta"]["sourceSha256"] = data["sourceSha256"]
    if include_verified_image:
        from native_tool_images import _VerifiedNativeImage
        content["_verifiedImage"] = _VerifiedNativeImage(png, "image/png", (width, height), content["uri"])
    return {
        "contents": [content]
    }
