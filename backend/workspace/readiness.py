"""Track Unity connection changes and reconcile interrupted writes on reconnect."""
from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from backend.workspace import selection as workspace_selection


CURRENT_UNITY_STATUS: dict[str, Any] | None = None
LAST_STATUS_FINGERPRINT = ""
LAST_STATUS_CONNECTED: bool | None = None
LAST_RECONCILED_UNITY_KEY: tuple[Any, Any, Any] | None = None


async def status_monitor_loop(
    *,
    read_snapshot: Callable[[], dict[str, Any]],
    broadcast: Callable[[str, Any], Awaitable[None]],
    emit_log: Callable[..., Awaitable[None]],
    active_apply_recoveries: Callable[[], list[dict[str, Any]]],
    reconcile_unsettled: Callable[..., Any],
    list_interrupted: Callable[[], dict[str, Any]],
    next_checkpoint_job_poll: Callable[[], Callable[[], None] | None],
) -> None:
    global CURRENT_UNITY_STATUS
    global LAST_STATUS_CONNECTED
    global LAST_STATUS_FINGERPRINT
    global LAST_RECONCILED_UNITY_KEY

    while True:
        snapshot = await asyncio.to_thread(read_snapshot)
        fingerprint = json.dumps(snapshot, ensure_ascii=False, sort_keys=True)
        connected = bool(snapshot.get("connected"))
        core_info = snapshot.get("coreInfo") if isinstance(snapshot.get("coreInfo"), Mapping) else {}
        reconcile_key = (
            snapshot.get("instance"),
            core_info.get("instanceId"),
            core_info.get("sessionToken"),
        ) if connected else None
        became_connected_or_reloaded = connected and (
            LAST_STATUS_CONNECTED is not True or reconcile_key != LAST_RECONCILED_UNITY_KEY
        )

        if fingerprint != LAST_STATUS_FINGERPRINT:
            CURRENT_UNITY_STATUS = snapshot
            LAST_STATUS_FINGERPRINT = fingerprint
            await broadcast("unity_status", snapshot)

        if LAST_STATUS_CONNECTED is None or connected != LAST_STATUS_CONNECTED:
            LAST_STATUS_CONNECTED = connected
            await emit_log(
                "success" if connected else "warn",
                "unity",
                "Unity MCP connected." if connected else "Unity MCP disconnected.",
                {
                    "host": snapshot.get("host"),
                    "port": snapshot.get("port"),
                    "instance": snapshot.get("instance"),
                },
            )
        if not connected:
            LAST_RECONCILED_UNITY_KEY = None
        elif became_connected_or_reloaded:
            LAST_RECONCILED_UNITY_KEY = reconcile_key
            if active_apply_recoveries():
                reconciled = await asyncio.to_thread(
                    reconcile_unsettled,
                    project_root=str(snapshot.get("projectPath") or ""),
                )
                if reconciled:
                    await broadcast(
                        "agentRecoveries",
                        list_interrupted(),
                    )

        if poll := next_checkpoint_job_poll():
            await asyncio.to_thread(poll)
        await asyncio.sleep(workspace_selection.DASHBOARD_STATE.status_push_interval_seconds)
