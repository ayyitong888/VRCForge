"""Combine accepted memory operations with current review preferences and capture policy."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from backend.memory.store import AcceptedMemory
from memory_consolidation_sources import MemoryScope


class MemoryAccess:
    def __init__(self, memory: AcceptedMemory) -> None:
        self.memory = memory
        self._preferences_provider: Callable[[], Mapping[str, Any]] = lambda: {
            "memoryEnabled": True, "crossSessionEnabled": True,
        }

    def bind_preferences(
        self,
        provider: Callable[[], Mapping[str, Any]],
    ) -> None:
        if not callable(provider):
            raise TypeError("memory preferences provider must be callable")
        self._preferences_provider = provider

    def preferences(self) -> dict[str, bool]:
        try:
            raw = self._preferences_provider()
        except Exception:
            raw = {}
        memory_enabled = bool(raw.get("memoryEnabled", False))
        cross_session_enabled = bool(raw.get("crossSessionEnabled", False))
        return {
            "memoryEnabled": memory_enabled,
            "crossSessionEnabled": memory_enabled and cross_session_enabled,
        }

    def create(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.memory.create(params, preferences=self.preferences())

    def admit_verified_project_memory(self, project_root: str, candidates, evidence) -> None:
        if not project_root or not candidates or not self.preferences()["crossSessionEnabled"]:
            return
        try:
            self.memory.store.admit_project_memories(project_root, candidates, evidence)
        except (OSError, ValueError):
            # The task or compaction is already durable. Memory is optional.
            pass


def capture_automatic_memory_after_chat_storage(
    groups: list[tuple[MemoryScope, str, list[dict[str, Any]]]],
    *, capture: Callable[..., Mapping[str, Any]],
) -> dict[str, int]:
    """The chat write has committed; failure here is deliberately non-blocking."""
    totals = {"eligibleCount": 0, "acceptedCount": 0, "conflictCount": 0}
    for scope, project_root, grouped_chats in groups:
        result = capture(grouped_chats, scope=scope, project_root=project_root)
        for key in totals:
            totals[key] += int(result.get(key) or 0)
    return totals
