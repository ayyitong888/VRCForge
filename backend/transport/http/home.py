from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import FileResponse

from backend.transport.auth import DashboardAuth


def build_router(directory: Path, auth: DashboardAuth) -> APIRouter:
    router = APIRouter()

    @router.get("/")
    def read_dashboard() -> FileResponse:
        response = FileResponse(directory / "index.html")
        auth.attach_dashboard_session_cookie(response)
        return response

    @router.get("/dashboard")
    @router.get("/dashboard/")
    def read_dashboard_alias() -> FileResponse:
        return read_dashboard()

    return router
