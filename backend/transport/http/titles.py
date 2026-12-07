"""HTTP endpoint for the isolated chat title generator."""
import asyncio
from threading import Event
from typing import Any

from fastapi import APIRouter

from chat_title_service import ChatTitleService
from dashboard_api_models import ChatTitleRequest


def build_title_router(service: ChatTitleService) -> APIRouter:
    router = APIRouter()

    @router.post("/api/app/chat-title")
    async def app_chat_title(request: ChatTitleRequest) -> dict[str, Any]:
        """Generate one isolated title request after a new chat's first turn."""

        cancel_event = Event()
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(
                    service.generate,
                    message=request.message,
                    provider=request.provider or "",
                    model=request.model or "",
                    cancel_event=cancel_event,
                ),
                timeout=15.0,
            )
        except asyncio.TimeoutError:
            return {"ok": False, "title": "", "reason": "timeout"}
        except Exception:  # noqa: BLE001 - title generation never fails the main turn.
            return {"ok": False, "title": "", "reason": "provider_failed"}
        finally:
            # wait_for() cancels this request task on timeout/disconnect, while the
            # provider probe runs in a bounded worker thread. Always signal that
            # worker on every exit path, including asyncio.CancelledError.
            cancel_event.set()
        return {"ok": result.ok, "title": result.title, "reason": result.reason}

    return router
