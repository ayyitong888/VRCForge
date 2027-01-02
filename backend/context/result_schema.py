"""Bounded result pages, historical receipts and opt-in observation images."""
from backend.common.media import CAPTURE_ID
from backend.sessions.history_format import RECEIPT_ID_PATTERN

DEFAULT_RESULT_SOURCE = "result"
MAX_PAGE_ITEMS = 20


def is_scan_tool(tool: str) -> bool:
    return tool.startswith("vrcforge_scan_") or tool == "vrcforge_read_avatar_descriptor"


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
        "captureId": {"type": "string", "pattern": r"^(?:[0-9a-f]{32}:(0|[1-9][0-9]?)|" + CAPTURE_ID.pattern + ")$",
                      "description": "With receiptId and source=observation, copy one captureId from the original preview or observation index."},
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
        "source": {"type": "string", "enum": ["result", "owner_model", "observation"], "default": DEFAULT_RESULT_SOURCE,
                   "description": "Use observation for recorded views, linked assessments and previews published with the original receipt. Omit source to page the original text. Use owner_model only with the owner-validated model payload attached to this exact result reference."},
    },
}
INPUT_SCHEMA["oneOf"] = [
    {
        "required": [selector],
        "properties": {key: ({"enum": ["result", "owner_model"]} if key == "source" else {}) for key in allowed},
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
INPUT_SCHEMA["oneOf"].append({
    "required": ["receiptId", "source"],
    "properties": {"receiptId": {}, "source": {"const": "observation"}, "captureId": {}},
    "additionalProperties": False,
})
