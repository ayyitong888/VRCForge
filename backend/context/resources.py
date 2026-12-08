from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from backend.external.resource_contract import McpResourceError
from execution_target import project_root_key

if TYPE_CHECKING:
    from backend.external.resources import ExternalResources


def read_native_tool_image_resource(
    resources: ExternalResources, preview: Mapping[str, object], project_path: str,
) -> dict[str, Any]:
    """Read only the exact current-session source preview returned by a Tool."""
    context_id = resources.context.get()
    registry = resources.registry
    if not context_id or registry is None or not project_path or not Path(project_path).is_absolute():
        raise ValueError("Tool image requires the current authenticated project session.")
    uri = preview.get("resourceUri")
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
