"""Identify the original user input across runtime continuations."""
import re

_CONTINUATION_MARKER = re.compile(r":(?:approval|revision|shell|subagent|question):")
_COMPACT_PARENT_TAG = re.compile(r"~c[0-9a-f]{24}$")


def root_client_turn_id(value: str) -> str:
    """Return the part of a client turn ID retained across continuations."""
    return _COMPACT_PARENT_TAG.sub("", _CONTINUATION_MARKER.split(value, maxsplit=1)[0])


def preview_input_version(client_turn_id: str | None, turn_id: str) -> str:
    return root_client_turn_id(client_turn_id) if client_turn_id else turn_id
