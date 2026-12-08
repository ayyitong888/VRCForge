"""Own the lazy app update service for the lifetime of the managed server."""

from __future__ import annotations

import asyncio
from threading import Lock

from app_update_service import AppUpdateService


APP_UPDATE_SERVICE_LOCK = Lock()
APP_UPDATE_SERVICE: AppUpdateService | None = None


def get_app_update_service(version: str) -> AppUpdateService:
    global APP_UPDATE_SERVICE
    with APP_UPDATE_SERVICE_LOCK:
        if APP_UPDATE_SERVICE is None:
            APP_UPDATE_SERVICE = AppUpdateService(version)
        return APP_UPDATE_SERVICE


async def close_app_update_service() -> None:
    global APP_UPDATE_SERVICE
    with APP_UPDATE_SERVICE_LOCK:
        service = APP_UPDATE_SERVICE
    if service is not None:
        await asyncio.to_thread(service.close)
    with APP_UPDATE_SERVICE_LOCK:
        if APP_UPDATE_SERVICE is service:
            APP_UPDATE_SERVICE = None
