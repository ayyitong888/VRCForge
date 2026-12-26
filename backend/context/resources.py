from __future__ import annotations

import mimetypes
import os
import sqlite3
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from backend.external.resource_contract import McpResourceError
from execution_target import project_root_key

if TYPE_CHECKING:
    from backend.external.resources import ExternalResources


def native_mcp_attachments(steps, reader, project_path):
    """Resolve local references only. Remote links are data, never download targets."""
    for step in steps:
        result = step.get("result") if isinstance(step, Mapping) else None
        if not isinstance(result, Mapping) or not isinstance(result.get("mcpMedia"), list):
            continue
        for ref in result["mcpMedia"]:
            uri = ref.get("resourceUri") if isinstance(ref, Mapping) else None
            if not isinstance(uri, str) or not uri.startswith("vrcforge://mcp-client/"):
                continue
            source = {"sourceUri": uri}
            try:
                if reader is None:
                    raise ValueError("No resource reader")
                data = reader({"schema": "vrcforge.mcp_client_blob.v1", "resourceUri": uri}, project_path)
                mime = data["mimeType"]
                url = f"data:{mime};base64,{data['blob']}"
                if mime.startswith("image/"):
                    part = {"type": "image_url", "image_url": {"url": url}}
                else:
                    name = "attachment" + (mimetypes.guess_extension(mime) or ".bin")
                    part = {"type": "file", "file": {"filename": name, "file_data": url}}
            except (OSError, ValueError, sqlite3.Error) as exc:
                source["status"] = f"Attachment unavailable ({type(exc).__name__})"
                part = None
            yield step, source, part


def read_native_tool_image_resource(
    resources: ExternalResources, preview: Mapping[str, object], project_path: str,
) -> dict[str, Any]:
    """Read a current-session attachment or project-bound Unity preview."""
    context_id = resources.context.get()
    registry = resources.registry
    if preview.get("schema") == "vrcforge.mcp_client_blob.v1":
        if not context_id or registry is None:
            raise ValueError("MCP attachments require their original session.")
        return registry.validate_reference(
            preview.get("resourceUri"), expected_type="mcp_client_blob", context_id=context_id,
        )["data"]
    if not context_id or registry is None or not project_path or not Path(project_path).is_absolute():
        raise ValueError("Tool image requires the current authenticated project session.")
    uri = preview.get("resourceUri")
    if preview.get("schema") == "vrcforge.runtime_observation_frame.v1":
        from runtime_frame_resources import RESOURCE_TYPE, _checked_bytes
        record = registry.validate_reference(
            uri, expected_type=RESOURCE_TYPE, context_id=context_id, project_root=project_path,
            expected_identity={"jobId": preview["jobId"], **({"scenePath": preview["scenePath"]} if "scenePath" in preview else {"avatarPath": preview["avatarPath"]})},
        )
        data = record["data"]
        if any(data[key] != preview[key] for key in ("fileIndex", "sampleIndex", "width", "height")):
            raise ValueError("Observation frame differs from the recorded sample.")
        return {"png": _checked_bytes(data), "sha256": data["sha256"], "contextId": context_id}
    is_capture = preview.get("schema") == "vrcforge.scene_capture_preview.v1"
    identity_keys = ("captureId",) if is_capture else ("assetPath", "assetGuid")
    envelope = registry.validate_reference(
        uri, expected_type="scene_capture_preview" if is_capture else "texture_asset_preview", context_id=context_id,
        expected_identity={key: preview.get(key) for key in identity_keys},
    )
    identity = envelope.get("identity", {})
    if os.path.normcase(os.path.abspath(str(identity.get("projectRoot") or ""))) != os.path.normcase(os.path.abspath(project_path)):
        raise ValueError("Tool image belongs to a different project.")
    data = envelope.get("data", {})
    expected_schema = "vrcforge.scene_capture_preview.v1" if is_capture else "vrcforge.texture_asset_preview.v1"
    if preview.get("schema") != expected_schema or preview.get("mimeType") != "image/png" \
            or any(not preview.get(key) or data.get(key) != preview.get(key)
                   for key in identity_keys):
        raise ValueError("Tool image does not match its captured preview receipt.")
    if is_capture:
        from scene_capture_preview import read_scene_capture_preview
        return read_scene_capture_preview(envelope, include_verified_image=True)
    from texture_preview_resources import read_texture_preview
    return read_texture_preview(envelope, include_verified_image=True)


def read_knowledge_topic(resources: ExternalResources, handle, project=""):
    registry = resources.registry
    owner = resources.context.get()
    if not owner or not registry:
        raise McpResourceError("Knowledge context requires the current MCP resource session.")
    origin = registry.validate_reference(handle, expected_type="knowledge_context", context_id=owner)
    record = registry.read(origin["canonicalUri"])["structuredContent"]
    bound = record["data"].get("projectRoot")
    if project and bound and project_root_key(project) != project_root_key(bound):
        raise McpResourceError("Knowledge context belongs to a different project.")
    return record


def delivered_ranges(method, response):
    structured = response.get("structuredContent") or {}
    if method == "prompts/get":
        structured = structured.get("context") or {}
    related = structured.get("relatedContext") or {}
    if not related.get("contextId"):
        return {}, []
    pages = [{key: item[key] for key in ("name", "file", "version", "start", "end", "totalChars") if key in item}
             for item in related.get("deliveries", ()) if item.get("text")]
    if method == "prompts/get" and "promptSource" in related:
        prompt = response["structuredContent"]
        skill = prompt["skill"]
        pages.extend({**related["promptSource"], "file": path, "bodyVisible": True}
                     for path in ["SKILL.md", *(item["path"] for item in skill.get("supportFiles", ()))])
    elif structured.get("tool") == "vrcforge_read_installed_skill":
        read = structured.get("result") or {}
        text = read.get("content") if read.get("file") else read.get("instructions")
        if read.get("ok") is True and read.get("name") and isinstance(text, str) and text:
            pages.append({"name": read["name"], "file": read.get("file") or "SKILL.md",
                          "version": read.get("version"), "start": 0, "end": len(text), "totalChars": len(text)})
    return related, pages
