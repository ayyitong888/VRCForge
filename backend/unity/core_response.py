"""Validation of Core transport and JSON-RPC response identity and completion."""
from __future__ import annotations

from typing import Any

from unity_mcp_core_auth import TRANSPORT_SCHEMA, UnityMcpCoreError


def _bounded_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, list):
        return [_bounded_json_value(item) for item in value[:20]]
    if isinstance(value, dict):
        return {str(key)[:80]: _bounded_json_value(item) for key, item in list(value.items())[:30]}
    return type(value).__name__[:80]


def validate_response(envelope: Any, expected_id: int, *, require_complete: bool) -> Any:
    if not isinstance(envelope, dict) or envelope.get("schema") != TRANSPORT_SCHEMA:
        raise UnityMcpCoreError("Unity MCP Core returned an invalid transport response.")
    message = envelope.get("message")
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or message.get("id") != expected_id:
        raise UnityMcpCoreError("Unity MCP Core returned an invalid JSON-RPC response.")
    if "error" in message:
        error = message.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        error_message = error.get("message") if isinstance(error, dict) else None
        data = error.get("data") if isinstance(error, dict) else None
        core_info = data.get("coreInfo") if isinstance(data, dict) else None
        summary = ""
        if isinstance(core_info, dict):
            summary = (
                f" core={str(core_info.get('coreIdentity', ''))[:100]}"
                f" version={str(core_info.get('coreVersion', ''))[:80]}"
                f" protocol={str(core_info.get('protocolRange', ''))[:120]}"
                f" instance={str(core_info.get('instanceId', ''))[:100]}"
            )
        failure = UnityMcpCoreError(
            f"Unity MCP Core rejected the request (code={code}): "
            f"{str(error_message or 'request rejected')[:240]}.{summary}"
        )
        failure.cause_code = "unity_core_jsonrpc_error"
        failure.details = {
            "kind": "json_rpc_error",
            "code": code,
            "message": str(error_message or "")[:240],
            "data": _bounded_json_value(data),
        }
        raise failure
    if "result" not in message:
        failure = UnityMcpCoreError("Unity MCP Core returned an invalid JSON-RPC response.")
        failure.cause_code = "unity_core_jsonrpc_missing_result"
        failure.details = {"kind": "invalid_json_rpc", "missing": "result"}
        raise failure
    result = message["result"]
    # Write-operation receipts are a distinct modern shape (submit-once,
    # poll-by-executionId), not tool results; recognize them explicitly.
    if require_complete and not (isinstance(result, dict) and (
            result.get("resultType") == "complete"
            or result.get("schema") == "vrcforge.write-operation.v1")):
        failure = UnityMcpCoreError("Unity MCP Core returned an incomplete modern result.")
        failure.cause_code = "unity_core_invalid_result_shape"
        failure.details = {
            "kind": "invalid_result_shape",
            "resultType": str(result.get("resultType") or "")[:80] if isinstance(result, dict) else None,
            "actualType": type(result).__name__[:80],
        }
        raise failure
    return result
