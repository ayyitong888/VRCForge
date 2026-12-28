"""Shared identity limits and continuation ID construction for runtime turns."""

from collections.abc import Mapping
from hashlib import sha256
import re

MAX_RUNTIME_SESSION_ID_LENGTH = 180
MAX_RUNTIME_CLIENT_TURN_ID_LENGTH = 240
_CONTINUATION_MARKER = re.compile(r":(?:approval|revision|shell|subagent|question):")
_COMPACT_PARENT_TAG = re.compile(r"~c[0-9a-f]{24}$")


def dispatch_turn_id(context: Mapping) -> str:
    """The execution that emitted a tool call, including after task resumption."""
    turn = context.get("usageParentTurnId") or context.get("turnId")
    return turn[:180] if isinstance(turn, str) else ""


def continuation_identity(source: str, context: Mapping | None) -> dict[str, str]:
    """Attach the actual dispatch owner, independent of the child's bounded id."""
    if not source:
        return {}
    identity = {"continuationSource": source}
    if context:
        turn = dispatch_turn_id(context)
        client = context.get("clientTurnId")
        if turn:
            identity["parentTurnId"] = turn
        if isinstance(client, str) and client:
            identity["parentClientTurnId"] = client[:MAX_RUNTIME_CLIENT_TURN_ID_LENGTH]
    return identity


def root_client_turn_id(value: str) -> str:
    """Return the part of a client turn ID retained across continuations."""
    return _COMPACT_PARENT_TAG.sub("", _CONTINUATION_MARKER.split(value, maxsplit=1)[0])


def continuation_client_turn_id(
    parent_id: str, kind: str, resource_id: str, *, feedback_revision: int = 0,
) -> str:
    """Keep a readable root and exact current-event suffix without losing parent identity."""
    suffix = f"{kind}:{resource_id}"
    if feedback_revision > 0:
        suffix += f":feedback:{feedback_revision}"
    if parent_id or kind == "question":
        suffix = ":" + suffix
    if len(parent_id) + len(suffix) <= MAX_RUNTIME_CLIENT_TURN_ID_LENGTH:
        return parent_id + suffix

    parent_tag = "~c" + sha256(parent_id.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    # Runtime-generated resource ids already fit. Give an oversized legacy
    # suffix its own digest so two inputs with the same visible prefix differ.
    max_suffix = MAX_RUNTIME_CLIENT_TURN_ID_LENGTH - len(parent_tag) - 1
    if len(suffix) > max_suffix:
        suffix_tag = "~e" + sha256(suffix.encode("utf-8", "surrogatepass")).hexdigest()[:24]
        suffix = suffix[:max_suffix - len(suffix_tag)] + suffix_tag
    root = root_client_turn_id(parent_id)
    root_room = MAX_RUNTIME_CLIENT_TURN_ID_LENGTH - len(parent_tag) - len(suffix)
    return root[:root_room] + parent_tag + suffix
