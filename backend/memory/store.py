"""Accepted memory operations over the session's shared durable store."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from agent_memory_store import AgentMemoryStore, _visible_memory, stated_memory_entry
from backend.common.redaction import redact_sensitive
from backend.tools.contracts import AgentGatewayError
from memory_safety import redact_memory_text


def safe_memory_record(record: Mapping[str, Any]) -> dict[str, Any]:
    safe = dict(record)
    for key in ("text", "reason", "kind", "source"):
        if key in safe:
            safe[key] = redact_memory_text(
                safe[key], limit=2000,
                preserve_paths=key == "text" and record.get("source") == "verified_project_receipt",
            )[0]
    return safe


class AcceptedMemory:
    def __init__(self, store: AgentMemoryStore) -> None:
        self.store = store

    def create(self, params: dict[str, Any] | None, *, preferences: Mapping[str, bool]) -> dict[str, Any]:
        if not preferences["memoryEnabled"]:
            raise AgentGatewayError("Memory is disabled in Settings.", status_code=409)
        if not preferences["crossSessionEnabled"]:
            raise AgentGatewayError("Cross-conversation Memory is disabled in Settings.", status_code=409)
        try:
            values = dict(params or {})
            source = str(values.get("source") or "user").strip().casefold()
            if source not in {"user", "stated"}:
                raise ValueError("Only explicit user-stated Memory can be saved.")
            values["source"] = "stated"
            payload = self.store.create_agent_memory(values)
        except ValueError as exc:
            raise AgentGatewayError(str(exc), status_code=400) from exc
        except OSError as exc:
            raise AgentGatewayError("Memory storage is unavailable.", status_code=503) from exc
        return {**payload, "memory": redact_sensitive(safe_memory_record(payload["memory"]))}

    def delete(self, memory_id: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            payload = self.store.delete_agent_memory(memory_id, params)
        except ValueError as exc:
            raise AgentGatewayError(str(exc), status_code=400) from exc
        except KeyError as exc:
            raise AgentGatewayError(f"Memory was not found: {memory_id}", status_code=404) from exc
        except OSError as exc:
            raise AgentGatewayError("Memory storage is unavailable.", status_code=503) from exc
        return {**payload, "memory": redact_sensitive(safe_memory_record(payload["memory"]))}

    def get(self, memory_id: str, *, project_root: str | None = None) -> dict[str, Any] | None:
        record = self.store.get(memory_id)
        if record is None or not _visible_memory(record):
            return None
        if project_root is not None and (not stated_memory_entry(record)
                or not self.store.in_scope(record, self.store._normalized_project(project_root))):
            return None
        return redact_sensitive(safe_memory_record(record))

    def clear(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self.store.clear_agent_memory(params)
        except ValueError as exc:
            raise AgentGatewayError(str(exc), status_code=400) from exc
        except OSError as exc:
            raise AgentGatewayError("Memory storage is unavailable.", status_code=503) from exc

    def list(
        self, *, limit: int = 50, project_root: str = "", scope: str = "",
        text_matches: Callable[[str], bool] | None = None, default_context_only: bool = False,
    ) -> dict[str, Any]:
        def matches_visible_text(text: str) -> bool:
            return text_matches(redact_sensitive(safe_memory_record({"text": text})["text"]))

        try:
            payload = self.store.list_agent_memory(
                limit=limit,
                project_root=project_root,
                scope=scope,
                text_matches=matches_visible_text if text_matches is not None else None,
                default_context_only=default_context_only,
            )
        except (ValueError, OSError) as exc:
            raise AgentGatewayError("Memory storage is unavailable.", status_code=503) from exc
        memories = [redact_sensitive(safe_memory_record(memory)) for memory in payload["memories"]]
        return {**payload, "memories": memories, "count": len(memories)}
