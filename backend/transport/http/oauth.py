"""App-authenticated ChatGPT connection UI and its shutdown hook."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from backend.providers.accounts import ChatGPTAccounts, ChatGPTDeactivationError
from backend.providers.configuration_service import ProviderApiConfig, ProviderConfigurationBusyError
from chatgpt_integration.service import ChatGPTAuthError


class ChatGPTAccountRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_id: str = Field(default="", max_length=256)


class ChatGPTActivationRequest(ChatGPTAccountRequest):
    model: str = Field(min_length=1, max_length=256)
    thinking_level: str = Field(default="", max_length=32)
    fast_mode: bool | None = None


def build_chatgpt_oauth_router(
    *,
    authorize: Callable[[Request], None],
    activate: Callable[[ProviderApiConfig], Awaitable[dict[str, Any]]],
    service_factory: Callable[[], Any] | None = None,
    current_config: Callable[[], ProviderApiConfig] | None = None,
    deactivate: Callable[[str], Awaitable[None]] | None = None,
    configuration_change: Callable[..., Any] = lambda **_: nullcontext(),
) -> APIRouter:
    router = APIRouter(prefix="/api/chatgpt")
    accounts = ChatGPTAccounts(
        activate=activate, service_factory=service_factory, current_config=current_config,
        deactivate=deactivate, configuration_change=configuration_change,
    )

    @contextmanager
    def account_request(request: Request, response: Response) -> Iterator[None]:
        authorize(request)
        response.headers["Cache-Control"] = "no-store"
        try:
            yield
        except ChatGPTAuthError as exc:
            raise HTTPException(400, str(exc)) from exc
        except ProviderConfigurationBusyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ChatGPTDeactivationError as exc:
            raise HTTPException(500, str(exc)) from exc

    @router.get("/status")
    async def status(request: Request, response: Response) -> Any:
        with account_request(request, response):
            return await accounts.status()

    @router.post("/login")
    async def login(body: ChatGPTAccountRequest, request: Request, response: Response) -> Any:
        with account_request(request, response):
            return await accounts.begin(body.account_id)

    @router.post("/cancel")
    async def cancel(request: Request, response: Response) -> Any:
        with account_request(request, response):
            await accounts.cancel()
            return {"ok": True}

    @router.post("/logout")
    async def logout(body: ChatGPTAccountRequest, request: Request, response: Response) -> Any:
        with account_request(request, response):
            return await accounts.logout(body.account_id)

    @router.post("/models")
    async def models(body: ChatGPTAccountRequest, request: Request, response: Response) -> Any:
        with account_request(request, response):
            return await accounts.models(body.account_id)

    @router.post("/activate")
    async def select(body: ChatGPTActivationRequest, request: Request, response: Response) -> Any:
        with account_request(request, response):
            return await accounts.select(body.account_id, body.model, body.thinking_level, body.fast_mode)

    @router.on_event("shutdown")
    async def close() -> None:
        await accounts.close()

    return router
