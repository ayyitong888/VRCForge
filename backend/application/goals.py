"""Goal notifications, timed-out wake settlement and background monitoring."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from backend.common.values import ensure_dict
from backend.tasks.goals import AgentGoalService


@dataclass
class BackgroundGoalActions:
    goals: AgentGoalService
    broadcast: Callable[[str, Any], Awaitable[None]]
    emit_log: Callable[..., Any]
    wake_drains: set[asyncio.Task[None]]

    async def broadcast_background_goal_state(self, _state: dict[str, Any]) -> None:
        await self.broadcast("agentGoals", self.goals.list_agent_goals())
        await self.broadcast("agentGoalBackground", self.goals.agent_goal_background_state())

    async def drain_timed_out_goal_wake(self, worker: asyncio.Task[dict[str, Any]]) -> None:
        try:
            payload = await worker
        except BaseException:
            return
        delivery = ensure_dict(payload.get("delivery")) if isinstance(payload, dict) else {}
        delivery_id = str(delivery.get("deliveryId") or "")
        if not delivery_id:
            return
        try:
            state = await asyncio.to_thread(self.goals.defer_agent_goal_delivery_wake_timeout, delivery_id)
            await self.broadcast_background_goal_state(state)
        except Exception as exc:  # Startup recovery remains the final fallback.
            self.emit_log("warn", "agent", "Timed-out goal wake drain had a warning.", {"error": str(exc)})

    def track_timed_out_goal_wake(self, worker: asyncio.Task[dict[str, Any]]) -> None:
        drain_task = asyncio.create_task(self.drain_timed_out_goal_wake(worker))
        self.wake_drains.add(drain_task)
        drain_task.add_done_callback(self.wake_drains.discard)

    async def background_goal_monitor_loop(
        self, schedule_review: Callable[[Callable[[], str]], Awaitable[Any]], review_blocker: Callable[[], str],
    ) -> None:
        while True:
            try:
                payload = await asyncio.to_thread(self.goals.reconcile_agent_goal_watchdogs)
                if payload.get("deliveries") or payload.get("reminders"):
                    await self.broadcast_background_goal_state({})
            except Exception as exc:  # Monitoring must not interrupt the core runtime.
                self.emit_log("warn", "agent", "Background goal monitor check had a warning.", {"error": str(exc)})
            try:
                await schedule_review(review_blocker)
            except Exception:  # Memory Review cannot interrupt Goal monitoring.
                self.emit_log("warn", "agent", "Memory Review monitor check had a bounded warning.", {"failureClass": "monitor"})
            await asyncio.sleep(30)
