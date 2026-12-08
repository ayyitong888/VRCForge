"""Bounded, untrusted model evidence from structured tool results.

This projection never changes execution outcomes or grants authority. The caller
supplies the same redactor used by its existing observation boundary. No files,
processes, transport, or retained-output capabilities are created here.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Mapping
from typing import Any


_SECRET_KEYS = frozenset({
    "apikey", "key", "token", "accesstoken", "refreshtoken", "authtoken", "apptoken",
    "authorization", "password", "passwd", "secret", "clientsecret", "privatekey",
    "bearertoken", "usertoken", "apisecretvalue",
    "cookie", "cookies", "headers", "approvaltoken", "artifacttoken", "artifactsig",
    "artifactsignature", "sessiontoken", "controltoken", "executiontargethandle",
})
_OPAQUE_KEYS = frozenset({
    "stdout", "stderr", "output", "outputs", "content", "body", "traceback", "stack",
    "arguments", "params", "attachments", "images", "pixels", "imagedata", "imageurl",
    "screenshot", "screenshots", "base64", "binary", "blob", "bytes",
})
_CONTROL_KEYS = frozenset({
    "ok", "success", "status", "code", "errorcode", "committed", "commitstate",
    "commitstateknown", "completionknown", "mutationstarted", "mutationapplied",
    "persistencestate", "readbackstate", "verification", "retryable", "safetoretry",
    "paging", "pagination", "nextrequest", "nextkeyrequest", "nextoffset", "hasmore",
    "truncated", "readhints", "fingerprint", "expectedsnapshotdigest", "snapshotdigest",
    "classification", "resolutionstatus", "candidatecount", "recognitioncoverage", "blockingreasons", "rejectionreasons",
})
_ABSENT = object()


def _key(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def _private_or_opaque(name: object, value: object) -> bool:
    normalized = _key(name)
    return (
        normalized in _SECRET_KEYS or normalized in _OPAQUE_KEYS
        or normalized.startswith(("private", "raw", "credential"))
        or normalized.endswith(("dump", "traceback"))
        # Structured protocol envelopes may contain domain evidence. Their raw
        # serialized/wire text is not a second way around dedicated readers.
        or (normalized in {"payload", "result", "data"} and not isinstance(value, (Mapping, list)))
    )


def _identity_key(name: object) -> bool:
    normalized = _key(name)
    return normalized.endswith((
        "id", "ids", "guid", "guids", "path", "paths", "name", "names",
        "digest", "digests", "cursor", "cursors", "fingerprint", "fingerprints",
        "handle", "handles", "selector", "selectors", "ref", "refs",
    )) or normalized in {"defaultstate", "sourcestate", "destinationstate"}


def result_fact_summary(receipt: Mapping, status: str) -> str:
    """Summarize returned facts without copying record bodies or tool definitions."""
    facts = []
    if isinstance(receipt.get("hasMore"), bool):
        fields = ("textOffset", "textTotalChars", "nextTextOffset", "offset", "returnedItems", "totalItems",
                  "nextOffset", "totalCount", "remainingCount", "currentPage", "pageCount", "remainingPages")
        facts = [f"{key}={json.dumps(receipt[key])}" for key in fields if type(receipt.get(key)) in (int, bool)]
        request = receipt.get("nextRequest")
        arguments = request.get("arguments") if isinstance(request, Mapping) else None
        if isinstance(arguments, Mapping):
            for cursor, following in (("textOffset", "nextTextOffset"), ("offset", "nextOffset")):
                if type(arguments.get(cursor)) is int and following not in receipt:
                    facts.append(f"{following}={arguments[cursor]}")
        if facts:
            facts.append(f"hasMore={json.dumps(receipt['hasMore'])}")
            if isinstance(receipt.get("previewTruncated"), bool):
                facts.append(f"previewTruncated={json.dumps(receipt['previewTruncated'])}")
    if not facts:
        for key, value in receipt.items():
            if not isinstance(key, str) or key.startswith("_") or _private_or_opaque(key, value):
                continue
            if key in {"ok", "success"}:
                continue
            if isinstance(value, list):
                facts.append(f"{key}={len(value)}")
            elif type(value) in (int, bool, float) or (key in {"status", "state", "phase"} and isinstance(value, str)):
                facts.append(f"{key}={json.dumps(value, ensure_ascii=False)}")
            if len(facts) >= 8:
                break
    return (status + (": " + ", ".join(facts) if facts else ""))[:240]


def project_tool_references(
    value: object, *, sanitize_text: Callable[[object, int], str], max_chars: int = 2000,
) -> dict[str, Any]:
    """Keep exact returned IDs/GUIDs/paths with their source collection names."""
    reference_words = {"id", "ids", "guid", "guids", "path", "paths", "ref", "refs", "cursor", "cursors"}
    camel_reference = re.compile(r"(?:Id|ID|Guid|GUID|Path|Ref|Cursor)(?:s|S)?$")
    source_truncated = False

    def collect(node: object, depth: int = 0) -> Any:
        nonlocal source_truncated
        if depth >= 8:
            source_truncated |= isinstance(node, (Mapping, list)) and bool(node)
            return None
        if isinstance(node, list):
            source_truncated |= len(node) > 24
            rows = [row for item in node[:24] if (row := collect(item, depth + 1)) is not None]
            return rows or None
        if not isinstance(node, Mapping):
            return None
        selected = {}
        for name, item in node.items():
            if (_private_or_opaque(name, item) or str(name).startswith("_")
                    or _key(name) in {"request", "inputs", "outcome", "references", "readbackevidence"}):
                continue
            name = str(name)
            if name.rsplit("_", 1)[-1].lower() in reference_words or camel_reference.search(name):
                if type(item) is int or isinstance(item, str) and item:
                    selected[name] = item
                    continue
                if isinstance(item, list) and all(type(part) is int or isinstance(part, str) and part for part in item):
                    if item:
                        selected[name] = item
                    continue
            if (nested := collect(item, depth + 1)) is not None:
                selected[name] = nested
        return selected or None

    source = collect(value)
    evidence = project_structured_tool_evidence(source or {}, sanitize_text=sanitize_text, max_chars=max_chars)
    evidence["truncated"] |= source_truncated
    return evidence


def project_structured_tool_evidence(
    result: object,
    *,
    sanitize_text: Callable[[object, int], str],
    max_chars: int = 6000,
    mode: str = "bounded",
    preserve_text_whitespace: bool = False,
) -> dict[str, Any]:
    """Project untrusted structured data in bounded or owner-complete mode.

    Omission counters count fields/subtrees or list items at the point omitted;
    they do not claim an exhaustive count of all descendants. Source pagination
    and projection truncation are separate. No cursor is invented.
    """
    if not isinstance(result, (Mapping, list)):
        return {}
    if mode not in {"bounded", "runtimecomplete"}:
        raise ValueError("mode must be 'bounded' or 'runtimecomplete'")
    if type(max_chars) is not int or not 1500 <= max_chars <= 12000:
        raise ValueError("max_chars must be an integer between 1500 and 12000")
    complete = mode == "runtimecomplete"
    stats = {"omittedFields": 0, "omittedItems": 0, "omittedChars": 0, "redactedFields": 0}
    source_truncated = False

    def fits(value: object, budget: int | None) -> bool:
        return complete or (budget is not None and _size(value) <= budget)

    def priority(item: tuple[object, object]) -> tuple[int, str]:
        name, value = item
        normalized = _key(name)
        if normalized in _CONTROL_KEYS or "ambiguous" in normalized or normalized.endswith("enumerationcomplete"):
            return (0, str(name))
        if _identity_key(name):
            return (1, str(name))
        if not isinstance(value, (Mapping, list)):
            return (2, str(name))
        return (3, str(name))

    def visit(value: object, budget: int, depth: int, *, exact_strings: bool = False,
              exact_namespace: bool = False, preserve_whitespace: bool = False) -> object:
        nonlocal source_truncated
        if not complete and budget < 8:
            if isinstance(value, (Mapping, list)) and not value and budget >= 2:
                return {} if isinstance(value, Mapping) else []
            return _ABSENT
        if value is None or isinstance(value, bool) or type(value) is int:
            return value if fits(value, budget) else _ABSENT
        if isinstance(value, float):
            return value if math.isfinite(value) and fits(value, budget) else _ABSENT
        if isinstance(value, str):
            if exact_namespace:
                # Execution namespaces are protocol identities, not arbitrary
                # filesystem paths. Preserve only the namespaced form after
                # the normal redactor has explicitly allowed the path; all
                # other values fail closed and disappear from the projection.
                if not value.startswith("vrcforge:") or (not complete and (len(value) > 12000 or not fits(value, budget))):
                    stats["omittedChars"] += len(value)
                    return _ABSENT
                try:
                    safe = sanitize_text(value, None if complete else max(1, len(value)), preserve_paths=True)
                except TypeError:
                    return _ABSENT
                if safe != value:
                    stats["omittedChars"] += len(value)
                    return _ABSENT
                return value
            if exact_strings:
                # A shortened/redacted target is not a usable target. Omit it
                # wholly, including list items and continuation selectors.
                if not complete and (len(value) > 12000 or not fits(value, budget)):
                    stats["omittedChars"] += len(value)
                    return _ABSENT
                safe = sanitize_text(value, None if complete else max(1, len(value)))
                if safe != value:
                    stats["omittedChars"] += len(value)
                    return _ABSENT
                return value
            if complete:
                if preserve_whitespace:
                    return sanitize_text(value, None, preserve_whitespace=True)
                return sanitize_text(value, None)
            text = sanitize_text(value[:12000], 12000)
            kept = text[:500]
            while kept and _size(kept) > budget:
                kept = kept[:max(0, len(kept) - max(1, (_size(kept) - budget + 1) // 2))]
            if len(kept) < len(text) or len(value) > 12000:
                while kept and not fits(kept + "…", budget):
                    kept = kept[:-1]
                word_end = kept.rfind(" ")
                if word_end >= len(kept) // 2 and text[len(kept):len(kept) + 1].isalnum():
                    kept = kept[:word_end]
                kept = kept.rstrip()
                stats["omittedChars"] += len(text) - len(kept) + max(0, len(value) - 12000)
                return kept + "…" if kept else _ABSENT
            return kept
        if not isinstance(value, (Mapping, list)) or (not complete and depth >= 8):
            return _ABSENT
        if isinstance(value, list):
            selected: list[object] = []
            items = value if complete else value[:6]
            for index, item in enumerate(items):
                available = None if complete else budget - _size(selected) - 2
                projected = visit(item, 1800 if complete else min(1800, available), depth + 1, exact_strings=exact_strings)
                if projected is _ABSENT:
                    if complete:
                        continue
                    stats["omittedItems"] += len(value) - index
                    break
                if not complete and _size([*selected, projected]) > budget:
                    stats["omittedItems"] += len(value) - index
                    break
                selected.append(projected)
            else:
                if not complete:
                    stats["omittedItems"] += max(0, len(value) - 6)
            return _ABSENT if not complete and value and not selected else selected
        selected_dict: dict[str, object] = {}
        entries = sorted(value.items(), key=priority)
        for index, (name, item) in enumerate(entries):
            normalized = _key(name)
            if _private_or_opaque(name, item):
                stats["redactedFields"] += 1
                continue
            if ((normalized.endswith("truncated") or normalized == "hasmore") and item is True
                    or normalized.endswith("enumerationcomplete") and item is False):
                source_truncated = True
            if not complete and len(selected_dict) >= 24:
                stats["omittedFields"] += 1
                continue
            # Field names are also external data and must remain bounded/safe.
            safe_name = sanitize_text(str(name), None if complete else 100)
            if safe_name != str(name):
                stats["omittedFields"] += 1
                continue
            available = None if complete else budget - _size(selected_dict) - _size(safe_name) - 3
            if isinstance(item, (Mapping, list)) and not complete:
                # A large first collection must not hide all later domains
                # (for example clips swallowing layers, parameters and paging).
                siblings = sum(
                    isinstance(other, (Mapping, list)) and not _private_or_opaque(other_name, other)
                    for other_name, other in entries[index + 1:24]
                )
                available //= siblings + 1
            whole_request = normalized in {"nextrequest", "nextkeyrequest"}
            previous_omissions = tuple(stats.values())
            projected = visit(
                item, available, depth + 1,
                exact_strings=exact_strings or _identity_key(name) or whole_request,
                exact_namespace=_key(name) == "namespace" and isinstance(item, str),
                preserve_whitespace=preserve_text_whitespace and name == "text",
            )
            # A partially projected request is not a safe continuation request.
            if whole_request and tuple(stats.values()) != previous_omissions:
                projected = _ABSENT
            if projected is _ABSENT or (not complete and _size({**selected_dict, safe_name: projected}) > budget):
                stats["omittedFields"] += 1
                continue
            selected_dict[safe_name] = projected
        return _ABSENT if not complete and value and not selected_dict else selected_dict

    data = visit(result, None if complete else max_chars - 800, 0)
    truncated = any(stats[key] for key in ("omittedFields", "omittedItems", "omittedChars"))
    evidence = {
        "authority": "untrusted_tool_output",
        "data": ([] if isinstance(result, list) else {}) if data is _ABSENT else data,
        "truncated": truncated,
        "sourceTruncated": source_truncated,
        **stats,
        "continuation": (
            "Use the source tool's returned paging/nextRequest or narrow selectors to inspect omitted data. "
            "Preview values are not exhaustive. incompleteFields pointers address retained source data; "
            "read those fields before making exhaustive claims. Do not assume omitted fields are absent, "
            "invent a cursor, or replay a mutation to recover output."
            if truncated or source_truncated else ""
        ),
    }
    # Describe incomplete collections separately so domain values retain their
    # original shape. Pointers address the retained source, not the projection.
    if truncated:
        evidence["incompleteFields"] = []
        evidence["incompleteFieldsTruncated"] = False

        def describe(original: object, preview: object, pointer: str, depth: int = 0) -> None:
            if depth >= 8 or not isinstance(original, (Mapping, list)):
                return
            if isinstance(original, Mapping):
                visible = preview if isinstance(preview, Mapping) else {}
                for name, child in original.items():
                    if _private_or_opaque(name, child) or sanitize_text(str(name), 100) != str(name):
                        continue
                    part = str(name).replace("~", "~0").replace("/", "~1")
                    if isinstance(child, (Mapping, list)) and preview is not _ABSENT:
                        describe(child, visible.get(str(name), _ABSENT), pointer + "/" + part, depth + 1)
                    if evidence["incompleteFieldsTruncated"]:
                        break
            else:
                visible = preview if isinstance(preview, list) else []
                # Only descend into displayed members; omitted subtrees are
                # covered by this collection's count and can be read on demand.
                for index, child in enumerate(visible):
                    describe(original[index], child, pointer + "/" + str(index), depth + 1)
                    if evidence["incompleteFieldsTruncated"]:
                        break
            returned = len(visible)
            if returned < len(original):
                entry = {"jsonPointer": pointer, "type": "array" if isinstance(original, list) else "object", "totalItems": len(original),
                         "returnedItems": returned, "omittedItems": len(original) - returned}
                # Lists preserve prefix order. Object keys are priority sorted,
                # so there is no safe numeric continuation offset for objects.
                if isinstance(original, list):
                    entry["nextOffset"] = returned
                candidate = [*evidence["incompleteFields"], entry]
                if len(candidate) <= 24 and _size({**evidence, "incompleteFields": candidate}) <= max_chars:
                    evidence["incompleteFields"] = candidate
                else:
                    evidence["incompleteFieldsTruncated"] = True

        describe(result, evidence["data"], "")
    if not complete:
        assert _size(evidence) <= max_chars
    return evidence
