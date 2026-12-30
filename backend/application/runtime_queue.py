"""Submit desktop queue input and publish its accepted delivery state."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from dashboard_api_models import AgentRuntimeQueueRequest
from runtime_queue_port import RuntimeQueuePort


async def submit_queue(
    queue_request: AgentRuntimeQueueRequest,
    *,
    queue: Callable[[], RuntimeQueuePort],
    notify_queue: Callable[[Mapping[str, Any]], Awaitable[None]],
) -> Mapping[str, Any] | None:
    steer_result: Mapping[str, Any] | None = None
    routing = queue_request.model_dump(by_alias=True, include={"agent_mode", "sub_agent_route", "plan_mode"}, exclude_none=True)
    if queue_request.agent_mode == "orchestrator" and queue_request.thinking_level is not None:
        routing["thinkingLevel"] = queue_request.thinking_level
    if queue_request.target_client_turn_id:
        steer_result = await asyncio.to_thread(
            queue().submit_runtime_steer,
            {
                "sessionId": queue_request.session_id,
                "chatId": queue_request.chat_id,
                "targetClientTurnId": queue_request.target_client_turn_id,
                "clientTurnId": queue_request.client_turn_id,
                "message": queue_request.message,
                "attachments": queue_request.attachments,
                "laneId": queue_request.lane_id,
                "provider": queue_request.provider,
                "providerLabel": queue_request.provider_label,
                "model": queue_request.model,
                "projectPath": queue_request.project_path,
                "projectRoot": queue_request.project_root,
                **routing,
                "projectType": queue_request.project_type
                or ("unity" if (queue_request.project_path or queue_request.project_root) else "general"),
            }
        )
        if steer_result.get("accepted") is True:
            await notify_queue(steer_result)
            return steer_result
        if steer_result.get("status") == "backpressure" or steer_result.get("reason") in {
            "reserved_input_id", "input_already_recorded", "chat_mismatch",
        }:
            return steer_result
    followup_lane_id = queue_request.lane_id or queue_request.session_id
    if steer_result is None or steer_result.get("accepted") is not True:
        payload = await asyncio.to_thread(queue().enqueue_runtime_followup, {
            "sessionId": followup_lane_id, "clientTurnId": queue_request.client_turn_id,
            "chatId": queue_request.chat_id,
            "runtimeSessionId": queue_request.session_id,
            "targetClientTurnId": queue_request.target_client_turn_id,
            "message": queue_request.message, "attachments": queue_request.attachments,
            "provider": queue_request.provider, "providerLabel": queue_request.provider_label,
            **routing,
            "model": queue_request.model, "projectPath": queue_request.project_path, "projectRoot": queue_request.project_root,
            "projectType": queue_request.project_type or ("unity" if (queue_request.project_path or queue_request.project_root) else "general"),
        })
        await notify_queue(payload)
        return payload
    return None
