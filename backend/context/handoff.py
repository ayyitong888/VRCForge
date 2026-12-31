"""Keep the compacted message fixed. Deliver later changes in ordinary host observations."""
from __future__ import annotations

import json

from agent_handoff_guidance import guidance_continuation
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX, model_handoff_fields, native_runtime_observation
from backend.common.values import ensure_dict


class HandoffProjection:
    """One request's view, reconstructed from the retained history even after restart."""

    def __init__(self):
        self.delivered = {}
        self.current = {}

    def render(self, entry, *, todo_items, handoff_snapshot):
        # The archive is fixed for this compaction. New TODOs and tool receipts are not.
        snapshot = handoff_snapshot or {}
        original = model_handoff_fields(entry, handoff_snapshot={"handoffArchive": snapshot.get("handoffArchive", {})})
        if original is None:
            return None
        prefix, fields = original
        self.delivered.update(fields)
        current = fields
        if todo_items is not None or any(row.get("role") == "tool" for row in snapshot.get("messages", ())):
            _, current = model_handoff_fields(entry, todo_items=todo_items, handoff_snapshot=snapshot)
        self.current.update(current)
        return prefix + json.dumps(fields, ensure_ascii=False, separators=(",", ":"))

    def observe(self, payload):
        if "handoffUpdate" in payload:
            for key, value in payload.items():
                if value is None:
                    self.delivered.pop(key, None)
                elif key != "handoffUpdate":
                    self.delivered[key] = value
        elif isinstance(payload.get("archivedGuidanceReads"), list):
            for key in ("archivedGuidanceReads", "guidanceRecovery"):
                if key in payload:
                    self.delivered[key] = self.current[key] = payload[key]

    def update(self, messages):
        if locators := self.current.get("archivedGuidanceReads"):
            recovery = ensure_dict(self.current.pop("guidanceRecovery", None))
            source = ensure_dict(recovery.get("source"))
            need = {**source, "textOffset": ensure_dict(source.get("page")).get("textOffset"),
                    "detail": recovery.get("detail"), "neededFor": recovery.get("neededFor")} if source else None
            refreshed = guidance_continuation(locators, (), messages, need=need)
            # A legacy locator gaining an empty version field is not new evidence.
            if recovery or any(row.get("bodyVisible") or row.get("visiblePages")
                               for row in [*locators, *refreshed["archivedGuidanceReads"]]):
                self.current.update(refreshed)
        delta = {key: value for key, value in self.current.items() if self.delivered.get(key) != value}
        delta.update({key: None for key in self.delivered if key not in self.current})
        if delta:
            return native_runtime_observation(NATIVE_RUNTIME_CONTEXT_PREFIX + json.dumps(
                {"handoffUpdate": "Replace matching earlier fields. Null clears a field.", **delta},
                ensure_ascii=False, separators=(",", ":")))
        return None
