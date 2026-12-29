"""Start and drain the dashboard runtime in process-owner order."""
from __future__ import annotations

from backend import engram

import asyncio
import threading
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from backend.application import settings as settings_workflow
from backend.host import server as host_server, updates
from backend.sessions import handoff as session_handoff_storage
from backend.workspace import selection as workspace_selection
from bundled_skill_delivery import deliver_bundled_docs, deliver_bundled_guide, deliver_bundled_packages
from runtime_error_schema import runtime_error

if TYPE_CHECKING:
    import uvicorn
    from agent_question_service import AgentQuestionService
    from agent_shell_service import AgentShellService
    from agent_skill_registry import AgentSkillRegistryService
    from backend.application.goals import BackgroundGoalActions
    from backend.approval.recovery import AgentCheckpointRecoveryService
    from backend.diagnostics.logs import DashboardLogs
    from backend.providers.configuration_service import ProviderConfigurationService
    from backend.providers.clients import ProviderClients
    from backend.sessions.runs import AgentRuntimeRunLedger
    from backend.skills.packages import SkillPackages
    from backend.tasks.goals import AgentGoalService
    from backend.tools.mcp_client.manager import McpClients
    from backend.transport.ws import DashboardEventBus
    from backend_owner_lease import BackendOwnerLease
    from background_goal_delivery import BackgroundGoalDeliveryCoordinator
    from desktop_computer_use_service import DesktopComputerUseService
    from memory_review_composition import MemoryReviewComposition
    from sub_agent_collaboration_service import SubAgentCollaborationService
    from telegram_bot_service import TelegramBotService


@dataclass
class DashboardLifecycle:
    app_version: str
    event_bus: DashboardEventBus
    logs: DashboardLogs
    skill_package_write_lock: AbstractContextManager
    skill_packages: SkillPackages
    skills: AgentSkillRegistryService
    runtime_runs: AgentRuntimeRunLedger
    questions: AgentQuestionService
    sub_agents: SubAgentCollaborationService
    goals: AgentGoalService
    memory_review: MemoryReviewComposition
    desktop: DesktopComputerUseService
    checkpoint_recovery: AgentCheckpointRecoveryService
    shell: AgentShellService
    goal_coordinator: BackgroundGoalDeliveryCoordinator
    background_goals: BackgroundGoalActions
    provider_configuration: ProviderConfigurationService
    provider_clients: ProviderClients
    telegram: TelegramBotService
    start_planner: Callable[[], None]
    shutdown_planner: Callable[[float], dict[str, Any]]
    start_continuations: Callable[[], None]
    shutdown_continuations: Callable[[float], dict[str, Any]]
    start_cross_session: Callable[[], None]
    close_cross_session: Callable[[], dict[str, Any]]
    replay_parent_continuations: Callable[[], Awaitable[int]]
    review_background_blocker: Callable[[], str]
    reconcile_trace_policy: Callable[[], bool]
    emit_safety_posture: Callable[[str], Awaitable[None]]
    initialize_mcp_mount: Callable[[], Awaitable[None]]
    mcp_clients: McpClients
    clear_mcp_mount: Callable[[], None]
    monitor_status: Callable[[], Awaitable[None]]


runtime: DashboardLifecycle
BACKEND_OWNER_LEASE: BackendOwnerLease
STATUS_MONITOR_TASK: asyncio.Task[None] | None = None
BACKGROUND_GOAL_MONITOR_TASK: asyncio.Task[None] | None = None
BACKGROUND_GOAL_WAKE_DRAIN_TASKS: set[asyncio.Task[None]] = set()
AGENT_MCP_INIT_TASK: asyncio.Task[None] | None = None
SUB_AGENT_CONTINUATION_REPLAY_TASK: asyncio.Task[int] | None = None
STARTUP_DEFERRED_MAINTENANCE_TASK: asyncio.Task[None] | None = None
DASHBOARD_RUNTIME_STARTUP_TASK: asyncio.Task[bool] | None = None
_MAINTENANCE_CANCEL_EVENT = threading.Event()


def _deliver_bundled_skills_on_startup() -> None:
    try:
        with runtime.skill_package_write_lock, runtime.skills.write_lock:
            bundled_guide = deliver_bundled_guide(
                runtime.skill_packages.projection,
                runtime.skills.user_skills_dir,
                version=runtime.app_version,
            )
        runtime.logs.emit_log("info", "skills", "Bundled setup and repair guide checked.", {"status": bundled_guide["status"]})
    except Exception as exc:  # noqa: BLE001 - guide delivery cannot block startup repair.
        runtime.logs.emit_log("warn", "skills", "Bundled setup and repair guide is unavailable.", {"error": str(exc)})
    try:
        with runtime.skill_package_write_lock, runtime.skills.write_lock:
            bundled_docs = deliver_bundled_docs(
                runtime.skill_packages.projection,
                runtime.skills.user_skills_dir,
                version=runtime.app_version,
            )
        runtime.logs.emit_log("info", "skills", "Bundled VRCForge Docs checked.", {"status": bundled_docs["status"]})
    except Exception as exc:  # noqa: BLE001 - preserve startup when documentation is unavailable.
        runtime.logs.emit_log("warn", "skills", "Bundled VRCForge Docs is unavailable.", {"error": str(exc)})
    try:
        with runtime.skill_package_write_lock, runtime.skills.write_lock:
            bundled_packages = deliver_bundled_packages(runtime.skill_packages.skill_package_service(), runtime.skill_packages.projection)
        runtime.logs.emit_log(
            "warn" if any(item["status"] == "conflict" for item in bundled_packages) else "info",
            "skills",
            "Bundled Avatar packages checked; new packages wait for user activation.",
            {"packages": bundled_packages},
        )
    except Exception as exc:  # noqa: BLE001 - optional packages cannot block startup.
        runtime.logs.emit_log("warn", "skills", "Bundled Avatar package delivery is unavailable.", {"error": str(exc)})


def _run_periodic_ledger_archiving() -> None:
    targets = (
        ("runtime-runs", runtime.runtime_runs.archive_old_records),
        ("agent-questions", runtime.questions.archive_old_records),
        ("sub-agent-events", runtime.sub_agents.archive_old_records),
        ("checkpoints", lambda: runtime.checkpoint_recovery.compact_checkpoint_ledger(
            cancel_check=_MAINTENANCE_CANCEL_EVENT.is_set,
        )),
        ("apply-recoveries", lambda: runtime.checkpoint_recovery.compact_apply_recovery_ledger(
            cancel_check=_MAINTENANCE_CANCEL_EVENT.is_set,
        )),
    )
    for ledger_name, archiver in targets:
        if _MAINTENANCE_CANCEL_EVENT.is_set():
            break
        try:
            receipt = archiver()
            if receipt.get("archived"):
                runtime.logs.emit_log(
                    "info",
                    "dashboard",
                    "Archived settled ledger records.",
                    {
                        "ledger": ledger_name,
                        "archivedCount": receipt.get("archivedCount", 0),
                        "keptCount": receipt.get("keptCount", 0),
                    },
                )
            elif receipt.get("ok") is False:
                runtime.logs.emit_log(
                    "warn",
                    "dashboard",
                    "Periodic ledger archiving had a bounded warning.",
                    {"ledger": ledger_name, "reason": str(receipt.get("reason") or "failed")},
                )
        except Exception as exc:  # noqa: BLE001 - periodic archiving must never break runtime.
            runtime.logs.emit_log(
                "warn",
                "dashboard",
                "Periodic ledger archiving had a bounded warning.",
                {"ledger": ledger_name, "failureClass": type(exc).__name__},
            )


async def _run_deferred_startup_maintenance() -> None:
    global SUB_AGENT_CONTINUATION_REPLAY_TASK

    await asyncio.to_thread(runtime.logs.manager.cleanup)
    if BACKEND_OWNER_LEASE.owned:
        await asyncio.to_thread(_deliver_bundled_skills_on_startup)
        try:
            runtime.sub_agents.start()
            await asyncio.to_thread(
                runtime.sub_agents.reconcile_startup,
                refresh_from_disk=True,
                replay_parent_continuations=False,
            )
        except Exception as exc:  # noqa: BLE001 - optional user-data recovery must not block startup.
            runtime.logs.emit_log("warn", "subagent", "Sub-agent startup reconciliation had a warning.", {"error": str(exc)})
        if (
            SUB_AGENT_CONTINUATION_REPLAY_TASK is None
            or SUB_AGENT_CONTINUATION_REPLAY_TASK.done()
        ):
            SUB_AGENT_CONTINUATION_REPLAY_TASK = asyncio.create_task(
                runtime.replay_parent_continuations()
            )
        try:
            await asyncio.to_thread(runtime.goals.reconcile_stale_agent_goal_deliveries)
            await asyncio.to_thread(
                runtime.goals.reconcile_agent_goal_watchdogs,
                finalize_orphans=True,
            )
        except Exception as exc:  # noqa: BLE001 - optional user-data recovery must not block startup.
            runtime.logs.emit_log("warn", "agent", "Goal delivery startup reconciliation had a warning.", {"error": str(exc)})
        try:
            await runtime.memory_review.host.reconcile_startup(runtime.memory_review.authorized_project_roots())
            await asyncio.to_thread(runtime.memory_review.service.ensure_automatic_capture_watermark)
        except Exception:  # noqa: BLE001 - review recovery remains isolated from core startup.
            runtime.logs.emit_log("warn", "agent", "Memory Review startup reconciliation had a bounded warning.", {"failureClass": "reconcile"})
        await asyncio.to_thread(_run_periodic_ledger_archiving)
    if runtime.desktop.embedded_worker_enabled():
        try:
            await asyncio.to_thread(runtime.desktop.start_embedded_worker)
        except Exception as exc:  # noqa: BLE001 - desktop control must not block core startup.
            runtime.logs.emit_log("warn", "desktop", "Embedded desktop executor failed to start.", {"error": str(exc)})


async def on_startup() -> None:
    global STATUS_MONITOR_TASK
    global BACKGROUND_GOAL_MONITOR_TASK
    global AGENT_MCP_INIT_TASK
    global STARTUP_DEFERRED_MAINTENANCE_TASK

    _MAINTENANCE_CANCEL_EVENT.clear()
    runtime.event_bus.set_loop(asyncio.get_running_loop())
    runtime.provider_clients.start()
    runtime.start_planner()
    runtime.start_continuations()
    if BACKEND_OWNER_LEASE.owned:
        runtime.start_cross_session()
    await runtime.mcp_clients.start()
    # Recovery belongs to startup; ordinary status reads must not replay the
    # complete ledger or mutate interrupted-run state on every refresh.
    if BACKEND_OWNER_LEASE.owned:
        await asyncio.to_thread(runtime.runtime_runs.recover_interrupted_runs)
        runtime.checkpoint_recovery.start_archive_maintenance()
    runtime.shell.start()
    runtime.goal_coordinator.start()
    try:
        workspace_selection.PROJECT_SNAPSHOT_SELECTION.load_project_snapshot_cache()
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        runtime.logs.emit_log("warn", "dashboard", "Project snapshot cache could not be loaded at startup.",
                 {"failureClass": type(exc).__name__})
    await asyncio.to_thread(settings_workflow.migrate_legacy_runtime_data_on_startup, runtime.logs.emit_log)
    try:
        await asyncio.to_thread(runtime.reconcile_trace_policy)
    except OSError as exc:
        runtime.logs.emit_log("warn", "dashboard", "Diagnostic trace policy could not be saved at startup.",
                 {"failureClass": type(exc).__name__, "effectiveLogLevel": runtime.logs.manager.log_level})
    await runtime.emit_safety_posture("startup")
    if AGENT_MCP_INIT_TASK is None or AGENT_MCP_INIT_TASK.done():
        AGENT_MCP_INIT_TASK = asyncio.create_task(runtime.initialize_mcp_mount())
    if not runtime.provider_configuration.config_path.exists():
        runtime.provider_configuration.save_api_config(
            runtime.provider_configuration.current_api_config()
        )
    if STATUS_MONITOR_TASK is None or STATUS_MONITOR_TASK.done():
        STATUS_MONITOR_TASK = asyncio.create_task(runtime.monitor_status())
    if BACKGROUND_GOAL_MONITOR_TASK is None or BACKGROUND_GOAL_MONITOR_TASK.done():
        BACKGROUND_GOAL_MONITOR_TASK = asyncio.create_task(runtime.background_goals.background_goal_monitor_loop(
            runtime.memory_review.host.schedule_due_background, runtime.review_background_blocker,
        ))
    if STARTUP_DEFERRED_MAINTENANCE_TASK is None or STARTUP_DEFERRED_MAINTENANCE_TASK.done():
        STARTUP_DEFERRED_MAINTENANCE_TASK = asyncio.create_task(_run_deferred_startup_maintenance())

    await runtime.logs.emit_log_async(
        "info",
        "dashboard",
        "Dashboard server started.",
        {
            "projectRoots": [str(path) for path in workspace_selection.DASHBOARD_STATE.project_roots],
            "unityEditorPath": workspace_selection.DASHBOARD_STATE.unity_editor_path,
            "provider": runtime.provider_configuration.current_api_config().provider,
            "model": runtime.provider_configuration.current_api_config().model,
        },
    )


async def dashboard_runtime_startup_error() -> dict[str, Any] | None:
    task = DASHBOARD_RUNTIME_STARTUP_TASK
    if task is None:
        return None
    if not await asyncio.shield(task):
        return runtime_error("runtime_startup_failed", message="Dashboard runtime startup failed.")
    server = host_server.current_owned_uvicorn_server()
    if server is not None and server.should_exit:
        return runtime_error("runtime_shutting_down", message="Dashboard runtime is shutting down.")
    return None


async def initialize_managed_dashboard_runtime(server: uvicorn.Server) -> bool:
    global DASHBOARD_RUNTIME_STARTUP_TASK

    try:
        await on_startup()
    except Exception as exc:
        host_server.signal_owned_uvicorn_server_exit(server)
        runtime.logs.emit_log("error", "dashboard", "Dashboard runtime startup failed.", {"failureClass": type(exc).__name__})
        return False
    DASHBOARD_RUNTIME_STARTUP_TASK = None
    return True


async def start_dashboard_runtime() -> None:
    global DASHBOARD_RUNTIME_STARTUP_TASK

    server = host_server.current_owned_uvicorn_server()
    if server is None:
        await on_startup()
        return
    # The managed listener can authenticate the client while application
    # state is still recovering. Stateful requests share the recovery task.
    DASHBOARD_RUNTIME_STARTUP_TASK = asyncio.create_task(initialize_managed_dashboard_runtime(server))


async def on_shutdown() -> None:
    global STATUS_MONITOR_TASK
    global BACKGROUND_GOAL_MONITOR_TASK
    global AGENT_MCP_INIT_TASK
    global SUB_AGENT_CONTINUATION_REPLAY_TASK
    global STARTUP_DEFERRED_MAINTENANCE_TASK
    global DASHBOARD_RUNTIME_STARTUP_TASK

    _MAINTENANCE_CANCEL_EVENT.set()
    # Recovery may own worker threads that still write to the leased store.
    if DASHBOARD_RUNTIME_STARTUP_TASK is not None:
        await asyncio.shield(DASHBOARD_RUNTIME_STARTUP_TASK)
    DASHBOARD_RUNTIME_STARTUP_TASK = None
    if STARTUP_DEFERRED_MAINTENANCE_TASK is not None:
        await asyncio.shield(STARTUP_DEFERRED_MAINTENANCE_TASK)
    STARTUP_DEFERRED_MAINTENANCE_TASK = None
    await asyncio.to_thread(runtime.checkpoint_recovery.stop_archive_maintenance)
    await runtime.mcp_clients.close()

    try:
        await runtime.telegram.stop()
    except Exception:
        runtime.logs.emit_log("warn", "telegram", "Telegram shutdown did not finish cleanly.", {"failureClass": "shutdown"})

    try:
        cross_session_shutdown = await asyncio.to_thread(runtime.close_cross_session)
        if not cross_session_shutdown.get("ok"):
            runtime.logs.emit_log(
                "warn",
                "agent",
                "Cross-session conversation worker reached its bounded shutdown deadline.",
                {"workerAlive": cross_session_shutdown.get("workerAlive") is True},
            )
    except Exception:  # noqa: BLE001 - remaining App owners still require shutdown.
        runtime.logs.emit_log(
            "warn",
            "agent",
            "Cross-session conversation worker shutdown had a warning.",
            {"failureClass": "shutdown"},
        )

    await updates.close_app_update_service()

    try:
        await asyncio.to_thread(session_handoff_storage.close_session_handoff_runtime)
    except Exception:  # noqa: BLE001 - remaining App owners still require shutdown.
        runtime.logs.emit_log(
            "warn",
            "agent",
            "Session handoff storage shutdown had a bounded warning.",
            {"failureClass": "store_close"},
        )

    await runtime.emit_safety_posture("normal_shutdown")

    try:
        provider_shutdown = await asyncio.to_thread(runtime.shutdown_planner, 1.0)
        if not provider_shutdown.get("ok"):
            runtime.logs.emit_log(
                "warn",
                "agent",
                "Runtime Provider planning shutdown reached its bounded deadline.",
                {"pendingOwnerIds": provider_shutdown.get("pendingOwnerIds") or []},
            )
    except Exception as exc:  # noqa: BLE001 - remaining app owners still require shutdown.
        runtime.logs.emit_log(
            "warn",
            "agent",
            "Runtime Provider planning shutdown had a warning.",
            {},
        )

    try:
        continuation_shutdown = await asyncio.to_thread(
            runtime.shutdown_continuations,
            5.0,
        )
        if not continuation_shutdown.get("ok"):
            runtime.logs.emit_log(
                "warn",
                "agent",
                "Runtime continuation shutdown reached its bounded deadline.",
                {
                    "timedOutShellSessionIds": (
                        continuation_shutdown.get("timedOutShellSessionIds") or []
                    )
                },
            )
    except Exception as exc:  # noqa: BLE001 - remaining app owners still require shutdown.
        runtime.logs.emit_log(
            "warn",
            "agent",
            "Runtime continuation shutdown had a warning.",
            {},
        )

    await asyncio.to_thread(runtime.desktop.browser.close)

    try:
        sub_agent_shutdown = await asyncio.to_thread(
            runtime.sub_agents.shutdown,
            5.0,
        )
        if not sub_agent_shutdown.get("ok"):
            runtime.logs.emit_log(
                "warn",
                "subagent",
                "Sub-agent shutdown reached its bounded deadline.",
                {
                    "timedOutTaskIds": sub_agent_shutdown.get("timedOutTaskIds") or [],
                    "timedOutContinuationTaskIds": (
                        sub_agent_shutdown.get("timedOutContinuationTaskIds") or []
                    ),
                    "cancellationErrors": sub_agent_shutdown.get("cancellationErrors") or [],
                },
            )
    except Exception as exc:  # noqa: BLE001 - remaining app owners still require shutdown.
        runtime.logs.emit_log(
            "warn",
            "subagent",
            "Sub-agent shutdown had a warning.",
            {},
        )

    if SUB_AGENT_CONTINUATION_REPLAY_TASK is not None:
        try:
            await asyncio.wait_for(
                asyncio.shield(SUB_AGENT_CONTINUATION_REPLAY_TASK),
                timeout=1.0,
            )
        except (asyncio.CancelledError, TimeoutError):
            SUB_AGENT_CONTINUATION_REPLAY_TASK.cancel()
            pass
        SUB_AGENT_CONTINUATION_REPLAY_TASK = None

    try:
        shell_shutdown = await asyncio.to_thread(runtime.shell.shutdown)
        if shell_shutdown.pending_count:
            runtime.logs.emit_log(
                "warn",
                "agent",
                "Shell process shutdown reached its bounded deadline.",
                {
                    "processSnapshotCount": shell_shutdown.snapshot_count,
                    "terminatedProcessCount": shell_shutdown.terminated_count,
                    "pendingProcessCount": shell_shutdown.pending_count,
                },
            )
    except Exception as exc:  # noqa: BLE001 - shutdown remains best-effort after stopping admission.
        runtime.logs.emit_log(
            "warn",
            "agent",
            "Shell process shutdown had a warning.",
            {},
        )

    try:
        await asyncio.to_thread(runtime.desktop.stop_embedded_worker)
    except Exception as exc:  # noqa: BLE001 - backend shutdown must remain best-effort.
        runtime.logs.emit_log("warn", "desktop", "Embedded desktop executor shutdown had a warning.", {"error": str(exc)})

    if AGENT_MCP_INIT_TASK is not None and not AGENT_MCP_INIT_TASK.done():
        AGENT_MCP_INIT_TASK.cancel()
        try:
            await AGENT_MCP_INIT_TASK
        except asyncio.CancelledError:
            pass
    AGENT_MCP_INIT_TASK = None
    if STATUS_MONITOR_TASK is not None:
        STATUS_MONITOR_TASK.cancel()
        try:
            await STATUS_MONITOR_TASK
        except asyncio.CancelledError:
            pass
        STATUS_MONITOR_TASK = None
    try:
        goal_shutdown = await runtime.goal_coordinator.shutdown()
        if goal_shutdown.pending_count:
            runtime.logs.emit_log(
                "warn",
                "agent",
                "Background goal drain shutdown reached its bounded deadline.",
                {
                    "drainSnapshotCount": goal_shutdown.snapshot_count,
                    "pendingDrainCount": goal_shutdown.pending_count,
                },
            )
    except Exception as exc:  # noqa: BLE001 - shutdown remains best-effort after stopping admission.
        runtime.logs.emit_log(
            "warn",
            "agent",
            "Background goal drain shutdown had a warning.",
            {},
        )
    if BACKGROUND_GOAL_MONITOR_TASK is not None:
        BACKGROUND_GOAL_MONITOR_TASK.cancel()
        try:
            await BACKGROUND_GOAL_MONITOR_TASK
        except asyncio.CancelledError:
            pass
        BACKGROUND_GOAL_MONITOR_TASK = None
    await runtime.memory_review.host.shutdown()
    await runtime.provider_clients.aclose()
    wake_drains = list(BACKGROUND_GOAL_WAKE_DRAIN_TASKS)
    for task in wake_drains:
        task.cancel()
    if wake_drains:
        await asyncio.gather(*wake_drains, return_exceptions=True)
    BACKGROUND_GOAL_WAKE_DRAIN_TASKS.clear()
    runtime.clear_mcp_mount()
    if engram.active is not None:
        engram.active.close()
