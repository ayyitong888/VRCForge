from __future__ import annotations

from copy import deepcopy
from typing import Any

from backend.common.values import McpResult, ensure_dict, summarize_text
from credential_redaction import redact_credential_text, redact_persistence_text
from diagnostic_privacy import _is_secret_key


def summarize_params(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {str(key): summarize_value(key, item) for key, item in value.items()}
    return {"value": summarize_value("value", value)}


def summarize_value(key: Any, value: Any) -> Any:
    if str(key).lower() in {"controltoken", "control_token"}:
        return "<omitted>"
    if isinstance(value, dict):
        return {"type": "object", "keys": sorted(str(item) for item in value.keys())[:20], "keyCount": len(value)}
    if isinstance(value, list):
        return {"type": "list", "count": len(value)}
    if isinstance(value, str):
        if len(value) > 140:
            return value[:137] + "..."
        return value
    return value


_RUNTIME_HOST_ONLY_RESULT_FIELDS = frozenset({"_generalallowedroots", "_nativereadobservation"})


def redact_sensitive(value: Any) -> Any:
    """Preserve local audit and execution values; sanitize only log exports."""
    return _redact_tool_value(value, filter_host_fields=False)


def redact_runtime_tool_result(value: Any) -> Any:
    """Keep executable data intact while omitting private host-only fields."""
    return _redact_tool_value(value, filter_host_fields=True)


def _redact_tool_value(value: Any, *, filter_host_fields: bool) -> Any:
    if isinstance(value, dict):
        result = {
            str(key): _redact_tool_value(item, filter_host_fields=filter_host_fields)
            for key, item in value.items()
            if str(key).lower() not in {"_nativereadobservation", "_nativeconversation", "_savedrulescope"}
            and not (filter_host_fields and str(key).lower() in _RUNTIME_HOST_ONLY_RESULT_FIELDS)
        }
        if value.get("targetTool") == "vrcforge_shell_execute":
            context = ensure_dict(result.get("taskContext"))
            for arguments in (ensure_dict(result.get("arguments")), ensure_dict(context.get("requestedArguments"))):
                arguments.pop("_shellOwner", None)
                environment = arguments.pop("env", None)
                if isinstance(environment, dict):
                    arguments["environmentNames"] = sorted(environment)
            ensure_dict(result.get("paramsSummary")).pop("_shellOwner", None)
        return result
    if isinstance(value, list):
        return [_redact_tool_value(item, filter_host_fields=filter_host_fields) for item in value]
    return value


_BACKGROUND_GOAL_SECRET_FIELDS = {
    "token",
    "app_token",
    "artifact_sig",
    "artifact_signature",
    "artifact_token",
    "authorization",
    "api_key",
    "apikey",
    "access_token",
    "approval_token",
    "control_token",
    "controltoken",
    "refresh_token",
    "secret",
    "user_constraints",
    "userconstraints",
    "_vrcforge_user_constraints",
}


_BACKGROUND_GOAL_PATH_FIELDS = {
    "cwd",
    "directory",
    "file",
    "path",
    "project_path",
    "project_root",
    "projectpath",
    "projectroot",
    "workspace_path",
    "workspace_root",
    "workspacepath",
    "workspaceroot",
}


def redact_background_goal_persistence(value: Any, *, depth: int = 0) -> Any:
    """Redact blocked background output before it enters durable run state."""

    if depth >= 8:
        return "<truncated>"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in list(value.items())[:64]:
            key_text = str(key)
            lowered = key_text.lower()
            if _is_secret_key(key_text) or lowered in _BACKGROUND_GOAL_SECRET_FIELDS:
                result[key_text] = "<redacted>"
            elif lowered in _BACKGROUND_GOAL_PATH_FIELDS and isinstance(item, str) and item:
                result[key_text] = "<path redacted>"
            else:
                result[key_text] = redact_background_goal_persistence(item, depth=depth + 1)
        return result
    if isinstance(value, list):
        return [redact_background_goal_persistence(item, depth=depth + 1) for item in value[:32]]
    if isinstance(value, str):
        return redact_persistence_text(summarize_text(value, 2_000))
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return summarize_text(str(value), 240)


def _bounded_dashboard_cause(kind: str, error: BaseException) -> dict[str, str]:
    return {
        "kind": kind[:80],
        "exceptionType": type(error).__name__[:80],
        "message": str(error).replace("\r", " ").replace("\n", " ").strip()[:240],
    }


def _bounded_dashboard_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _redact_dashboard_text(value[:500])
    if isinstance(value, list):
        return [_bounded_dashboard_value(item) for item in value[:20]]
    if isinstance(value, dict):
        output: dict[str, Any] = {}
        for key, item in list(value.items())[:30]:
            label = str(key)[:80]
            if any(marker in label.lower() for marker in ("secret", "token", "password", "credential", "privatekey", "api_key")):
                output["[REDACTED_FIELD]"] = "[REDACTED]"
            else:
                output[label] = _bounded_dashboard_value(item)
        return output
    return type(value).__name__[:80]


def _redact_dashboard_text(value: str) -> str:
    # Credential assignments pass through to the model face (a454051); this
    # export boundary scrubs them through the shared pattern module.
    return redact_credential_text(value)


def _safe_transport_result(result: McpResult) -> dict[str, Any]:
    return {
        "exitCode": int(result.exit_code),
        "stdout": _redact_dashboard_text(str(result.stdout or "")[:300]),
        "stderr": _redact_dashboard_text(str(result.stderr or "")[:500]),
        "payload": _bounded_dashboard_value(result.payload if isinstance(result.payload, dict) else {}),
    }


def copy_planner_value(value: object) -> object:
    """Retain local planner data; log export owns privacy redaction."""
    return deepcopy(value)
