"""Tool receipt resource capture and in-process material scan results."""

from __future__ import annotations

import sqlite3
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any, Callable, Mapping

from backend.external.resource_contract import McpResourceError
from credential_redaction import redact_credential_text

if TYPE_CHECKING:
    from agent_scan_result_store import ScanResultStore


class ToolResults:
    def __init__(self, scan_store: ScanResultStore) -> None:
        self.scan_store = scan_store
        # Only the exact in-process scan invocation can supply its complete index.
        self.material_capture: ContextVar[dict[str, Any] | None] = ContextVar(
            "vrcforge_material_scan_capture", default=None,
        )
        self.on_scan_invalidation: Callable[[str, str, Any], Any] | None = None

    def capture_material_scan_result(self, payload: object) -> bool | None:
        """Borrow a validated compact index into the current exact scan call."""
        capture = self.material_capture.get()
        if capture is None:
            return None
        if capture.get("tool") != "vrcforge_scan_materials" or capture.get("payload") is not None:
            return False
        if (not isinstance(payload, Mapping)
                or set(payload) != {"ok", "avatarPath", "index", "totalItems"}
                or payload.get("ok") is not True
                or not isinstance(payload.get("avatarPath"), str)
                or type(payload.get("totalItems")) is not int):
            return False
        rows = payload.get("index")
        if not isinstance(rows, list) or payload["totalItems"] != len(rows):
            return False
        allowed = {"material_id", "material_name", "renderer_path", "shader_name",
                   "material_id_ambiguous", "renderer_id_ambiguous"}
        copied_rows: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping) or not row or set(row) - allowed:
                return False
            for key, value in row.items():
                if (key in {"material_id_ambiguous", "renderer_id_ambiguous"}
                        and type(value) is not bool):
                    return False
                if key not in {"material_id_ambiguous", "renderer_id_ambiguous"} and not isinstance(value, str):
                    return False
            if not isinstance(row.get("material_id"), str) or not row.get("material_id"):
                return False
            copied_rows.append(dict(row))
        capture["payload"] = {
            "ok": True,
            "avatarPath": payload["avatarPath"],
            "index": copied_rows,
            "totalItems": len(copied_rows),
        }
        return True

    def invalidate_scan_results(self, project_root: str, reason: str) -> Any:
        name, _, phase = reason.rpartition(":")
        if phase == "starting":
            return self.scan_store.begin_mutation(project_root, name)
        if phase == "finished":
            result = self.scan_store.end_mutation(project_root, name)
        else:
            result = self.scan_store.invalidate(project_root, None, reason)
        if self.on_scan_invalidation is not None:
            self.on_scan_invalidation(project_root, name if phase == "finished" else reason, None)
        return result

    def complete_scan_mutation(
        self, project_root: str, reason: str, outcome: Any = None, marker: Any = None,
    ) -> Any:
        result = self.scan_store.end_mutation(project_root, reason, outcome=outcome, marker=marker)
        if self.on_scan_invalidation is not None:
            self.on_scan_invalidation(project_root, reason, outcome)
        return result


def capture_tool_receipt_resources(
    publish: Callable[..., Any], tool_name: str, arguments: Mapping[str, Any], result: dict[str, Any], *, source_mode: str,
) -> None:
    try:
        publish(tool_name, arguments, result, source_mode=source_mode)
    except (OSError, McpResourceError, sqlite3.Error) as exc:
        result["resources"] = {"status": "unavailable", "error": redact_credential_text(str(exc))}
