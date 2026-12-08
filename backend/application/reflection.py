"""Memory Review use cases shared by the HTTP adapters."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from memory_consolidation_sources import project_scope_key
from memory_review_composition import MemoryReviewComposition
from memory_review_host import MemoryReviewCandidateRequest, MemoryReviewHost

if TYPE_CHECKING:
    from backend.memory.store import AcceptedMemory


def read_review(review: MemoryReviewComposition, scope: str = "", project_root: str = "") -> dict[str, Any]:
    _resolved, canonical = review.resolve_scope(scope, project_root)
    return review.host.snapshot(requested_project_root=canonical)


def read_unavailable_project_review(
    review: MemoryReviewComposition, scope: str, project_root: str,
) -> dict[str, Any] | None:
    # A moved or removed project can expose only metadata-only erase handles.
    normalized_scope = str(scope or "").strip().casefold().replace("-", "_")
    requested = str(project_root or "").strip()
    if normalized_scope != "project" and (normalized_scope or not requested):
        return None
    configured_scope_key = str(
        review.service.review_store.snapshot(include_internal=True)
        .get("config", {}).get("projectScopeKey", "")
    )
    if requested:
        try:
            if project_scope_key(requested, require_existing=False) != configured_scope_key:
                return None
        except (OSError, ValueError):
            return None
    fallback = review.host.snapshot(requested_project_root="")
    if fallback.get("scope") == "project" and any(
        isinstance(candidate, dict) and candidate.get("eraseOnly") is True
        for candidate in fallback.get("candidates", [])
    ):
        return fallback
    return None


async def mutate_candidate(
    host: MemoryReviewHost,
    candidate_id: str,
    action: str,
    request: MemoryReviewCandidateRequest,
) -> dict[str, Any]:
    if candidate_id.startswith("dreaming:"):
        return await host.decide_dreaming(
            candidate_id.removeprefix("dreaming:"),
            action,
            expected_revision=request.expected_revision,
            requested_project_root=request.project_root or "",
        )
    return await host.mutate(candidate_id, action, request)


async def delete_memory_and_reconcile(
    memory: AcceptedMemory, review: MemoryReviewComposition, memory_id: str, *, reason: str = "",
) -> dict[str, Any]:
    payload = memory.delete(memory_id, {"reason": reason})
    await asyncio.to_thread(review.service.reconcile_external_memory_deletions, [memory_id])
    await review.broadcast("agentMemory", memory.list(limit=30))
    await review.notify_review_changed()
    return payload


async def clear_memory_and_reconcile(
    memory: AcceptedMemory, review: MemoryReviewComposition, *, scope: str, reason: str, project_root: str,
) -> dict[str, Any]:
    payload = memory.clear({"scope": scope, "reason": reason, "projectRoot": project_root})
    await asyncio.to_thread(review.service.reconcile_external_memory_deletions)
    await review.broadcast("agentMemory", memory.list(limit=30, project_root=project_root or ""))
    await review.notify_review_changed()
    return payload
