"""Thin HTTP adapters for Reflection/Memory Review application use cases."""

from __future__ import annotations

from typing import Any, NoReturn

from fastapi import APIRouter, HTTPException

from backend.application import reflection
from backend.tools.contracts import AgentGatewayError
from memory_consolidation import CandidateStateError, MemoryConsolidationError, RevisionConflictError, StoreCorruptionError
from memory_consolidation_sources import ScopeResolutionError
from memory_review_composition import MemoryReviewComposition
from memory_review_host import (
    MemoryReviewCandidateRequest,
    MemoryReviewCancelRequest,
    MemoryReviewConfigRequest,
    MemoryReviewRunRequest,
)
from memory_review_provider import MemoryReviewProviderError
from memory_review_runtime import MemoryReviewCommitDeferred


def raise_memory_review_http_error(exc: Exception) -> NoReturn:
    if isinstance(exc, HTTPException):
        raise exc
    if isinstance(exc, RevisionConflictError):
        raise HTTPException(status_code=409, detail="Memory Review state changed; refresh and retry.") from exc
    if isinstance(exc, MemoryReviewCommitDeferred):
        raise HTTPException(status_code=409, detail="Memory Review project state is busy; retry shortly.") from exc
    if isinstance(exc, CandidateStateError):
        status = 404 if "not found" in str(exc).casefold() else 400
        raise HTTPException(status_code=status, detail="Memory Review candidate is unavailable for that action.") from exc
    if isinstance(exc, ScopeResolutionError):
        raise HTTPException(status_code=400, detail="Memory Review scope is unavailable.") from exc
    if isinstance(exc, StoreCorruptionError):
        raise HTTPException(status_code=503, detail="Memory Review storage needs repair.") from exc
    if isinstance(exc, (MemoryConsolidationError, MemoryReviewProviderError, ValueError)):
        raise HTTPException(status_code=400, detail="Memory Review request failed validation.") from exc
    raise HTTPException(status_code=500, detail="Memory Review could not complete the durable operation.") from exc


def build_reflection_router(review: MemoryReviewComposition) -> APIRouter:
    router = APIRouter()
    host = review.host

    @router.get("/api/app/agent/memory/review")
    def read_review(scope: str = "", projectRoot: str = "") -> dict[str, Any]:
        try:
            return reflection.read_review(review, scope, projectRoot)
        except ScopeResolutionError as exc:
            fallback = reflection.read_unavailable_project_review(review, scope, projectRoot)
            if fallback is not None:
                return fallback
            raise_memory_review_http_error(exc)
        except Exception as exc:  # noqa: BLE001
            raise_memory_review_http_error(exc)

    @router.post("/api/app/agent/memory/review/config")
    async def update_review(request: MemoryReviewConfigRequest) -> dict[str, Any]:
        try:
            return await host.update_config(request)
        except Exception as exc:  # noqa: BLE001
            raise_memory_review_http_error(exc)

    @router.post("/api/app/agent/memory/review/run")
    async def run_review(request: MemoryReviewRunRequest) -> dict[str, Any]:
        try:
            return await host.execute(
                scope_name=request.scope, project_root=request.project_root or "",
                expected_revision=request.expected_revision, lane="interactive",
                rebuild_source_ids=request.rebuild_source_ids,
            )
        except Exception as exc:  # noqa: BLE001
            raise_memory_review_http_error(exc)

    @router.post("/api/app/agent/memory/review/cancel")
    async def cancel_review(request: MemoryReviewCancelRequest) -> dict[str, Any]:
        try:
            return await host.cancel(request)
        except Exception as exc:  # noqa: BLE001
            raise_memory_review_http_error(exc)

    @router.post("/api/app/agent/memory/review/candidates/{candidate_id}/{action}")
    async def mutate_candidate(candidate_id: str, action: str, request: MemoryReviewCandidateRequest) -> dict[str, Any]:
        try:
            if candidate_id.startswith("experience:"):
                return await reflection.confirm_global_experience(review, candidate_id, action, request)
            return await reflection.mutate_candidate(host, candidate_id, action, request)
        except AgentGatewayError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise_memory_review_http_error(exc)

    return router
