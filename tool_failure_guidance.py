"""The actionable part of a failed tool receipt, shared by its transports."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
import logging
from typing import Any
import warnings


logger = logging.getLogger(__name__)


class IncompleteToolReceiptWarning(UserWarning):
    """Emitted at runtime when a tool receipt is missing required guidance or has an invalid status."""


def warn_incomplete_tool_receipt(message: str) -> None:
    """Log and emit the test-enforced warning without raising at runtime."""
    logger.warning(message)
    warnings.warn(message, IncompleteToolReceiptWarning, stacklevel=2)


def instruction(text: str) -> dict:
    return {"action": "follow_instruction", "instruction": text}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def search_error(error: str, surface: str) -> dict:
    if not error.strip():
        return instruction("Report the failure without attributing a cause.")
    if surface == "http":
        return {**instruction(f"Call tools/list and search the returned catalogue using this error: {error}"),
                "method": "tools/list", "query": error}
    if surface == "stdio":
        tool, arguments = "vrcforge_list_tool_blocks", {"query": error}
    else:
        tool, arguments = "load_internal_tool_block", {"query": error, "tools": []}
    return {"action": "call_tool", "tool": tool, "arguments": arguments}


def is_catalogue_search(route: Mapping) -> bool:
    if _text(route.get("tool")) not in {"vrcforge_list_tool_blocks", "vrcforge_load_internal_tool_block", "load_internal_tool_block"}:
        return False
    args = route.get("arguments", {})
    return (isinstance(args, Mapping) and bool(_text(args.get("query")))
            and not (set(args) - {"query", "tools"}) and not args.get("tools"))


def validate_failure_guidance(
    fields: Mapping,
    *,
    error: str,
    surface: str,
    warn_if_incomplete: bool = True,
) -> dict:
    what, why, route = _text(fields.get("what")), _text(fields.get("why")), fields.get("next")
    valid = isinstance(route, Mapping) and (
        route.get("action") == "call_tool" and _text(route.get("tool"))
        and isinstance(route.get("arguments"), Mapping)
        or route.get("action") == "follow_instruction" and _text(route.get("instruction"))
    )
    missing = [key for key, value in (("what", what), ("why", why), ("next", valid)) if not value]
    if missing and warn_if_incomplete:
        warn_incomplete_tool_receipt(f"Incomplete tool failure guidance: {', '.join(missing)}")
    diagnosis = why or _text(error)
    return {
        "what": what or "Tool execution failed.",
        "why": diagnosis or "The tool did not report a cause.",
        "next": deepcopy(route) if valid else search_error(diagnosis, surface),
    }


def failure_guidance(sources: Sequence[Mapping], *, what: str, why: str,
                     default_next: Mapping | None, surface: str = "internal",
                     declared: Mapping | None = None) -> dict:
    """Validate declared receipts as-is. Raw producers contribute facts independently."""
    if declared is not None:
        fields = validate_failure_guidance(declared, error=why, surface=surface)
    else:
        keys = ("what", "why", "next")
        producers = [source for source in sources if any(key in source for key in keys)]
        if not producers:
            return validate_failure_guidance(
                {"what": what, "why": why, "next": _domain_route(sources) or default_next},
                error=why, surface=surface, warn_if_incomplete=False,
            )
        supplied = {}
        for source in producers:
            for key in keys:
                if key in source:
                    supplied.setdefault(key, source[key])
        # Only the producer can supply missing facts. A transport's generated
        # error or summary must not make an incomplete receipt look complete.
        for source in producers:
            summary = _text(source.get("summary")) or _text(source.get("errorCode")) or _text(source.get("code"))
            cause = _text(source.get("error")) or _text(source.get("message"))
            if summary:
                supplied.setdefault("what", summary)
            if cause:
                supplied.setdefault("why", cause)
        if "next" not in supplied:
            supplied["next"] = _domain_route(sources) or default_next
        fields = validate_failure_guidance(supplied, error=why, surface=surface)
    return catalogue_guidance(fields, surface)


def catalogue_guidance(fields: dict, surface: str) -> dict:
    """Project just the suggested search. Preserve tool-specific actions and the stored receipt."""
    route = fields.get("next")
    if isinstance(route, Mapping):
        if route.get("method") == "tools/list" and _text(route.get("query")):
            return {**fields, "next": search_error(route["query"], surface)}
        if is_catalogue_search(route):
            return {**fields, "next": search_error(route["arguments"]["query"], surface)}
    return fields


def _domain_route(sources: Sequence[Mapping]) -> dict | None:
    # The source may offer several independently valid calls. Expose the first
    # executable step and leave its siblings in the original receipt.
    route = None
    for source in sources:
        for key in ("recoveryToolCall", "recoveryToolCalls", "loadCalls", "nextAction", "nextActions", "recommendedAction"):
            item = source.get(key)
            if key in {"recoveryToolCalls", "loadCalls"} and isinstance(item, list) and item:
                item = item[0]
            if isinstance(item, Mapping):
                tool = _text(item.get("tool") or item.get("name"))
                if tool and isinstance(item.get("arguments"), Mapping):
                    route = {"action": "call_tool", "tool": tool, "arguments": item["arguments"]}
                    break
            if route is None:
                if isinstance(item, (list, tuple)):
                    item = " ".join(_text(part) for part in item).strip()
                if _text(item):
                    route = instruction(item)
        if route:
            break
    return route
