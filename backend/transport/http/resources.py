"""Read local resources within the requested chat scope."""
from pathlib import Path
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from backend.application import chats
from backend.transport.models import ChatResourceFileRequest, ChatResourceImageRequest


def build_resources_router(registry: Callable, read_timeline: Callable, artifact_root: Callable[[], Path]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/agent/resource-image")
    def app_agent_resource_image(request: ChatResourceImageRequest) -> dict[str, Any]:
        return chats.read_resource_image(request, registry(), read_timeline)

    @router.post("/api/app/agent/resource-file")
    def app_agent_resource_file(request: ChatResourceFileRequest) -> dict[str, Any]:
        return chats.read_resource_file(request, artifact_root)

    return router
