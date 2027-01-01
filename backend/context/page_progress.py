"""Keep the current page's controls separate from the producer's coverage."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any


INCOMPLETE_READ_FLAGS = ("hasMore", "previewTruncated", "truncated", "downscaled")
PAGE_PROGRESS_FIELDS = (
    "textOffset", "textTotalChars", "totalChars", "nextTextOffset", "offset", "returnedItems", "totalItems",
    "nextOffset", "totalCount", "remainingCount", "pageSize", "currentPage", "pageCount", "remainingPages",
    *INCOMPLETE_READ_FLAGS, "nextCursor", "nextRequest",
)


def preferred_page(pages):
    """Prefer the first incomplete page to an outer envelope reporting completion."""
    first = None
    for page in pages:
        if any(page.get(flag) is True for flag in INCOMPLETE_READ_FLAGS):
            return page
        if first is None and any(isinstance(page.get(flag), bool) for flag in INCOMPLETE_READ_FLAGS):
            first = page
    return first


def page_progress(page: Mapping[str, Any]) -> dict[str, Any]:
    progress = {key: page[key] for key in PAGE_PROGRESS_FIELDS if key in page}
    request = progress.get("nextRequest")
    if isinstance(request, Mapping):
        arguments = request.get("arguments", request)
        if isinstance(arguments, Mapping):
            for cursor, following in (("textOffset", "nextTextOffset"), ("offset", "nextOffset")):
                if type(arguments.get(cursor)) is int:
                    progress.setdefault(following, arguments[cursor])
    return progress


def source_page_extent(progress):
    """Keep source coordinates ahead of large bodies. The callable route stays in the receipt."""
    if type(progress.get("hasMore")) is not bool:
        return {}
    return {key: value for key, value in progress.items()
            if key not in {"nextRequest", "nextCursor"} and type(value) is int and value >= 0}


def published_coordinates(page):
    """Use only public navigation facts, never the contents of a continuation request."""
    if page.get("ambiguous") or type(page.get("hasMore")) is not bool:
        return {}
    return {"hasMore": page["hasMore"], **source_page_extent(page_progress(page))}


def source_completeness(result: Mapping) -> list[dict[str, object]]:
    """Carry only declared coverage facts, separately from the page being read."""
    scopes = [("", result)] + [
        ("/" + name, result[name])
        for name in ("summary", "recognitionCoverage", "coverage", "paging")
        if isinstance(result.get(name), Mapping)
    ]
    keys = ("truncated", "captureComplete", "menuTraversalComplete",
            "candidateEnumerationComplete", "generalTopologyComplete",
            "missingMatchProvesAbsence", "hasMore", "itemCount", "totalItems",
            "skipped_resource_limit", "totalDiscoveredClips", "scannedClipCount",
            "totalBindingCount", "matchedBindingCount", "returnedBindingCount",
            "returnedKeyCount", "keyDetailsOmitted", "allSelectedDetailsReturned",
            "clipOffset", "bindingOffset", "nextBindingOffset", "nextClipOffset")
    nullable_offsets = ("nextBindingOffset", "nextClipOffset")
    return [{"jsonPointer": pointer, "facts": facts}
            for pointer, fields in scopes
            if (facts := source_page_extent(page_progress(fields)) | {
                key: fields[key] for key in keys if type(fields.get(key)) in (bool, int)
                or (key in nullable_offsets and key in fields and fields[key] is None)})]
