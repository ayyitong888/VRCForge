from __future__ import annotations

import ctypes
from contextlib import AbstractContextManager
import ntpath
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Protocol

from desktop_executor import (
    WINDOWS_DESKTOP_OPERATIONS,
    DesktopActionCancelled,
    DesktopController,
    DesktopExecutorError,
    WindowsDesktopController,
)
from desktop_overlay import WindowsDesktopActivityOverlay


class DesktopActionBrokerError(RuntimeError):
    """Base error raised by the narrow embedded-worker broker contract."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class DesktopActionBrokerPort(Protocol):
    """In-process broker operations required by the app-owned worker."""

    def register_desktop_bridge(self, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def heartbeat_desktop_bridge(self, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def unregister_desktop_bridge(self, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def claim_desktop_action(self, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def desktop_action_cancel_requested(self, action_id: str) -> bool: ...

    def authorize_application(self, action: dict[str, Any], app: str, cancelled: Callable[[], bool]) -> None: ...

    def checkpoint_input(self, action: dict[str, Any]) -> str: ...

    def desktop_capture_lease(self, action_id: str = "") -> AbstractContextManager[None]: ...

    def request_desktop_action_cancel(
        self,
        action_id: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def complete_desktop_action(self, params: dict[str, Any] | None = None) -> dict[str, Any]: ...


class EmbeddedDesktopWorker:
    def __init__(
        self,
        broker: DesktopActionBrokerPort,
        capture_dir: Path,
        *,
        on_actions_changed: Callable[[], None] | None = None,
        on_turn_stopped: Callable[[dict[str, Any]], None] | None = None,
        controller_factory: Callable[[Path], DesktopController] | None = None,
        poll_interval_seconds: float = 0.2,
        heartbeat_interval_seconds: float = 10.0,
    ) -> None:
        self.broker = broker
        self.capture_dir = capture_dir
        self.on_actions_changed = on_actions_changed
        self.on_turn_stopped = on_turn_stopped
        self._uses_default_controller = controller_factory is None
        self.controller_factory = controller_factory or (lambda path: WindowsDesktopController(path))
        self.poll_interval_seconds = max(0.05, poll_interval_seconds)
        self.heartbeat_interval_seconds = max(1.0, heartbeat_interval_seconds)
        self._stop_event = threading.Event()
        self._state_lock = threading.RLock()
        self._worker_thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._controller: DesktopController | None = None
        self._activity_overlay: WindowsDesktopActivityOverlay | None = None
        self._bridge_id = ""
        self._bridge_credential = ""
        self._current_action_id = ""
        self._last_error = ""

    @property
    def available(self) -> bool:
        return sys.platform == "win32" and hasattr(ctypes, "WinDLL")

    def start(self) -> dict[str, Any]:
        with self._state_lock:
            if self._worker_thread is not None and self._worker_thread.is_alive():
                return self.status()
            if not self.available and self._uses_default_controller:
                self._last_error = "The native desktop executor is available only on Windows."
                return self.status()
            self._stop_event.clear()
            self._controller = self.controller_factory(self.capture_dir)
            self._activity_overlay = WindowsDesktopActivityOverlay() if self._uses_default_controller and self.available else None
            self._register_bridge()
            self._worker_thread = threading.Thread(target=self._worker_loop, name="vrcforge-desktop-worker", daemon=True)
            self._heartbeat_thread = threading.Thread(target=self._heartbeat_loop, name="vrcforge-desktop-heartbeat", daemon=True)
            self._worker_thread.start()
            self._heartbeat_thread.start()
            return self.status()

    def stop(self, timeout: float = 5.0) -> dict[str, Any]:
        self._stop_event.set()
        if self._activity_overlay is not None:
            self._activity_overlay.hide()
        for thread in (self._worker_thread, self._heartbeat_thread):
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.1, timeout))
        with self._state_lock:
            alive = [
                thread.name
                for thread in (self._worker_thread, self._heartbeat_thread)
                if thread is not None and thread.is_alive()
            ]
            if alive:
                self._last_error = "Desktop executor threads did not stop: " + ", ".join(alive)
                return {**self.status(), "stopBlocked": True, "aliveThreads": alive}
            bridge_id = self._bridge_id
            credential = self._bridge_credential
            self._worker_thread = None
            self._heartbeat_thread = None
            self._current_action_id = ""
            self._activity_overlay = None
            if bridge_id and credential:
                try:
                    self.broker.unregister_desktop_bridge(
                        {"bridgeId": bridge_id, "bridgeCredential": credential}
                    )
                except DesktopActionBrokerError:
                    pass
            self._bridge_id = ""
            self._bridge_credential = ""
            return self.status()

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            overlay_info = self._activity_overlay.diagnostics() if self._activity_overlay is not None else {}
            return {
                "available": self.available,
                "running": bool(self._worker_thread and self._worker_thread.is_alive()),
                "bridgeId": self._bridge_id,
                "currentActionId": self._current_action_id,
                "nativeOverlay": bool(self._activity_overlay),
                "nativeOverlayInfo": overlay_info,
                "lastError": self._last_error,
                "operations": sorted(WINDOWS_DESKTOP_OPERATIONS),
            }

    def _register_bridge(self) -> None:
        registration = self.broker.register_desktop_bridge(
            {
                "name": "VRCForge Windows Desktop",
                "provider": "embedded-ctypes-win32",
                "capabilities": ["computer_use", "desktop_rescue"],
                "operations": sorted(WINDOWS_DESKTOP_OPERATIONS),
            }
        )
        self._bridge_id = str(registration["bridge"]["bridgeId"])
        self._bridge_credential = str(registration["bridgeCredential"])
        self._last_error = ""

    def _credentials(self) -> tuple[str, str]:
        with self._state_lock:
            return self._bridge_id, self._bridge_credential

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(self.heartbeat_interval_seconds):
            bridge_id, credential = self._credentials()
            if not bridge_id or not credential:
                continue
            try:
                self.broker.heartbeat_desktop_bridge(
                    {"bridgeId": bridge_id, "bridgeCredential": credential}
                )
            except DesktopActionBrokerError as exc:
                with self._state_lock:
                    self._last_error = str(exc)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            bridge_id, credential = self._credentials()
            if not bridge_id or not credential:
                self._stop_event.wait(self.poll_interval_seconds)
                continue
            try:
                claim = self.broker.claim_desktop_action(
                    {
                        "bridgeId": bridge_id,
                        "bridgeCredential": credential,
                        "actions": ["computer_use", "desktop_rescue"],
                        "claimRequestId": f"embedded-{time.monotonic_ns()}",
                    }
                )
            except DesktopActionBrokerError as exc:
                with self._state_lock:
                    self._last_error = str(exc)
                self._stop_event.wait(self.poll_interval_seconds)
                continue
            action = claim.get("action")
            if not isinstance(action, dict):
                self._stop_event.wait(self.poll_interval_seconds)
                continue
            self._execute_claimed_action(bridge_id, credential, action)

    def _execute_claimed_action(
        self,
        bridge_id: str,
        credential: str,
        action: dict[str, Any],
    ) -> None:
        action_id = str(action.get("actionId") or "")
        with self._state_lock:
            self._current_action_id = action_id
        self._notify_changed()
        status = "completed"
        result: dict[str, Any] = {}
        error = ""
        overlay = self._activity_overlay
        current_app = ""
        current_step = ""
        try:
            if self._controller is None:
                raise DesktopExecutorError("Desktop controller is not initialized.")
            if overlay is not None:
                action_params = action.get("params") or {}
                visual_theme = str(action_params.get("_visualTheme") or "light")
                visual_accent = str(action_params.get("_visualAccent") or "")
                current_app = ntpath.splitext(ntpath.basename(str(action_params.get("app") or "")))[0]
                overlay.show(
                    lambda: self._cancel_from_overlay(action),
                    theme=visual_theme,
                    accent=visual_accent,
                    appearance=action_params.get("_visualAppearance"),
                    app_name=current_app,
                )
                overlay.update(state="running")
            native_action = dict(action)
            if isinstance(self._controller, WindowsDesktopController):
                native_action["_authorizeApplication"] = self.broker.authorize_application
                native_action["_checkpointInput"] = self.broker.checkpoint_input
                native_action["_captureGuard"] = lambda: self.broker.desktop_capture_lease(action_id)
                if overlay is not None:
                    def report_step(*, target_hwnd: int | None, app_name: str | None, step_label: str) -> None:
                        nonlocal current_app, current_step
                        if app_name is not None:
                            current_app = app_name
                        current_step = step_label
                        overlay.update(
                            state="running", target_hwnd=target_hwnd, app_name=app_name, step_label=step_label,
                        )

                    def handoff(app: str, resume: Callable[[], None] | None) -> None:
                        overlay.update(
                            state="waiting_for_user" if resume is not None else "running",
                            app_name=current_app or ntpath.splitext(ntpath.basename(app))[0],
                            step_label="" if resume is not None else current_step,
                            confirm_callback=resume,
                        )

                    native_action["_desktopActivityHandoff"] = handoff
                    native_action["_desktopProgress"] = report_step
            result = self._controller.execute(
                native_action,
                lambda: self._stop_event.is_set() or self.broker.desktop_action_cancel_requested(action_id),
            )
            if self.broker.desktop_action_cancel_requested(action_id):
                status = "cancelled"
                result = {}
        except DesktopActionCancelled as exc:
            status = "cancelled"
            error = str(exc)
            result = self._failure_facts(exc)
        except DesktopExecutorError as exc:
            status = "failed"
            error = str(exc)
            result = self._failure_facts(exc)
        except Exception as exc:  # noqa: BLE001 - claimed actions must always settle.
            status = "failed"
            error = str(exc)
        try:
            self.broker.complete_desktop_action(
                {
                    "bridgeId": bridge_id,
                    "bridgeCredential": credential,
                    "actionId": action_id,
                    "status": status,
                    "result": result,
                    "error": error,
                }
            )
            with self._state_lock:
                self._last_error = error if status == "failed" else ""
        except DesktopActionBrokerError as exc:
            with self._state_lock:
                self._last_error = str(exc)
        finally:
            if overlay is not None:
                if status == "completed":
                    overlay.update(state="completed", steps=int(result.get("stepCount") or 1))
                else:
                    overlay.update(state="error", step_label=error)
            with self._state_lock:
                self._current_action_id = ""
            self._notify_changed()

    @staticmethod
    def _failure_facts(exc: DesktopExecutorError) -> dict[str, Any]:
        return {
            "mutationStarted": exc.mutation_started,
            "failedStepMutationStarted": exc.failed_step_mutation_started,
            "retryable": exc.retryable and not exc.mutation_started,
            **({"steps": exc.completed_steps} if exc.completed_steps else {}),
        }

    def _cancel_from_overlay(self, action: dict[str, Any]) -> None:
        action_id = str(action.get("actionId") or "")
        try:
            self.broker.request_desktop_action_cancel(
                action_id,
                {"reason": "User stopped Computer Use from the desktop overlay."},
            )
        except DesktopActionBrokerError:
            pass
        if action.get("turnId") and action.get("clientTurnId") and self.on_turn_stopped is not None:
            self.on_turn_stopped({key: action[key] for key in ("turnId", "clientTurnId", "sessionId")})
        self._notify_changed()

    def _notify_changed(self) -> None:
        if self.on_actions_changed is None:
            return
        try:
            self.on_actions_changed()
        except Exception:
            pass


def desktop_executor_enabled() -> bool:
    value = os.environ.get("VRCFORGE_DESKTOP_EXECUTOR", "").strip().lower()
    if value in {"0", "false", "off", "disabled"}:
        return False
    if value in {"1", "true", "on", "enabled"}:
        return True
    return sys.platform == "win32" and "pytest" not in sys.modules
