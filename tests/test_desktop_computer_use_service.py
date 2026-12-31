from __future__ import annotations

from backend.host.settings import configure_paths
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from desktop_executor import DesktopActionCancelled, DesktopExecutorError
from desktop_worker import DesktopActionBrokerError


def test_overlay_theme_tokens_are_validated_and_scoped_to_the_runtime_turn(tmp_path, monkeypatch):
    monkeypatch.delenv("VRCFORGE_USER_DATA_DIR", raising=False)
    service = _enabled_gateway(tmp_path).desktop
    params = {
        "_computerUseVisualTheme": "dark",
        "_computerUseVisualAccent": "#ECD",
        "_computerUseVisualAppearance": {"card": "#123", "border": "#456789", "muted": "invalid", "radius": 14},
    }
    with service.runtime_turn_context(params):
        context = service._runtime_computer_use_context
        assert context.visual_appearance == {
            "theme": "dark", "accent": "#eeccdd", "card": "#112233", "border": "#456789", "radius": 14,
        }
    assert context.visual_appearance == {}


def test_managed_appearance_merges_turn_overrides_and_updates_unity_confirmation(tmp_path, monkeypatch):
    service = _enabled_gateway(tmp_path).desktop
    theme_dir = tmp_path / "theme"
    theme_dir.mkdir(exist_ok=True)
    snapshot = theme_dir / "active-appearance.json"
    stored = {
        "theme": "dark", "palette": "custom", "background": "#2a1f19", "accent": "#14b8a6",
        "card": "#30251f", "border": "#554433", "mutedSurface": "#4e3c32", "foreground": "#fff6ee",
        "muted": "#b29a8c", "primaryForeground": "#101010", "warning": "#e49f45", "success": "#7fc6a4",
        "destructive": "#ed738f", "destructiveForeground": "#221011", "radius": 6,
    }
    snapshot.write_text(json.dumps(stored), encoding="utf-8")
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path))
    context = service._runtime_computer_use_context
    with service.runtime_turn_context({"_computerUseVisualTheme": "", "_computerUseVisualAccent": ""}):
        assert context.visual_appearance == stored

    calls = []

    class Overlay:
        def show(self, _cancel, _detail, **kwargs):
            calls.append(kwargs)

        def hide(self):
            pass

    monkeypatch.setattr("desktop_computer_use_service.WindowsDesktopActivityOverlay", Overlay)
    monkeypatch.setattr(service._worker, "status", lambda: {"nativeOverlay": True})
    with service.runtime_turn_context({
        "_computerUseVisualTheme": "light", "_computerUseVisualAccent": "#abc",
        "_computerUseVisualAppearance": {"palette": "forest", "border": "#234", "radius": 0, "muted": ""},
    }, desktop_foreground=True):
        overrides = {"theme": "light", "accent": "#aabbcc", "palette": "forest", "border": "#223344", "radius": 0}
        assert context.visual_appearance == {**stored, **overrides}
        request, _ = service._turn_desktop_request({"params": {"operation": "window_state", "_visualAccent": "#ffffff"}})
        assert request["params"] == {
            "operation": "window_state", "_visualTheme": "light", "_visualAccent": "#aabbcc", "_visualAppearance": overrides,
        }
        newer = {**stored, "card": "#decdbb", "muted": "#635546"}
        snapshot.write_text(json.dumps(newer), encoding="utf-8")
        service.show_unity_desktop_confirmation("theme", "Confirm input", lambda _: None)
        try:
            assert calls[0]["appearance"] == {**newer, **overrides}
        finally:
            assert service.dismiss_unity_desktop_confirmation("theme")
    assert context.visual_appearance == {}


@pytest.mark.parametrize("choice", ["once", "always", "deny", "stop"])
def test_desktop_application_consent(tmp_path, choice):
    gateway = _enabled_gateway(tmp_path)
    owner = gateway.desktop
    action = {"actionId": "click", "sessionId": "chat", "turnId": "turn"}
    app = r"C:\Fixture\Editor.exe"
    stop = threading.Event()
    with ThreadPoolExecutor(1) as worker:
        result = worker.submit(owner.authorize_application, action, app, stop.is_set)
        with owner._desktop_action_condition:
            assert owner._desktop_action_condition.wait_for(
                lambda: owner.pending_application("click") == app, timeout=3
            )
        if choice == "stop":
            stop.set()
        else:
            owner.decide_application("click", app, choice)
        if choice in {"deny", "stop"}:
            with pytest.raises(RuntimeError):
                result.result(timeout=3)
        else:
            result.result(timeout=3)
        assert owner.pending_application("click") is None
    assert owner.application_allowed(action, app) == (choice in {"once", "always"})
    assert not owner.application_allowed(action, r"C:\Other\Editor.exe")
    assert owner.application_allowed({**action, "turnId": "next"}, app) == (choice == "always")
    reopened = AgentGateway(gateway.external_config.path, tmp_path / "audit")
    assert reopened.desktop.application_allowed(action, app) == (choice == "always")
    if choice == "always":
        owner.remove_application(app)
        assert not owner.application_allowed(action, app)


@pytest.mark.parametrize(
    ("mode", "unity_bound", "requires_prompt"),
    [("roslyn_full_auto", True, False), ("roslyn_full_auto", False, True), ("auto", True, True)],
)
def test_full_permission_skips_app_consent_only_for_the_bound_unity_editor(tmp_path, mode, unity_bound, requires_prompt):
    gateway = _enabled_gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.execution_mode = mode
    gateway.external_config.save_config(config)
    owner = gateway.desktop
    app = r"C:\Fixture\Unity.exe"
    prompts = []

    def handoff(app_id, resume):
        if resume is not None:
            prompts.append(app_id)
            owner.decide_application("input", app_id, "deny")

    action = {"actionId": "input", "sessionId": "chat", "turnId": "turn", "_desktopActivityHandoff": handoff}
    if unity_bound:
        action["requiredUnityProcessId"] = 372
    if requires_prompt:
        with pytest.raises(DesktopExecutorError, match="declined access"):
            owner.authorize_application(action, app, lambda: False)
        assert prompts == [app]
    else:
        owner.authorize_application(action, app, lambda: False)
        assert not prompts
    assert gateway.external_config.ensure_config().computer_use_apps == []


def test_decision_returns_before_worker_consumes_prompt(tmp_path):
    owner = _enabled_gateway(tmp_path).desktop
    owner._app_prompts["id"] = {"app": "Editor"}
    with ThreadPoolExecutor(1) as pool:
        decision = pool.submit(owner.decide_application, "id", "Editor", "always")
        try:
            decision.result(timeout=1)
            assert "Editor" in owner._ports.ensure_config().computer_use_apps
        finally:
            with owner._desktop_action_condition:
                owner._app_prompts.pop("id", None)
                owner._desktop_action_condition.notify_all()


def test_mode_change_releases_pending_foreground_application_without_reusing_once(tmp_path):
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock
    from backend.host.composition import APP_SETTINGS

    gateway = _enabled_gateway(tmp_path)
    owner = gateway.desktop
    settings = replace(APP_SETTINGS, permissions=gateway.approval_transactions, desktop=owner,
                       logs=AsyncMock(), broadcast=AsyncMock())
    action = {"sessionId": "chat", "turnId": "turn", "actionId": "input", "taskApplicationAuthority": True}
    app = r"C:\Fixture\Editor.exe"
    stop = threading.Event()

    def switch(mode):
        asyncio.run(settings.update_agentic_app_permission(mode, acknowledge_roslyn_risk=mode == "roslyn_full_auto"))

    with ThreadPoolExecutor(1) as pool:
        def request():
            dispatch = pool.submit(owner.authorize_application, action, app, stop.is_set)
            with owner._desktop_action_condition:
                assert owner._desktop_action_condition.wait_for(lambda: owner.pending_application("input") == app, timeout=3)
            return dispatch

        try:
            switch("approval")
            manual = request()
            owner.decide_application("input", app, "once")
            manual.result(timeout=3)
            assert owner.application_allowed(action, app)
            switch("auto")
            assert not owner.application_allowed(action, app)
            pending = request()
            switch("roslyn_full_auto")
            pending.result(timeout=3)
            assert owner.pending_application("input") is None
            assert not owner.application_allowed({**action, "taskApplicationAuthority": False}, app)
            switch("approval")
            assert not owner.application_allowed(action, app)
        finally:
            stop.set()


@pytest.mark.parametrize("pending", ["application", "desktop"])
def test_desktop_capture_lease_rejects_pending_confirmation(tmp_path, pending):
    owner = _enabled_gateway(tmp_path).desktop
    if pending == "application":
        owner._app_prompts["pending"] = {"app": "Editor"}
    else:
        owner._unity_confirmation = ("pending", object())
    with pytest.raises(DesktopExecutorError, match="blocked while user confirmation is pending"):
        with owner.desktop_capture_lease("pending"):
            raise AssertionError("capture lease must not open")


def test_desktop_capture_lease_rejects_cancelled_action(tmp_path, monkeypatch):
    owner = _enabled_gateway(tmp_path).desktop
    monkeypatch.setattr(owner, "desktop_action_cancel_requested", lambda _action_id: True)
    with pytest.raises(DesktopActionCancelled, match="User stopped Computer Use"):
        with owner.desktop_capture_lease("cancelled"):
            raise AssertionError("capture lease must not open")


def test_desktop_confirmation_blocks_direct_and_compound_capture_without_overlay(tmp_path):
    from dataclasses import replace

    owner = _enabled_gateway(tmp_path).desktop
    captured = []
    owner._ports = replace(
        owner._ports, has_tool=lambda _: True, call_tool=lambda *args: captured.append(args) or {"ok": True},
    )
    owner.show_unity_desktop_confirmation("review", "Confirm input", lambda _: None)
    try:
        direct = owner.request_desktop_action({"action": "screenshot"})
        assert direct["status"] == "failed"
        assert "user confirmation" in direct["error"]
        with pytest.raises(RuntimeError, match="user confirmation"):
            owner.request_desktop_action({"action": "computer_use", "params": {
                "operation": "sequence", "steps": [{"operation": "window_state"}],
            }})
        assert captured == []
    finally:
        assert owner.dismiss_unity_desktop_confirmation("review")
    assert owner.request_desktop_action({"action": "screenshot"})["status"] == "executed"
    assert len(captured) == 1


def test_application_permission_handoff_can_resume_once_and_is_cleared(tmp_path):
    owner = _enabled_gateway(tmp_path).desktop
    handoff_events = []
    resume = {}

    def handoff(app, callback):
        handoff_events.append((app, callback is None))
        if callback is not None:
            resume["callback"] = callback

    action = {
        "actionId": "handoff",
        "sessionId": "chat",
        "turnId": "turn",
        "_desktopActivityHandoff": handoff,
    }
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(owner.authorize_application, action, r"C:\\Fixture\\Editor.exe", lambda: False)
        with owner._desktop_action_condition:
            assert owner._desktop_action_condition.wait_for(
                lambda: owner.pending_application("handoff") is not None, timeout=3
            )
        resume["callback"]()
        result.result(timeout=3)
    assert handoff_events == [(r"C:\\Fixture\\Editor.exe", False), (r"C:\\Fixture\\Editor.exe", True)]


@pytest.mark.parametrize("direct_stop", [True, False])
def test_stop_ends_wait_and_removes_application_prompt(tmp_path, direct_stop):
    gateway = _enabled_gateway(tmp_path)
    owner = gateway.desktop
    event = {"event": "desktop_action", "actionId": "id", "sessionId": "owner", "turnId": "turn",
             "clientTurnId": "client", "action": "computer_use", "status": "requested"}
    owner._append_desktop_action_event(event)
    owner._app_prompts["id"] = {"app": "Editor"}
    with ThreadPoolExecutor(1) as pool:
        wait = pool.submit(owner._wait_for_desktop_action_payload, {**event, "event": event}, {})
        try:
            if direct_stop:
                gateway.runtime_sessions.mark_cancel_requested(session_id="owner")
            else:
                owner.request_desktop_action_cancel("id")
            assert wait.result(timeout=1)["status"] == "cancelled"
            assert owner.pending_application("id") is None
        finally:
            with owner._desktop_action_condition:
                owner._app_prompts.clear()
                owner.request_desktop_action_cancel("id")
                owner._desktop_action_condition.notify_all()


def _enabled_gateway(root: Path) -> AgentGateway:
    return AgentGateway(root / "config" / "gateway.json", root / "audit")


@pytest.mark.parametrize("offset,end_reached", [(0, False), (16000, False), (16000, True)])
def test_observation_pages_from_the_end_of_text_actually_shown(tmp_path, offset, end_reached):
    owner = _enabled_gateway(tmp_path).desktop
    body = "文" * 16000
    result = {
        "operation": "read_snapshot", "snapshotId": "snapshot-page",
        "textOffset": offset, "documentText": body,
        "documentTextLength": offset + len(body) + (0 if end_reached else 8000),
        "nextTextOffset": None if end_reached else offset + len(body),
        "documentTextEndReached": end_reached,
        "summary": f"Snapshot page: text chars {offset}–{offset + len(body)}.",
    }
    observation = owner.desktop_action_observation(result)
    expected_next = offset + owner.OBSERVATION_TEXT_BUDGET
    assert f"documentText={body[:9000]}" in observation
    assert f"nextTextOffset={expected_next}" in observation
    assert f"read_snapshot snapshotId=snapshot-page textOffset={expected_next}" in observation
    assert "documentTextEndReached=False" in observation
    assert f"nextTextOffset={offset + len(body)}" not in observation
    assert f"{offset}–{offset + len(body)}" not in observation
    assert result["documentText"] == body  # Presentation must not alter the receipt.


@pytest.mark.parametrize("body", ["line  \r\n\t" * 2000, " \n\t" * 5000, "😀中\n" * 6000],
                         ids=["whitespace-lines", "whitespace-only", "unicode"])
def test_observation_preserves_raw_text_coordinates_and_defaults_to_first_page(tmp_path, body):
    owner = _enabled_gateway(tmp_path).desktop
    observation = owner.desktop_action_observation({
        "operation": "inspect_window", "snapshotId": "snapshot-first",
        "documentText": body, "documentTextEndReached": True,
    })
    assert f"documentText={body[:9000]}" in observation
    assert "nextTextOffset=9000" in observation
    assert "documentTextEndReached=False" in observation


@pytest.mark.parametrize("body", ["", "\nlast  line\t😀\n"], ids=["empty", "tail"])
def test_observation_last_page_keeps_whitespace_and_finished_state(tmp_path, body):
    owner = _enabled_gateway(tmp_path).desktop
    observation = owner.desktop_action_observation({
        "operation": "read_snapshot", "snapshotId": "snapshot-last",
        "textOffset": 25000, "documentText": body,
        "documentTextLength": 25000 + len(body),
        "nextTextOffset": None, "documentTextEndReached": True,
    })
    if body:
        assert f"documentText={body}" in observation
    assert "documentTextEndReached=True" in observation
    assert "more text remains" not in observation
    assert "nextTextOffset=" not in observation


def test_window_state_observation_reports_ocr_skipped_for_light_read(tmp_path):
    owner = _enabled_gateway(tmp_path).desktop
    observation = owner.desktop_action_observation({
        "operation": "window_state",
        "screenshot": None,
        "ocrUnavailableReason": "includeScreenshot=false; OCR was not run and no screenshot was captured.",
    })
    assert "ocrUnavailableReason=includeScreenshot=false; OCR was not run and no screenshot was captured." in observation
    assert "screenshot=(" not in observation


def test_selected_text_truncation_does_not_invent_a_document_offset(tmp_path):
    owner = _enabled_gateway(tmp_path).desktop
    observation = owner.desktop_action_observation({
        "operation": "inspect_window", "snapshotId": "snapshot-selection",
        "selectedText": "选\n" * 8000,
    })
    assert "selectedText=" + ("选\n" * 4500) in observation
    assert "selectedText truncated" in observation
    assert "textOffset=" not in observation


def test_desktop_owner_holds_all_state_and_embedded_worker(tmp_path: Path) -> None:
    gateway = _enabled_gateway(tmp_path)
    owner = gateway.desktop

    assert owner._lock is gateway._lock  # noqa: SLF001
    assert owner._worker.broker is owner  # noqa: SLF001
    for name in (
        "_desktop_bridges",
        "_desktop_action_payloads",
        "_desktop_action_results",
        "_runtime_computer_use_context",
        "_desktop_action_condition",
    ):
        assert name not in gateway.__dict__
        assert name in owner.__dict__


def test_configure_paths_rebinds_owner_and_clears_transient_authority(tmp_path: Path) -> None:
    gateway = _enabled_gateway(tmp_path)
    owner = gateway.desktop
    registration = gateway.desktop.register_desktop_bridge(
        {
            "name": "fixture",
            "provider": "test",
            "capabilities": ["computer_use"],
        }
    )
    assert registration["bridgeCredential"]
    assert owner._desktop_bridges  # noqa: SLF001

    next_audit = tmp_path / "rebound" / "audit"
    configure_paths(gateway, tmp_path / "rebound" / "gateway.json", next_audit)

    assert owner.audit_dir == next_audit
    assert owner.capture_dir == next_audit / "desktop-captures"
    assert owner._worker.capture_dir == owner.capture_dir  # noqa: SLF001
    assert owner._desktop_bridges == {}  # noqa: SLF001
    assert owner._desktop_action_payloads == {}  # noqa: SLF001
    assert owner._desktop_action_results == {}  # noqa: SLF001


def test_desktop_action_projection_reuses_cursor_and_invalidates_on_reset(tmp_path: Path) -> None:
    gateway = _enabled_gateway(tmp_path)
    owner = gateway.desktop
    first_event = {
        "event": "desktop_action", "actionId": "action-one", "status": "requested",
        "action": "computer_use", "createdAt": "2026-01-01T00:00:00Z",
    }
    owner._append_desktop_action_event(first_event)  # noqa: SLF001
    first = owner._project_desktop_action_rows()  # noqa: SLF001
    assert first[0]["status"] == "requested"

    # An unchanged claim poll must not call the generic full-file reader.
    with patch.object(Path, "read_bytes", side_effect=AssertionError("desktop action ledger rescanned")):
        assert owner._project_desktop_action_rows() == first  # noqa: SLF001

    owner._append_desktop_action_event({  # noqa: SLF001
        "event": "desktop_action_claimed", "actionId": "action-one", "status": "claimed",
        "action": "computer_use", "bridgeId": "bridge-one",
        "createdAt": "2026-01-01T00:00:01Z",
    })
    appended = owner._project_desktop_action_rows()  # noqa: SLF001
    assert appended[0]["status"] == "claimed"

    owner.desktop_action_log_path.write_bytes(json.dumps(first_event, separators=(",", ":")).encode("utf-8"))
    assert owner._project_desktop_action_rows() == []  # noqa: SLF001
    with owner.desktop_action_log_path.open("ab") as handle:
        handle.write(
            b"\n" + json.dumps({
                "event": "desktop_action", "actionId": "action-two", "status": "requested",
                "action": "computer_use", "createdAt": "2026-01-01T00:00:02Z",
            }, separators=(",", ":")).encode("utf-8") + b"\n"
        )
    completed_tail = owner._project_desktop_action_rows()  # noqa: SLF001
    assert [row["id"] for row in completed_tail] == ["action-one", "action-two"]

    same_size_rewrite = dict(first_event, status="cancelled")
    original_bytes = (json.dumps(first_event, separators=(",", ":")) + "\n").encode("utf-8")
    rewritten_bytes = (json.dumps(same_size_rewrite, separators=(",", ":")) + "\n").encode("utf-8")
    assert len(original_bytes) == len(rewritten_bytes)
    owner.desktop_action_log_path.write_bytes(rewritten_bytes)
    rewritten = owner._project_desktop_action_rows()  # noqa: SLF001
    assert rewritten[0]["status"] == "cancelled"

    owner.desktop_action_log_path.write_text(
        json.dumps({"actionId": "action-one", "status": "requested"}) + "\n",
        encoding="utf-8",
    )
    truncated = owner._project_desktop_action_rows()  # noqa: SLF001
    assert truncated[0]["status"] == "requested"

    replacement = owner.desktop_action_log_path.with_suffix(".replacement")
    replacement.write_text(json.dumps({
        "event": "desktop_action", "actionId": "action-two", "status": "requested",
        "action": "computer_use", "createdAt": "2026-01-01T00:00:02Z",
    }) + "\n", encoding="utf-8")
    os.replace(replacement, owner.desktop_action_log_path)
    replaced = owner._project_desktop_action_rows()  # noqa: SLF001
    assert [row["id"] for row in replaced] == ["action-two"]


def test_composed_owner_error_preserves_gateway_and_worker_status_contract(tmp_path: Path) -> None:
    gateway = _enabled_gateway(tmp_path)

    with pytest.raises(AgentGatewayError) as domain_error:
        gateway.desktop.register_desktop_bridge({"capabilities": []})
    assert domain_error.value.status_code == 400
    assert isinstance(domain_error.value, DesktopActionBrokerError)


def test_stop_blocked_keeps_bridge_authority_until_threads_are_owned_down(
    tmp_path: Path,
) -> None:
    gateway = _enabled_gateway(tmp_path)
    worker = gateway.desktop._worker  # noqa: SLF001

    class StuckThread:
        name = "vrcforge-desktop-worker"

        @staticmethod
        def is_alive() -> bool:
            return True

        @staticmethod
        def join(timeout: float) -> None:
            assert timeout >= 0.1

    worker._worker_thread = StuckThread()  # type: ignore[assignment]  # noqa: SLF001
    worker._bridge_id = "bridge-still-owned"  # noqa: SLF001
    worker._bridge_credential = "credential-still-owned"  # noqa: SLF001

    result = gateway.desktop.stop_embedded_worker()

    assert result["stopBlocked"] is True
    assert result["aliveThreads"] == ["vrcforge-desktop-worker"]
    assert worker._bridge_id == "bridge-still-owned"  # noqa: SLF001
    assert worker._bridge_credential == "credential-still-owned"  # noqa: SLF001


def test_root_modules_expose_no_second_desktop_owner() -> None:
    root = Path(__file__).resolve().parents[1]
    dashboard_source = (root / "backend/host/composition.py").read_text(encoding="utf-8")
    worker_source = (root / "desktop_worker.py").read_text(encoding="utf-8")
    gateway_source = (root / "backend/host/gateway.py").read_text(encoding="utf-8")

    assert "DESKTOP_EXECUTOR" not in dashboard_source
    assert "DESKTOP_CAPTURE_DIR" not in dashboard_source
    assert "from agent_gateway import" not in worker_source
    assert "STOPGAP(1.5)" not in gateway_source
    for facade in (
        "_desktop_gateway_call",
        "request_desktop_action",
        "list_desktop_actions",
        "register_desktop_bridge",
        "complete_desktop_action",
    ):
        assert f"def {facade}(" not in gateway_source
    assert "_impl" not in (root / "desktop_computer_use_service.py").read_text(encoding="utf-8")
