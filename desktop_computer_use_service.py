from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from backend.desktop.browser import execute_browser_turn
from backend.desktop.browser_service import BrowserService
from desktop_capture import screenshot_identity
from desktop_executor import DesktopActionCancelled, DesktopController, DesktopExecutorError
from desktop_overlay import DesktopOverlayError, WindowsDesktopActivityOverlay
from desktop_overlay_visuals import load_managed_theme_appearance
from desktop_operations import (
    DESKTOP_INTERACTIVE_OPERATIONS,
    DESKTOP_REPLAY_SAFE_OPERATIONS,
    canonical_desktop_operation,
    canonical_desktop_params,
)
from desktop_worker import DesktopActionBrokerError, EmbeddedDesktopWorker, desktop_executor_enabled
from unity_editor_window_probe import resolve_unity_project_process_id


AGENT_DESKTOP_ACTION_MAX_ITEMS = 120
DESKTOP_BRIDGE_HEARTBEAT_TTL_SECONDS = 45
DESKTOP_BRIDGE_ACTION_TYPES = {"desktop_rescue", "computer_use"}
DESKTOP_ACTION_PARAMS_MAX_BYTES = 64 * 1024
DESKTOP_ACTION_RESULT_MAX_BYTES = 128 * 1024
DESKTOP_ACTION_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
UNITY_DESKTOP_OBSERVATIONS = {"list_windows", "get_window", "window_state", "inspect_window", "read_snapshot", "screenshot", "ocr_screenshot", "wait", "focus_window"}
UNITY_DESKTOP_INPUTS = DESKTOP_INTERACTIVE_OPERATIONS - {"launch_app", "focus_window"}
DESKTOP_ACTION_CLEARABLE_FIELDS = {
    "bridgeId",
    "bridgeName",
    "provider",
    "claimRequestId",
    "claimedAt",
    "error",
    "result",
    "resultSummary",
}


def _ensure_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _ensure_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_utc_timestamp(value: str) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True, slots=True)
class DesktopComputerUsePorts:
    """Frozen host capabilities used by the app-lifetime Desktop owner."""

    shared_state_lock: threading.RLock
    ensure_config: Callable[[], Any]
    runtime_cancel_requested: Callable[..., bool]
    signal_background_activity: Callable[[str], None]
    has_tool: Callable[[str], bool]
    call_tool: Callable[[str, dict[str, Any], str], dict[str, Any]]
    run_vision_analysis: Callable[[str, list[dict[str, Any]]], dict[str, Any]]
    build_screenshot_attachment: Callable[[Path, Path], dict[str, Any]]
    append_jsonl: Callable[[Path, str, dict[str, Any]], dict[str, Any]]
    read_jsonl: Callable[[Path, int], list[dict[str, Any]]]
    summarize_text: Callable[[str, int], str]
    summarize_params: Callable[[Any], dict[str, Any]]
    redact_sensitive: Callable[[Any], Any]
    normalize_filesystem_path: Callable[[str], str]
    normalize_execution_mode: Callable[[Any], str]
    create_input_checkpoint: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    save_config: Callable[[Any], None] | None = None
    error_factory: Callable[[str, int], Exception] = (
        lambda detail, status: DesktopActionBrokerError(detail, status)
    )
    on_actions_changed: Callable[[], None] | None = None
    on_turn_stopped: Callable[[dict[str, Any]], None] | None = None
    controller_factory: Callable[[Path], DesktopController] | None = None


class DesktopComputerUseService:
    """Own Desktop action state, bridge authority, turn scope and worker life."""

    def __init__(
        self,
        audit_dir: Path,
        capture_dir: Path,
        ports: DesktopComputerUsePorts,
    ) -> None:
        self.audit_dir = audit_dir
        self.capture_dir = capture_dir
        self._ports = ports
        self._lock = ports.shared_state_lock
        self._desktop_bridges: dict[str, dict[str, Any]] = {}
        self._desktop_action_payloads: dict[str, dict[str, Any]] = {}
        self._desktop_action_results: dict[str, dict[str, Any]] = {}
        self._desktop_action_projection_cache: dict[str, Any] | None = None
        self._runtime_computer_use_context = threading.local()
        self._desktop_action_condition = threading.Condition(self._lock)
        self._desktop_capture_lock = threading.Lock()
        self._computer_use_turn_grants: dict[str, dict[str, str]] = {}
        self._unity_confirmation: tuple[str, WindowsDesktopActivityOverlay | None] | None = None
        self._app_prompts: dict[str, dict[str, str]] = {}
        self._turn_apps: set[tuple[str, str, str]] = set()
        self.browser = BrowserService()
        self._worker = EmbeddedDesktopWorker(
            self,
            capture_dir,
            on_actions_changed=ports.on_actions_changed,
            on_turn_stopped=ports.on_turn_stopped,
            controller_factory=ports.controller_factory,
        )

    @property
    def desktop_action_log_path(self) -> Path:
        return self.audit_dir / "desktop-actions.jsonl"

    @property
    def desktop_bridge_log_path(self) -> Path:
        return self.audit_dir / "desktop-bridges.jsonl"

    def configure_paths(self, audit_dir: Path) -> None:
        if self.audit_dir != audit_dir:
            self.browser.close()
            self.browser = BrowserService()
        with self._lock:
            self.audit_dir = audit_dir
            self.capture_dir = audit_dir / "desktop-captures"
            self._worker.capture_dir = self.capture_dir
            self._desktop_bridges.clear()
            self._desktop_action_payloads.clear()
            self._desktop_action_results.clear()
            self._desktop_action_projection_cache = None
            self._computer_use_turn_grants.clear()

    @staticmethod
    def embedded_worker_enabled() -> bool:
        return desktop_executor_enabled()

    def start_embedded_worker(self) -> dict[str, Any]:
        return self._worker.start()

    def stop_embedded_worker(self) -> dict[str, Any]:
        with self._lock:
            confirmation_id = self._unity_confirmation[0] if self._unity_confirmation else ""
        if confirmation_id:
            self.dismiss_unity_desktop_confirmation(confirmation_id)
        return self._worker.stop()

    def embedded_worker_status(self) -> dict[str, Any]:
        return self._worker.status()

    def _error(self, message: str, status_code: int = 400) -> Exception:
        return self._ports.error_factory(message, status_code)

    def _text(self, value: Any, limit: int = 240) -> str:
        return self._ports.summarize_text(str(value if value is not None else ""), limit)

    @staticmethod
    def normalize_visual_accent(value: Any) -> str:
        text = str(value or "").strip().lower()
        if not text:
            return ""
        if not text.startswith("#"):
            text = "#" + text
        digits = text[1:]
        if len(digits) == 3 and all(char in "0123456789abcdef" for char in digits):
            digits = "".join(char * 2 for char in digits)
        if len(digits) == 6 and all(char in "0123456789abcdef" for char in digits):
            return "#" + digits
        return ""

    @classmethod
    def normalize_visual_appearance(cls, value: Any) -> dict[str, str | float]:
        source = _ensure_dict(value)
        result: dict[str, str | float] = {}
        for key, choices in (
            ("theme", {"light", "dark"}),
            ("palette", {"default", "ocean", "violet", "sakura", "forest", "sunset", "custom"}),
        ):
            value_text = str(source.get(key) or "").strip().lower()
            if value_text in choices:
                result[key] = value_text
        for key in (
            "background", "accent", "primaryForeground", "card", "border", "mutedSurface", "foreground",
            "muted", "warning", "success", "destructive", "destructiveForeground",
        ):
            color = cls.normalize_visual_accent(source.get(key))
            if color:
                result[key] = color
        radius = source.get("radius")
        if isinstance(radius, (int, float)) and not isinstance(radius, bool) and 0 <= radius <= 24:
            result["radius"] = radius
        return result

    @contextmanager
    def runtime_turn_context(
        self, params: dict[str, Any], *, browser_requested: bool = False, browser_parent_turn_id: str = "",
        browser_adult_confirmed: bool = False, browser_click_target: str = "", browser_click_approved: bool = False,
        browser_available: bool = False, browser_open_decision: tuple[str, str, bool] | None = None,
        desktop_foreground: bool = False,
        desktop_user_instruction: str = "",
    ) -> Iterator[None]:
        context = self._runtime_computer_use_context
        previous = {
            "enabled": bool(getattr(context, "enabled", False)),
            "unity_scope": bool(getattr(context, "unity_scope", False)),
            "unity_task_apps": bool(getattr(context, "unity_task_apps", False)),
            "user_instruction": str(getattr(context, "user_instruction", "")),
            "visual_appearance": getattr(context, "visual_appearance", {}),
            "visual_overrides": getattr(context, "visual_overrides", {}),
            "session_id": str(getattr(context, "session_id", "")),
            "turn_id": str(getattr(context, "turn_id", "")),
            "client_turn_id": str(getattr(context, "client_turn_id", "")),
            "project_root": str(getattr(context, "project_root", "")),
            "browser_requested": bool(getattr(context, "browser_requested", False)),
            "browser_available": bool(getattr(context, "browser_available", False)),
            "browser_foreground": bool(getattr(context, "browser_foreground", False)),
            "browser_open_decision": getattr(context, "browser_open_decision", None),
            "browser_parent_turn_id": str(getattr(context, "browser_parent_turn_id", "")),
            "browser_adult_confirmed": bool(getattr(context, "browser_adult_confirmed", False)),
            "browser_click_target": str(getattr(context, "browser_click_target", "")),
            "browser_click_approved": bool(getattr(context, "browser_click_approved", False)),
        }
        computer_use_requested = bool(params.get("_computerUseRequested"))
        if computer_use_requested:
            self.consume_computer_use_turn_grant(
                str(params.get("_computerUseGrantId") or ""),
                session_id=str(params.get("session_id") or params.get("sessionId") or ""),
                client_turn_id=str(params.get("client_turn_id") or params.get("clientTurnId") or ""),
                project_root=str(
                    params.get("projectRoot")
                    or params.get("project_root")
                    or params.get("projectPath")
                    or ""
                ),
            )
        human_source = _ensure_dict(params.get("_humanUserMessageSource"))
        project_root = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "")
        session_id = str(params.get("session_id") or params.get("sessionId") or "")
        client_turn_id = str(params.get("client_turn_id") or params.get("clientTurnId") or "")
        authenticated_foreground = (
            human_source.get("source") == "app_user_message"
            and human_source.get("sessionId") == session_id and human_source.get("clientTurnId") == client_turn_id
            and self._ports.normalize_filesystem_path(str(human_source.get("projectRoot") or ""))
                == self._ports.normalize_filesystem_path(project_root)
        )
        human_instruction = str(human_source.get("message") or "") if authenticated_foreground else ""
        context.enabled = computer_use_requested and params.get("planMode") is not True
        context.unity_scope = (
            desktop_foreground and params.get("_projectType") == "unity"
            and params.get("planMode") is not True
            and bool(params.get("projectPath") or params.get("projectRoot"))
            and self._worker.available
        )
        instruction = human_instruction or desktop_user_instruction
        context.user_instruction = self._text(instruction, 800)
        context.unity_task_apps = context.unity_scope and (context.enabled or authenticated_foreground)
        context.browser_requested = browser_requested
        context.browser_available = browser_available
        context.browser_foreground = params.get("planMode") is not True and (
            authenticated_foreground or browser_requested or bool(browser_available and browser_parent_turn_id)
        )
        context.browser_open_decision = browser_open_decision
        context.browser_parent_turn_id = browser_parent_turn_id
        context.browser_adult_confirmed = browser_adult_confirmed
        context.browser_click_target = browser_click_target
        context.browser_click_approved = browser_click_approved
        managed = self.normalize_visual_appearance(load_managed_theme_appearance())
        explicit = self.normalize_visual_appearance(params.get("_computerUseVisualAppearance"))
        scalar_overrides = self.normalize_visual_appearance({
            "theme": params.get("_computerUseVisualTheme"), "accent": params.get("_computerUseVisualAccent"),
        })
        context.visual_overrides = {**explicit, **scalar_overrides}
        context.visual_appearance = {**managed, **context.visual_overrides}
        context.session_id = session_id
        context.turn_id = ""
        context.client_turn_id = client_turn_id
        context.project_root = project_root
        try:
            yield
        finally:
            with self._lock:
                self._turn_apps = {key for key in self._turn_apps if key[:2] != (context.session_id, context.turn_id)}
            for key, value in previous.items():
                setattr(context, key, value)

    def bind_runtime_identity(self, *, session_id: str, turn_id: str, client_turn_id: str) -> None:
        context = self._runtime_computer_use_context
        context.session_id = session_id
        context.turn_id = turn_id
        context.client_turn_id = client_turn_id

    @staticmethod
    def desktop_action_operations(params: dict[str, Any]) -> list[str]:
        operation = canonical_desktop_operation(params.get("operation"))
        operations = [operation] if operation else []
        if operation == "sequence":
            operations.extend(
                canonical_desktop_operation(step.get("operation"))
                for step in _ensure_list(params.get("steps"))
                if isinstance(step, dict)
            )
        return [item for item in operations if item]

    @classmethod
    def desktop_action_is_replay_safe(cls, params: dict[str, Any]) -> bool:
        operations = cls.desktop_action_operations(params)
        return bool(operations) and all(item in DESKTOP_REPLAY_SAFE_OPERATIONS for item in operations)

    @classmethod
    def desktop_action_is_interactive(cls, params: dict[str, Any]) -> bool:
        return any(item in DESKTOP_INTERACTIVE_OPERATIONS for item in cls.desktop_action_operations(params))

    @staticmethod
    def desktop_action_captures(params: dict[str, Any]) -> bool:
        def captures(step: dict[str, Any]) -> bool:
            operation = canonical_desktop_operation(step.get("operation"))
            if operation == "screenshot":
                return True
            if operation == "ocr_screenshot":
                return not str(step.get("screenshotId") or step.get("screenshot_id") or "").strip()
            if operation == "inspect_window":
                return step.get("includeScreenshot", step.get("include_screenshot")) is True
            return (
                operation == "window_state" and step.get("includeScreenshot", step.get("include_screenshot", True)) is not False
            )

        if canonical_desktop_operation(params.get("operation")) == "sequence":
            return any(captures(step) for step in _ensure_list(params.get("steps")) if isinstance(step, dict))
        return captures(params)

    @classmethod
    def desktop_action_params_audit(cls, params: dict[str, Any]) -> dict[str, Any]:
        operations = cls.desktop_action_operations(params)
        text_length = 0
        if isinstance(params.get("text"), str):
            text_length += len(str(params.get("text") or ""))
        if isinstance(params.get("value"), str):
            text_length += len(str(params.get("value") or ""))
        for step in _ensure_list(params.get("steps")):
            if isinstance(step, dict) and isinstance(step.get("text"), str):
                text_length += len(str(step.get("text") or ""))
            if isinstance(step, dict) and isinstance(step.get("value"), str):
                text_length += len(str(step.get("value") or ""))
        return {
            "operation": operations[0] if operations else "",
            "operations": operations[:32],
            "stepCount": len(_ensure_list(params.get("steps"))) if operations[:1] == ["sequence"] else 0,
            "textLength": text_length,
            "parameterKeys": sorted(str(key) for key in params if str(key) not in {"text", "steps"})[:32],
        }

    @classmethod
    def desktop_action_result_audit(cls, result: dict[str, Any]) -> dict[str, Any]:
        scalar_keys = {
            "operation", "count", "stepCount", "characterCount", "width", "height",
            "format", "durationMs", "clicks", "button", "repeat", "sampleColorCount",
            "frameWarning", "artifactRelativePath",
            "mutationStarted", "failedStepMutationStarted", "retryable",
        }
        summary = {
            key: value
            for key, value in result.items()
            if key in scalar_keys and isinstance(value, (str, int, float, bool))
        }
        steps = _ensure_list(result.get("steps"))
        if steps:
            summary["steps"] = [
                {
                    "index": int(step.get("index") or index + 1),
                    "operation": str(step.get("operation") or ""),
                    "result": cls.desktop_action_result_audit(_ensure_dict(step.get("result"))),
                }
                for index, step in enumerate(steps[:32])
                if isinstance(step, dict)
            ]
        summary["resultKeys"] = sorted(str(key) for key in result)[:32]
        return summary

    @staticmethod
    def desktop_action_result_payload(value: Any) -> dict[str, Any]:
        current = _ensure_dict(value)
        for _ in range(3):
            nested = _ensure_dict(current.get("result"))
            if not nested:
                break
            current = nested
        return current

    @staticmethod
    def failed_action_execution(facts: dict[str, Any]) -> dict[str, Any]:
        mutation_started = facts.get("mutationStarted")
        if mutation_started is False:
            retryable = facts.get("retryable") is not False
            return {"status": "not_executed", "errorCode": "desktop_preflight_rejected",
                    "failurePhase": "preflight", "mutationStarted": False, "committed": False,
                    "commitState": "not_started", "safeToRetry": retryable, "retryable": retryable}
        if mutation_started is not True:
            return {}
        if facts.get("failedStepMutationStarted") is False:
            return {"status": "partial", "errorCode": "desktop_execution_partial",
                    "mutationStarted": True, "mutationApplied": True, "commitState": "partial",
                    "safeToRetry": False, "retryable": False}
        return {"status": "unknown", "errorCode": "desktop_execution_unknown",
                "mutationStarted": True, "commitState": "unknown", "safeToRetry": False, "retryable": False}

    def desktop_action_vision_analysis(self, message: str, value: Any) -> dict[str, Any] | None:
        result = self.desktop_action_result_payload(value)
        def screenshot_for(candidate: dict[str, Any]) -> dict[str, Any] | None:
            operation = canonical_desktop_operation(candidate.get("operation"))
            if operation == "screenshot":
                return candidate
            if operation == "window_state":
                screenshot = _ensure_dict(candidate.get("screenshot"))
                if candidate.get("includeScreenshot") is False:
                    return None
                return screenshot if screenshot.get("operation") == "screenshot" else {}
            if operation == "inspect_window":
                for menu in _ensure_list(candidate.get("menus")):
                    facts = _ensure_dict(_ensure_dict(menu).get("facts"))
                    screenshot = _ensure_dict(facts.get("screenshot"))
                    handle = facts.get("windowHandle")
                    if (
                        screenshot.get("operation") == "screenshot"
                        and screenshot.get("artifactPath")
                        and type(handle) is int and handle > 0
                        and screenshot.get("windowHandle") == handle
                        and str(screenshot.get("id") or "").strip()
                    ):
                        return screenshot
                return None
            if operation == "sequence":
                for step in reversed(_ensure_list(candidate.get("steps"))[:32]):
                    step = _ensure_dict(step)
                    nested = self.desktop_action_result_payload(step.get("result"))
                    image = screenshot_for(nested)
                    if image is not None or nested.get("operation") == "window_state":
                        return image
                    if step.get("operation") in {"screenshot", "window_state"}:
                        return {}
            return None

        screenshot = screenshot_for(result)
        if screenshot is None:
            return None
        if not screenshot.get("artifactPath"):
            return {
                "schema": "vrcforge.vision_analysis.v1", "status": "error",
                "reason": "desktop_screenshot_unavailable", "imageCount": 0,
                "error": "The latest desktop capture did not return an image.",
            }
        try:
            attachment = self._ports.build_screenshot_attachment(
                Path(str(screenshot.get("artifactPath"))),
                self.capture_dir,
            )
        except (OSError, ValueError) as exc:
            return {
                "schema": "vrcforge.vision_analysis.v1",
                "status": "error",
                "reason": "desktop_screenshot_unreadable",
                "error": self._text(exc, 300),
                "imageCount": 1,
            }
        image_note = f"{attachment.get('width')}x{attachment.get('height')}px"
        if (attachment.get("originalWidth"), attachment.get("originalHeight")) != (
            attachment.get("width"), attachment.get("height")
        ):
            image_note += f" from {attachment.get('originalWidth')}x{attachment.get('originalHeight')}px capture"
        identity = screenshot_identity(screenshot)
        if identity:
            image_note += "; " + ", ".join(f"{key}={self._text(value, 160)}" for key, value in identity.items())
        return self._ports.run_vision_analysis(
            f"{self._text(message, 1200)}\nImage: {image_note}. "
            "Usually 1-3 lines: visible facts, blockers, uncertainty. Transcribe only relevant text. "
            "Occlusion needs visible overlap cutting off each object's own edge, not just its container. "
            "Adjacent regions don't count. Don't guess hidden content. "
            "Report popups separately. Blocked input needs modal evidence. "
            "Give coordinates only on request. Coordinates use image pixels. "
            "Full detail if requested.",
            [attachment],
        )

    # Content-first budgets for the model-facing observation. The document or
    # selection text is what the agent usually needs; structural element lists
    # must never crowd it out, and any drop must be announced with a recovery
    # path instead of silently clamping (general-agent positioning).
    OBSERVATION_TEXT_BUDGET = 9000
    OBSERVATION_TOTAL_BUDGET = 24000

    def desktop_action_observation(self, value: Any) -> str:
        envelope = _ensure_dict(value)
        result = self.desktop_action_result_payload(value)
        envelope_error = str(envelope.get("error") or "").strip()
        envelope_status = str(envelope.get("status") or "").strip()
        if not result:
            # Failed/cancelled envelopes carry the reason on the outer row while
            # .result is empty; without this branch the model never sees why the
            # action settled (the "blocked silently" failure class).
            if envelope_error or envelope_status:
                return self._text(
                    f"status={envelope_status or 'unknown'}; error={envelope_error or '(no error detail)'}",
                    1200,
                )
            return ""
        document_text = str(result.get("documentText") or "")
        if len(document_text) > self.OBSERVATION_TEXT_BUDGET:
            # read_snapshot offsets count the original Python string. The
            # observation can show less than the returned page, so its cursor
            # and end flag must describe that displayed prefix, not the page.
            text_offset = int(result.get("textOffset") or 0)
            shown_end = text_offset + self.OBSERVATION_TEXT_BUDGET
            result = {
                **result,
                "textOffset": text_offset,
                "nextTextOffset": shown_end,
                "documentTextEndReached": False,
                "summary": (
                    f"Snapshot text chars {text_offset}–{shown_end} of "
                    f"{result.get('documentTextLength', text_offset + len(document_text))} captured chars."
                ),
            }
        parts: list[str] = []
        if envelope_error and envelope_status != "completed":
            parts.append(f"error={self._text(envelope_error, 1200)}")
        if envelope.get("errorCode") and envelope_status in {"not_executed", "partial", "unknown"}:
            parts.append(f"status={envelope_status}; mutationStarted={envelope.get('mutationStarted')}")
        notices: list[str] = []
        for key in (
            "operation", "status", "summary", "count", "stepCount", "width", "height",
            "visionWidth", "visionHeight", "capturedAt", "consumedScreenshotId",
            "ocrEngine", "ocrUnavailableReason", "language",
            "windowHandle", "x", "y", "left", "top", "durationMs", "snapshotId",
            "frameWarning", "inputReady", "ownerWindowHandle", "rootOwnerWindowHandle", "minimized", "foreground",
            "elementOffset", "elementCount", "nextElementOffset",
            "textOffset", "documentTextLength", "nextTextOffset", "documentTextEndReached",
            "documentArtifactPath", "documentArtifactChars",
        ):
            item = result.get(key)
            if item not in (None, ""):
                parts.append(f"{key}={self._text(item, 240)}")
        if result.get("operation") == "screenshot" and result.get("id"):
            parts.append(f"screenshotId={self._text(result['id'], 160)}")
        snapshot_id = str(result.get("snapshotId") or "")
        page_hint = (
            f"page it with agent_desktop_action read_snapshot snapshotId={snapshot_id}"
            if snapshot_id
            else "re-call agent_desktop_action inspect_window to capture a snapshot first"
        )
        for key in ("documentText", "selectedText"):
            raw = str(result.get(key) or "")
            if not raw:
                continue
            shown = raw[: self.OBSERVATION_TEXT_BUDGET]
            parts.append(f"{key}={shown}")
            if len(shown) < len(raw):
                continuation = (
                    f"{page_hint} textOffset={result['nextTextOffset']}"
                    if key == "documentText"
                    else "selection excerpt; document paging offsets do not apply"
                )
                notices.append(
                    f"{key} truncated to {len(shown)} of {len(raw)} chars ({continuation})"
                )
        if str(result.get("documentText") or ""):
            # The model must know whether reading is finished; a cap hit must
            # never masquerade as end-of-document.
            next_text_offset = result.get("nextTextOffset")
            end_flag = result.get("documentTextEndReached")
            end_flag_unknown = "documentTextEndReached" in result and end_flag is None
            if next_text_offset not in (None, ""):
                notices.append(f"more text remains in this snapshot ({page_hint} textOffset={next_text_offset})")
            elif end_flag is False:
                notices.append(
                    "documentTextEndReached=false: more text exists beyond this snapshot; "
                    "continue with read_snapshot (it reads further from the live document into the same snapshot)"
                )
            if end_flag_unknown:
                notices.append(
                    "documentTextEndReached=unknown: the body text came from an element-name fallback "
                    "(this window exposes no TextPattern document); the true document end cannot be proven"
                )
            artifact_path = str(result.get("documentArtifactPath") or "")
            reading_unfinished = end_flag is not True or next_text_offset not in (None, "")
            if artifact_path and reading_unfinished:
                notices.append(
                    f"full captured text saved at {artifact_path}; page it with vrcforge_read_text_file if readable there"
                )
        elif "documentTextEndReached" in result and result["documentTextEndReached"] is None:
            notices.append(
                "documentTextEndReached=unknown: no readable body text was found in this window "
                "(no TextPattern document); treat the body as unreadable rather than finished"
            )
        apps = [item for item in _ensure_list(result.get("apps")) if isinstance(item, dict)][:30]
        if apps:
            parts.append(
                "apps="
                + json.dumps(
                    [
                        {
                            "displayName": self._text(item.get("displayName") or item.get("name"), 120),
                            "id": self._text(item.get("id") or item.get("appId"), 300),
                            "isRunning": bool(item.get("isRunning")),
                            "windows": [
                                {
                                    "windowHandle": window.get("windowHandle"),
                                    "title": self._text(window.get("title"), 140),
                                    "processId": window.get("processId"),
                                }
                                for window in _ensure_list(item.get("windows"))[:6]
                                if isinstance(window, dict)
                            ],
                        }
                        for item in apps
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        windows = [item for item in _ensure_list(result.get("windows")) if isinstance(item, dict)]
        shown_windows = windows[:12]
        if shown_windows:
            parts.append(
                "windows="
                + json.dumps(
                    [
                        {
                            "windowHandle": item.get("windowHandle"),
                            "title": self._text(item.get("title"), 160),
                            "className": self._text(item.get("className"), 80),
                            "processId": item.get("processId"),
                            "rect": item.get("rect"),
                            "ownerWindowHandle": item.get("ownerWindowHandle"),
                            "rootOwnerWindowHandle": item.get("rootOwnerWindowHandle"),
                            "minimized": item.get("minimized"),
                            "foreground": item.get("foreground"),
                        }
                        for item in shown_windows
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        if len(shown_windows) < len(windows):
            notices.append(
                f"windows truncated: shown {len(shown_windows)} of {len(windows)} returned "
                "(re-call list_windows with processId or titleContains to narrow the results)"
            )
        controls = [item for item in _ensure_list(result.get("controls")) if isinstance(item, dict)]
        shown_controls = controls[:80]
        if shown_controls:
            parts.append(
                "elements="
                + json.dumps(
                    [
                        {
                            "index": item.get("index"),
                            "name": self._text(item.get("name") or item.get("title"), 240),
                            "automationId": self._text(item.get("automationId"), 100),
                            "controlType": self._text(item.get("controlType") or item.get("className"), 80),
                            "enabled": item.get("enabled"),
                            "offscreen": item.get("offscreen"),
                            "focused": item.get("focused"),
                            "rect": item.get("rect"),
                        }
                        for item in shown_controls
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
        if len(controls) > len(shown_controls) or result.get("truncated"):
            walk_note = (
                "; UIA walk hit its limit, re-call inspect_window with a higher limit (up to 500) for a fresh snapshot"
                if result.get("truncated")
                else ""
            )
            notices.append(
                f"elements truncated: shown {len(shown_controls)} of {len(controls)} enumerated{walk_note}"
                f" ({page_hint} offset={len(shown_controls)} reads the same stable snapshot)"
            )
        ocr_items = [item for item in _ensure_list(result.get("items")) if isinstance(item, dict)]
        if result.get("ocrEngine") and ocr_items:
            shown_ocr = ocr_items[:80]
            parts.append(
                "ocrAnchors="
                + json.dumps(
                    [
                        {
                            "index": item.get("index"),
                            "text": self._text(item.get("text"), 120),
                            "visionCenter": item.get("visionCenter"),
                            "visionRect": item.get("visionRect"),
                            "xRatio": item.get("xRatio"),
                            "yRatio": item.get("yRatio"),
                        }
                        for item in shown_ocr
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
            )
            if len(ocr_items) > len(shown_ocr) or result.get("truncated"):
                notices.append(
                    f"ocrAnchors truncated: shown {len(shown_ocr)} of {result.get('total', len(ocr_items))} items"
                    f" (re-call ocr_screenshot with search or offset={result.get('nextOffset', len(shown_ocr))})"
                )
        steps = [item for item in _ensure_list(result.get("steps")) if isinstance(item, dict)][:32]
        if steps:
            step_summaries = []
            for index, step in enumerate(steps, start=1):
                nested = self.desktop_action_observation(step.get("result"))
                step_summaries.append(
                    f"{int(step.get('index') or index)}:{step.get('operation') or ''}({nested})"
                )
            parts.append("steps=" + " | ".join(step_summaries))
        for nested_key in ("screenshot", "accessibility", "ocr"):
            nested = _ensure_dict(result.get(nested_key))
            if nested:
                parts.append(f"{nested_key}=({self.desktop_action_observation(nested)})")
        window = _ensure_dict(result.get("window"))
        if window:
            fields = ("windowHandle", "title", "className", "processId", "rect", "minimized", "foreground",
                      "ownerWindowHandle", "rootOwnerWindowHandle")
            parts.append("window=" + json.dumps({key: window[key] for key in fields if key in window}, ensure_ascii=False))
        observation = "; ".join(parts)
        if len(observation) > self.OBSERVATION_TOTAL_BUDGET:
            observation = observation[: self.OBSERVATION_TOTAL_BUDGET]
            notices.insert(0, f"observation truncated at {self.OBSERVATION_TOTAL_BUDGET} chars")
        if notices:
            observation += "; truncationNotice=" + " | ".join(notices)
        return observation

    def _append_desktop_action_event(self, event: dict[str, Any]) -> dict[str, Any]:
        with self._desktop_action_condition:
            row = self._ports.append_jsonl(
                self.desktop_action_log_path,
                "vrcforge.desktop_action.v1",
                event,
            )
            self._desktop_action_condition.notify_all()
            return row

    def _desktop_action_with_payload(self, row: dict[str, Any]) -> dict[str, Any]:
        action_id = str(row.get("actionId") or "")
        payload = self._desktop_action_payloads.get(action_id)
        return {**row, **({"params": payload} if payload is not None else {})}

    def computer_use_turn_active(self) -> bool:
        return self.unity_desktop_turn_active() or bool(getattr(self._runtime_computer_use_context, "enabled", False))

    def unity_desktop_turn_active(self) -> bool:
        return bool(getattr(self._runtime_computer_use_context, "unity_scope", False))

    def _general_desktop_enabled(self, config: Any = None) -> bool:
        config = config or self._ports.ensure_config()
        return bool(config.developer_options_enabled and config.computer_use_enabled)

    def unity_desktop_task_apps_active(self) -> bool:
        return bool(getattr(self._runtime_computer_use_context, "unity_task_apps", False)) and self._general_desktop_enabled()

    def computer_use_model_invocable(self, config: Any = None) -> bool:
        return not self.computer_use_activation_reason(config)

    def computer_use_activation_reason(self, config: Any = None) -> str:
        if self.unity_desktop_turn_active():
            return ""
        config = config or self._ports.ensure_config()
        if not config.developer_options_enabled or not config.computer_use_enabled:
            return "Computer Use is disabled. Enable it in Developer Options to use Desktop Rescue."
        if not self.computer_use_turn_active():
            return "Computer Use is enabled, but this turn has no user-issued Desktop Rescue grant."
        return ""

    def browser_model_invocable(self) -> bool:
        context = self._runtime_computer_use_context
        session_id = getattr(context, "session_id", "")
        client_turn_id = getattr(context, "client_turn_id", "")
        parent_turn_id = getattr(context, "browser_parent_turn_id", "")
        return bool(session_id and client_turn_id and (
            getattr(context, "browser_requested", False)
            or getattr(context, "browser_available", False)
            or getattr(context, "browser_open_decision", None)
            or (parent_turn_id and self.browser.can_resume(session_id, client_turn_id, parent_turn_id))
        ))

    def browser_adult_confirmed(self) -> bool:
        return bool(getattr(self._runtime_computer_use_context, "browser_adult_confirmed", False))

    def run_browser_tool(self, params: dict[str, Any]) -> dict[str, Any]:
        if not self.browser_model_invocable():
            raise self._error("Browser access is available in a foreground App conversation.", 403)
        context = self._runtime_computer_use_context
        config = self._ports.ensure_config()
        full_permission = context.browser_foreground and (
            self._ports.normalize_execution_mode(config.execution_mode) == "roslyn_full_auto"
        )
        return execute_browser_turn(
            self.browser, context, params, full_permission=full_permission,
            cancel_requested=self._ports.runtime_cancel_requested,
        )

    def release_browser_turn(self) -> None:
        context = self._runtime_computer_use_context
        session_id, client_turn_id = context.session_id, context.client_turn_id
        parent_turn_id = context.browser_parent_turn_id
        if parent_turn_id and self.browser.can_resume(session_id, client_turn_id, parent_turn_id):
            self.browser.cancel_owner(session_id, parent_turn_id)
        self.browser.cancel_owner(session_id, client_turn_id)

    def require_computer_use_enabled(self) -> Any:
        config = self._ports.ensure_config()
        if not config.developer_options_enabled or not config.computer_use_enabled:
            raise self._error(
                "Computer Use is disabled. Enable it under Settings > Developer Options first.",
                403,
            )
        return config

    def checkpoint_input(self, action: dict[str, Any]) -> str:
        record = self._ports.create_input_checkpoint(action)
        if not record.get("ok"):
            raise DesktopExecutorError(record.get("error") or "Could not checkpoint the project before Unity input.")
        return record["checkpointId"]

    def application_allowed(self, action: dict[str, Any], app: str) -> bool:
        with self._lock:
            key = (action.get("sessionId", ""), action.get("turnId") or action["actionId"], app.casefold())
            if key in self._turn_apps:
                return True
            config = self._ports.ensure_config()
            scoped_unity = action.get("requiredUnityProcessId") and action.get("unityDesktopWithTaskApps") is not True
            granted_apps = action.get("taskApplicationAuthority") is True and self._general_desktop_enabled(config)
            if ((scoped_unity or granted_apps)
                    and self._ports.normalize_execution_mode(config.execution_mode) == "roslyn_full_auto"):
                return True
            return any(path.casefold() == key[2] for path in config.computer_use_apps)

    def pending_application(self, action_id: str) -> str | None:
        with self._lock:
            prompt = self._app_prompts.get(action_id)
            return prompt["app"] if prompt and not prompt.get("choice") else None

    def decide_application(self, action_id: str, app: str, choice: str) -> None:
        with self._desktop_action_condition:
            if self.pending_application(action_id) != app or choice not in {"once", "always", "deny"}:
                raise self._error("This application permission request is no longer pending.", 400)
            if choice == "always":
                config = self._ports.ensure_config()
                if app not in config.computer_use_apps:
                    config.computer_use_apps.append(app)
                    self._ports.save_config(config)
            self._app_prompts[action_id]["choice"] = choice
            self._desktop_action_condition.notify_all()

    def remove_application(self, app: str) -> None:
        with self._lock:
            config = self._ports.ensure_config()
            config.computer_use_apps = [path for path in config.computer_use_apps if path.casefold() != app.casefold()]
            self._ports.save_config(config)
            self._turn_apps = {key for key in self._turn_apps if key[2] != app.casefold()}

    def authorize_application(self, action: dict[str, Any], app: str, cancelled: Callable[[], bool]) -> None:
        action_id = action["actionId"]
        handoff = action.get("_desktopActivityHandoff")
        with self._desktop_capture_lock, self._desktop_action_condition:
            if cancelled():
                raise DesktopActionCancelled("User stopped Computer Use.")
            if action.get("taskApplicationAuthority") is True and not self._general_desktop_enabled():
                raise DesktopExecutorError("General Computer Use was disabled before the application action started.")
            if self.application_allowed(action, app):
                return
            prompt = {"app": app}
            self._app_prompts[action_id] = prompt
            self._desktop_action_condition.notify_all()
        try:
            if self._ports.on_actions_changed:
                self._ports.on_actions_changed()
            if callable(handoff):
                def resume() -> None:
                    with self._desktop_action_condition:
                        if self.pending_application(action_id) == app:
                            self.decide_application(action_id, app, "once")

                handoff(app, resume)
            with self._desktop_action_condition:
                while self._app_prompts.get(action_id) is prompt and not prompt.get("choice") and not cancelled():
                    self._desktop_action_condition.wait(0.1)
                if self._app_prompts.get(action_id) is not prompt or cancelled():
                    raise DesktopActionCancelled("User stopped Computer Use.")
                if prompt["choice"] == "always":
                    return
                if prompt["choice"] == "once":
                    self._turn_apps.add((action.get("sessionId", ""), action.get("turnId") or action_id, app.casefold()))
                else:
                    raise DesktopExecutorError("The user declined access to this application.", retryable=False)
        finally:
            with self._desktop_action_condition:
                self._app_prompts.pop(action_id, None)
                self._desktop_action_condition.notify_all()
            if callable(handoff):
                handoff(app, None)

    @contextmanager
    def desktop_capture_lease(self, action_id: str = "") -> Iterator[None]:
        """Keep handoff publication outside the capture while allowing cancellation."""
        with self._desktop_capture_lock:
            with self._desktop_action_condition:
                self._require_capture_allowed()
                if action_id and self.desktop_action_cancel_requested(action_id):
                    raise DesktopActionCancelled("User stopped Computer Use.")
            yield

    def _require_capture_allowed(self) -> None:
        if self._app_prompts or self._unity_confirmation:
            raise DesktopExecutorError("Screenshot capture is blocked while user confirmation is pending.")

    def issue_computer_use_turn_grant(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.require_computer_use_enabled()
        params = params or {}
        client_turn_id = str(params.get("clientTurnId") or params.get("client_turn_id") or "").strip()
        if not client_turn_id:
            raise self._error("clientTurnId is required for a Computer Use turn grant.", 400)
        grant_id = f"cug_{secrets.token_urlsafe(24)}"
        grant = {
            "sessionId": str(params.get("sessionId") or params.get("session_id") or "").strip(),
            "clientTurnId": client_turn_id,
            "projectRoot": str(
                params.get("projectRoot")
                or params.get("project_root")
                or params.get("projectPath")
                or ""
            ).strip(),
        }
        with self._lock:
            while len(self._computer_use_turn_grants) >= 64:
                self._computer_use_turn_grants.pop(next(iter(self._computer_use_turn_grants)))
            self._computer_use_turn_grants[grant_id] = grant
        return {"ok": True, "schema": "vrcforge.computer_use_turn_grant.v1", "grantId": grant_id}

    def consume_computer_use_turn_grant(
        self,
        grant_id: str,
        *,
        session_id: str = "",
        client_turn_id: str = "",
        project_root: str = "",
    ) -> None:
        grant_id = str(grant_id or "").strip()
        if not grant_id:
            raise self._error(
                "Computer Use requires a user-issued turn grant from + > Desktop Rescue or /desktop.",
                403,
            )
        with self._lock:
            grant = self._computer_use_turn_grants.pop(grant_id, None)
        if grant is None:
            raise self._error("Computer Use turn grant is missing, invalid, or already consumed.", 403)
        if str(grant.get("clientTurnId") or "") != str(client_turn_id or "").strip():
            raise self._error("Computer Use turn grant does not match this client turn.", 403)
        granted_session = str(grant.get("sessionId") or "").strip()
        if granted_session and granted_session != str(session_id or "").strip():
            raise self._error("Computer Use turn grant does not match this session.", 403)
        granted_project = str(grant.get("projectRoot") or "").strip()
        if granted_project and self._ports.normalize_filesystem_path(
            granted_project
        ) != self._ports.normalize_filesystem_path(project_root):
            raise self._error("Computer Use turn grant does not match this project.", 403)

    def _turn_desktop_request(self, params: dict[str, Any] | None) -> tuple[dict[str, Any], str]:
        if not self.computer_use_turn_active():
            raise self._error(
                "Computer Use requires a foreground Unity conversation or a user-started Desktop Rescue task.",
                403,
            )
        request_params = dict(params or {})
        context = self._runtime_computer_use_context
        session_id = str(getattr(context, "session_id", ""))
        turn_id = str(getattr(context, "turn_id", ""))
        client_turn_id = str(getattr(context, "client_turn_id", ""))
        project_root = str(getattr(context, "project_root", ""))
        for canonical, aliases, authorized in (
            ("sessionId", ("sessionId", "session_id"), session_id),
            ("clientTurnId", ("clientTurnId", "client_turn_id"), client_turn_id),
            ("projectRoot", ("projectRoot", "project_root", "projectPath"), project_root),
        ):
            for alias in aliases:
                supplied = str(request_params.get(alias) or "").strip()
                if not supplied:
                    continue
                expected = authorized.strip()
                if canonical == "projectRoot":
                    supplied = self._ports.normalize_filesystem_path(supplied)
                    expected = self._ports.normalize_filesystem_path(expected)
                if supplied != expected:
                    raise self._error(
                        f"Computer Use action {canonical} does not match the authorized turn.", 403
                    )
            request_params[canonical] = authorized
        if self._ports.runtime_cancel_requested(
            session_id=session_id,
            turn_id=turn_id,
            client_turn_id=client_turn_id,
        ):
            raise self._error(
                "Computer Use turn was cancelled before the desktop action started.",
                409,
            )
        action_params = {key: value for key, value in _ensure_dict(request_params.get("params")).items()
                         if isinstance(key, str) and not key.startswith("_")}
        appearance = getattr(context, "visual_appearance", {})
        action_params["_visualTheme"] = appearance.get("theme", "light")
        action_params["_visualAccent"] = appearance.get("accent", "")
        # The worker reads the current snapshot when the overlay actually opens.
        action_params["_visualAppearance"] = dict(getattr(context, "visual_overrides", {}))
        request_params["params"] = action_params
        return request_params, turn_id

    def _unity_desktop_process(self, project_root: str) -> int:
        project = Path(project_root).resolve()
        if not project_root or not (project / "ProjectSettings" / "ProjectVersion.txt").is_file():
            raise self._error("Choose an existing Unity project in the current conversation.", 400)
        try:
            process_id = resolve_unity_project_process_id(project)
        except (OSError, ValueError, RuntimeError) as exc:
            raise self._error("Could not verify one running Unity Editor for the current project.", 409) from exc
        if not process_id:
            raise self._error("Open the current Unity project in its Editor, then try Computer Use again.", 409)
        return process_id

    def show_unity_desktop_confirmation(
        self, approval_id: str, detail: str, decide: Callable[[bool], None], *, target_hwnd: int = 0,
    ) -> None:
        """Expose the same approval on Windows without focusing the chat window."""
        context = self._runtime_computer_use_context
        overlay = WindowsDesktopActivityOverlay() if self._worker.status().get("nativeOverlay") else None
        with self._desktop_capture_lock, self._lock:
            if self._unity_confirmation is not None:
                return  # The additional request remains in the App's approval list.
            self._unity_confirmation = (approval_id, overlay)
        if overlay is None:
            return

        def choose(approved: bool) -> None:
            if self.dismiss_unity_desktop_confirmation(approval_id):
                decide(approved)

        try:
            appearance = {
                **self.normalize_visual_appearance(load_managed_theme_appearance()),
                **getattr(context, "visual_overrides", {}),
            }
            overlay.show(
                lambda: choose(False), detail, appearance=appearance,
                confirm_callback=lambda: choose(True), app_name="Unity Editor", target_hwnd=target_hwnd,
            )
        except (DesktopOverlayError, OSError):
            # The App's existing approval surface still owns the pending decision.
            overlay.hide()

    def dismiss_unity_desktop_confirmation(self, approval_id: str) -> bool:
        with self._lock:
            pending = self._unity_confirmation
            if pending is None or pending[0] != approval_id:
                return False
            self._unity_confirmation = None
        if pending[1] is not None:
            pending[1].hide()
        return True

    def prepare_unity_desktop_input(self, params: dict[str, Any], _preview: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
        if not self.unity_desktop_turn_active():
            raise self._error("Unity input must originate in a foreground conversation for the selected project.", 403)
        request, turn_id = self._turn_desktop_request(params)
        if not all(request.get(key) for key in ("sessionId", "clientTurnId", "projectRoot")) or not turn_id:
            raise self._error("The current Unity turn identity is unavailable.", 409)
        operation = canonical_desktop_params(request["params"])
        if canonical_desktop_operation(operation.get("operation")) not in UNITY_DESKTOP_INPUTS:
            raise self._error("Request approval for one exact click, drag, key, scroll, or other Unity input action.", 400)
        purpose = self._text(request.get("prompt"), 400)
        if not purpose:
            raise self._error("Describe the exact Unity control and the expected effect in prompt.", 400)
        request = {key: request[key] for key in ("sessionId", "clientTurnId", "projectRoot")}
        request.update(action="computer_use", params=operation, prompt=purpose, turnId=turn_id,
                       userInstruction=self._runtime_computer_use_context.user_instruction,
                       unityProcessId=self._unity_desktop_process(request["projectRoot"]), waitForCompletion=True)
        preview = self.desktop_action_params_audit(operation)
        return request, {"summary": purpose, "desktopInput": preview, "projectName": Path(request["projectRoot"]).name}

    def apply_unity_desktop_input(self, request: dict[str, Any]) -> dict[str, Any]:
        project_root = str(request.get("projectRoot") or "")
        process_id = self._unity_desktop_process(project_root)
        if process_id != request.get("unityProcessId"):
            raise self._error("The selected Unity Editor changed after approval. Observe its window again.", 409)
        owner = {
            "session_id": str(request.get("sessionId") or ""),
            "turn_id": str(request.get("turnId") or ""),
            "client_turn_id": str(request.get("clientTurnId") or ""),
        }
        if self._ports.runtime_cancel_requested(**owner):
            raise self._error("The Unity Computer Use turn was stopped before input started.", 409)
        payload = self.request_desktop_action(
            request, runtime_turn_id=owner["turn_id"], required_unity_process_id=process_id, approved_unity_input=True,
        )
        result = self._wait_for_desktop_action_payload(payload, request)
        return {**result, "ok": result.get("status") == "completed"}

    def request_turn_authorized_desktop_action_and_wait(
        self, params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        unity_scope = self.unity_desktop_turn_active()
        if not unity_scope:
            self.require_computer_use_enabled()
        request_params, turn_id = self._turn_desktop_request(params)
        request_params["action"] = "computer_use"
        task_apps = self.unity_desktop_task_apps_active()
        if unity_scope:
            if not task_apps and any(op in {"list_apps", "launch_app", "cursor_position"} for op in self.desktop_action_operations(request_params["params"])):
                raise self._error("This operation is outside the current Unity project.", 403)
            process_id = self._unity_desktop_process(request_params["projectRoot"])
        else:
            process_id = None
        scope = {"unity_desktop_with_task_apps": True} if task_apps else {}
        if task_apps or not unity_scope:
            scope["task_application_authority"] = True
        payload = self.request_desktop_action(request_params, runtime_turn_id=turn_id, required_unity_process_id=process_id, **scope)
        action_id = str(payload.get("actionId") or "")
        if action_id and self._ports.runtime_cancel_requested(
            session_id=request_params["sessionId"],
            turn_id=turn_id,
            client_turn_id=request_params["clientTurnId"],
        ):
            self.request_desktop_action_cancel(
                action_id,
                {"reason": "User stopped the Computer Use turn."},
            )
        return self._wait_for_desktop_action_payload(payload, request_params)

    def request_desktop_action(
        self, params: dict[str, Any] | None = None, *, runtime_turn_id: str = "",
        required_unity_process_id: int | None = None, approved_unity_input: bool = False,
        unity_desktop_with_task_apps: bool = False, task_application_authority: bool = False,
        request_screenshot: Callable[[dict[str, Any], str], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        action = re.sub(
            r"[^a-z0-9_.-]+",
            "_",
            str(params.get("action") or "").strip().lower(),
        ).strip("_")
        if action not in {"screenshot", "annotation", "browser", "desktop_rescue", "computer_use"}:
            raise self._error("Unsupported desktop action.", 400)
        self._ports.signal_background_activity("desktop_action")
        project_root = str(
            params.get("projectRoot")
            or params.get("project_root")
            or params.get("projectPath")
            or ""
        ).strip()
        session_id = str(params.get("sessionId") or params.get("session_id") or "").strip()
        client_turn_id = str(params.get("clientTurnId") or params.get("client_turn_id") or "").strip()
        prompt = self._text(params.get("prompt") or params.get("message"), 800)
        status = "requested"
        result: dict[str, Any] = {}
        error = ""
        action_id = ""
        required_bridge_id = ""
        bridge_candidates: list[dict[str, Any]] = []
        action_params = self._ports.redact_sensitive(_ensure_dict(params.get("params")))
        params_size = len(json.dumps(action_params, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        if params_size > DESKTOP_ACTION_PARAMS_MAX_BYTES:
            raise self._error("Desktop action params exceed the 64 KiB limit.", 413)
        if action in DESKTOP_BRIDGE_ACTION_TYPES and self.desktop_action_captures(action_params):
            with self._lock:
                try:
                    self._require_capture_allowed()
                except DesktopExecutorError as exc:
                    raise self._error(str(exc), 409) from exc
        if (action in DESKTOP_BRIDGE_ACTION_TYPES and self.desktop_action_is_interactive(action_params)
                and not runtime_turn_id and not approved_unity_input and not required_unity_process_id):
            config = self._ports.ensure_config()
            if self._ports.normalize_execution_mode(config.execution_mode) not in {
                "auto",
                "roslyn_full_auto",
            }:
                raise self._error(
                    "Interactive Computer Use requires Auto Approval or Full Permission. Read-only list_windows, cursor_position, screenshot, and wait remain available.",
                    403,
                )
        if action == "screenshot":
            try:
                if request_screenshot is not None:
                    receipt = request_screenshot(action_params, project_root)
                    approval = _ensure_dict(receipt.get("approval"))
                    action_id = str(approval.get("id") or "")
                    project_root = str(approval.get("projectRoot") or project_root)
                    if action_id and receipt.get("status") in {"pending", "awaiting_approval"}:
                        status = "pending_approval"
                    else:
                        status, result, error = self._app_screenshot_result(receipt)
                elif self._ports.has_tool("vrcforge_capture_screenshot"):
                    with self.desktop_capture_lease():
                        dispatch = self._ports.call_tool("vrcforge_capture_screenshot", action_params, "desktop-agent")
                    result = _ensure_dict(dispatch.get("result")) or dispatch
                    status = "executed" if result.get("ok") is True else "failed"
                    error = str(dispatch.get("error") or result.get("error") or "")
                else:
                    status, error = "failed", "Screenshot capture requires the app approval flow."
            except Exception as exc:  # noqa: BLE001 - explicit actions return actionable errors.
                status = "failed"
                error = str(exc)
        elif action in DESKTOP_BRIDGE_ACTION_TYPES:
            if required_unity_process_id is not None or runtime_turn_id:
                required_bridge_id = str(self._worker.status().get("bridgeId") or "")
            capable = [
                bridge
                for bridge in self._live_desktop_bridges()
                if action in set(bridge.get("capabilities") or [])
                and (not (required_unity_process_id or runtime_turn_id) or bridge.get("bridgeId") == required_bridge_id)
            ]
            if capable:
                action_id = (
                    f"dact_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
                    f"{secrets.token_hex(3)}"
                )
                bridge_candidates = [
                    {
                        "bridgeId": str(bridge.get("bridgeId") or ""),
                        "name": str(bridge.get("name") or ""),
                        "provider": str(bridge.get("provider") or ""),
                    }
                    for bridge in capable[:5]
                ]
            else:
                status = "unavailable"
                error = (
                    "Desktop control bridge is not connected. Launch this action from a configured "
                    "desktop skill/provider."
                )
        elif action == "browser":
            status = "failed"
            error = (
                "No browser executor is available for action=browser; no page was opened or read. "
                "Use action=computer_use with a connected desktop bridge to interact with an existing browser."
            )
        else:
            status = "recorded"
        event = {
            "event": "desktop_action",
            "status": status,
            "action": action,
            "sessionId": session_id,
            "clientTurnId": client_turn_id,
            **({"turnId": runtime_turn_id} if runtime_turn_id else {}),
            **({"requiredUnityProcessId": required_unity_process_id} if required_unity_process_id else {}),
            **({"unityDesktopWithTaskApps": True} if unity_desktop_with_task_apps else {}),
            **({"taskApplicationAuthority": True} if task_application_authority else {}),
            **({"requiredBridgeId": required_bridge_id} if required_bridge_id else {}),
            "projectRoot": project_root,
            "promptSummary": prompt,
            "paramsSummary": self.desktop_action_params_audit(action_params),
            "replaySafe": self.desktop_action_is_replay_safe(action_params),
            "controlRisk": "interactive" if self.desktop_action_is_interactive(action_params) else "read_only",
            "resultSummary": self._ports.summarize_params(result) if result else {},
            "error": error,
        }
        if action_id:
            event["actionId"] = action_id
            with self._lock:
                if request_screenshot is not None and action == "screenshot":
                    event["approvalId"] = action_id
                    if result:
                        self._remember_desktop_action_result(action_id, result)
                else:
                    self._desktop_action_payloads[action_id] = action_params
        if bridge_candidates:
            event["bridgeCandidates"] = bridge_candidates
        self._append_desktop_action_event(event)
        return {
            "ok": status != "failed",
            "schema": "vrcforge.desktop_action.v1",
            "status": status,
            "action": action,
            "actionId": action_id,
            **({"approvalId": event["approvalId"]} if "approvalId" in event else {}),
            "event": self._ports.redact_sensitive(event),
            "result": self._ports.redact_sensitive(result),
            "error": error,
        }

    @staticmethod
    def _app_screenshot_result(receipt: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
        result = _ensure_dict(receipt.get("result"))
        if receipt.get("status") in {"done", "applied"} and result.get("ok") is True and result.get("imageUrl"):
            return "executed", result, ""
        error = receipt.get("error") or result.get("error") or _ensure_dict(receipt.get("outcome")).get("summary")
        return "failed", {}, str(error or "Screenshot capture did not return an image.")

    def settle_app_screenshot(
        self, approval_id: str, *, execution: dict[str, Any], rejected: bool = False,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._desktop_action_rows_by_id().get(approval_id)
            if not row or row.get("action") != "screenshot" or row.get("approvalId") != approval_id:
                return None
            if row.get("status") != "pending_approval" or (not execution and not rejected):
                return None
            status, result, error = ("rejected", {}, "") if rejected else self._app_screenshot_result(execution)
            if result:
                self._remember_desktop_action_result(approval_id, result)
            self._append_desktop_action_event({
                "event": "desktop_action_completed",
                "actionId": approval_id,
                "status": status,
                "resultSummary": self.desktop_action_result_audit(result) if result else {},
                "error": error,
            })
            return {"status": status, "result": result, "error": error}

    def request_desktop_action_and_wait(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        payload = self.request_desktop_action(params)
        return self._wait_for_desktop_action_payload(payload, params)

    def _wait_for_desktop_action_payload(
        self,
        payload: dict[str, Any],
        params: dict[str, Any],
    ) -> dict[str, Any]:
        action_id = str(payload.get("actionId") or "")
        if payload.get("status") == "unavailable":
            execution = self.failed_action_execution({"mutationStarted": False})
            return {**payload, "operationStatus": execution.pop("status"), **execution, "ok": False}
        if payload.get("status") != "requested" or not action_id or params.get("waitForCompletion") is False:
            return payload
        timeout_ms = max(100, min(int(params.get("waitTimeoutMs") or 60_000), 120_000))
        deadline = time.monotonic() + timeout_ms / 1000
        with self._desktop_action_condition:
            owner = _ensure_dict(payload.get("event"))
            while time.monotonic() < deadline or self.pending_application(action_id):
                row = self._desktop_action_rows_by_id().get(action_id)
                status = str((row or {}).get("status") or "")
                if status in DESKTOP_ACTION_TERMINAL_STATUSES:
                    execution = self.failed_action_execution(_ensure_dict((row or {}).get("resultSummary"))) if status == "failed" else {}
                    return {
                        "ok": status in {"completed", "cancelled"},
                        "schema": "vrcforge.desktop_action.v1",
                        "status": status,
                        "action": str((row or {}).get("action") or payload.get("action") or ""),
                        "actionId": action_id,
                        "event": self._ports.redact_sensitive(row or {}),
                        "result": self._ports.redact_sensitive(
                            self._desktop_action_results.get(action_id, {})
                        ),
                        "error": str((row or {}).get("error") or ""),
                        **execution,
                    }
                if owner.get("sessionId") and self._ports.runtime_cancel_requested(
                    session_id=owner["sessionId"], turn_id=owner.get("turnId", ""), client_turn_id=owner.get("clientTurnId", ""),
                ):
                    decision = self.request_desktop_action_cancel(action_id, {"reason": "User stopped the Computer Use turn."})
                    return {**payload, "status": decision["status"], "event": decision["action"], "ok": False}
                if self.pending_application(action_id):
                    self._desktop_action_condition.wait(0.25)
                    deadline = time.monotonic() + timeout_ms / 1000
                    continue
                self._desktop_action_condition.wait(
                    timeout=min(0.25, max(0.0, deadline - time.monotonic()))
                )
        row = self._desktop_action_rows_by_id().get(action_id) or {}
        try:
            cancelled = self.request_desktop_action_cancel(
                action_id,
                {"reason": "Computer Use action exceeded its turn wait timeout."},
            )
            row = _ensure_dict(cancelled.get("action")) or row
        except DesktopActionBrokerError:
            pass
        return {
            **payload,
            "status": str(row.get("status") or payload.get("status") or "requested"),
            "event": self._ports.redact_sensitive(row or _ensure_dict(payload.get("event"))),
            "timedOut": True,
            "error": "Desktop action exceeded the turn wait timeout and cancellation was requested.",
        }

    def list_desktop_actions(
        self,
        *,
        limit: int = 50,
        session_id: str = "",
        project_root: str = "",
    ) -> dict[str, Any]:
        rows = self._project_desktop_action_rows()
        normalized_project_root = (
            self._ports.normalize_filesystem_path(project_root) if project_root else ""
        )
        filtered = []
        for row in rows:
            if session_id and str(row.get("sessionId") or "") != session_id:
                continue
            row_project = str(row.get("projectRoot") or "").strip()
            if (
                normalized_project_root
                and row_project
                and self._ports.normalize_filesystem_path(row_project) != normalized_project_root
            ):
                continue
            filtered.append(self._ports.redact_sensitive(row))
        filtered.sort(
            key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""),
            reverse=True,
        )
        filtered = filtered[: max(1, min(limit, AGENT_DESKTOP_ACTION_MAX_ITEMS))]
        active = self._active_desktop_action_rows(rows, limit=8)
        return {
            "ok": True,
            "schema": "vrcforge.desktop_actions.v1",
            "actions": filtered,
            "count": len(filtered),
            "activeActions": active["actions"],
            "activeCount": active["count"],
        }

    def list_active_desktop_actions(self, *, limit: int = 8) -> dict[str, Any]:
        return self._active_desktop_action_rows(self._project_desktop_action_rows(), limit=limit)

    def _active_desktop_action_rows(self, projected: list[dict[str, Any]], *, limit: int) -> dict[str, Any]:
        rows = [
            self._ports.redact_sensitive(row)
            for row in projected
            if str(row.get("action") or "") in DESKTOP_BRIDGE_ACTION_TYPES
            and str(row.get("status") or "") in {"requested", "claimed", "cancel_requested"}
        ]
        running = [
            row for row in rows if str(row.get("status") or "") in {"claimed", "cancel_requested"}
        ]
        waiting = [row for row in rows if str(row.get("status") or "") == "requested"]
        running.sort(
            key=lambda item: (
                0 if str(item.get("status") or "") == "cancel_requested" else 1,
                str(item.get("updatedAt") or item.get("createdAt") or ""),
            )
        )
        waiting.sort(key=lambda item: str(item.get("createdAt") or item.get("updatedAt") or ""))
        active = (running + waiting)[: max(1, min(limit, 32))]
        for row in active:
            if app := self.pending_application(row["actionId"]):
                row["appConsent"] = app
        return {
            "ok": True,
            "schema": "vrcforge.desktop_active_actions.v1",
            "actions": active,
            "count": len(active),
        }

    def get_desktop_action_result(self, action_id: str) -> dict[str, Any]:
        action_id = str(action_id or "").strip()
        if not action_id:
            raise self._error("Desktop action id is required.", 400)
        row = self._desktop_action_rows_by_id().get(action_id)
        if row is None:
            raise self._error("Unknown desktop action id.", 404)
        result = self._desktop_action_results.get(action_id)
        return {
            "ok": True,
            "schema": "vrcforge.desktop_action_result.v1",
            "action": self._ports.redact_sensitive(row),
            "resultAvailable": result is not None,
            "result": self._ports.redact_sensitive(result or {}),
        }

    def _remember_desktop_action_result(self, action_id: str, result: dict[str, Any]) -> None:
        self._desktop_action_results[action_id] = result
        while len(self._desktop_action_results) > AGENT_DESKTOP_ACTION_MAX_ITEMS:
            self._desktop_action_results.pop(next(iter(self._desktop_action_results)))

    def _project_desktop_action_rows(self) -> list[dict[str, Any]]:
        """Fold the appended ledger suffix into the latest row for each action."""
        path = self.desktop_action_log_path
        with self._lock:
            try:
                stat = path.stat()
            except FileNotFoundError:
                self._desktop_action_projection_cache = None
                return []
            except OSError:
                return []
            cached = self._desktop_action_projection_cache
            identity = (path, stat.st_dev, stat.st_ino)
            signature = (identity, stat.st_size, stat.st_mtime_ns)
            if cached and cached["signature"] == signature:
                return list(cached["rows"].values())
            offset = 0
            rows: dict[str | int, dict[str, Any]] = {}
            try:
                with path.open("rb") as source:
                    if cached and cached["signature"][0] == identity and stat.st_size > cached["signature"][1]:
                        boundary = cached["boundary"]
                        source.seek(cached["offset"] - len(boundary))
                        if source.read(len(boundary)) == boundary:
                            offset = cached["offset"]
                            rows = cached["rows"]
                    source.seek(offset)
                    while offset < stat.st_size:
                        line = source.readline(stat.st_size - offset)
                        if not line.endswith(b"\n"):
                            break
                        record_offset, offset = offset, offset + len(line)
                        try:
                            event = json.loads(line.decode("utf-8"))
                        except (UnicodeDecodeError, json.JSONDecodeError):
                            continue
                        if isinstance(event, dict):
                            self._merge_desktop_action_event(rows, record_offset, event)
                    source.seek(max(0, offset - 64))
                    boundary = source.read(min(64, offset))
            except OSError:
                self._desktop_action_projection_cache = None
                return []
            self._desktop_action_projection_cache = {
                "signature": signature, "offset": offset, "boundary": boundary, "rows": rows,
            }
            return list(rows.values())

    @staticmethod
    def _merge_desktop_action_event(rows: dict[str | int, dict[str, Any]], offset: int, event: dict[str, Any]) -> None:
        action_id = str(event.get("actionId") or "").strip()
        if not action_id:
            rows[offset] = event
            return
        previous = rows.get(action_id)
        if previous is None:
            rows[action_id] = {**event, "id": action_id}
            return
        row = {
            **previous, **{
                key: value for key, value in event.items()
                if key in DESKTOP_ACTION_CLEARABLE_FIELDS or value not in (None, "", {}, [])
            },
        }
        row["id"] = action_id
        row["createdAt"] = previous.get("createdAt") or event.get("createdAt")
        row["updatedAt"] = event.get("updatedAt") or event.get("createdAt") or row.get("updatedAt")
        rows[action_id] = row

    def _pending_desktop_actions(self) -> list[dict[str, Any]]:
        pending = [
            row
            for row in self._project_desktop_action_rows()
            if str(row.get("actionId") or "").strip()
            and str(row.get("status") or "") == "requested"
        ]
        pending.sort(key=lambda item: str(item.get("createdAt") or item.get("updatedAt") or ""))
        return pending

    def _live_desktop_bridges(self) -> list[dict[str, Any]]:
        now = datetime.now(timezone.utc)
        live: list[dict[str, Any]] = []
        with self._lock:
            for record in self._desktop_bridges.values():
                heartbeat = _parse_utc_timestamp(str(record.get("lastHeartbeatAt") or ""))
                if heartbeat is not None and (
                    now - heartbeat
                ).total_seconds() <= DESKTOP_BRIDGE_HEARTBEAT_TTL_SECONDS:
                    record["status"] = "connected"
                    live.append(self._public_desktop_bridge(record))
                else:
                    record["status"] = "stale"
        return live

    @staticmethod
    def _public_desktop_bridge(record: dict[str, Any]) -> dict[str, Any]:
        return {key: value for key, value in record.items() if key != "credentialDigest"}

    @staticmethod
    def _desktop_bridge_credential_digest(credential: str) -> str:
        return hashlib.sha256(credential.encode("utf-8")).hexdigest()

    def _require_desktop_bridge(
        self,
        bridge_id: str,
        credential: str,
        *,
        require_live: bool = True,
    ) -> dict[str, Any]:
        bridge_id = str(bridge_id or "").strip()
        credential = str(credential or "").strip()
        with self._lock:
            record = self._desktop_bridges.get(bridge_id)
            if record is None:
                raise self._error(
                    "Unknown desktop bridge. Register the bridge before continuing.",
                    404,
                )
            expected = str(record.get("credentialDigest") or "")
            supplied = self._desktop_bridge_credential_digest(credential) if credential else ""
            if not expected or not supplied or not hmac.compare_digest(expected, supplied):
                raise self._error("Desktop bridge credential is missing or invalid.", 401)
            heartbeat = _parse_utc_timestamp(str(record.get("lastHeartbeatAt") or ""))
            is_live = bool(
                heartbeat is not None
                and (
                    datetime.now(timezone.utc) - heartbeat
                ).total_seconds() <= DESKTOP_BRIDGE_HEARTBEAT_TTL_SECONDS
            )
            record["status"] = "connected" if is_live else "stale"
            if require_live and not is_live:
                raise self._error(
                    "Desktop bridge heartbeat is stale. Register or heartbeat before continuing.",
                    409,
                )
            return self._public_desktop_bridge(dict(record))

    def register_desktop_bridge(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        name = self._text(str(params.get("name") or "").strip(), 120) or "desktop-bridge"
        provider = self._text(str(params.get("provider") or "").strip(), 120) or "unknown"
        capabilities: list[str] = []
        for item in _ensure_list(params.get("capabilities")):
            capability = re.sub(r"[^a-z0-9_.-]+", "_", str(item).strip().lower()).strip("_")
            if capability in DESKTOP_BRIDGE_ACTION_TYPES and capability not in capabilities:
                capabilities.append(capability)
        if not capabilities:
            raise self._error(
                "Desktop bridge must declare at least one supported capability.",
                400,
            )
        operations: list[str] = []
        for item in _ensure_list(params.get("operations")):
            operation = re.sub(r"[^a-z0-9_.-]+", "_", str(item).strip().lower()).strip("_")
            if operation and operation not in operations:
                operations.append(operation)
        operations = operations[:64]
        bridge_id = (
            f"bridge_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
            f"{secrets.token_hex(3)}"
        )
        bridge_credential = secrets.token_urlsafe(32)
        now = _utc_now_iso()
        record = {
            "id": bridge_id,
            "bridgeId": bridge_id,
            "name": name,
            "provider": provider,
            "capabilities": capabilities,
            "operations": operations,
            "status": "connected",
            "registeredAt": now,
            "lastHeartbeatAt": now,
            "credentialDigest": self._desktop_bridge_credential_digest(bridge_credential),
        }
        with self._lock:
            self._desktop_bridges[bridge_id] = record
        public_record = self._public_desktop_bridge(record)
        self._ports.append_jsonl(
            self.desktop_bridge_log_path,
            "vrcforge.desktop_bridge.v1",
            {"event": "desktop_bridge_registered", **public_record},
        )
        return {
            "ok": True,
            "schema": "vrcforge.desktop_bridge.v1",
            "bridge": self._ports.redact_sensitive(public_record),
            "bridgeCredential": bridge_credential,
            "heartbeatTtlSeconds": DESKTOP_BRIDGE_HEARTBEAT_TTL_SECONDS,
        }

    def heartbeat_desktop_bridge(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        bridge_id = str(params.get("bridgeId") or params.get("bridge_id") or "").strip()
        credential = str(
            params.get("bridgeCredential") or params.get("bridge_credential") or ""
        ).strip()
        self._require_desktop_bridge(bridge_id, credential, require_live=False)
        with self._lock:
            record = self._desktop_bridges[bridge_id]
            record["lastHeartbeatAt"] = _utc_now_iso()
            record["status"] = "connected"
            snapshot = self._public_desktop_bridge(dict(record))
        return {
            "ok": True,
            "schema": "vrcforge.desktop_bridge.v1",
            "bridge": self._ports.redact_sensitive(snapshot),
            "pendingActionCount": len(self._pending_desktop_actions()),
            "heartbeatTtlSeconds": DESKTOP_BRIDGE_HEARTBEAT_TTL_SECONDS,
        }

    def unregister_desktop_bridge(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        bridge_id = str(params.get("bridgeId") or params.get("bridge_id") or "").strip()
        credential = str(
            params.get("bridgeCredential") or params.get("bridge_credential") or ""
        ).strip()
        bridge = self._require_desktop_bridge(bridge_id, credential, require_live=False)
        with self._lock:
            self._desktop_bridges.pop(bridge_id, None)
            self._recover_stale_desktop_action_claims()
        self._ports.append_jsonl(
            self.desktop_bridge_log_path,
            "vrcforge.desktop_bridge.v1",
            {"event": "desktop_bridge_unregistered", **bridge, "status": "disconnected"},
        )
        return {
            "ok": True,
            "schema": "vrcforge.desktop_bridge.v1",
            "bridgeId": bridge_id,
            "status": "disconnected",
        }

    def desktop_bridge_status(self) -> dict[str, Any]:
        live = self._live_desktop_bridges()
        supported_operations = sorted(
            {
                str(operation)
                for bridge in live
                for operation in _ensure_list(bridge.get("operations"))
                if str(operation).strip()
            }
        )
        return {
            "ok": True,
            "schema": "vrcforge.desktop_bridge_status.v1",
            "connected": bool(live),
            "bridges": [self._ports.redact_sensitive(bridge) for bridge in live],
            "count": len(live),
            "pendingActionCount": len(self._pending_desktop_actions()),
            "heartbeatTtlSeconds": DESKTOP_BRIDGE_HEARTBEAT_TTL_SECONDS,
            "supportedActions": sorted(DESKTOP_BRIDGE_ACTION_TYPES),
            "supportedOperations": supported_operations,
        }

    def _desktop_action_rows_by_id(self) -> dict[str, dict[str, Any]]:
        return {
            str(row.get("actionId") or ""): row
            for row in self._project_desktop_action_rows()
            if str(row.get("actionId") or "").strip()
        }

    def _recover_stale_desktop_action_claims(self) -> int:
        live_bridge_ids = {
            str(bridge.get("bridgeId") or "") for bridge in self._live_desktop_bridges()
        }
        recovered = 0
        for row in self._desktop_action_rows_by_id().values():
            status = str(row.get("status") or "")
            bridge_id = str(row.get("bridgeId") or "")
            if (
                status not in {"claimed", "cancel_requested"}
                or not bridge_id
                or bridge_id in live_bridge_ids
            ):
                continue
            terminal_cancel = status == "cancel_requested"
            replay_safe = bool(row.get("replaySafe"))
            failed_closed = not terminal_cancel and not replay_safe
            event = {
                "event": (
                    "desktop_action_cancelled"
                    if terminal_cancel
                    else ("desktop_action_failed_closed" if failed_closed else "desktop_action_requeued")
                ),
                "actionId": str(row.get("actionId") or ""),
                "status": "cancelled" if terminal_cancel else ("failed" if failed_closed else "requested"),
                "action": row.get("action"),
                "bridgeId": "",
                "bridgeName": "",
                "provider": "",
                "claimRequestId": "",
                "claimedAt": "",
                "sessionId": row.get("sessionId"),
                "projectRoot": row.get("projectRoot"),
                "error": (
                    "Cancelled after the desktop bridge disconnected."
                    if terminal_cancel
                    else (
                        "Desktop bridge disconnected after a non-idempotent action started; the action was not replayed."
                        if failed_closed
                        else ""
                    )
                ),
                "releasedBridgeId": bridge_id,
            }
            self._append_desktop_action_event(event)
            if terminal_cancel or failed_closed:
                self._desktop_action_payloads.pop(str(row.get("actionId") or ""), None)
            recovered += 1
        return recovered

    def claim_desktop_action(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        bridge_id = str(params.get("bridgeId") or params.get("bridge_id") or "").strip()
        credential = str(
            params.get("bridgeCredential") or params.get("bridge_credential") or ""
        ).strip()
        claim_request_id = self._text(
            str(params.get("claimRequestId") or params.get("claim_request_id") or "").strip(),
            160,
        )
        bridge = self._require_desktop_bridge(bridge_id, credential, require_live=True)
        requested_types: list[str] = []
        for item in _ensure_list(params.get("actions")):
            action_type = re.sub(r"[^a-z0-9_.-]+", "_", str(item).strip().lower()).strip("_")
            if action_type in DESKTOP_BRIDGE_ACTION_TYPES and action_type not in requested_types:
                requested_types.append(action_type)
        capabilities = set(bridge.get("capabilities") or [])
        with self._lock:
            self._recover_stale_desktop_action_claims()
            rows = self._desktop_action_rows_by_id()
            owned = [
                row
                for row in rows.values()
                if str(row.get("status") or "") in {"claimed", "cancel_requested"}
                and str(row.get("bridgeId") or "") == bridge_id
            ]
            if claim_request_id:
                matching = [
                    row
                    for row in owned
                    if str(row.get("claimRequestId") or "") == claim_request_id
                ]
                if matching:
                    target = max(
                        matching,
                        key=lambda item: str(
                            item.get("updatedAt") or item.get("createdAt") or ""
                        ),
                    )
                    return {
                        "ok": True,
                        "schema": "vrcforge.desktop_action.v1",
                        "action": self._ports.redact_sensitive(
                            self._desktop_action_with_payload(target)
                        ),
                        "pendingCount": len(self._pending_desktop_actions()),
                        "idempotent": True,
                    }
            if owned:
                target = max(
                    owned,
                    key=lambda item: str(item.get("updatedAt") or item.get("createdAt") or ""),
                )
                return {
                    "ok": True,
                    "schema": "vrcforge.desktop_action.v1",
                    "action": self._ports.redact_sensitive(
                        self._desktop_action_with_payload(target)
                    ),
                    "pendingCount": len(self._pending_desktop_actions()),
                    "idempotent": True,
                }
            pending = self._pending_desktop_actions()
            target = None
            for row in pending:
                action_type = str(row.get("action") or "")
                if row.get("requiredBridgeId") and row["requiredBridgeId"] != bridge_id:
                    continue
                if requested_types and action_type not in requested_types:
                    continue
                if action_type not in capabilities:
                    continue
                action_id = str(row.get("actionId") or "")
                if action_id not in self._desktop_action_payloads:
                    self._append_desktop_action_event(
                        {
                            "event": "desktop_action_failed_closed",
                            "actionId": action_id,
                            "status": "failed",
                            "action": action_type,
                            "sessionId": row.get("sessionId"),
                            "projectRoot": row.get("projectRoot"),
                            "error": (
                                "Desktop action payload is unavailable after backend restart; "
                                "the action was not replayed."
                            ),
                        }
                    )
                    continue
                if (self._app_prompts or self._unity_confirmation) and self.desktop_action_captures(
                    self._desktop_action_payloads[action_id]
                ):
                    self._append_desktop_action_event({
                        "event": "desktop_action_failed_closed",
                        "actionId": action_id,
                        "status": "failed",
                        "action": action_type,
                        "sessionId": row.get("sessionId"),
                        "projectRoot": row.get("projectRoot"),
                        "error": "Screenshot capture is blocked while user confirmation is pending.",
                    })
                    self._desktop_action_payloads.pop(action_id, None)
                    continue
                target = row
                break
            if target is None:
                return {
                    "ok": True,
                    "schema": "vrcforge.desktop_action.v1",
                    "action": None,
                    "pendingCount": len(self._pending_desktop_actions()),
                }
            event = {
                "event": "desktop_action_claimed",
                "actionId": str(target.get("actionId") or ""),
                "status": "claimed",
                "action": target.get("action"),
                "bridgeId": bridge_id,
                "bridgeName": bridge.get("name"),
                "provider": bridge.get("provider"),
                "claimRequestId": claim_request_id or f"claim_{secrets.token_hex(8)}",
                "claimedAt": _utc_now_iso(),
                "sessionId": target.get("sessionId"),
                "projectRoot": target.get("projectRoot"),
            }
            self._append_desktop_action_event(event)
        merged = {
            **self._desktop_action_with_payload(target),
            **{key: value for key, value in event.items() if value not in (None, "")},
            "id": str(target.get("actionId") or ""),
        }
        return {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "action": self._ports.redact_sensitive(merged),
            "pendingCount": max(0, len(pending) - 1),
            "idempotent": False,
        }

    def request_desktop_action_cancel(
        self,
        action_id: str,
        params: dict[str, Any] | None = None,
        *,
        cancel_screenshot: Callable[[str, str], None] | None = None,
    ) -> dict[str, Any]:
        params = params or {}
        action_id = str(
            action_id or params.get("actionId") or params.get("action_id") or ""
        ).strip()
        reason = self._text(params.get("reason") or "User requested cancellation.", 500)
        if not action_id:
            raise self._error("Desktop action id is required.", 400)
        with self._lock:
            row = self._desktop_action_rows_by_id().get(action_id)
            if row is None:
                raise self._error("Unknown desktop action id.", 404)
            current = str(row.get("status") or "")
            if cancel_screenshot is not None and row.get("action") == "screenshot" and row.get("approvalId") == action_id:
                pending = current == "pending_approval"
                if pending:
                    cancel_screenshot(action_id, str(row.get("projectRoot") or ""))
                    event = {"event": "desktop_action_cancelled", "actionId": action_id,
                             "status": "cancelled", "cancelReason": reason}
                    self._append_desktop_action_event(event)
                    row = {**row, **event}
                return {
                    "ok": True,
                    "schema": "vrcforge.desktop_action.v1",
                    "status": row["status"],
                    "action": self._ports.redact_sensitive(row),
                    "idempotent": not pending,
                }
            if self._app_prompts.pop(action_id, None) is not None:
                self._desktop_action_condition.notify_all()
            if current in DESKTOP_ACTION_TERMINAL_STATUSES or current == "cancel_requested":
                return {
                    "ok": True,
                    "schema": "vrcforge.desktop_action.v1",
                    "status": current,
                    "action": self._ports.redact_sensitive(row),
                    "idempotent": True,
                }
            if current not in {"requested", "claimed"}:
                raise self._error(
                    f"Desktop action cannot be cancelled from {current or 'unknown'}.",
                    409,
                )
            next_status = "cancel_requested" if current == "claimed" else "cancelled"
            event = {
                "event": (
                    "desktop_action_cancel_requested"
                    if next_status == "cancel_requested"
                    else "desktop_action_cancelled"
                ),
                "actionId": action_id,
                "status": next_status,
                "action": row.get("action"),
                "bridgeId": row.get("bridgeId"),
                "sessionId": row.get("sessionId"),
                "projectRoot": row.get("projectRoot"),
                "cancelReason": reason,
            }
            self._append_desktop_action_event(event)
            merged = {**row, **event, "id": action_id}
            if next_status == "cancelled":
                self._desktop_action_payloads.pop(action_id, None)
        return {
            "ok": True,
            "schema": "vrcforge.desktop_action.v1",
            "status": next_status,
            "action": self._ports.redact_sensitive(merged),
            "idempotent": False,
        }

    def desktop_action_cancel_requested(self, action_id: str) -> bool:
        row = self._desktop_action_rows_by_id().get(str(action_id or "").strip())
        return str((row or {}).get("status") or "") in {"cancel_requested", "cancelled"}

    def complete_desktop_action(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        bridge_id = str(params.get("bridgeId") or params.get("bridge_id") or "").strip()
        credential = str(
            params.get("bridgeCredential") or params.get("bridge_credential") or ""
        ).strip()
        action_id = str(params.get("actionId") or params.get("action_id") or "").strip()
        status = str(params.get("status") or "completed").strip().lower()
        if status not in DESKTOP_ACTION_TERMINAL_STATUSES:
            raise self._error(
                "Desktop action completion status must be completed, failed, or cancelled.",
                400,
            )
        self._require_desktop_bridge(bridge_id, credential, require_live=False)
        with self._lock:
            row = self._desktop_action_rows_by_id().get(action_id)
            if row is None:
                raise self._error("Unknown desktop action id.", 404)
            row_status = str(row.get("status") or "")
            claimed_bridge = str(row.get("bridgeId") or "")
            if row_status in DESKTOP_ACTION_TERMINAL_STATUSES:
                if claimed_bridge == bridge_id and row_status == status:
                    return {
                        "ok": status in {"completed", "cancelled"},
                        "schema": "vrcforge.desktop_action.v1",
                        "status": status,
                        "action": self._ports.redact_sensitive(row),
                        "error": str(row.get("error") or ""),
                        "idempotent": True,
                    }
                raise self._error(
                    f"Desktop action is already {row_status or 'closed'}.",
                    409,
                )
            self._require_desktop_bridge(bridge_id, credential, require_live=True)
            if row_status not in {"claimed", "cancel_requested"}:
                raise self._error("Desktop action must be claimed before completion.", 409)
            if claimed_bridge != bridge_id:
                raise self._error("Desktop action is claimed by another bridge.", 409)
            if row_status == "cancel_requested":
                status = "cancelled"
            error = self._text(params.get("error"), 500)
            result_payload = (
                self._ports.redact_sensitive(_ensure_dict(params.get("result")))
                if params.get("result")
                else {}
            )
            result_size = len(
                json.dumps(result_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
            )
            if result_size > DESKTOP_ACTION_RESULT_MAX_BYTES:
                raise self._error("Desktop action result exceeds the 128 KiB limit.", 413)
            result_summary = (
                self.desktop_action_result_audit(result_payload) if result_payload else {}
            )
            event = {
                "event": "desktop_action_cancelled" if status == "cancelled" else "desktop_action_completed",
                "actionId": action_id,
                "status": status,
                "action": row.get("action"),
                "bridgeId": bridge_id,
                "resultSummary": result_summary,
                "error": error,
                "sessionId": row.get("sessionId"),
                "projectRoot": row.get("projectRoot"),
            }
            self._remember_desktop_action_result(action_id, result_payload)
            self._desktop_action_payloads.pop(action_id, None)
            self._append_desktop_action_event(event)
        merged = {**row, **event, "status": status, "id": action_id}
        return {
            "ok": status in {"completed", "cancelled"},
            "schema": "vrcforge.desktop_action.v1",
            "status": status,
            "action": self._ports.redact_sensitive(merged),
            "error": error,
            "idempotent": False,
        }
