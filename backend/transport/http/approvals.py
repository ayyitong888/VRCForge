"""Approval HTTP projections."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter


def build_router(*, list_approvals, display_approval) -> APIRouter:
    router = APIRouter()

    @router.get("/api/app/agent/approvals")
    def app_agent_approvals(projectRoot: str = "", globalOnly: bool = False) -> dict[str, Any]:
        approvals = list_approvals(project_root=projectRoot, global_only=globalOnly)
        return {"ok": True, "approvals": [display_approval(row) for row in approvals], "count": len(approvals)}

    return router
