"""HTTP validation, cancellation and disconnect handling for input prediction."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from chat_input_prediction import CancelPrediction, PREDICTION_TIMEOUT, PredictInput, PredictionModelSelection, generate
from backend.providers.configuration_service import ProviderApiConfig, ProviderConfigurationService
from runtime_error_schema import runtime_error
from vrchat_blendshape_agent import Settings, normalize_provider_api_type


def build_input_prediction_router(
    configuration: ProviderConfigurationService,
    settings_factory: Callable[[ProviderApiConfig], Settings],
    resolve_vertex: Callable[[str], tuple[str, str]],
    cached_catalog_efforts: Callable[[ProviderApiConfig], list[str] | None] = lambda _: None,
) -> APIRouter:
    router = APIRouter()
    active: dict[UUID, asyncio.Task[str | None]] = {}
    cancelled: dict[UUID, float] = {}

    @router.post("/api/app/chat/input-prediction/validate", include_in_schema=False)
    def validate_prediction_model(body: PredictionModelSelection) -> dict[str, str]:
        current = configuration.current_api_config()
        if body.provider != current.provider:
            raise HTTPException(status_code=409, detail=runtime_error(
                "prediction_provider_changed", message="The saved provider changed. Reopen model settings and try again.",
            ))
        model = body.model.strip()
        if model:
            try:
                normalize_provider_api_type(current.provider, model, current.api_type)
            except ValueError as exc:
                protocol = current.api_type.replace("_", " ").title() if current.api_type else "provider default"
                raise HTTPException(status_code=400, detail=runtime_error(
                    "prediction_model_incompatible",
                    message=f"Input prediction model '{model}' is incompatible with the saved protocol ({protocol}). {exc}",
                )) from exc
        return {"model": model}

    def expire_cancelled() -> None:
        now = time.monotonic()
        while cancelled and next(iter(cancelled.values())) <= now:
            del cancelled[next(iter(cancelled))]

    async def wait_for_disconnect(request: Request) -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    @router.post("/api/app/chat/input-prediction", include_in_schema=False)
    async def predict(body: PredictInput, request: Request) -> dict[str, str | None]:
        expire_cancelled()
        if body.request_id in cancelled or body.request_id in active:
            return {"suggestion": None}
        task = asyncio.create_task(generate(
            body, configuration, settings_factory, resolve_vertex, cached_catalog_efforts,
        ))
        active[body.request_id] = task
        disconnected = asyncio.create_task(wait_for_disconnect(request))
        try:
            done, _ = await asyncio.wait({task, disconnected}, timeout=PREDICTION_TIMEOUT, return_when=asyncio.FIRST_COMPLETED)
            suggestion = task.result() if task in done and disconnected not in done and not task.cancelled() else None
            return {"suggestion": suggestion}
        finally:
            task.cancel()
            disconnected.cancel()
            await asyncio.gather(task, disconnected, return_exceptions=True)
            active.pop(body.request_id, None)

    @router.post("/api/app/chat/input-prediction/cancel", include_in_schema=False)
    async def cancel(body: CancelPrediction) -> dict[str, bool]:
        expire_cancelled()
        # The two IPC requests can arrive in either order.
        if body.request_id not in cancelled:
            cancelled[body.request_id] = time.monotonic() + PREDICTION_TIMEOUT
        task = active.get(body.request_id)
        if task is not None:
            task.cancel()
        return {"ok": True}

    return router
