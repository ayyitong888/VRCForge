"""Unity/dashboard result and artifact helpers."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from backend.common.redaction import _bounded_dashboard_value, _redact_dashboard_text
from backend.common.values import McpResult, resolve_local_path, sanitize_artifact_name
from dashboard_api_models import DashboardRequest
from vrchat_blendshape_agent import Settings, load_export_payload


# The host assigns the active runtime artifact root after data-root activation.
DASHBOARD_ARTIFACTS_DIR: Path


class UnityOperationRejected(RuntimeError):
    """A domain rejection whose original failure is returned to HTTP and tool clients."""

    def __init__(self, error: RuntimeError):
        super().__init__(str(error))
        self.error = error


def load_dashboard_export_payload(
    settings: Settings,
    request: DashboardRequest,
    *, renderer_paths: list[str] | None = None,
) -> tuple[dict[str, Any], str, bool]:
    source_mode = request.source_mode
    export_json_path: Path | None = None
    skip_export = False
    mvp_mode = False

    if source_mode == "mvp_sample":
        mvp_mode = True
    elif source_mode == "configured_export":
        skip_export = True
    elif source_mode == "custom_export":
        if not request.export_json:
            raise RuntimeError("source_mode=custom_export requires an export_json path.")
        export_json_path = resolve_local_path(request.export_json)
    elif source_mode != "unity_live_export":
        raise RuntimeError(f"Unsupported source mode: {source_mode}")

    return load_export_payload(
        settings=settings,
        export_json_path=export_json_path,
        skip_export=skip_export,
        mvp_mode=mvp_mode,
        mock_execute=request.mock_execute,
        renderer_paths=renderer_paths,
    )


def build_dashboard_artifact_path(prefix: str, avatar_path: str | None, suffix: str) -> Path:
    latest_dir = DASHBOARD_ARTIFACTS_DIR / "latest"
    latest_dir.mkdir(parents=True, exist_ok=True)
    safe_avatar = sanitize_artifact_name(str(avatar_path or "avatar"))
    return latest_dir / f"{prefix}_{safe_avatar}.{suffix.lstrip('.')}"


def write_dashboard_json_artifact(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    payload.setdefault("jsonPath", str(path))


def confirmed_atomic_rollback_failure(result: Any, facts: Mapping[str, Any] | None = None) -> bool:
    """Accept only explicit, consistent domain restoration facts; never execute recovery."""
    if not isinstance(result, Mapping):
        return False
    # The external MCP adapter may retain the Core domain result in one of
    # these known envelope locations.  Inspect only these single-hop paths;
    # never recursively search arbitrary payloads for a restoration flag.
    rollback_facts: dict[str, Any] = {}
    nested_sources: list[Mapping[str, Any]] = []
    outcome = result.get("outcome")
    if isinstance(outcome, Mapping) and isinstance(outcome.get("data"), Mapping):
        nested_sources.append(outcome["data"])
    error_details = result.get("errorDetails")
    if isinstance(error_details, Mapping):
        nested_sources.append(error_details)
    envelope = result.get("result")
    if isinstance(envelope, Mapping):
        structured = envelope.get("structuredContent")
        if isinstance(structured, Mapping) and isinstance(structured.get("data"), Mapping):
            nested_sources.append(structured["data"])
    for source in [result, *nested_sources]:
        for key in (
            "commitState", "restored", "commitStateKnown", "committed",
            "cleanupRequired", "checkpointRecoveryRequired", "requestMayHaveCommitted",
        ):
            value = source.get(key)
            if value is None:
                continue
            if key in rollback_facts and rollback_facts[key] != value:
                return False
            rollback_facts[key] = value
    proven = bool(
        rollback_facts.get("commitState") == "rolled_back"
        and rollback_facts.get("restored") is True
        and rollback_facts.get("commitStateKnown") is True
        and rollback_facts.get("committed") is False
        # Core's atomic rollback envelope omits cleanupRequired; an explicit
        # true remains a conflict, while omission is covered by restored and
        # checkpointRecoveryRequired=false.
        and rollback_facts.get("cleanupRequired") is not True
        and rollback_facts.get("checkpointRecoveryRequired") is False
        and rollback_facts.get("requestMayHaveCommitted") is not True
    )
    return proven and (facts is None or (
        (facts.get("status") == "rolled_back" or facts.get("commitState") == "rolled_back")
        and facts.get("committed") is False
        and facts.get("checkpointRecoveryRequired") is False
    ))


def checkpoint_result_cause(result: McpResult, code: str, message: str) -> dict[str, Any]:
    payload = result.payload if isinstance(result.payload, dict) else {}
    return {
        "kind": "checkpoint_core_rejection" if payload.get("isError") is True else "checkpoint_failure",
        "code": code[:120],
        "message": message[:500],
        "exitCode": int(result.exit_code),
        "stderr": _redact_dashboard_text(str(result.stderr or "")[:500]),
    }


def mcp_transport_failure_cause(result: McpResult) -> dict[str, Any]:
    payload = result.payload if isinstance(result.payload, dict) else {}
    return {
        "kind": "transport_failure",
        "exitCode": int(result.exit_code),
        "stderr": _redact_dashboard_text(str(result.stderr or "")[:500]),
        "stdout": _redact_dashboard_text(str(result.stdout or "")[:300]),
        "payload": _bounded_dashboard_value(payload),
    }
