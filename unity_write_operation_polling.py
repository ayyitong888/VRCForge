"""Interpret a receipt for one submitted write; never submit or infer a mutation."""
from __future__ import annotations

import math
from typing import Any

from unity_mcp_core_auth import UnityMcpCoreError


SCHEMA = "vrcforge.write-operation.v1"

# Receipts bind to one submission by executionId. Core re-states the tool name
# on terminal receipts; an argument digest cannot be re-derived across the
# language boundary, so submission uniqueness rests on the one-time executionId.
IN_FLIGHT_STATUSES = {"queued", "running", "unknown", "not_found", "expired"}


def write_poll_delay(hint_ms: Any) -> float:
    """Keep the ordinary half-second wait for missing or malformed hints."""
    if isinstance(hint_ms, bool):
        return 0.5
    try:
        delay = float(hint_ms) / 1000
    except (ValueError, TypeError, OverflowError):
        return 0.5
    return min(delay, 2.0) if math.isfinite(delay) and delay > 0 else 0.5


def write_operation_result(
    snapshot: Any, *, execution_id: str, tool_name: str,
    observation: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if (not isinstance(snapshot, dict) or snapshot.get("schema") != SCHEMA
            or snapshot.get("executionId") != execution_id):
        raise UnityMcpCoreError("The write-operation receipt does not match the submitted execution.")
    status = snapshot.get("status")
    if status in IN_FLIGHT_STATUSES:
        if observation is not None and snapshot.get("toolName") in (None, tool_name):
            observation["status"] = status
            error = snapshot.get("error")
            if (status == "unknown" and snapshot.get("toolName") == tool_name
                    and isinstance(error, dict) and error.get("code") == "editor_restarted"):
                observation["editorRestarted"] = True
        # In-flight or unknown means no authoritative receipt is available;
        # it never proves failure.
        return None
    if status not in {"done", "failed"}:
        raise UnityMcpCoreError("The write-operation receipt has an invalid state.")
    if snapshot.get("toolName") != tool_name:
        raise UnityMcpCoreError("The write-operation receipt does not match the submitted tool.")
    result = snapshot.get("result")
    return result if isinstance(result, dict) else None
