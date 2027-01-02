"""Memory Review use cases shared by the HTTP adapters."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from backend.tools.contracts import AgentGatewayError
from memory_consolidation_sources import project_scope_key
from memory_review_composition import MemoryReviewComposition
from memory_review_host import MemoryReviewCandidateRequest, MemoryReviewHost

if TYPE_CHECKING:
    from backend.memory.store import AcceptedMemory


def guidance_outcome(use):
    """Classify the next observation, never the overall task or the user's preference."""
    effect = use["effect"]
    if not effect.get("actionId"):
        return "confounded"
    if effect["signal"] == "unchanged":
        return "no_effect"
    if (effect["signal"] == "settled" and effect["status"] in {"ok", "done"}
            and effect["verification"] == "passed"
            and use.get("tool") and effect.get("tool") and use["tool"] != effect["tool"]):
        return "resolved_via_alternate_tool"
    if effect["signal"] != "changed" and effect["corrects"] != use["actionId"]:
        return "confounded"
    if effect["verification"] == "failed" and (use["verification"] == "passed" or effect["mutationStarted"]):
        return "harmful"
    if effect["status"] == "ok" and effect["verification"] == "passed":
        return "helpful"
    if use["trigger"] == "blocked" and effect["status"] in {"failed", "blocked", "not_executed"}:
        return "no_effect"
    return "confounded"


def queue_guidance_review(event_loop, append, session_id, turn_id, project_root, exposures):
    """One finite local audit append on the app's executor. No model, journal scan or memory write."""
    loop = event_loop()
    if loop is None or not loop.is_running():
        return

    def record():
        try:
            append({
                "event": "agent_guidance_review", "sessionId": session_id, "turnId": turn_id,
                "projectRoot": project_root,
                "uses": [{**use, "outcome": guidance_outcome(use)} for use in exposures],
            })
        except OSError:
            logging.getLogger(__name__).warning("Could not record guidance outcomes for turn %s", turn_id)

    try:
        loop.call_soon_threadsafe(loop.run_in_executor, None, record)
    except RuntimeError:
        # The desktop event loop can close between the terminal receipt and this optional audit.
        return


def read_review(review: MemoryReviewComposition, scope: str = "", project_root: str = "") -> dict[str, Any]:
    _resolved, canonical = review.resolve_scope(scope, project_root)
    snapshot = review.host.snapshot(requested_project_root=canonical)
    if canonical and review.service.memory_preferences()["crossSessionEnabled"]:
        eligible = [
            {"candidateId": f"experience:{row['memoryId']}:{row['updatedAt']}", "memoryId": row["memoryId"],
             "proposedText": row["text"], "shared": row["shared"],
             "action": "confirm_global", "targetScope": "user"}
            for row in review.service.accepted_store.project_experiences(canonical)
        ]
        if eligible:
            snapshot["crossProjectExperiences"] = eligible
    return snapshot


async def confirm_global_experience(review, candidate_id, action, request):
    """The desktop must explicitly confirm this project revision and its exact stated text."""
    memory_id, _, updated_at = candidate_id.removeprefix("experience:").partition(":")
    if action != "confirm_global" or not updated_at or not request.edited_text or not request.project_root:
        raise ValueError("Confirm the exact project experience for use across projects.")
    _, canonical = review.resolve_scope("project", request.project_root)
    if not review.service.memory_preferences()["crossSessionEnabled"]:
        raise AgentGatewayError("Cross-conversation Memory is disabled.", status_code=409)
    try:
        saved = await asyncio.to_thread(
            review.service.accepted_store.promote_stated_memory,
            memory_id, updated_at, request.edited_text, project_root=canonical,
        )
    except (KeyError, PermissionError) as exc:
        raise AgentGatewayError("Project experience not found.", status_code=404) from exc
    except ValueError as exc:
        raise AgentGatewayError("Project experience changed. Review its current text.", status_code=409) from exc
    await review.notify_review_changed()
    return {"ok": True, "memoryId": saved["memoryId"], "scope": saved["scope"], "derivedFrom": saved["derivedFrom"]}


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
