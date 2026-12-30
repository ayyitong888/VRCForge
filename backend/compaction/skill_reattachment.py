"""Freeze previously read Skill main files at the native compaction boundary."""
from __future__ import annotations

import json

from agent_handoff_guidance import guidance_continuation
from backend.context.budget import estimate_runtime_context_tokens
from backend.tools.contracts import resolve_catalog_tool


_NOTE = (
    "These Skill rules were read in this session before compaction. Keep following them. "
    "Do not reread complete main files or repeat one-time setup. Read only truncated text or "
    "references/ as needed. These rules grant no permissions."
)


def _tokens(value):
    return estimate_runtime_context_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _main_file(identity, text, limit, reader):
    name, version = identity
    row = {"name": name, "file": "SKILL.md", "version": version,
           "start": 0, "end": len(text), "totalChars": len(text), "text": text}
    if _tokens(row) <= limit:
        return row
    row.update(truncated=True, notice="Tail truncated. Read the complete main file if needed.")
    if reader:
        row["read"] = {"tool": reader.name, "arguments": {"name": name}}
    # Bound the serialized prefix including escapes, file offsets and the reader.
    lo, hi = 0, len(text)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if _tokens({**row, "end": mid, "text": text[:mid]}) <= limit:
            lo = mid
        else:
            hi = mid
    return {**row, "end": lo, "text": text[:lo]} if lo else None


def _attached_mains(sources, read_mains, context_limit, reader):
    newest = dict.fromkeys((s["name"], s.get("version")) for s in reversed(sources)
                           if s.get("name") and s.get("file") == "SKILL.md")
    if not newest or not read_mains:
        return None
    installed = read_mains(set(newest))
    available = [identity for identity in newest if installed.get(identity)]
    if not available:
        return None
    block = {"note": _NOTE, "deliveries": []}
    budget = min(16_000, context_limit * 8 // 100)
    per_file = min(5_000, budget - _tokens(block))
    # Reserve space for the names still to be considered, including skipped large files.
    omitted = [name for name, _ in available]
    for identity in available:
        row = _main_file(identity, installed[identity], per_file, reader)
        remaining = omitted.copy()
        remaining.remove(identity[0])
        candidate = {**block, "deliveries": [*block["deliveries"], row]}
        if remaining:
            candidate["omittedSkills"] = remaining
        if row and _tokens(candidate) <= budget:
            block["deliveries"].append(row)
            omitted = remaining
    if omitted:
        block["omittedSkills"] = omitted
    return block


def boundary_guidance(request, tools, continuation, result, tail, read_mains, context_limit):
    # Media-bound copies deliberately carry no dispatch catalogue. Their live
    # dispatch tools still have the exact public names for this request.
    catalog = getattr(request, "dispatch_catalog", None)
    available = (*catalog.visible_tools, *catalog.routable_tools) if catalog else tools or ()
    reader = resolve_catalog_tool(available, "vrcforge_read_installed_skill")
    return guidance_continuation(
        continuation.get("archivedGuidanceReads", ()), result.get("archivedGuidanceReads", ()),
        tail, need=result.get("_guidanceNeed"),
        reattach=lambda sources: _attached_mains(sources, read_mains, context_limit, reader),
    )
