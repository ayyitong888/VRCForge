"""Account selection and configuration for the ChatGPT provider."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from backend.providers.configuration import configuration_payload
from backend.providers.configuration_service import ProviderApiConfig, ProviderConfigurationService
from chatgpt_integration import service as oauth_service
from chatgpt_integration.reasoning import DIRECT_REASONING_EFFORTS, direct_reasoning_effort
from chatgpt_integration.service import ChatGPTAuthError


class ChatGPTDeactivationError(RuntimeError):
    """The local account was cleared but its active configuration was not."""


def _normalize_direct_model(model: dict[str, Any]) -> dict[str, Any]:
    item = dict(model)
    levels = item.get("supportedReasoningLevels")
    if isinstance(levels, list):
        item["supportedReasoningLevels"] = [
            entry for entry in levels
            if isinstance(entry, dict) and entry.get("effort") in DIRECT_REASONING_EFFORTS
        ]
        if item.get("defaultReasoningLevel") not in {
            entry["effort"] for entry in item["supportedReasoningLevels"]
        }:
            item.pop("defaultReasoningLevel", None)
    return item


class ChatGPTAccounts:
    def __init__(
        self,
        *,
        activate: Callable[[ProviderApiConfig], Awaitable[dict[str, Any]]],
        service_factory: Callable[[], Any] | None,
        current_config: Callable[[], ProviderApiConfig] | None,
        deactivate: Callable[[str], Awaitable[None]] | None,
        configuration_change: Callable[..., Any],
    ) -> None:
        self._activate = activate
        self._service_factory = service_factory
        self._current_config = current_config
        self._deactivate = deactivate
        self._configuration_change = configuration_change
        self._service: Any = None

    def _owner(self) -> Any:
        if self._service is None:
            factory = self._service_factory if self._service_factory is not None else oauth_service.get_chatgpt_auth_service
            self._service = factory()
        return self._service

    async def _call(self, method: str, *args: str) -> Any:
        try:
            return await asyncio.to_thread(getattr(self._owner(), method), *args)
        except ChatGPTAuthError:
            raise
        except Exception as exc:
            # Other provider exceptions can carry credential URLs or response bodies.
            raise ChatGPTAuthError("ChatGPT connection operation failed. Check connection status or sign in again.") from exc

    async def begin(self, account_id: str) -> Any:
        return await self._call("begin", account_id)

    async def cancel(self) -> None:
        await self._call("cancel")

    async def close(self) -> None:
        if self._service_factory is None:
            await asyncio.to_thread(oauth_service.close_chatgpt_auth_service)
        elif self._service is not None:
            await asyncio.to_thread(self._service.close)

    async def _direct_models(self, account_id: str) -> list[dict[str, Any]]:
        return [_normalize_direct_model(model) for model in await self._call("models", account_id)]

    async def _configured_model_metadata(self, account_id: str, model_id: str) -> dict[str, Any] | None:
        current = self._current_config() if self._current_config is not None else None
        if not current or current.provider != "chatgpt" or current.api_key != account_id or current.model != model_id:
            return None
        if not callable(getattr(self._owner(), "model_metadata", None)):
            return None
        meta = await self._call("model_metadata", account_id, model_id)
        if not isinstance(meta, dict) or meta.get("id") != model_id:
            return None
        return _normalize_direct_model(meta)

    async def status(self) -> dict[str, Any]:
        payload = await self._call("status")
        config = self._current_config() if self._current_config is not None else None
        active_account_id = (
            config.api_key
            if config and config.provider == "chatgpt"
            and any(item.get("id") == config.api_key for item in payload.get("accounts", []))
            else ""
        )
        return {
            **payload,
            "activeAccountId": active_account_id,
            "activeModel": config.model if active_account_id else "",
            "activeThinkingLevel": config.thinking_level if active_account_id else "",
            **({"activeFastMode": True} if active_account_id and config.chatgpt_fast_mode else {}),
        }

    async def logout(self, account_id: str) -> dict[str, Any]:
        with self._configuration_change():
            result = await self._call("logout", account_id)
            if self._deactivate is not None and result.get("localCleared"):
                try:
                    await self._deactivate(account_id)
                except Exception as exc:
                    raise ChatGPTDeactivationError(
                        "ChatGPT sign-out cleared the account locally, but the active provider configuration could not be cleared."
                    ) from exc
            return result

    async def models(self, account_id: str) -> dict[str, Any]:
        listed = await self._direct_models(account_id)
        current = self._current_config() if self._current_config is not None else None
        if (
            current
            and current.provider == "chatgpt"
            and current.api_key == account_id
            and current.model
            and not any(item.get("id") == current.model for item in listed)
        ):
            configured = await self._configured_model_metadata(account_id, current.model)
            if configured is not None:
                listed = [configured, *listed]
        return {"models": listed}

    async def select(
        self, account_id: str, model: str, thinking_level: str, fast_mode: bool | None,
    ) -> dict[str, Any]:
        catalog = await self._direct_models(account_id)
        selected = next((item for item in catalog if item.get("id") == model), None)
        if selected is None:
            selected = await self._configured_model_metadata(account_id, model)
        if selected is None:
            raise ChatGPTAuthError("Select a model from this ChatGPT account's catalog.")
        supports_fast = selected.get("supportsFastMode") is True
        if fast_mode and not supports_fast:
            raise ChatGPTAuthError("This ChatGPT model does not advertise Fast mode for the selected account.")
        raw_levels = selected.get("supportedReasoningLevels")
        supported_levels = [
            entry.get("effort") for entry in raw_levels
            if isinstance(entry, dict) and isinstance(entry.get("effort"), str)
        ] if isinstance(raw_levels, list) else []
        requested_level = thinking_level.strip().lower()
        try:
            direct_reasoning_effort(requested_level)
        except ValueError as exc:
            raise ChatGPTAuthError(str(exc)) from None
        if supported_levels and requested_level not in supported_levels:
            raise ChatGPTAuthError("Choose a supported reasoning level for this ChatGPT model.")
        if requested_level and not supported_levels:
            raise ChatGPTAuthError("This ChatGPT model does not advertise configurable reasoning levels.")
        config = ProviderApiConfig(
            provider="chatgpt", api_key=account_id,
            base_url="https://api.openai.com/v1", model=model,
            api_type="responses", thinking_level=requested_level,
            chatgpt_fast_mode=fast_mode is True,
        )
        current = self._current_config() if self._current_config is not None else None
        if current and (current.provider, current.api_key, current.base_url, current.model, current.api_type) == (
            config.provider, config.api_key, config.base_url, config.model, config.api_type,
        ):
            config = replace(
                config, context_window=current.context_window,
                chatgpt_fast_mode=(supports_fast and current.chatgpt_fast_mode
                                   if fast_mode is None else config.chatgpt_fast_mode),
            )
        with self._configuration_change(api_config=config, verified_account=True):
            return await self._activate(config)


async def deactivate_chatgpt_account(
    account_id: str,
    *,
    configuration: ProviderConfigurationService,
    broadcast: Callable[[str, dict[str, Any]], Awaitable[None]],
    emit_log: Callable[[str, str, str, dict[str, Any]], Awaitable[None]],
) -> None:
    if not configuration.clear_active_chatgpt_account(account_id):
        return
    await broadcast("config", configuration_payload(configuration))
    await emit_log(
        "success", "config", "ChatGPT sign-out cleared the active provider configuration.",
        {"provider": "chatgpt"},
    )


async def activate_chatgpt_oauth_config(
    config: ProviderApiConfig,
    *,
    configuration: ProviderConfigurationService,
    broadcast: Callable[[str, dict[str, Any]], Awaitable[None]],
    emit_log: Callable[[str, str, str, dict[str, Any]], Awaitable[None]],
) -> dict[str, bool]:
    """Persist config after the account validates its model catalog entry."""
    configuration.save_api_config(config)
    await broadcast("config", configuration_payload(configuration))
    await emit_log(
        "success", "config", "ChatGPT model and reasoning level activated.",
        {"provider": "chatgpt", "model": config.model},
    )
    return {"ok": True}
