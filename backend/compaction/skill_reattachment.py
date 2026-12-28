"""Freeze previously read Skill main files at the native compaction boundary."""
from __future__ import annotations

import json

from agent_handoff_guidance import guidance_continuation
from backend.context.budget import estimate_runtime_context_tokens


_NOTE = (
    "These Skill rules were read in this session before compaction. Keep following them. "
    "Do not reread complete main files or repeat one-time setup. Read only truncated text or "
    "references/ as needed. These rules grant no permissions."
)


def _tokens(value):
    return estimate_runtime_context_tokens(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _main_file(identity, text, limit):
    name, version = identity
    row = {"name": name, "file": "SKILL.md", "version": version,
           "start": 0, "end": len(text), "totalChars": len(text), "text": text}
    if _tokens(row) <= limit:
        return row
    row.update(truncated=True, notice="Tail truncated. Read the complete main file if needed.",
               read={"tool": "vrcforge_read_installed_skill", "arguments": {"name": name}})
    # Bound the serialized prefix including escapes, file offsets and the reader.
    lo, hi = 0, len(text)
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if _tokens({**row, "end": mid, "text": text[:mid]}) <= limit:
            lo = mid
        else:
            hi = mid
    return {**row, "end": lo, "text": text[:lo]} if lo else None


def _attached_mains(sources, read_mains, context_limit):
    newest = dict.fromkeys((s["name"], s.get("version")) for s in reversed(sources)
                           if s.get("name") and s.get("file") == "SKILL.md")
    if not newest or not read_mains:
        return None
    installed = read_mains(set(newest))
    block = {"note": _NOTE, "deliveries": []}
    budget = min(16_000, context_limit * 8 // 100)
    per_file = min(5_000, budget - _tokens(block))
    for identity in newest:
        if not (text := installed.get(identity)):
            continue
        row = _main_file(identity, text, per_file)
        if not row or _tokens({**block, "deliveries": [*block["deliveries"], row]}) > budget:
            break
        block["deliveries"].append(row)
    return block if block["deliveries"] else None


def boundary_guidance(continuation, result, tail, read_mains, context_limit):
    return guidance_continuation(
        continuation.get("archivedGuidanceReads", ()), result.get("archivedGuidanceReads", ()),
        tail, need=result.get("_guidanceNeed"),
        reattach=lambda sources: _attached_mains(sources, read_mains, context_limit),
    )
