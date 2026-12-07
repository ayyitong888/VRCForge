"""Shared MCP resource URI, media and error contracts."""

import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit


RESOURCE_MIME_TYPE = "application/vnd.vrcforge.resource+json"
_WRITE_RECEIPT_ALIAS = re.compile(r"vrcforge://operation/[A-Za-z0-9_-]+/receipt")
WRITE_RECEIPT_READBACK_GUIDANCE = {
    "recoveryAction": "read_live_target",
    "safeToRetry": False,
    "nextAction": (
        "Use a read-only Unity tool to read the target's current state in the same project, "
        "compare it with the original request, and decide what remains. Do not resend the previous write."
    ),
}


def is_write_receipt_alias(uri: str) -> bool:
    return _WRITE_RECEIPT_ALIAS.fullmatch(uri) is not None


class McpWriteReceiptUnavailable(ValueError):
    def __init__(self) -> None:
        super().__init__(
            "The operation receipt is unavailable in the current context. A missing receipt does not "
            "establish whether the write took effect. " + WRITE_RECEIPT_READBACK_GUIDANCE["nextAction"]
        )


class McpResourceError(ValueError):
    pass


def resource_base_uri(uri: str) -> str:
    parts = urlsplit(uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    query.pop("revision", None)
    query.pop("store", None)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))


def scoped_base_uri(base_uri: str, context_id: str | None) -> str:
    """Partition current context; this is not an authentication credential."""
    if context_id is None:
        return base_uri
    if not isinstance(context_id, str) or not context_id:
        raise McpResourceError("context_id must be a non-empty string")
    parts = urlsplit(base_uri)
    query = parse_qs(parts.query, keep_blank_values=True)
    query["context"] = [context_id]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query, doseq=True), parts.fragment))
