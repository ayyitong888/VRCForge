"""Runtime turn display."""

from __future__ import annotations

from typing import Any


from agent_runtime_event_projection import RUNTIME_TURN_EVENT_SCHEMA
from backend.sessions import history
from chat_display_projection import project_response, run_owner


def _desktop_turn(response: dict[str, Any]) -> dict[str, Any]:
    projected = project_response(response)
    if response.get("schema") == RUNTIME_TURN_EVENT_SCHEMA:
        if len(run_owner(response)) == 3 and projected.get("timelineTruncated"):
            projected["displayTurn"] = True
        return projected
    if projected == response:
        return response
    if len(owner := run_owner(response)) == 3:
        projected["displayTurn"] = True
        keys = [list(history._chat_recovery_key(row)) for row in history._chat_recovery_entries({"response": response})]
        if keys:
            projected["contextCompaction"]["recoveryTurn"] = {**owner, "recoveryKeys": keys}
    return projected
