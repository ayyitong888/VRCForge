"""Read bounded pages of owner-retained structured results.

Authority and borrowed steps are gateway-bound for a callback's lifetime. This
module owns no raw-result store, files, processes, transport or Unity capability.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from backend.context.receipt_lookup import archive_record, batch_member, child_selector
from backend.context.removed_checks import REMOVAL_RECEIPT_PREFIX, removed_check_page_root
from backend.tools.scan_weight_receipts import scan_weight_fields
from backend.unity.transaction_contract import public_scope
from planner_structured_tool_evidence import _identity_key, _key, _private_or_opaque, project_structured_tool_evidence

TOOL_NAME = "vrcforge_read_tool_result"
PAGE_SCHEMA = "vrcforge.tool_result_page.v1"
MAX_PAGE_CHARS = 12000
MAX_SCAN_SUMMARY_CHARS = 6000
MAX_INLINE_SCAN_CHARS = 4000
from backend.sessions.history_format import RECEIPT_ID_PATTERN
DEFAULT_PAGE_ITEMS = 6
MAX_PAGE_ITEMS = 20
_DEFAULT_RESULT_SOURCE = "result"
_VRCHAT_SYNCED_PARAMETER_LIMIT_BITS = 256
_SCAN_PAGING_FIELDS = ("paging", "pagination", "nextRequest", "nextKeyRequest",
                       "nextOffset", "hasMore", "total", "totalCount", "returned", "complete", "readHints")


class _ResultFieldUnavailable(ValueError):
    def __init__(self, pointer: str, parent_pointer: str, fields: list[tuple[str, object]]) -> None:
        super().__init__("Requested result field is unavailable")
        self.pointer = pointer
        self.parent_pointer = parent_pointer
        self.fields = fields


INPUT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "messageId": {"type": "string", "minLength": 1, "description": "Copy the exact archived messageId including any version suffix. Never construct it from a task node ID. Use textOffset to continue."},
        "executionId": {"type": "string", "minLength": 1, "description": "Read an execution receipt by its exact executionId or recoverOperations value."},
        "stepId": {"type": "string", "minLength": 1,
                   "description": "With executionId set to the batch call ID, read one child or its atomic write group."},
        "receiptId": {"type": "string", "pattern": RECEIPT_ID_PATTERN,
                      "description": "Read a tool receipt by a recoverReceipts value, a receipt evidence ID or a history match's receiptId. Use textOffset to continue."},
        "historyQuery": {"type": "string", "minLength": 1, "maxLength": 128,
                         "description": "Find literal keyword substrings in this conversation's archives and retained tool receipts. All whitespace-separated keywords must match the same record in any order. Review the excerpts, then open a receiptId for full text only if needed. Follow the page-level nextRequest for more matches."},
        "archiveId": {"type": "string", "pattern": "^[0-9a-f]{64}:(0|[1-9][0-9]{0,9})$",
                      "description": "Read a sourceDigest:recordIndex pointer from a handoff or historyQuery match. Use textOffset to start at its excerpt or continue."},
        "resultRef": {"type": "string", "pattern": "^result_[0-9a-f]{32}$",
                      "description": "Copy the exact resultRef from resultContinuation. Honor its scope and freshness; a stale owned reference pages the captured content and identifies its freshness. Never guess another session's reference."},
        "jsonPointer": {"type": "string", "maxLength": 1024, "default": "",
                        "pattern": r"^(?:/(?:[^~/]|~[01])*){0,32}$",
                        "description": "RFC6901 pointer: empty string selects root; otherwise keep the leading slash, e.g. /parameters or /layers/0/states. Escape a key's slash as ~1 and tilde as ~0. Copy exact pointers from returned rows."},
        "offset": {"type": "integer", "minimum": 0, "default": 0,
                   "description": "Zero-based item or field offset, or match offset when matchNameOrPath is set. Use nextRequest to continue."},
        "limit": {"type": "integer", "minimum": 1, "default": MAX_PAGE_ITEMS,
                  "description": "Omit to fit up to 20 items within 12000 characters. Set a smaller window when needed. Follow nextRequest when hasMore is true."},
        "textOffset": {"type": "integer", "minimum": 0,
                       "description": "Only for an exact text field with offset=0: character offset in its sanitized text, independent of item offset/limit. Copy nextRequest to retrieve remaining text."},
        "matchNameOrPath": {"type": "string", "minLength": 1, "maxLength": 1024,
                            "description": "Find an exact known name or path among direct members of the selected retained array or object. Matches public name/path fields, object keys or string entries. Returns original JSON pointers and pages only the matches. Omit to browse all members. Does not search outside the retained collection."},
        "source": {"type": "string", "enum": ["result", "owner_model"], "default": _DEFAULT_RESULT_SOURCE,
                   "description": "Use owner_model only with the owner-validated model payload attached to this exact result reference."},
    },
}
INPUT_SCHEMA["oneOf"] = [
    {
        "required": [selector],
        "properties": {key: {} for key in allowed},
        "additionalProperties": False,
    }
    for selector, allowed in (
        ("resultRef", ("resultRef", "source", "jsonPointer", "offset", "limit", "textOffset", "matchNameOrPath")),
        ("messageId", ("messageId", "textOffset")),
        ("executionId", ("executionId", "stepId", "textOffset")),
        ("receiptId", ("receiptId", "textOffset")),
        ("historyQuery", ("historyQuery", "offset")),
        ("archiveId", ("archiveId", "textOffset")),
    )
]


@dataclass(frozen=True)
class RetainedResultPosition:
    result_ref: str
    source: str
    pointer: str
    offset: int
    text_offset: int | None
    match_name_or_path: str | None

    @classmethod
    def from_request(cls, arguments: Mapping[str, Any]) -> "RetainedResultPosition":
        return cls(
            arguments.get("resultRef"), arguments.get("source", _DEFAULT_RESULT_SOURCE),
            arguments.get("jsonPointer", ""), arguments.get("offset", 0),
            arguments.get("textOffset"), arguments.get("matchNameOrPath"),
        )


def retained_result_position(arguments: Any) -> RetainedResultPosition | None:
    """Identify a retained page even when unrelated arguments need correction."""
    if not isinstance(arguments, Mapping):
        return None
    position = RetainedResultPosition.from_request(arguments)
    ref, source, pointer = position.result_ref, position.source, position.pointer
    offset, text_offset, match = position.offset, position.text_offset, position.match_name_or_path
    if (not isinstance(ref, str) or not ref
            or source not in (_DEFAULT_RESULT_SOURCE, "owner_model")
            or not isinstance(pointer, str) or len(pointer) > 1024
            or re.fullmatch(INPUT_SCHEMA["properties"]["jsonPointer"]["pattern"], pointer) is None
            or type(offset) is not int or offset < 0
            or ("textOffset" in arguments and (type(text_offset) is not int or text_offset < 0 or offset != 0))
            or ("matchNameOrPath" in arguments and (not isinstance(match, str) or not 1 <= len(match) <= 1024
                                                    or text_offset is not None))):
        return None
    return position


# Existing owner-validated channels must not gain a generic raw-result escape.
_RESTRICTED = frozenset({
    TOOL_NAME, "vrcforge_list_internal_tool_blocks", "vrcforge_load_internal_tool_block",
    "vrcforge_unload_internal_tool_block", "vrcforge_get_compile_errors", "vrcforge_read_recent_logs",
    "vrcforge_agent_desktop_action", "vrcforge_capture_screenshot", "vrcforge_capture_multi_view", "vrcforge_capture_multi_screenshot",
    "vrcforge_vision_audit", "vrcforge_vision_audit_multi", "vrcforge_read_text_file",
    "vrcforge_search_text", "vrcforge_find_files", "vrcforge_list_directory",
    "vrcforge_web_fetch", "vrcforge_web_search", "shell", "unity_shell",
    "vrcforge_execute_shell", "vrcforge_shell_process", "vrcforge_list_memory", "vrcforge_read_memory",
    "vrcforge_remember_memory", "vrcforge_delete_memory", "vrcforge_read_installed_skill",
    "vrcforge_list_installed_skills", "vrcforge_compare_skill_versions",
})


@dataclass(frozen=True)
class DeferredModelText:
    """Turn-owned reader for an archived text field, resolved only on an authorized page request."""
    read: Callable[[], str]


@dataclass(frozen=True)
class ResultReadContext:
    session_id: str
    turn_id: str
    project_root: str
    steps: tuple[Mapping[str, Any], ...]
    snapshot_lookup: Callable[[str, str, str, str], dict[str, Any] | None] | None = None
    handoff_lookup: Callable[[str, str], dict[str, Any] | None] | None = None
    recovery_lookup: Callable[[], Iterable[Mapping[str, Any]]] | None = None
    receipt_lookup: Callable[[str | None], Iterable[Mapping[str, Any]]] | None = None
    archive_lookup: Callable[[str], Mapping[str, Any] | None] | None = None

    def archives(self) -> Iterable[Mapping[str, Any]]:
        return self.recovery_lookup() if self.recovery_lookup else ()



_CONTEXT: ContextVar[ResultReadContext | None] = ContextVar("tool_result_read_context", default=None)


@contextmanager
def bind_tool_result_context(session_id: str, turn_id: str, project_root: str,
                             steps: list[dict[str, Any]], *,
                             snapshot_lookup: Callable[[str, str, str, str], dict[str, Any] | None] | None = None,
                             handoff_lookup: Callable[[str, str], dict[str, Any] | None] | None = None,
                             recovery_lookup: Callable[[], Iterable[Mapping[str, Any]]] | None = None,
                             receipt_lookup: Callable[[str | None], Iterable[Mapping[str, Any]]] | None = None,
                             archive_lookup: Callable[[str], Mapping[str, Any] | None] | None = None) -> Iterator[None]:
    token = _CONTEXT.set(ResultReadContext(session_id, turn_id, project_root, tuple(steps),
                                           snapshot_lookup, handoff_lookup, recovery_lookup, receipt_lookup, archive_lookup))
    try:
        yield
    finally:
        _CONTEXT.reset(token)


def eligible_result(tool: str, result: object) -> bool:
    return tool not in _RESTRICTED and isinstance(result, (dict, list))


def is_scan_tool(tool: str) -> bool:
    return tool.startswith("vrcforge_scan_") or tool == "vrcforge_read_avatar_descriptor"


def _validated_scan_snapshot(step: Mapping[str, Any]) -> bool:
    snapshot = step.get("scanSnapshot")
    if not is_scan_tool(str(step.get("tool") or "")) or not isinstance(snapshot, Mapping):
        return False
    scope = snapshot.get("scanScope")
    return (snapshot.get("persisted") is True and snapshot.get("scope") == "validated_scope"
            and snapshot.get("freshness") in {"validated", "validated_on_read"} and snapshot.get("expired") is not True
            and not snapshot.get("reason") and isinstance(scope, Mapping)
            and ((scope.get("schema") == "vrcforge.scan_scope.v1" and scope.get("dependencyCoverage") == "complete")
                 or (scope.get("schema") == "vrcforge.scan_result_equivalence.v1"
                     and scope.get("validation") == "observable_result_on_read")))


def scan_result_continuation(step: Mapping[str, Any]) -> dict[str, Any]:
    """Project only the new observation; retained descriptors stay byte-exact."""
    descriptor = deepcopy(step.get("resultRead", {}))
    if isinstance(descriptor, dict) and descriptor and _validated_scan_snapshot(step):
        descriptor.update(scope="validated_scope", freshness="validated_on_read", instructions=(
            "Owned references may be read across turns. For the same target and scan parameters, read this reference "
            "before rescanning, including after Play "
            "or domain reload. The host verifies Core scope or the complete observable business result. "
            "Page replacementRef if supplied; the host already rescanned. Otherwise rescan the expired scope "
            "as needed. Use matchNameOrPath with a collection pointer for an exact known retained member. "
            "Failure to verify is not validity. Use the loaded reader name via call_tool."))
    return descriptor if isinstance(descriptor, dict) else {}


def observation_result_continuation(step: Mapping[str, Any], visible_result: object,
                                    sanitize: Callable[[object, int], str]) -> tuple[Any, dict[str, Any]]:
    """Align reader hints with delivered rows, without changing retained source pages."""
    fields = deepcopy(visible_result)
    descriptor = scan_result_continuation(step)
    request = descriptor.get("nextRequest")
    if not isinstance(request, dict) or request.get("tool") not in {TOOL_NAME, "read_tool_result"}:
        return fields, descriptor
    args = request.get("arguments")
    if (not isinstance(args, dict) or args.get("resultRef") != descriptor.get("resultRef")
            or args.get("source", "result") != "result" or args.get("textOffset") is not None
            or not isinstance(args.get("jsonPointer"), str)):
        return fields, descriptor
    pointer = args["jsonPointer"]
    suggested = None
    if not pointer:
        if args.get("offset") != 0:
            return fields, descriptor
        collections = [row for row in descriptor.get("collections", [])
                       if row["type"] == "array" and row["count"] > DEFAULT_PAGE_ITEMS]
        if len(collections) != 1:
            return fields, descriptor
        suggested = collections[0]
        pointer = suggested["jsonPointer"]
        if not pointer:
            return fields, descriptor
    following = 0
    try:
        source = select_result_field(step.get("result"), pointer, sanitize)
        visible = select_result_field(fields, pointer, sanitize)
        parent = select_result_field(step.get("result"), pointer.rsplit("/", 1)[0], sanitize)
        base = parent.get("paging", {}).get("offset", 0) if isinstance(parent, Mapping) else 0
        if isinstance(source, list) and isinstance(visible, list) and type(base) is int and base >= 0:
            # Projection may drop array members. Only an exact continuous
            # source prefix proves that the model received those positions.
            delivered = 0
            for original, observed in zip(source, visible):
                if original != observed:
                    break
                delivered += 1
            if delivered:
                following = base + delivered
    except (ValueError, PermissionError, TypeError, AttributeError):
        pass  # Missing or hidden collection: no delivered prefix, start at zero.
    replacement = deepcopy(request)
    replacement["arguments"].update(jsonPointer=pointer, offset=following)
    if suggested is not None and following >= suggested["count"]:
        descriptor.pop("nextRequest", None)
        return fields, descriptor
    descriptor["nextRequest"] = replacement

    def align(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if (key == "nextRequest" and isinstance(child, dict) and set(child) == set(request)
                        and child.get("tool") in {TOOL_NAME, "read_tool_result"}
                        and child.get("arguments") == args):
                    value[key] = deepcopy(replacement)
                else:
                    align(child)
        elif isinstance(value, list):
            for child in value:
                align(child)

    if suggested is None:
        align(fields)
    return fields, descriptor


def ndmf_merged_parameter_budget_summary(step: Mapping[str, Any]) -> dict[str, Any]:
    if step.get("tool") != "vrcforge_scan_parameters":
        return {}
    result = step.get("result")
    merged = result.get("mergedParameterUsage") if isinstance(result, Mapping) else None
    if not isinstance(merged, Mapping) or merged.get("available") is not True:
        return {}
    total = merged.get("totalBitUsage")
    if type(total) is not int or total < 0:
        return {}
    limit = _VRCHAT_SYNCED_PARAMETER_LIMIT_BITS
    over = max(0, total - limit)
    status = f"over limit by {over} bits" if over else "within limit"
    return {
        "mergedParameterBudgetSummary": f"NDMF merged synced parameters: {total} / {limit} bits ({status}).",
        "mergedParameterTotalBitUsage": total,
        "mergedParameterLimitBits": limit,
        "mergedParameterOverLimitBits": over,
        "mergedParameterOverLimit": over > 0,
    }


def scan_result_summary(step: Mapping[str, Any], sanitize: Callable[[object, int], str]) -> dict[str, Any] | None:
    """Project new owner-captured scans; never rewrite earlier native history."""
    result, snapshot = step.get("result"), step.get("scanSnapshot")
    if not isinstance(snapshot, Mapping) or not is_scan_tool(str(step.get("tool") or "")) or not eligible_result(str(step.get("tool") or ""), result):
        return None
    fields: dict[str, Any] = {}
    if isinstance(result, dict):
        for key, value in result.items():
            if isinstance(value, (dict, list)) or not _safe_key(key, value, sanitize):
                continue
            projected = project_structured_tool_evidence({key: value}, sanitize_text=sanitize, mode="runtimecomplete")["data"]
            if _size({**fields, **projected}) <= 1200:
                fields.update(projected)
    constraints, truncated = _source_constraints(result, "", sanitize)
    scope = snapshot.get("scanScope", {})
    safe_scope = project_structured_tool_evidence(scope, sanitize_text=sanitize, max_chars=1500)
    scope_preview = sanitize(json.dumps(safe_scope.get("data", {}), ensure_ascii=False, separators=(",", ":")), 800)
    model_payload = step.get("modelInformation", {}).get("payload", {})
    completeness = model_payload.get("sourceCompleteness", []) if isinstance(model_payload, Mapping) else []
    # Only the owner's bounded coverage facts belong in the summary, not its
    # retained evidence text or the first large text page.
    if _size(completeness) > 1600:
        completeness = [{"facts": {"coverageDetailsOmitted": True}}]
    summary = {**ndmf_merged_parameter_budget_summary(step), "authority": "untrusted_tool_output", "fields": fields,
            "capturedAt": snapshot.get("capturedAt"), "persisted": snapshot.get("persisted") is True,
            "scope": "validated_scope" if _validated_scan_snapshot(step) else "current_turn",
            "freshness": "validated_on_read" if _validated_scan_snapshot(step) else "unverified",
            "expired": snapshot.get("expired") is True,
            "status": "snapshot", "stale": snapshot.get("expired") is True,
            "reason": sanitize(snapshot.get("reason", ""), 160),
            "scanScopePreview": scope_preview, "detailsOmitted": True, "inlineComplete": False,
            "sourceCompleteness": completeness, "sourceConstraints": constraints,
            "sourceConstraintsTruncated": truncated,
            "interpretation": "Summary only; missing details are not evidence of absence. Page the exact reference. Paging completion is not scan completeness or freshness verification."}
    # A small complete public page needs no second read. Use the same redactor
    # and exact-selector rules as the reader; never label a partial projection
    # complete, nor confuse a complete page with an exhaustive source scan.
    if _size(result) <= MAX_INLINE_SCAN_CHARS:
        public = project_structured_tool_evidence(result, sanitize_text=sanitize, mode="runtimecomplete")
        candidate = {**summary, "fields": public["data"], "detailsOmitted": False, "inlineComplete": True,
                     "interpretation": "Complete public result page; hidden private fields are not evidence of absence. Paging completion is not scan completeness or freshness verification."}
        if not public["truncated"] and _size(candidate) <= MAX_SCAN_SUMMARY_CHARS:
            return candidate
    # Source cursors belong to the control plane. Do not force a separate
    # reader call merely to discover the authoritative next offset, and never
    # publish a shortened/partially projected continuation request.
    incomplete = False
    if isinstance(result, Mapping):
        for name in _SCAN_PAGING_FIELDS:
            if name not in result:
                continue
            raw = {name: result[name]}
            if _size(raw) > 1800:
                incomplete = True
                continue
            public = project_structured_tool_evidence(raw, sanitize_text=sanitize, mode="runtimecomplete")
            value = result[name]
            if name in {"nextRequest", "nextKeyRequest"} and isinstance(value, dict) and set(value) == {"tool", "arguments"}:
                # Only this source-owned continuation envelope can carry an
                # argument map. Project its values normally and require an
                # exact match; generic argument/output fields stay opaque.
                arguments = value["arguments"]
                tool = value["tool"]
                if isinstance(arguments, dict) and isinstance(tool, str) and sanitize(tool, 160) == tool:
                    safe_args = project_structured_tool_evidence(arguments, sanitize_text=sanitize, mode="runtimecomplete")
                    if not safe_args["truncated"] and not safe_args["redactedFields"] and safe_args["data"] == arguments:
                        public = {"data": raw, "truncated": False, "redactedFields": 0}
            candidate = {**summary, "fields": {**summary["fields"], **public["data"]}}
            if public["truncated"] or public["redactedFields"] or public["data"] != raw or _size(candidate) > MAX_SCAN_SUMMARY_CHARS - 64:
                incomplete = True
                continue
            summary = candidate
    summary["pagingControlsIncomplete"] = incomplete
    summary["fields"].update(scan_weight_fields(step, sanitize, MAX_SCAN_SUMMARY_CHARS - _size(summary) - 2))
    return summary


def result_reference(session_id: str, turn_id: str, project_root: str, step: Mapping[str, Any]) -> str:
    identity = [session_id, turn_id, project_root, step.get("index"), step.get("actionId"), step.get("tool")]
    return "result_" + hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()[:32]


def _size(value: object) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def _fit_text_page(start: int, total: int, build: Callable[[int], dict[str, Any]]) -> dict[str, Any]:
    if total - start <= MAX_PAGE_CHARS:
        complete = build(total)
        if _size(complete) <= MAX_PAGE_CHARS:
            return complete
    low, high = start, min(total, start + MAX_PAGE_CHARS)
    while low < high:
        middle = (low + high + 1) // 2
        if _size(build(middle)) <= MAX_PAGE_CHARS:
            low = middle
        else:
            high = middle - 1
    result = build(low)
    if _size(result) > MAX_PAGE_CHARS or low == start < total:
        raise ValueError("Text page metadata exceeds the page budget; select a narrower field")
    return result


def _pointer(parent: str, name: object) -> str:
    return parent + "/" + str(name).replace("~", "~0").replace("/", "~1")


def page_next_request_arguments(page: Mapping[str, Any]) -> dict[str, Any] | None:
    """Recognize the bounded reader continuation before generic log summarization.

    Only the validated reader cursor fields may bypass path shortening. Page content and
    unrelated arguments retain the existing recursive redaction behavior.
    """
    request = page.get("nextRequest")
    if (page.get("schema") != PAGE_SCHEMA or page.get("authority") != "untrusted_tool_output"
            or page.get("ok") is not True or page.get("hasMore") is not True
            or not isinstance(request, dict) or set(request) != {"tool", "arguments"}
            or request.get("tool") != TOOL_NAME):
        return None
    args = request.get("arguments")
    required = {"resultRef", "jsonPointer", "offset", "limit"}
    if (not isinstance(args, dict) or not required <= set(args)
            or set(args) - required - {"textOffset", "source", "matchNameOrPath"}
            or (position := retained_result_position(args)) is None
            or re.fullmatch(INPUT_SCHEMA["properties"]["resultRef"]["pattern"], position.result_ref) is None):
        return None
    if "matchNameOrPath" in args:
        lookup = page.get("lookup")
        if not isinstance(lookup, Mapping) or lookup.get("matchNameOrPath") != position.match_name_or_path:
            return None
    elif "lookup" in page:
        return None
    if (position.source != page.get("source", _DEFAULT_RESULT_SOURCE)
            or position.result_ref != page.get("resultRef") or position.pointer != page.get("jsonPointer")):
        return None
    offset, limit, current, count = position.offset, args.get("limit"), page.get("offset"), page.get("totalItems")
    if any(type(value) is not int for value in (limit, current, count)) or not 1 <= limit <= MAX_PAGE_ITEMS:
        return None
    if "textOffset" in args:
        start, following, total = page.get("textOffset"), args["textOffset"], page.get("textTotalChars")
        if (any(type(value) is not int for value in (start, following, total))
                or not 0 <= start < following < total or offset != 0 or current != 0 or count != 1):
            return None
        items = page.get("items")
        if (not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)
                or not isinstance(items[0].get("value"), str) or items[0].get("jsonPointer") != position.pointer
                or following != start + len(items[0]["value"])):
            return None
    elif not 0 <= current < offset < count:
        return None
    return dict(args)


def _safe_key(name: object, value: object, sanitize: Callable[[object, int], str]) -> bool:
    return isinstance(name, str) and not _private_or_opaque(name, value) and sanitize(name, 100) == name


def page_item_request_arguments(page: Mapping[str, Any], row: Mapping[str, Any]) -> dict[str, Any] | None:
    """Recognize an exact child expansion; execution still requires owner binding."""
    if (page.get("schema") != PAGE_SCHEMA or page.get("authority") != "untrusted_tool_output"
            or page.get("ok") is not True or not isinstance(page.get("items"), list)
            or row not in page["items"] or row.get("expandable") is not True
            or row.get("truncated") is not True or "value" in row
            or row.get("type") not in {"object", "array", "string"}):
        return None
    request = row.get("nextRequest")
    if (not isinstance(request, dict) or set(request) != {"tool", "arguments"}
            or request.get("tool") != TOOL_NAME or not isinstance(request.get("arguments"), dict)):
        return None
    args = request["arguments"]
    required = {"resultRef", "source", "jsonPointer", "offset", "limit"}
    if set(args) != required | ({"textOffset"} if row["type"] == "string" else set()):
        return None
    ref, source, pointer, parent = args["resultRef"], args["source"], args["jsonPointer"], page.get("jsonPointer")
    if (not isinstance(ref, str) or re.fullmatch(r"result_[0-9a-f]{32}", ref) is None
            or ref != page.get("resultRef") or source not in {"result", "owner_model"}
            or source != page.get("source", "result") or pointer != row.get("jsonPointer")):
        return None
    for path in (pointer, parent):
        if (not isinstance(path, str) or len(path) > 1024
                or re.fullmatch(INPUT_SCHEMA["properties"]["jsonPointer"]["pattern"], path) is None):
            return None
    if pointer == parent:
        if row["type"] != "string" or page.get("totalItems") != 1:
            return None
    elif not pointer.startswith(parent + "/") or "/" in pointer[len(parent) + 1:]:
        return None
    if (type(args["offset"]) is not int or args["offset"] != 0
            or type(args["limit"]) is not int or not 1 <= args["limit"] <= 20):
        return None
    if row["type"] == "string" and (type(args["textOffset"]) is not int or args["textOffset"] != 0):
        return None
    return dict(args)


def collection_manifest(value: object, sanitize: Callable[[object, int], str], parent: str = "") -> list[dict[str, Any]]:
    if isinstance(value, list):
        return [{"jsonPointer": parent, "type": "array", "count": len(value)}]
    rows: list[dict[str, Any]] = []
    if isinstance(value, dict):
        for name, child in value.items():
            if isinstance(child, (dict, list)) and _safe_key(name, child, sanitize):
                row = {"jsonPointer": _pointer(parent, name), "type": "array" if isinstance(child, list) else "object", "count": len(child)}
                if _size(rows + [row]) > 1600 or len(rows) >= 12:
                    break
                rows.append(row)
    return rows


def nested_collection_manifest(value: object, sanitize: Callable[[object, int], str],
                               collections: list[dict[str, Any]], removed_facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    compact = lambda item: json.dumps(item, ensure_ascii=False, separators=(",", ":"))
    # Pointers sit inside observation JSON and are escaped again in the provider context.
    escaped = lambda item: len(json.dumps(json.dumps(compact(item), ensure_ascii=False, separators=(",", ":")),
                                          ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    removed = compact(removed_facts).encode("utf-8")
    removed_escaped = escaped(removed_facts)
    rows, seen = [], {row.get("jsonPointer") for row in collections if isinstance(row, Mapping)}
    for parent in collections:
        if (not isinstance(parent, Mapping) or parent.get("type") != "array"
                or type(parent.get("count")) is not int or parent["count"] != 1
                or not isinstance(parent.get("jsonPointer"), str)):
            continue
        try:
            items = select_result_field(value, parent["jsonPointer"], sanitize)
        except (ValueError, PermissionError, TypeError):
            continue
        if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
            continue
        for row in collection_manifest(items[0], sanitize, _pointer(parent["jsonPointer"], "0")):
            proposed = collections + rows + [row]
            addition = rows + [row]
            if (row["type"] != "array" or row["jsonPointer"] in seen or len(proposed) > 12 or _size(proposed) > 1600
                    or len(compact(addition).encode("utf-8")) > len(removed) or escaped(addition) > removed_escaped):
                continue
            rows.append(row)
            seen.add(row["jsonPointer"])
    return collections + rows


def result_continuation(session_id: str, turn_id: str, project_root: str, step: Mapping[str, Any],
                        sanitize: Callable[[object, int], str]) -> dict[str, Any]:
    if not eligible_result(str(step.get("tool") or ""), step.get("result")):
        return {}
    ref = result_reference(session_id, turn_id, project_root, step)
    return {"resultRef": ref, "scope": "current_turn", "sourceStep": step["index"],
            "collections": collection_manifest(step["result"], sanitize),
            "nextRequest": {"tool": TOOL_NAME, "arguments": {"resultRef": ref, "jsonPointer": "", "offset": 0}},
            "instructions": "Use matchNameOrPath with a collection pointer to find an exact known retained member. Otherwise use nextRequest or copy the needed collection's jsonPointer with offset 0. Use root only for other fields. Do not rerun the tool. References expire when this turn ends."}


def model_payload_continuation(session_id: str, turn_id: str, project_root: str,
                               step: Mapping[str, Any], payload: object,
                               sanitize: Callable[[object, int], str], *,
                               authority: str = "untrusted_tool_output", result_ref: str | None = None) -> dict[str, Any]:
    """Describe an owner-validated model payload without creating another store.

    The gateway must attach this descriptor to the same step that owns ``resultRead``
    and retain the payload in that step for the lifetime of the bound ContextVar.
    This helper deliberately accepts a payload supplied by the owner only; the
    reader never accepts an arbitrary payload or field name from model arguments.
    """
    # Restricted tools keep their raw result inaccessible; an owner may still
    # publish a separately projected dict/list for model reading.
    if not isinstance(payload, (dict, list, str, DeferredModelText)):
        return {}
    ref = result_ref or result_reference(session_id, turn_id, project_root, step)
    return {"resultRef": ref, "source": "owner_model", "scope": "current_turn",
            "sourceStep": step["index"], "authority": authority,
            "collections": collection_manifest(payload, sanitize),
            "nextRequest": {"tool": TOOL_NAME, "arguments": {
                "resultRef": ref, "source": "owner_model", "jsonPointer": "", "offset": 0}},
            "instructions": "Read the owner-validated model payload by jsonPointer and offset. References expire when this turn ends."}


def retain_model_information(session_id: str, turn_id: str, project_root: str,
                             step: Mapping[str, Any], payload: object,
                             sanitize: Callable[[object, int], str], *,
                             authority: str = "untrusted_tool_output", result_ref: str | None = None,
                             brief_read: bool = False) -> dict[str, Any]:
    """Return the step attachments for an owner-approved model payload.

    The caller owns the authorization decision. This function only packages the
    payload into the existing step lifetime; it creates no store or transport.
    The gateway should merge the returned mapping into both step and loop_state.
    """
    if not authority or not isinstance(payload, (dict, list, str, DeferredModelText)):
        return {}
    descriptor = model_payload_continuation(session_id, turn_id, project_root, step, payload, sanitize,
                                             authority=authority, result_ref=result_ref)
    model_information = {"authority": authority, "retainedBy": "agent_tool_result_reader", "payload": payload}
    if isinstance(payload, DeferredModelText):
        return {"modelInformation": model_information, "modelInformationRead": descriptor}
    # The owner already holds this step. Only a later reader request needs to
    # look up the step by its turn-scoped reference.
    if not session_id or not turn_id:
        raise PermissionError("Result reads require the owning active runtime turn")
    probe_step = {**dict(step), "modelInformation": model_information,
                  "modelInformationRead": descriptor}
    pointer = "/text" if isinstance(payload, dict) and isinstance(payload.get("text"), str) else ""
    request = {"resultRef": descriptor["resultRef"], "source": "owner_model",
               "jsonPointer": pointer, "offset": 0, "limit": 6}
    first_page = _retained_page(probe_step, request, RetainedResultPosition.from_request(request),
                                sanitize, stale={}, host_verification=None, brief_read=brief_read)
    return {"modelInformation": model_information,
            "modelInformationRead": {**descriptor, "page": first_page}}


def _unavailable_field_page(
    error: _ResultFieldUnavailable,
    *,
    result_ref: str,
    source: str,
    step: Mapping[str, Any],
    sanitize: Callable[[object, int], str],
) -> dict[str, Any]:
    fields: list[dict[str, Any]] = []
    for name, value in error.fields:
        if not _safe_key(name, value, sanitize):
            continue
        pointer = _pointer(error.parent_pointer, name)
        if len(pointer) > 1024:
            continue
        fields.append({"jsonPointer": pointer,
                       "type": "array" if isinstance(value, list) else "object" if isinstance(value, dict) else "value"})
        if len(fields) >= 12 or _size(fields) > 1200:
            break
    return {
        "schema": PAGE_SCHEMA,
        "ok": False,
        "status": "failed",
        "authority": "untrusted_tool_output",
        "resultRef": result_ref,
        "source": source,
        "sourceStep": step["index"],
        "sourceTool": step["tool"],
        "jsonPointer": error.pointer,
        "errorCode": "result_pointer_unavailable",
        "error": "Requested result field is unavailable",
        "what": "The requested result field could not be read.",
        "why": "The supplied JSON pointer did not resolve to a retained field.",
        "next": {"action": "call_tool", "tool": TOOL_NAME, "arguments": {
            "resultRef": result_ref, "source": source, "jsonPointer": error.parent_pointer, "offset": 0}},
        "availableFields": fields,
        "interpretation": "Choose one of the bounded availableFields pointers and retry the same resultRef. No result values were returned.",
    }


def select_result_field(root: object, pointer: str, sanitize: Callable[[object, int], str]) -> object:
    if not isinstance(pointer, str) or len(pointer) > 1024 or (pointer and not pointer.startswith("/")):
        raise ValueError("jsonPointer must be a bounded RFC6901 pointer")
    parts = pointer.split("/")[1:] if pointer else []
    if len(parts) > 32:
        raise ValueError("jsonPointer is too deep")
    value = root
    for depth, part in enumerate(parts):
        if re.search(r"~(?![01])", part):
            raise ValueError("Invalid JSON pointer escape")
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(value, dict):
            if key not in value:
                parent_pointer = "" if depth == 0 else "/" + "/".join(parts[:depth])
                raise _ResultFieldUnavailable(pointer, parent_pointer, list(value.items()))
            if not _safe_key(key, value[key], sanitize):
                raise PermissionError("Requested result field is unavailable")
            value = public_scope(value[key]) if key == "scope" else value[key]
        elif isinstance(value, list) and re.fullmatch(r"0|[1-9][0-9]*", key):
            index = int(key)
            if index >= len(value):
                raise ValueError("Result array index is outside its range")
            value = value[index]
        else:
            raise ValueError("JSON pointer does not resolve to a retained result field")
    return value


def _matches_name_or_path(key: object, child: object, target: str,
                          sanitize: Callable[[object, int], str]) -> bool:
    if isinstance(key, str):
        if not _safe_key(key, child, sanitize):
            return False
        if key == target:
            return True
    if isinstance(child, str):
        return child == target
    return isinstance(child, dict) and any(
        isinstance(value, str) and value == target and _key(field).endswith(("name", "path"))
        and _safe_key(field, value, sanitize)
        for field, value in child.items()
    )


def _lookup_source_controls(
    root: object, tool: str, pointer: str, sanitize: Callable[[object, int], str],
) -> dict[str, Any]:
    if not isinstance(root, dict):
        return {}
    if tool == "vrcforge_scan_avatar_items" and pointer == "/items":
        total, offset, has_more = (root.get(key) for key in ("totalCount", "offset", "hasMore"))
        if type(total) is not int or type(offset) is not int or type(has_more) is not bool:
            return {}
        controls: dict[str, Any] = {"sourceCoverage": {
            "scope": "source_page", "offset": offset, "totalItems": total, "hasMore": has_more,
        }}
        request = root.get("nextRequest")
        if has_more and isinstance(request, dict):
            next_offset = request.get("offset")
            limit = request.get("maxItems")
            avatar = request.get("avatarPath")
            if (type(next_offset) is int and offset < next_offset < total
                    and type(limit) is int and 1 <= limit <= 2000
                    and isinstance(avatar, str) and sanitize(avatar, 1024) == avatar):
                controls["sourceNextRequest"] = {"tool": tool, "arguments": {
                    "avatarPath": avatar, "offset": next_offset, "maxItems": limit,
                }}
        return controls
    if tool == "vrcforge_scan_blendshapes" and pointer in {"/blendshapes", "/unknownBlendshapes"}:
        scope = root.get("filterScope")
        if scope not in ("all", "face", "face_static", "face_unknown"):
            return {}
        arguments: dict[str, Any] = {}
        for key in ("rendererPaths", "blendshapeNames"):
            value = root.get(key)
            if (isinstance(value, list) and 1 <= len(value) <= 32
                    and all(isinstance(item, str) and item.strip() and sanitize(item, 1024) == item
                            for item in value)):
                arguments[key] = value
        controls = {"sourceCoverage": {"scope": "selected_avatar", "filterScope": scope, **arguments}}
        avatar = root.get("selectedAvatar")
        avatar_path = avatar.get("avatarPath") if isinstance(avatar, dict) else None
        if (scope != "all" and (pointer != "/unknownBlendshapes" or scope == "face_static")
                and isinstance(avatar_path, str) and avatar_path.strip() and sanitize(avatar_path, 1024) == avatar_path
                and all(key not in root or key in arguments for key in ("rendererPaths", "blendshapeNames"))):
            controls["sourceRequery"] = {"tool": tool, "arguments": {
                "avatarPath": avatar_path, "scope": "face_unknown" if pointer == "/unknownBlendshapes" else "all",
                **arguments,
            }}
        if _size(controls) <= 3000:
            return controls
    return {}


def _source_constraints(root: object, pointer: str, sanitize: Callable[[object, int], str]) -> tuple[list[dict[str, Any]], bool]:
    """Carry source uncertainty into narrow reads without traversing sibling data."""
    keys = ("classification", "resolutionStatus", "candidateCount", "analysisRequired",
            "hasAmbiguousDestinations", "candidateEnumerationComplete",
            "generalTopologyComplete", "missingMatchProvesAbsence")
    parts = pointer.split("/")[1:] if pointer else []
    rows: list[dict[str, Any]] = []
    # Most local constraints have priority. Parent scopes remain explicit; a
    # global incomplete search does not invalidate an individually proven item.
    for depth in range(len(parts), -1, -1):
        path = "/" + "/".join(parts[:depth]) if depth else ""
        value = select_result_field(root, path, sanitize)
        if not isinstance(value, dict):
            continue
        scopes = [(path, value)]
        scopes.extend((_pointer(path, name), child) for name, child in value.items()
                      if isinstance(child, dict) and _safe_key(name, child, sanitize)
                      and (name.lower().endswith("evidence") or name == "recognitionCoverage"))
        for scope, fields in scopes:
            facts = {}
            for key in keys:
                raw = fields.get(key)
                if type(raw) in (bool, int):
                    facts[key] = raw
                elif isinstance(raw, str) and len(raw) <= 100 and sanitize(raw, 100) == raw:
                    facts[key] = raw
            if not facts or any(row["jsonPointer"] == scope for row in rows):
                continue
            candidate = [*rows, {"jsonPointer": scope, "facts": facts}]
            if len(candidate) > 12 or _size(candidate) > 1600:
                return rows, True
            rows = candidate
    return rows, False


def _inline_object_fields(row: Mapping[str, Any], projected: Mapping[str, Any], *,
                          child_pointer: str, ref: str, source: str, limit: int,
                          page: Mapping[str, Any], next_collection: Mapping[str, Any]) -> dict[str, Any] | None:
    """Keep complete shallow metadata visible when an object needs expansion.

    Nested values retain their exact reader cursor.  The projection is all-or-
    nothing: if the enriched row cannot fit, callers keep the historical
    expandable skeleton instead of presenting an incomplete object value.
    """
    immediate: dict[str, Any] = {}
    children: list[dict[str, Any]] = []
    for name, value in projected.items():
        pointer = _pointer(child_pointer, name)
        if (len(pointer) > 1024 or pointer.count("/") > 32
                or re.fullmatch(INPUT_SCHEMA["properties"]["jsonPointer"]["pattern"], pointer) is None):
            return None
        if isinstance(value, (dict, list)):
            child = {"jsonPointer": pointer,
                     "type": "array" if isinstance(value, list) else "object",
                     "count": len(value),
                     "expandable": True,
                     "truncated": True,
                     "nextRequest": {"tool": TOOL_NAME, "arguments": {
                         "resultRef": ref, "source": source, "jsonPointer": pointer,
                         "offset": 0, "limit": limit}}}
            children.append(child)
        else:
            immediate[str(name)] = value
    enriched = {**dict(row), "expandable": True, "truncated": True,
                "immediateFields": immediate, "childReferences": children}
    enriched.pop("value", None)
    candidate = {**dict(page), "items": [enriched], "returnedItems": 1,
                 "nextRequest": dict(next_collection)}
    return enriched if _size(candidate) <= MAX_PAGE_CHARS else None


def _archive_rows(archives: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    seen = set()
    for archive in archives:
        digest = archive["sourceDigest"]
        if digest not in seen:
            seen.add(digest)
            for index, entry in enumerate(archive["sourceEntries"]):
                yield {**entry, "archiveId": f"{digest}:{index}"}


def _transaction_receipt_rows(archives: Iterable[Mapping[str, Any]]) -> Iterator[dict[str, Any]]:
    from agent_handoff_operations import _archived_messages

    for message in _archived_messages({"compactionRecovery": archives}):
        if isinstance(message, Mapping) and message.get("role") == "tool":
            identity, content = message.get("tool_call_id"), message.get("content")
            if (isinstance(identity, str) and re.fullmatch(RECEIPT_ID_PATTERN, identity)
                    and isinstance(content, str) and content):
                yield {"receiptId": identity, "role": "tool", "text": content}


def _search_history(archives: Callable[[], Iterable[Mapping[str, Any]]], receipts: Iterable[Mapping[str, Any]],
                    query: str, offset: int) -> dict[str, Any]:
    phrase = re.compile(re.escape(query.strip()), re.IGNORECASE)
    keywords = [re.compile(re.escape(word), re.IGNORECASE)
                for word in sorted(set(query.split()), key=lambda word: (-len(word), word))]

    def excerpt_match(text):
        if match := phrase.search(text):
            return match
        # The longest keyword is usually the most useful anchor for a short excerpt.
        matches = [keyword.search(text) for keyword in keywords]
        return matches[0] if all(matches) else None

    page = {"schema": PAGE_SCHEMA, "ok": True, "authority": "historical_context_data", "items": [],
            "offset": offset, "hasMore": False}
    def rows():
        yield from (row for row in _archive_rows(archives()) if "receiptId" in row)
        yield from _transaction_receipt_rows(archives())
        yield from receipts
        yield from (row for row in _archive_rows(archives()) if "receiptId" not in row)

    seen_receipts = set()
    skipped = 0
    for entry in rows():
        receipt_id = entry.get("receiptId")
        if receipt_id in seen_receipts or (match := excerpt_match(entry["text"])) is None:
            continue
        if receipt_id:
            seen_receipts.add(receipt_id)
        if skipped < offset:
            skipped += 1
            continue
        if len(page["items"]) == DEFAULT_PAGE_ITEMS:
            page.update(hasMore=True, nextRequest={"tool": TOOL_NAME, "arguments": {
                "historyQuery": query, "offset": offset + len(page["items"])}})
            return page
        start = max(0, match.start() - 64)
        ids = {key: entry[key] for key in ("archiveId", "receiptId") if key in entry}
        reader = {"receiptId": receipt_id} if receipt_id else {"archiveId": ids["archiveId"], "textOffset": start}
        page["items"].append({**ids, "role": entry["role"], "textOffset": start,
                              "excerpt": entry["text"][start:match.end() + 64],
                              "nextRequest": {"tool": TOOL_NAME, "arguments": reader}})
    if not page["items"]:
        page["readHint"] = (
            "No matches remain at this offset. Omit offset to read the first matches." if skipped else
            "No retained record in this conversation and project contains all keywords in the same record. "
            "Try fewer literal terms or open a known receiptId."
        )
    return page


def read_tool_result(params: Mapping[str, Any], *, sanitize: Callable[[object, int], str]) -> dict[str, Any]:
    context = _CONTEXT.get()
    if context is None or not context.session_id or not context.turn_id:
        raise PermissionError("Result reads require the owning active runtime turn")
    if set(params) - set(INPUT_SCHEMA["properties"]):
        raise ValueError("Result reader received unknown parameters")
    child = child_selector(params)
    if "historyQuery" in params:
        query, offset = params["historyQuery"], params.get("offset", 0)
        if (set(params) - {"historyQuery", "offset"} or not isinstance(query, str) or not query.strip()
                or len(query) > 128 or type(offset) is not int or offset < 0):
            raise ValueError("Use a historyQuery of 1 to 128 characters and an optional match offset")
        receipts = ({**row, "text": sanitize(row["text"], None)} for row in context.receipt_lookup(None)) if context.receipt_lookup else ()
        return _search_history(context.archives, receipts, query, offset)
    for key in ("messageId", "executionId", "archiveId", "receiptId"):
        if key not in params:
            continue
        identity, offset = params[key], params.get("textOffset", 0)
        if (not isinstance(identity, str) or not identity or set(params) - {key, "textOffset"} - child.keys()
                or type(offset) is not int or offset < 0):
            raise ValueError("Use one exact handoff ID with an optional nonnegative textOffset")
        if key == "archiveId":
            if not re.fullmatch(INPUT_SCHEMA["properties"][key]["pattern"], identity):
                raise ValueError("Use the exact sourceDigest:recordIndex archive pointer")
            record = archive_record(context, identity)
        elif key == "receiptId":
            if not re.fullmatch(RECEIPT_ID_PATTERN, identity):
                raise ValueError("Use the exact tool receipt ID")
            record = next((entry for entry in _archive_rows(context.archives()) if entry.get("receiptId") == identity), None)
            if record is None:
                record = next((entry for entry in _transaction_receipt_rows(context.archives()) if entry["receiptId"] == identity), None)
            if record is None and context.receipt_lookup:
                record = next((entry for entry in context.receipt_lookup(identity) if entry.get("receiptId") == identity), None)
                if record and not identity.startswith(REMOVAL_RECEIPT_PREFIX):
                    record = {**record, "text": sanitize(record["text"], None)}
            if record is None and context.handoff_lookup:
                execution = context.handoff_lookup("executionId", identity)
                if execution:
                    record = {"text": json.dumps(execution, ensure_ascii=False, separators=(",", ":"))}
        else:
            record = context.handoff_lookup(key, identity) if context.handoff_lookup else None
        if not record:
            raise ValueError(f"The {key} record is unavailable in this session and project. Use historyQuery to find a retained source.")
        if child:
            record = batch_member(record, identity, child["stepId"])
        content = json.dumps(record, ensure_ascii=False, separators=(",", ":")) if key == "executionId" else record.get("text")
        if not isinstance(content, str):
            raise ValueError("The handoff record has no readable content")
        page = {"schema": PAGE_SCHEMA, "ok": True, "authority": "historical_context_data", key: identity,
                **child, "textOffset": offset, "textTotalChars": len(content)}
        if child and "stepIds" in record:
            page["stepIds"] = record["stepIds"]
        if key == "messageId" and isinstance(record.get("attachments"), list):
            descriptors = []
            for attachment in record["attachments"]:
                if not isinstance(attachment, dict):
                    continue
                descriptor = {key: attachment[key] for key in (
                    "name", "type", "size", "messageId", "payloadHash", "vaultPayloadHash", "vaultKind", "truncated",
                ) if key in attachment}
                if descriptor.get("messageId"):
                    descriptor["availability"] = "retained"
                elif descriptor.get("vaultPayloadHash") or (
                    attachment.get("payloadKind") == "vault_file" and descriptor.get("payloadHash")
                ):
                    descriptor["availability"] = "vault"
                else:
                    descriptor["availability"] = "unavailable"
                descriptors.append(descriptor)
            if descriptors:
                metadata = {"attachments": descriptors}
                first = {**page, **metadata, "text": content[:1], "hasMore": True,
                         "nextRequest": {"tool": TOOL_NAME, "arguments": {key: identity, "textOffset": 1}}}
                if _size(first) > MAX_PAGE_CHARS:
                    content += "\n" + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
                    page.update(attachmentsInText=True, textTotalChars=len(content))
                elif not offset:
                    page.update(metadata)
        offset = min(offset, len(content))
        page["textOffset"] = offset

        def handoff_text_page(end: int) -> dict[str, Any]:
            more = end < len(content)
            result = {**page, "text": content[offset:end], "hasMore": more}
            if more:
                result["nextRequest"] = {"tool": TOOL_NAME, "arguments": {key: identity, **child, "textOffset": end}}
            return result

        return _fit_text_page(offset, len(content), handoff_text_page)
    position = RetainedResultPosition.from_request(params)
    source = position.source
    if source not in ("result", "owner_model"):
        raise ValueError("source must be result or owner_model")
    ref = position.result_ref
    stale = {}
    host_verification = None
    descriptor_key = "modelInformationRead" if source == "owner_model" else "resultRead"
    step = next((row for row in context.steps if isinstance(ref, str)
                 and row.get(descriptor_key, {}).get("resultRef") == ref
                 and result_reference(context.session_id, context.turn_id, context.project_root, row) == ref), None)
    if context.snapshot_lookup is not None and isinstance(ref, str):
        saved = context.snapshot_lookup(context.session_id, context.turn_id, context.project_root, ref)
        if saved is not None and saved.get("expired") is True:
            scope = project_structured_tool_evidence(
                saved.get("rescanScope", {}), sanitize_text=sanitize, max_chars=2500)
            changed = project_structured_tool_evidence(
                {"changedAssetPaths": saved.get("changedAssetPaths", [])}, sanitize_text=sanitize, max_chars=1500)
            stale = {"stale": True, "expired": True, "freshness": "unverified",
                     "reason": saved["reason"], "capturedAt": saved.get("capturedAt"),
                     "rescanScope": scope.get("data", {}), "rescanScopeTruncated": scope.get("truncated", False),
                     "changedAssetPaths": changed.get("data", {}).get("changedAssetPaths", []),
                     "changedAssetPathsTruncated": changed.get("truncated", False)}
            replacement = saved.get("replacement")
            if isinstance(replacement, dict) and isinstance(replacement.get("step"), dict):
                stale.update(replacementRef=replacement["resultRef"],
                             replacementSummary=scan_result_summary(replacement["step"], sanitize))
        if saved is not None:
            step = saved.get("step") or step
            if saved.get("verification") in ("current_turn", "core_scope", "observable_result"):
                host_verification = saved["verification"]
    if step is None or (source == "result" and not eligible_result(str(step.get("tool") or ""), step.get("result"))):
        raise PermissionError("Result reference is unavailable in this runtime turn. For an earlier observation, "
                              "open its archiveId or receiptId, or use historyQuery to locate the retained record.")
    return _retained_page(step, params, position, sanitize, stale=stale, host_verification=host_verification)


def _retained_page(step, params, position, sanitize, *, stale, host_verification, brief_read=False):
    ref, source = position.result_ref, position.source
    if source == "owner_model":
        model = step.get("modelInformation")
        if (not isinstance(model, Mapping)
                or model.get("retainedBy") != "agent_tool_result_reader"
                or not isinstance(model.get("authority"), str) or not model.get("authority")
                or not isinstance(model.get("payload"), (dict, list, str, DeferredModelText))):
            raise PermissionError("Owner-validated model payload is unavailable in this runtime turn")
        payload = model["payload"]
        root = {"text": payload.read()} if isinstance(payload, DeferredModelText) else payload
    else:
        root = removed_check_page_root(step, position.pointer)
    pointer = position.pointer
    try:
        value = select_result_field(root, pointer, sanitize)
    except _ResultFieldUnavailable as exc:
        missing = _unavailable_field_page(
            exc, result_ref=ref, source=source, step=step, sanitize=sanitize,
        )
        if (source == "owner_model" and step.get("resultRead", {}).get("resultRef") == ref
                and eligible_result(str(step.get("tool") or ""), step.get("result"))):
            try:
                select_result_field(step["result"], pointer, sanitize)
            except (ValueError, PermissionError):
                pass
            else:
                missing["next"]["arguments"] = {**params, "source": "result"}
                missing["interpretation"] = "The field is absent from the model projection but is present in the retained result. No values were read."
        return missing
    offset, requested_limit = position.offset, params.get("limit", MAX_PAGE_ITEMS)
    if type(offset) is not int or offset < 0 or type(requested_limit) is not int or requested_limit < 1:
        raise ValueError("offset must be a nonnegative integer and limit must be a positive integer")
    limit = min(requested_limit, MAX_PAGE_ITEMS)
    members = list(value.items()) if isinstance(value, dict) else list(enumerate(value)) if isinstance(value, list) else [(None, value)]
    lookup = {}
    continuation_filters = {}
    if "matchNameOrPath" in params:
        target = position.match_name_or_path
        if not isinstance(target, str) or not 1 <= len(target) <= 1024:
            raise ValueError("matchNameOrPath must be a string of 1 to 1024 characters")
        if not isinstance(value, (dict, list)) or "textOffset" in params:
            raise ValueError("matchNameOrPath requires a retained collection")
        # A redacted selector must never reveal whether the underlying value
        # is retained. Use the same exact-string redactor as the page projector.
        public = sanitize(target, None) == target
        retained_count = len(members)
        members = [
            (key, child) for key, child in members
            if public and _matches_name_or_path(key, child, target, sanitize)
            and len(_pointer(pointer, key)) <= 1024 and pointer.count("/") < 32
        ]
        lookup = {"scope": "retained_direct_members", "retainedItems": retained_count, "matchMode": "exact",
                  "interpretation": "Exact matches cover public direct members in this retained collection. For a partial name or path, browse the retained entries. Use the producing tool's source continuation or requery for data outside this page or filter."}
        if members:
            lookup["matchNameOrPath"] = target
            continuation_filters["matchNameOrPath"] = target
        elif public:
            if retained_count:
                lookup["browseRequest"] = {"tool": TOOL_NAME, "arguments": {
                    "resultRef": ref, "source": source, "jsonPointer": pointer, "offset": 0, "limit": limit,
                }}
            if source == "result":
                lookup.update(_lookup_source_controls(root, step["tool"], pointer, sanitize))
    field_name = pointer.rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
    scalar_text = isinstance(value, str)
    if scalar_text and _identity_key(field_name):
        # Identity pages are coordinates into a complete safe value, never a
        # shortened/redacted identity that could be mistaken for a real target.
        scalar_text = sanitize(value, max(1, len(value) * 4 + 100)) == value
    if "textOffset" in params and (not scalar_text or offset != 0):
        raise ValueError("textOffset requires an exact safe text field with offset=0")
    page: dict[str, Any] = {"schema": PAGE_SCHEMA, "ok": True, "authority": "untrusted_tool_output",
                           "resultRef": ref, "source": source, "sourceStep": step["index"], "sourceTool": step["tool"],
                           "jsonPointer": pointer, "offset": offset, "totalItems": len(members),
                           "items": [], "redactedFields": 0, "hasMore": False, "previewTruncated": False}
    page.update(stale)
    if limit != requested_limit:
        page.update(requestedLimit=requested_limit, effectiveLimit=limit,
                    maxPageItems=MAX_PAGE_ITEMS, limitReducedBy=requested_limit - limit)
    if lookup:
        page["lookup"] = lookup
    if source == "result" and host_verification is not None:
        page.update(freshness="captured_this_turn" if host_verification == "current_turn" else "verified_on_read",
                    verification=host_verification, verificationAuthority="host_scan_result_store", expired=False)
    if source == "owner_model" and isinstance(root, dict) and isinstance(root.get("sourceCompleteness"), list):
        # These facts were filtered by the owner before retention. They apply
        # to every page, even when the source summary is far beyond this slice.
        page["sourceCompleteness"] = root["sourceCompleteness"]
    constraints, constraints_truncated = _source_constraints(root, pointer, sanitize)
    if constraints or constraints_truncated:
        page["sourceConstraints"] = constraints
        page["sourceConstraintsTruncated"] = constraints_truncated
        page["interpretation"] = (
            "Preserve these source-scoped constraints when interpreting this page. "
            "Candidate details are not confirmed mappings when their resolution is ambiguous or unresolved. "
            "hasMore=false only completes this retained page, not source resolution or search coverage. "
            "If constraints are truncated, inspect the parent scopes before claiming resolution."
        )
    if scalar_text and offset == 0:
        # Sanitize the entire retained string before slicing: a secret must not
        # straddle chunks and escape the normal redactor. Cursors address this
        # deterministic sanitized text, not raw-source or collection offsets.
        # Owner projection is already complete and safety-filtered before it is
        # retained. Re-sanitizing serialized JSON would reinterpret escapes or
        # whitespace; raw-result reads keep the historical sanitizer.
        text = value if source == "owner_model" else sanitize(value, max(1, len(value) * 4 + 100))
        start = position.text_offset if "textOffset" in params else 0
        if type(start) is not int or start < 0:
            raise ValueError("textOffset is outside the sanitized text")

        start = min(start, len(text))

        def text_page(end: int) -> dict[str, Any]:
            more = end < len(text)
            candidate = {**page, "textOffset": start, "textTotalChars": len(text),
                         "items": [{"jsonPointer": pointer, "value": text[start:end],
                                    "truncated": more, "redactedFields": 0}],
                         "returnedItems": 1, "hasMore": more, "previewTruncated": more}
            if more:
                candidate["nextRequest"] = {"tool": TOOL_NAME, "arguments": {
                    "resultRef": ref, "source": source, "jsonPointer": pointer, "offset": 0,
                    "limit": limit, "textOffset": end}}
            return candidate

        end = min(len(text), MAX_INLINE_SCAN_CHARS) if brief_read else len(text)
        return _fit_text_page(start, end, text_page)
    cursor = offset
    for key, child in members[offset:]:
        if len(page["items"]) >= limit:
            break
        if isinstance(value, dict) and not _safe_key(key, child, sanitize):
            page["redactedFields"] += 1
            cursor += 1
            continue
        child_pointer = pointer if key is None else _pointer(pointer, key)
        # Wrapping a scalar under its original key preserves the exact-identity
        # and sensitive-value rules of the existing structured evidence channel.
        wrapper_key = str(key) if isinstance(value, dict) else pointer.rsplit("/", 1)[-1] if pointer else "value"
        evidence = project_structured_tool_evidence(
            {wrapper_key: child}, sanitize_text=sanitize, mode="runtimecomplete")
        safe = evidence["data"]
        row = {"jsonPointer": child_pointer, "truncated": False,
               "redactedFields": evidence["redactedFields"]}
        if wrapper_key in safe:
            row["value"] = safe[wrapper_key]
        if isinstance(child, (dict, list)):
            row["type"] = "object" if isinstance(child, dict) else "array"
            row["count"] = len(child)
        next_collection = {"tool": TOOL_NAME, "arguments": {
            "resultRef": ref, "source": source, "jsonPointer": pointer, "offset": cursor + 1, "limit": limit,
            **continuation_filters}}
        single = {**page, "items": [row], "returnedItems": 1, "nextRequest": next_collection}
        if _size(single) > MAX_PAGE_CHARS and "value" in row:
            # No cut preview: retain the complete value in the same owning
            # step, and return only an executable expansion into that value.
            projected = row.pop("value")
            row.update({"expandable": True, "truncated": True,
                        "type": "object" if isinstance(projected, dict) else "array" if isinstance(projected, list) else "string",
                        "nextRequest": {"tool": TOOL_NAME, "arguments": {
                            "resultRef": ref, "source": source, "jsonPointer": child_pointer,
                            "offset": 0, "limit": limit}}})
            if isinstance(projected, str):
                row["textTotalChars"] = len(projected)
                row["nextRequest"]["arguments"]["textOffset"] = 0
            if len(child_pointer) > 1024 or child_pointer.count("/") > 32:
                raise ValueError("Result expansion exceeds the existing JSON pointer bounds")
            if isinstance(projected, dict):
                enriched = _inline_object_fields(row, projected, child_pointer=child_pointer,
                                                 ref=ref, source=source, limit=limit, page=page,
                                                 next_collection=next_collection)
                if enriched is not None:
                    row = enriched
        candidate = {**page, "items": [*page["items"], row], "returnedItems": len(page["items"]) + 1,
                     "nextRequest": next_collection}
        if _size(candidate) > MAX_PAGE_CHARS:
            if not page["items"]:
                raise ValueError("Result page metadata exceeds the page budget; select a narrower field")
            break
        page["items"].append(row)
        cursor += 1
    page["hasMore"] = cursor < len(members)
    if page["hasMore"]:
        page["nextRequest"] = {"tool": TOOL_NAME, "arguments": {"resultRef": ref, "source": source, "jsonPointer": pointer,
                                                                "offset": cursor, "limit": limit, **continuation_filters}}
    page["returnedItems"] = len(page["items"])
    # hasMore covers siblings; expandable rows carry their own exact requests.
    page["previewTruncated"] = any(row["truncated"] for row in page["items"])
    assert _size(page) <= MAX_PAGE_CHARS
    return page
