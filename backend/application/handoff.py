"""App-level conversation forks and handoff reads."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from backend.sessions import handoff
from cross_session_conversation_service import CrossSessionConversationError
from session_handoff_chat_port import ChatPortConflict


class HandoffForkConflict(RuntimeError):
    pass


def fork_conversation(
    source_chat_id: str,
    params: Mapping[str, Any],
    conversation_context: Callable[[Mapping[str, Any]], dict[str, Any]],
    fork: Callable[[Mapping[str, Any]], dict[str, Any]],
) -> dict[str, Any] | None:
    source = handoff._load_handoff_chat(source_chat_id, "")
    if not isinstance(source, Mapping):
        return None
    try:
        return fork({**params, "_trustedConversationContext": conversation_context(source)})
    except (CrossSessionConversationError, ChatPortConflict) as exc:
        raise HandoffForkConflict(str(exc)) from exc
