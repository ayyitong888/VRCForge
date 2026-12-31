from __future__ import annotations

import json
import os
from functools import partial
from pathlib import Path
from typing import Any, Mapping

from agent_unity_path_guard import path_is_within
from backend.approval.checkpoints import CHECKPOINT_POLICY_REASON, checkpoint_target_overlaps
from backend.common.values import ensure_dict, normalize_bool
from backend.tools.contracts import AgentGatewayError
from backend.unity import scene as unity_scene
from backend.workspace import guard as workspace_guard
from general_agent_tools import (
    MAX_READ_BYTES as GENERAL_MAX_READ_BYTES,
    find_files as general_find_files,
    list_directory as general_list_directory,
    read_text_file as general_read_text_file,
    search_text as general_search_text,
    web_fetch as general_web_fetch,
    web_search as general_web_search,
)
from general_agent_write_tools import (
    GENERAL_AGENT_WRITE_TOOLS,
    apply_patch as general_apply_patch,
    delete_path as general_delete_path,
    edit_file as general_edit_file,
    general_write_manual_approval_reason,
    move_path as general_move_path,
    write_file as general_write_file,
)
from local_image_reader import (
    TOOL_DESCRIPTION as LOCAL_IMAGE_READER_DESCRIPTION,
    TOOL_NAME as LOCAL_IMAGE_READER_TOOL_NAME,
    read_local_image,
)
from pdf_document_reader import pdf_options, set_pdf_next_request


def general_params(params: object) -> dict[str, Any]:
    raw = ensure_dict(params or {})
    return {
        str(key): value
        for key, value in raw.items()
        if str(key) not in {"token", "apiKey", "secret"}
    }

def bounded_int(value: object, default: int, ceiling: int) -> int:
    try:
        return max(0, min(int(value), ceiling))
    except (TypeError, ValueError):
        return default

def general_read_continuation(result: dict[str, Any], tool: str, raw: dict[str, Any]) -> None:
    if result.get("nextOffset") is None:
        return
    # Replay only public read parameters. Authorization roots are injected
    # afresh by the caller boundary, never included in a model cursor.
    names = {"path", "projectPath", "pattern", "patterns", "modifiedSince", "query", "queries", "regex", "contextLines", "context_lines",
             "maxDepth", "max_depth", "maxCount", "max_count", "maxFileBytes", "max_file_bytes",
             "caseSensitive", "case_sensitive"}
    arguments = {key: value for key, value in raw.items() if key in names}
    for legacy, canonical in (("max_depth", "maxDepth"), ("max_count", "maxCount"),
                              ("max_file_bytes", "maxFileBytes"), ("case_sensitive", "caseSensitive"),
                              ("context_lines", "contextLines")):
        if legacy in arguments:
            arguments.setdefault(canonical, arguments.pop(legacy))
    arguments["offset"] = result["nextOffset"]
    result["nextRequest"] = {"tool": tool, "arguments": arguments}

def general_list_directory_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    allowed_roots = raw.pop("_generalAllowedRoots", [])
    result = general_list_directory(
        raw.get("path", ""),
        allowed_roots=allowed_roots if isinstance(allowed_roots, list) else [],
        max_depth=bounded_int(raw.get("maxDepth", raw.get("max_depth", 1)), 1, 8),
        max_count=bounded_int(raw.get("maxCount", raw.get("max_count", 200)), 200, 200),
        offset=raw.get("offset", 0),
    )
    general_read_continuation(result, "vrcforge_list_directory", raw)
    result["summary"] = json.dumps(
        [{key: entry[key] for key in ("name", "type", "size") if key in entry} for entry in result.get("entries", [])],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    result["notice"] = (
        "Directory listing is incomplete because the entry limit was reached. "
        "Do not infer that unlisted entries are absent; follow nextRequest for the next page."
        if result.get("truncated") else
        "Directory listing is complete within the requested depth. Do not repeat it through "
        "Shell dir/ls/Get-ChildItem; continue with find_files, search_text, or read_text_file "
        "when more evidence is needed."
    )
    return result

def general_read_text_file_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    allowed_roots = raw.pop("_generalAllowedRoots", [])
    roots_list = allowed_roots if isinstance(allowed_roots, list) else []
    raw_path_text = str(raw.get("path") or "").strip()
    if raw_path_text.casefold().endswith((".unity", ".prefab")):
        candidate_roots: list[Path] = []
        if str(raw.get("projectPath") or "").strip():
            candidate_roots.append(Path(os.path.abspath(str(raw["projectPath"]))))
        for root_item in roots_list:
            if str(root_item or "").strip():
                candidate_roots.append(Path(os.path.abspath(str(root_item))))
        if not os.path.isabs(raw_path_text) and candidate_roots:
            candidate_file = Path(os.path.abspath(candidate_roots[0] / raw_path_text))
        else:
            candidate_file = Path(os.path.abspath(raw_path_text))
        if not candidate_roots or any(path_is_within(candidate_file, root_dir) for root_dir in candidate_roots):
            for root_dir in candidate_roots:
                if not path_is_within(candidate_file, root_dir):
                    continue
                rel_asset = os.path.relpath(candidate_file, root_dir).replace("\\", "/")
                if not rel_asset.startswith("Assets/"):
                    continue
                live = unity_scene._inspect_open_unity_asset_in_memory(str(root_dir), rel_asset)
                if isinstance(live, dict) and live.get("isOpenInEditor") is True and isinstance(live.get("liveInspection"), Mapping):
                    live_text = json.dumps(dict(live["liveInspection"]), ensure_ascii=False, indent=2)
                    lines = live_text.splitlines(keepends=True)
                    s_line = raw.get("startLine")
                    e_line = raw.get("endLine")
                    if s_line is not None or e_line is not None:
                        start_idx = max(1, int(s_line or 1))
                        end_idx = min(len(lines), int(e_line if e_line is not None else len(lines)))
                        live_text = "".join(lines[start_idx - 1:end_idx])
                    return {
                        "path": str(candidate_file),
                        "assetPath": rel_asset,
                        "source": "unity_live_memory",
                        "isOpenInEditor": True,
                        "isOpenDirtyInEditor": bool(live.get("isOpenDirtyInEditor", live["liveInspection"].get("sceneDirty", False))),
                        "text": live_text,
                        "summary": live_text,
                        "status": "truncated", "truncated": True, "sourceComplete": False,
                        "next": {"action": "follow_instruction", "instruction": unity_scene.LIVE_INSPECTION_NEXT},
                        "redacted": False,
                        "liveInspection": dict(live["liveInspection"]),
                        "note": unity_scene.LIVE_INSPECTION_NOTE,
                    }
    result = general_read_text_file(
        raw.get("path", ""),
        allowed_roots=roots_list,
        max_bytes=bounded_int(raw.get("maxBytes", raw.get("max_bytes", GENERAL_MAX_READ_BYTES)), GENERAL_MAX_READ_BYTES, GENERAL_MAX_READ_BYTES),
        start_line=raw.get("startLine"),
        end_line=raw.get("endLine"),
        text_offset=raw.get("textOffset"),
        page_chars=raw.get("pageChars", 32_000),
        enable_source_paging=True,
        pdf_read=pdf_options(raw),
        max_output_chars=(
            bounded_int(raw["maxOutputChars"], 32_000, 32_000)
            if raw.get("maxOutputChars") is not None
            else None
        ),
    )
    if result.get("documentType") == "pdf":
        set_pdf_next_request(result, "vrcforge_read_text_file", raw)
        return result
    if result.get("hasMore") is True:
        arguments = {key: value for key, value in raw.items() if key in {
            "path", "projectPath", "startLine", "endLine", "maxBytes", "pageChars",
        }}
        arguments.update(textOffset=result["nextTextOffset"])
        result["nextRequest"] = {"tool": "vrcforge_read_text_file", "arguments": arguments}
    if raw_path_text.casefold().endswith((".unity", ".prefab")):
        result["note"] = unity_scene.SAVED_ASSET_TEXT_NOTE
    result["summary"] = str(result.get("text") or "")
    return result

def general_read_local_image_tool(params: object, *, publish_preview=None) -> dict[str, Any]:
    raw = general_params(params)
    allowed_roots = raw.pop("_generalAllowedRoots", [])
    preview_ctx = raw.pop("_localImagePreviewContext", None)
    result = read_local_image(
        raw,
        allowed_roots=allowed_roots if isinstance(allowed_roots, list) else [],
    )
    if (result.get("ok") is True and callable(publish_preview) and isinstance(preview_ctx, Mapping)
            and preview_ctx.get("sessionId") and preview_ctx.get("projectRoot")):
        content = result.get("content")
        first = content[0] if isinstance(content, list) and content else None
        if isinstance(first, Mapping) and first.get("mimeType") == "image/png":
            try:
                result["preview"] = publish_preview(
                    first, str(preview_ctx["projectRoot"]), str(preview_ctx["sessionId"]),
                )
                result["angle"] = str(result.get("entryPath") or result.get("sourceName") or "image")[:80]
            except (ValueError, KeyError, TypeError, OSError):
                pass
    return result

def general_find_files_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    allowed_roots = raw.pop("_generalAllowedRoots", [])
    result = general_find_files(
        raw.get("path", ""),
        allowed_roots=allowed_roots if isinstance(allowed_roots, list) else [],
        pattern=raw.get("pattern"),
        patterns=raw.get("patterns"),
        modified_since=raw.get("modifiedSince"),
        max_depth=bounded_int(raw.get("maxDepth", raw.get("max_depth", 8)), 8, 8),
        max_count=bounded_int(raw.get("maxCount", raw.get("max_count", 200)), 200, 200),
        offset=raw.get("offset", 0),
    )
    general_read_continuation(result, "vrcforge_find_files", raw)
    root = Path(str(result.get("path") or "."))
    result["summary"] = json.dumps(
        [
            str(candidate.relative_to(root)) if candidate.is_relative_to(root) else str(item.get("name") or "")
            for item in result.get("files", [])
            for candidate in [Path(str(item.get("path") or ""))]
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return result

def general_search_text_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    allowed_roots = raw.pop("_generalAllowedRoots", [])
    case_sensitive = normalize_bool(raw.get("caseSensitive", raw.get("case_sensitive")), True)
    regex = normalize_bool(raw.get("regex"), False)
    context_lines = bounded_int(raw.get("contextLines", raw.get("context_lines", 0)), 0, 10)
    result = general_search_text(
        raw.get("path", ""),
        str(raw.get("query", "")),
        allowed_roots=allowed_roots if isinstance(allowed_roots, list) else [],
        pattern=str(raw.get("pattern", "*")),
        max_depth=bounded_int(raw.get("maxDepth", raw.get("max_depth", 8)), 8, 8),
        max_count=bounded_int(raw.get("maxCount", raw.get("max_count", 200)), 200, 200),
        max_file_bytes=bounded_int(raw.get("maxFileBytes", raw.get("max_file_bytes", 1_048_576)), 1_048_576, GENERAL_MAX_READ_BYTES),
        case_sensitive=case_sensitive,
        offset=raw.get("offset", 0),
        queries=raw.get("queries"),
        regex=regex,
        context_lines=context_lines,
    )
    general_read_continuation(result, "vrcforge_search_text", raw)
    result["summary"] = json.dumps(
        [
            {
                "file": Path(str(item.get("path") or "")).name,
                "line": item.get("line"),
                "text": item.get("text"),
                **({"before": item["before"], "after": item["after"]} if "before" in item else {}),
            }
            for item in result.get("matches", [])
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return result

def general_write_guard(path: object, **_context: Any) -> bool:
    return workspace_guard.refresh_unity_project_path_guard().is_write_allowed(path)

def general_edit_file_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    return general_edit_file(
        str(raw.get("path") or ""),
        raw.get("content", ""),
        path_guard=general_write_guard,
    )

def general_write_file_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    return general_write_file(
        str(raw.get("path") or ""),
        raw.get("content", ""),
        path_guard=general_write_guard,
        overwrite=normalize_bool(raw.get("overwrite"), False),
    )

def general_delete_path_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    return general_delete_path(str(raw.get("path") or ""), path_guard=general_write_guard)

def general_move_path_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    return general_move_path(
        str(raw.get("source") or ""),
        str(raw.get("destination") or ""),
        path_guard=general_write_guard,
        overwrite=normalize_bool(raw.get("overwrite"), False),
    )

def general_apply_patch_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    return general_apply_patch(
        str(raw.get("path") or ""),
        str(raw.get("patch") or ""),
        path_guard=general_write_guard,
    )

def general_web_fetch_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    result = general_web_fetch(
        str(raw.get("url") or ""),
        timeout=float(raw.get("timeout") or 10.0),
        max_bytes=bounded_int(raw.get("maxBytes", raw.get("max_bytes", 2 * 1024 * 1024)), 2 * 1024 * 1024, 2 * 1024 * 1024),
        pdf_read=pdf_options(raw),
    )
    if result.get("documentType") == "pdf":
        set_pdf_next_request(result, "vrcforge_web_fetch", raw)
    if isinstance(result.get("text"), str):
        result["summary"] = result["text"]
    return result

def general_web_search_tool(params: object) -> dict[str, Any]:
    raw = general_params(params)
    result = general_web_search(
        str(raw.get("query") or ""),
        timeout=float(raw.get("timeout") or 10.0),
        max_results=bounded_int(raw.get("maxResults", raw.get("max_results", 5)), 5, 10),
        offset=raw.get("offset", 0),
    )
    result["summary"] = json.dumps(result.get("results") or [], ensure_ascii=False, separators=(",", ":"))
    return result


def register_general_tools(register_tool, register_write_handler, *, checkpoint_paths, publish_local_image_preview=None) -> None:
    register_tool(
        "vrcforge_list_directory",
        "when-to-use: inspect a bounded local directory tree during read-only planning. when-NOT-to-use: do not use for writes, deletion, process control, or Unity project changes. Negative example: do not call it merely to explain what directory listing means.",
        "read/debug",
        general_list_directory_tool,
        write=False,
    )
    register_tool(
        "vrcforge_read_text_file",
        "when-to-use: read an authorized UTF-8 text file or PDF as local evidence. For PDFs, startPage and maxPages select physical pages (1-based), renderScannedPages includes low-text page images, and maxBytes applies only to inline UTF-8 text. Uploaded PDF attachments have a 10 MiB limit. For UTF-8 text, the complete file is decoded and redacted before optional startLine/endLine selection (1-based, inclusive). maxBytes is the inline threshold (default and maximum 4 MiB), larger files use source pages, and maxOutputChars does not discard source text. Follow nextRequest to continue. when-NOT-to-use: do not use for other binary files, writes, secrets, or Unity project changes. Negative example: do not treat a resource-limit failure as proof of file contents.",
        "read/debug",
        general_read_text_file_tool,
        write=False,
    )
    register_tool(
        LOCAL_IMAGE_READER_TOOL_NAME,
        LOCAL_IMAGE_READER_DESCRIPTION,
        "read/debug",
        lambda params: general_read_local_image_tool(params, publish_preview=publish_local_image_preview),
        write=False,
    )
    register_tool(
        "vrcforge_find_files",
        "when-to-use: find regular files in an accessible local directory by one pattern or multiple patterns (OR), optionally filtered by modifiedSince in Unix seconds. when-NOT-to-use: do not use for writes, deletion, process control, or Unity project changes. Negative example: a filename match alone does not establish file contents.",
        "read/debug",
        general_find_files_tool,
        write=False,
    )
    register_tool(
        "vrcforge_search_text",
        "when-to-use: search bounded UTF-8 text files by literal text, optional regex, multi-keyword queries (OR), and optional contextLines during read-only planning. when-NOT-to-use: do not use for binary files, writes, secrets, or Unity project changes. Negative example: do not call it for general questions unrelated to local evidence.",
        "read/debug",
        general_search_text_tool,
        write=False,
    )
    general_write_handlers = {
        "edit_file": general_edit_file_tool,
        "write_file": general_write_file_tool,
        "delete_path": general_delete_path_tool,
        "move_path": general_move_path_tool,
        "apply_patch": general_apply_patch_tool,
    }

    def prepare_file_write(arguments, preview, *, tool):
        targets = ("source", "destination") if tool == "move_path" else ("path",)
        protected = checkpoint_paths()
        for key in targets:
            target = arguments.get(key)
            if target and checkpoint_target_overlaps(
                Path(str(target)), protected, removing=key == "source" or tool == "delete_path",
            ):
                raise AgentGatewayError(
                    CHECKPOINT_POLICY_REASON, status_code=403, cause_code="checkpoint_storage_protected",
                    operation_kind="write", tool=f"vrcforge_{tool}", mutation_started=False,
                    committed=False, commit_state="not_started",
                )
        return arguments, preview

    def execute_file_write(arguments, *, tool):
        # A pending approval may predate a user-directed archive relocation.
        prepare_file_write(arguments, None, tool=tool)
        return general_write_handlers[tool](arguments)

    for metadata in GENERAL_AGENT_WRITE_TOOLS:
        model_name = str(metadata["name"])
        internal_name = f"vrcforge_{model_name}"
        description = str(metadata["description"])
        handler = partial(execute_file_write, tool=model_name)
        register_tool(
            internal_name,
            description,
            "supervised-write",
            handler,
            write=True,
        )
        register_write_handler(
            internal_name,
            description,
            "medium",
            handler,
            request_preparer=partial(prepare_file_write, tool=model_name),
            manual_approval_resolver=(
                lambda arguments, _preview, exact_name=model_name: general_write_manual_approval_reason(
                    exact_name, arguments
                )
            ),
            approval_category=f"general-file-{model_name.replace('_', '-')}",
            allow_future_category=True,
            # Host-file operations retain approval and path guards without
            # requiring a checkpoint of an unrelated Unity project.
            pre_write_checkpoint_required=False,
        )
