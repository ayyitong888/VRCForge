"""Paging helpers for sorted Unity audit results."""
from __future__ import annotations

from typing import Any


def audit_page(
    rows: list[dict[str, Any]], offset: int, limit: int, tool: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    offset = max(0, int(offset or 0))
    limit = min(200, max(1, int(limit or 200)))
    page = rows[offset:offset + limit]
    next_offset = offset + len(page) if offset + len(page) < len(rows) else None
    paging = {
        "total": len(rows), "offset": offset, "returned": len(page),
        "remaining": max(0, len(rows) - offset - len(page)), "nextOffset": next_offset,
        "hasMore": next_offset is not None,
    }
    if next_offset is not None:
        paging["nextRequest"] = {"tool": tool, "arguments": {"offset": next_offset, "limit": limit}}
    return page, paging


def add_audit_continuation_context(result: dict[str, Any], params: dict[str, Any]) -> None:
    paging = result.get("paging")
    if not isinstance(paging, dict) or not paging.get("hasMore"):
        return
    request = paging.get("nextRequest")
    arguments = request.get("arguments") if isinstance(request, dict) else None
    if not isinstance(arguments, dict):
        return
    for name, aliases in {
        "projectPath": ("projectPath", "project_path"),
        "avatarPath": ("avatarPath", "avatar_path"),
        "includeQuest": ("includeQuest", "include_quest"),
        "maxErrors": ("maxErrors", "max_errors"),
    }.items():
        value = next((params[key] for key in aliases if key in params), None)
        if value is not None:
            arguments[name] = value
    result.setdefault("notes", []).append(
        f"{paging['remaining']} sorted result(s) remain. Follow paging.nextRequest to continue."
    )
