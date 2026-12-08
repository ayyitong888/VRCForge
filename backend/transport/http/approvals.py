"""Approval HTTP projections."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from backend.application.approvals import ApprovalDecisionError, ApprovalDecisions
from dashboard_api_models import AgentApprovalRevisionRequest, AgentApprovalScopeRequest


def build_router(*, list_approvals, display_approval) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/agent/approvals")
    def app_agent_approvals(projectRoot: str = "", globalOnly: bool = False) -> dict[str, Any]:
        approvals = list_approvals(project_root=projectRoot, global_only=globalOnly)
        return {"ok": True, "approvals": [display_approval(row) for row in approvals], "count": len(approvals)}

    return router


def build_decisions_router(decisions: ApprovalDecisions) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/agent/approvals/{approval_id}/approve")
    async def app_agent_approve_and_execute(
        approval_id: str, request: AgentApprovalScopeRequest | None = None,
    ) -> dict[str, Any]:
        try:
            return await decisions.approve(approval_id, request)
        except ApprovalDecisionError as error:
            raise HTTPException(status_code=error.status_code, detail=error.detail) from error

    @router.post("/api/app/agent/approvals/{approval_id}/reject")
    async def app_agent_reject(
        approval_id: str, request: AgentApprovalScopeRequest | None = None,
    ) -> dict[str, Any]:
        try:
            return await decisions.reject(approval_id, request)
        except ApprovalDecisionError as error:
            raise HTTPException(status_code=error.status_code, detail=error.detail) from error

    @router.post("/api/app/agent/approvals/{approval_id}/revision")
    async def app_agent_request_approval_revision(approval_id: str, request: AgentApprovalRevisionRequest) -> dict[str, Any]:
        try:
            return await decisions.request_revision(approval_id, request)
        except ApprovalDecisionError as error:
            raise HTTPException(status_code=error.status_code, detail=error.detail) from error

    return router
