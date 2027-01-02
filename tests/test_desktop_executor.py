from __future__ import annotations
from backend.context import assembly as context_assembly
from backend.context import observations

from backend.host.settings import configure_paths
import io
import json
import struct
import subprocess
import tempfile
import sys
import time
import unittest
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from PIL import Image

from backend.common.values import summarize_text
from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway
from backend.desktop.images import desktop_screenshot_attachment
from desktop_computer_use_service import DesktopComputerUseService
from desktop_apps import WindowsAppCatalog
from desktop_executor import DesktopActionCancelled, DesktopExecutorError, WindowsDesktopController
from desktop_operations import canonical_desktop_params
from desktop_uia import DesktopUiaCancelled, DesktopUiaError, WindowsUiaAdapter
from desktop_worker import EmbeddedDesktopWorker
from backend.agent.planner import RuntimePlannerService


class FakeDesktopController:
    def __init__(self, _capture_dir: Path) -> None:
        self.calls: list[dict[str, Any]] = []

    def execute(self, action: dict[str, Any], cancel_check) -> dict[str, Any]:
        self.calls.append(action)
        params = action.get("params") if isinstance(action.get("params"), dict) else {}
        if params.get("operation") == "wait_for_cancel":
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                if cancel_check():
                    raise DesktopActionCancelled("cancelled by test")
                time.sleep(0.01)
            raise AssertionError("cancel signal was not observed")
        return {
            "operation": params.get("operation"),
            "echo": params.get("value"),
            "summary": "fake desktop action completed",
        }


class DesktopExecutorTests(unittest.TestCase):
    def test_mutation_facts_distinguish_preflight_from_emitted_input_and_completed_steps(self):
        controller = object.__new__(WindowsDesktopController)
        controller._resolve_window = lambda params: {
            "windowHandle": params["windowHandle"], "processId": 100, "minimized": False,
        }
        controller._require_interactive_desktop = lambda: None
        controller.kernel32 = SimpleNamespace(GetCurrentThreadId=lambda: 7)
        controller.user32 = SimpleNamespace(
            GetForegroundWindow=lambda: 42, GetWindowThreadProcessId=lambda *_args: 7,
            BringWindowToTop=lambda _handle: False, SetForegroundWindow=lambda _handle: False,
            SendInput=lambda *_args: 1,
        )
        key = {"operation": "key_press", "windowHandle": 42, "key": "a"}
        denied = {"operation": "focus_window", "windowHandle": 43}
        with self.assertRaisesRegex(DesktopExecutorError, "denied foreground") as preflight:
            controller.execute({"params": denied}, lambda: False)
        self.assertFalse(preflight.exception.mutation_started)

        with self.assertRaisesRegex(DesktopExecutorError, "denied foreground") as partial:
            controller.execute({"params": {"operation": "sequence", "steps": [key, denied]}}, lambda: False)
        self.assertTrue(partial.exception.mutation_started)
        self.assertFalse(partial.exception.failed_step_mutation_started)
        self.assertEqual(len(partial.exception.completed_steps), 1)
        self.assertEqual(partial.exception.completed_steps[0]["operation"], "key_press")

        sent = iter((1, 0))
        controller.user32.SendInput = lambda *_args: next(sent)
        with self.assertRaisesRegex(DesktopExecutorError, "SendInput keyboard event failed") as interrupted:
            controller.execute({"params": key}, lambda: False)
        self.assertTrue(interrupted.exception.mutation_started)
        self.assertTrue(interrupted.exception.failed_step_mutation_started)
        self.assertEqual(interrupted.exception.completed_steps, [])

        window = {"windowHandle": 43, "processId": 100, "minimized": True}
        controller._resolve_window = lambda _params: dict(window)
        controller.user32.ShowWindow = lambda *_args: window.update(minimized=False)
        controller.user32.IsIconic = lambda _hwnd: window["minimized"]
        with self.assertRaisesRegex(DesktopExecutorError, "denied foreground") as restored:
            controller.execute({"params": denied}, lambda: False)
        self.assertTrue(restored.exception.mutation_started)
        self.assertFalse(restored.exception.failed_step_mutation_started)

    def test_uia_helper_reports_dispatched_actions_through_errors_and_cancellation(self):
        adapter = WindowsUiaAdapter()
        request = {"windowHandle": 42, "operation": "invoke"}
        for stderr, expected in (("target not found", False), ("VRCFORGE_UIA_MUTATION_STARTED\nprovider failed", True)):
            process = SimpleNamespace(communicate=lambda **_: ("", stderr), returncode=1)
            with self.subTest(stderr=stderr), patch("desktop_uia.subprocess.Popen", return_value=process):
                with self.assertRaises(DesktopUiaError) as raised:
                    adapter.execute(request)
                self.assertEqual(raised.exception.mutation_started, expected)
                self.assertNotIn("VRCFORGE_UIA_MUTATION_STARTED", str(raised.exception))

        process = SimpleNamespace(terminate=lambda: None)
        with patch("desktop_uia.subprocess.Popen", return_value=process), patch.object(
            process, "communicate", create=True,
            side_effect=[subprocess.TimeoutExpired("PowerShell", 0.05), ("", "VRCFORGE_UIA_MUTATION_STARTED\n")],
        ):
            with self.assertRaises(DesktopUiaCancelled) as cancelled:
                adapter.execute(request, lambda: True)
        self.assertTrue(cancelled.exception.mutation_started)

    def test_artifact_failure_after_confirmed_unity_restore_is_known_partial(self):
        controller = object.__new__(WindowsDesktopController)
        minimized = [True]

        def resolve(_params):
            return {
                "windowHandle": 42, "processId": 100, "processPath": "Unity.exe", "minimized": minimized[0],
                "rect": {"left": 0, "top": 0, "width": 0 if minimized[0] else 400, "height": 300},
            }

        def restore(_hwnd, _mode):
            minimized[0] = False
            return True

        controller._resolve_window = resolve
        controller._require_interactive_desktop = lambda: None
        controller.user32 = SimpleNamespace(ShowWindowAsync=restore)
        with tempfile.TemporaryDirectory() as directory:
            controller.capture_dir = Path(directory) / "not-a-directory"
            controller.capture_dir.touch()
            with self.assertRaisesRegex(DesktopExecutorError, "could not access its helper or artifact") as failed:
                controller.execute({
                    "requiredUnityProcessId": 100, "params": {"operation": "screenshot", "windowHandle": 42},
                }, lambda: False)
        self.assertTrue(failed.exception.mutation_started)
        self.assertFalse(failed.exception.failed_step_mutation_started)

    def test_unity_desktop_task_allows_other_apps_without_expanding_unity_scope(self):
        controller = object.__new__(WindowsDesktopController)
        windows = {
            11: {"windowHandle": 11, "processId": 110, "title": "Scene - Unity", "processPath": "Unity.exe"},
            22: {"windowHandle": 22, "processId": 220, "title": "Other scene - Unity", "processPath": "Unity.exe"},
            33: {"windowHandle": 33, "processId": 330, "title": "Blender", "processPath": "blender.exe"},
            44: {"windowHandle": 44, "processId": 440, "title": "Browser", "processPath": "firefox.exe"},
        }
        for window in windows.values():
            window["applicationId"] = window["processPath"]
        controller.user32 = SimpleNamespace(IsWindow=lambda _hwnd: True, IsWindowVisible=lambda _hwnd: True,
                                            GetForegroundWindow=lambda: 11)
        controller._screenshot_snapshots = {}
        controller._window_info = windows.__getitem__
        controller._enumerate_windows = lambda **_: list(windows.values())
        context = {"requiredUnityProcessId": 110, "unityDesktopWithTaskApps": True}

        def execute(operation, **params):
            return controller.execute({**context, "params": {"operation": operation, **params}}, lambda: False)

        self.assertEqual([window["windowHandle"] for window in execute("list_windows")["windows"]], [11, 33, 44])
        self.assertEqual(execute("get_window", titleContains="scene")["window"]["windowHandle"], 11)
        self.assertEqual(execute("get_window", windowHandle=33)["window"]["windowHandle"], 33)
        with self.assertRaisesRegex(DesktopExecutorError, "outside the authorized Unity window scope"):
            execute("get_window", windowHandle=22)
        with self.assertRaisesRegex(DesktopExecutorError, "An explicit Unity window"):
            execute("screenshot", region={"width": 10, "height": 10})

        checkpoints = []
        controller._type_text = lambda *_args: {"operation": "type_text"}
        for hwnd in (33, 11):
            result = controller.execute({
                **context,
                "params": {"operation": "type_text", "windowHandle": hwnd, "text": "fixture"},
                "_authorizeApplication": lambda *_: None,
                "_checkpointInput": lambda _action: checkpoints.append(hwnd) or "fixture-checkpoint",
            }, lambda: False)
            self.assertEqual(result.get("checkpointId"), "fixture-checkpoint" if hwnd == 11 else None)
        self.assertEqual(checkpoints, [11])

    def test_list_windows_keeps_the_bound_editor_in_a_crowded_observation(self):
        controller = object.__new__(WindowsDesktopController)
        service = object.__new__(DesktopComputerUseService)
        service._ports = SimpleNamespace(summarize_text=summarize_text)
        windows = [
            {"windowHandle": number, "processId": 100 + number, "title": f"Window {number}", "processPath": "app.exe"}
            for number in range(1, 20)
        ]
        windows[9].update(title="Unity Hub", processPath="Unity Hub.exe")
        windows[16].update(title="Selected project - Unity", processId=300, processPath="Unity.exe")
        controller._enumerate_windows = lambda **_: windows
        context = {"requiredUnityProcessId": 300, "unityDesktopWithTaskApps": True}

        result = controller.execute({**context, "params": {"operation": "list_windows"}}, lambda: False)
        observation = service.desktop_action_observation({"status": "completed", "result": result})
        shown, _ = json.JSONDecoder().raw_decode(observation.split("windows=", 1)[1])
        self.assertEqual([window["windowHandle"] for window in shown], [17, *range(1, 12)])
        self.assertIn("windows truncated: shown 12 of 19", observation)

        limited = controller.execute({**context, "params": {"operation": "list_windows", "limit": 1}}, lambda: False)
        self.assertEqual([window["windowHandle"] for window in limited["windows"]], [17])
        general = controller.execute({"params": {"operation": "list_windows", "limit": 1}}, lambda: False)
        self.assertEqual([window["windowHandle"] for window in general["windows"]], [1])

    def test_step_progress_uses_each_resolved_window_before_authorization(self) -> None:
        controller = WindowsDesktopController.__new__(WindowsDesktopController)
        windows = {
            11: {"windowHandle": 11, "processId": 4, "title": "Draft - Document Editor", "processPath": "fixture-editor.exe"},
            22: {"windowHandle": 22, "processId": 5, "title": "Home - Sample Browser", "processPath": "fixture-browser.exe"},
        }
        controller._resolve_window = lambda params: windows[params["windowHandle"]]
        controller._resolve_read_window = controller._resolve_window
        events = []
        action = {
            "params": {"operation": "sequence", "steps": [
                {"operation": "get_window", "windowHandle": 11, "prompt": "Locate the draft"},
                {"operation": "get_window", "windowHandle": 22, "prompt": "Check the browser"},
            ]},
            "_authorizeApplication": lambda _action, app, _cancelled: events.append(("authorize", app)),
            "_desktopProgress": lambda **detail: events.append(("progress", detail)),
        }
        result = controller.execute(action, lambda: False)
        self.assertEqual(result["stepCount"], 2)
        self.assertEqual(events, [
            ("progress", {"target_hwnd": 11, "app_name": "Document Editor", "step_label": "Locate the draft"}),
            ("authorize", "fixture-editor.exe"),
            ("progress", {"target_hwnd": 22, "app_name": "Sample Browser", "step_label": "Check the browser"}),
            ("authorize", "fixture-browser.exe"),
        ])

    def test_host_window_permission_binds_the_packaged_application(self) -> None:
        with tempfile.TemporaryDirectory() as capture_dir:
            controller = WindowsDesktopController(Path(capture_dir))
            observed = {"windowHandle": 42, "processId": 12, "processPath": r"C:\Windows\System32\ApplicationFrameHost.exe",
                        "applicationId": "ExamplePublisher_abc!Editor"}
            binding = {"processId": 12, "app": observed["processPath"], "_applicationId": observed["applicationId"]}
            self.assertEqual(controller._validate_window_identity(observed, binding), observed)
            with self.assertRaisesRegex(DesktopExecutorError, "application"):
                controller._validate_window_identity({**observed, "applicationId": "ExamplePublisher_abc!Viewer"}, binding)

    def test_launch_app_breaks_away_from_backend_job(self) -> None:
        catalog = WindowsAppCatalog()
        catalog.resolve_app = lambda _selector: {
            "name": "Fixture",
            "appId": r"C:\Fixture.exe",
            "launchKind": "executable",
        }

        with patch("desktop_apps.subprocess.Popen") as popen:
            catalog.launch_app("Fixture")

        flags = int(popen.call_args.kwargs["creationflags"])
        breakaway_flag = int(getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0))
        if not breakaway_flag:
            self.skipTest("Windows process breakaway flags are unavailable on this platform")
        self.assertTrue(flags & breakaway_flag)

    @unittest.skipUnless(sys.platform == "win32", "Windows desktop controller requires Win32")
    def test_windows_controller_initializes_uia_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            controller = WindowsDesktopController(Path(temp_dir))

        self.assertTrue(hasattr(controller, "uia"))

    def test_uia_element_action_returns_bounded_metadata_without_value(self) -> None:
        class FakeUia:
            def execute(self, request: dict[str, Any], _cancel_check=None) -> dict[str, Any]:
                self.request = request
                return {
                    "ok": True,
                    "performed": "set_value",
                    "element": {"index": 7, "name": "Composer", "controlType": "ControlType.Edit"},
                }

        controller = object.__new__(WindowsDesktopController)
        controller.uia = FakeUia()
        window = {"windowHandle": 42, "processId": 9, "processPath": "C:/Fixture.exe"}
        controller._focus_window = lambda *_args: {"window": window}
        controller._resolve_input_window = lambda _params: window
        controller._uia_snapshots = {
            42: {
                "observedAt": time.monotonic(),
                "processId": 9,
                "processPath": "C:/Fixture.exe",
                "elements": [
                    {
                        "index": 7,
                        "name": "Composer",
                        "automationId": "MarkerInput",
                        "controlType": "ControlType.Edit",
                        "className": "TextBox",
                    }
                ],
            }
        }
        result = controller._uia_action(
            {"operation": "set_value", "elementIndex": 7, "value": "private text"},
            {},
            lambda: False,
        )

        self.assertEqual(result["performed"], "set_value")
        self.assertEqual(result["characterCount"], len("private text"))
        self.assertNotIn("value", result)

    def test_gateway_canonicalizes_desktop_aliases_before_permission_classification(self) -> None:
        for operation in ("press", "press_key", "type", "invoke", "set_element_value", "perform_secondary_action"):
            self.assertTrue(DesktopComputerUseService.desktop_action_is_interactive({"operation": operation}))
        self.assertTrue(DesktopComputerUseService.desktop_action_is_replay_safe({"operation": "get_window_state"}))
        self.assertFalse(DesktopComputerUseService.desktop_action_is_replay_safe({"operation": "drag_pointer"}))

    def test_window2_parameter_shape_is_normalized_once(self) -> None:
        normalized = canonical_desktop_params(
            {
                "operation": "click",
                "window": {"id": 42, "app": "C:/Fixture.exe", "processId": 9},
                "element_index": 7,
                "click_count": 2,
                "mouse_button": "right",
                "screenshot_id": "frame.png",
            }
        )

        self.assertEqual(normalized["windowHandle"], 42)
        self.assertEqual(normalized["elementIndex"], 7)
        self.assertEqual(normalized["clicks"], 2)
        self.assertEqual(normalized["button"], "right")
        self.assertEqual(normalized["screenshotId"], "frame.png")

    def test_pixel_click_requires_explicit_window_and_observed_screenshot(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        for target in ({"titleContains": "Unity", "screenshotId": "frame.png"}, {"windowHandle": 42}):
            with self.subTest(target=target), self.assertRaisesRegex(DesktopExecutorError, "windowHandle and screenshotId"):
                controller._validate_operation_params("click", {"x": 10, "y": 10, **target})

    def test_pixel_click_through_owned_popup_uses_its_observed_frame_without_reactivating_owner(self) -> None:
        controller = self._pixel_controller(hit_handle=43)
        params = {"windowHandle": 43, "screenshotId": "frame.png", "x": 10, "y": 20}
        receipt = controller._click(params, {}, lambda: False)
        service = object.__new__(DesktopComputerUseService)
        service._ports = SimpleNamespace(summarize_text=summarize_text)
        self.assertIn("consumedScreenshotId=frame.png", service.desktop_action_observation(receipt))
        with self.assertRaises(DesktopExecutorError):
            controller._click(params, {}, lambda: False)
        self.assertEqual(controller.user32.moves, [(112, 222)])
        self.assertEqual(controller.sent_mouse, [controller.MOUSEEVENTF_LEFTDOWN, controller.MOUSEEVENTF_LEFTUP])

    def test_pixel_click_rejects_a_foreign_window_at_the_observed_coordinate(self) -> None:
        controller = self._pixel_controller(hit_handle=81)
        with self.assertRaisesRegex(DesktopExecutorError, "different window") as failure:
            controller._click({"windowHandle": 43, "screenshotId": "frame.png", "x": 10, "y": 20}, {}, lambda: False)
        self.assertIn("consumedScreenshotId=frame.png", str(failure.exception))
        self.assertNotIn("frame.png", controller._screenshot_snapshots)
        self.assertEqual(controller.sent_mouse, [])

    def test_absolute_coordinate_cannot_escape_observed_screenshot(self) -> None:
        controller = self._pixel_controller(hit_handle=43)
        with self.assertRaisesRegex(DesktopExecutorError, "outside the observed screenshot") as failure:
            controller._click(
                {"windowHandle": 43, "screenshotId": "frame.png", "relativeToWindow": False, "x": 99, "y": 220},
                {},
                lambda: False,
            )
        self.assertNotIn("consumedScreenshotId", str(failure.exception))
        self.assertIn("frame.png", controller._screenshot_snapshots)
        self.assertEqual(controller.sent_mouse, [])

    def test_pixel_click_rejects_screenshot_after_window_moves(self) -> None:
        controller = self._pixel_controller(hit_handle=43)
        controller.popup["rect"]["left"] += 10
        with self.assertRaisesRegex(DesktopExecutorError, "moved or resized"):
            controller._click({"windowHandle": 43, "screenshotId": "frame.png", "x": 10, "y": 20}, {}, lambda: False)
        self.assertEqual(controller.sent_mouse, [])

    def test_pixel_click_maps_vision_image_coordinates_back_to_capture_pixels(self) -> None:
        class FakeUser32:
            def __init__(self):
                self.moves = []

            def WindowFromPoint(self, point):
                return 43

            def GetAncestor(self, hwnd, _flag):
                return hwnd

            def GetWindowThreadProcessId(self, hwnd, process_id):
                process_id._obj.value = 9
                return 7

            def SetCursorPos(self, x, y):
                self.moves.append((x, y))
                return True

        controller = object.__new__(WindowsDesktopController)
        controller.user32 = FakeUser32()
        rect = {"left": 0, "top": 0, "width": 1920, "height": 1080, "right": 1920, "bottom": 1080}
        window = {"windowHandle": 43, "processId": 9, "processPath": "C:/EditorFixture/Unity.exe", "rect": rect}
        controller._resolve_input_window = lambda _params: window
        controller._virtual_screen_rect = lambda: {"left": 0, "top": 0, "right": 1920, "bottom": 1080}
        controller._focus_pointer_window = lambda *_args: None
        controller._require_interactive_desktop = lambda: None
        controller._cache_screenshot_state("large.png", window, {"left": 0, "top": 0, "width": 1920, "height": 1080})
        controller.sent_mouse = []
        controller._send_mouse = controller.sent_mouse.append

        controller._click({"windowHandle": 43, "screenshotId": "large.png", "x": 640, "y": 360}, {}, lambda: False)

        self.assertEqual(controller.user32.moves, [(960, 540)])

    def test_portrait_screenshot_binds_vision_and_native_pointer_spaces(self) -> None:
        controller = self._pixel_controller(hit_handle=43)
        rect = {"left": 102, "top": 202, "width": 712, "height": 862}
        controller.popup["rect"] = rect
        controller._virtual_screen_rect = lambda: {"left": 0, "top": 0, "right": 1920, "bottom": 1080}
        controller._resolve_read_window = lambda _: controller.popup
        controller._capture_bounds = lambda *_: rect
        controller.capture = SimpleNamespace(capture_window=lambda *_: {"capturedAt": "fixture", **rect})
        with tempfile.TemporaryDirectory() as folder:
            controller.capture_dir = Path(folder)
            frame = controller._screenshot({"windowHandle": 43}, {}, lambda: False)
        self.assertEqual((frame["visionWidth"], frame["visionHeight"]), (594, 720))
        self.assertEqual((frame["scaleX"], frame["scaleY"]), (712 / 594, 862 / 720))
        service = object.__new__(DesktopComputerUseService)
        service._ports = SimpleNamespace(summarize_text=summarize_text)
        summary = service.desktop_action_observation({"operation": "window_state", "screenshot": frame})
        for label in ("coordinateSpace=vision", "594x720", "712x862", "native"):
            self.assertIn(label, summary)

        target = {"windowHandle": 43, "screenshotId": frame["id"]}
        for space, x, y in (("vision", 594, 0), ("vision", 0, 720), ("vision", -1, 0),
                            ("vision", 682, 216), ("native", 712, 0), ("native", 0, 862)):
            with self.subTest(space=space, x=x, y=y), self.assertRaisesRegex(
                DesktopExecutorError, "594x720.*712x862"
            ):
                controller._click({**target, "coordinateSpace": space, "x": x, "y": y}, {}, lambda: False)
        self.assertEqual(controller.user32.moves, [])
        with self.assertRaisesRegex(DesktopExecutorError, "imageWidth.*imageHeight"):
            controller._move_pointer({**target, "imageWidth": 595, "imageHeight": 720, "x": 1, "y": 1}, {}, lambda: False)
        controller._move_pointer({**target, "imageWidth": 712, "imageHeight": 862, "x": 682, "y": 216}, {}, lambda: False)
        controller._move_pointer({**target, "x": 297, "y": 360}, {}, lambda: False)
        controller._move_pointer({**target, "coordinateSpace": "vision", "x": 593, "y": 719}, {}, lambda: False)
        controller._click({**target, "coordinateSpace": "native", "x": 682, "y": 216}, {}, lambda: False)
        self.assertEqual(controller.user32.moves, [(784, 418), (458, 633), (813, 1063), (784, 418)])

    def test_drag_respects_native_space_and_preserves_window_relative_ratios(self) -> None:
        controller = self._pixel_controller(hit_handle=43)
        bounds = {"left": 100, "top": 20, "width": 712, "height": 862, "visionWidth": 594, "visionHeight": 720}
        self.assertEqual(controller._drag_points({
            "coordinateSpace": "native", "fromX": 682, "fromY": 216, "toXRatio": 1, "toYRatio": 0,
        }, bounds), ((782, 236), (811, 20)))

    def test_desktop_attachment_declares_vision_and_original_dimensions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "frame.png"
            Image.new("RGB", (1920, 1080), (10, 20, 30)).save(path, format="PNG")
            attachment = desktop_screenshot_attachment(path, allowed_root=root)

        self.assertEqual((attachment["width"], attachment["height"]), (1280, 720))
        self.assertEqual((attachment["originalWidth"], attachment["originalHeight"]), (1920, 1080))

    def test_host_unity_scope_filters_windows_even_when_no_pid_is_supplied(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        candidates = [
            {"windowHandle": 42, "processId": 8, "processPath": "C:/app/Unity.exe", "title": "Editor"},
            {"windowHandle": 43, "processId": 8, "processPath": "C:/app/Unity.exe", "title": "", "ownerWindowHandle": 42},
            {"windowHandle": 44, "processId": 9, "processPath": "C:/app/Unity.exe", "title": "Other project"},
            {"windowHandle": 45, "processId": 8, "processPath": "C:/app/other.exe", "title": "Other app"},
        ]
        controller._enumerate_windows = lambda *, include_untitled: candidates if include_untitled else candidates[:1]
        result = controller.execute(
            {"requiredUnityProcessId": 8, "params": {"operation": "list_windows"}},
            lambda: False,
        )
        self.assertEqual([item["windowHandle"] for item in result["windows"]], [42, 43])

    def test_host_unity_scope_cannot_be_overridden_or_capture_full_desktop(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        for params in ({"operation": "list_windows", "processId": 9}, {"operation": "screenshot"}, {"operation": "list_apps"}):
            with self.subTest(params=params), self.assertRaisesRegex(DesktopExecutorError, "scope|explicit Unity window"):
                controller.execute({"requiredUnityProcessId": 8, "params": params}, lambda: False)

    def test_host_unity_scope_rejects_cached_documents_from_another_pid(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {
            42: {"snapshotId": "secret", "windowHandle": 42, "processId": 9, "processPath": "C:/app/Unity.exe"}
        }
        with self.assertRaisesRegex(DesktopExecutorError, "observed process"):
            controller.execute(
                {"requiredUnityProcessId": 8, "params": {"operation": "read_snapshot", "snapshotId": "secret"}},
                lambda: False,
            )

    def test_general_desktop_action_cannot_grant_itself_unity_input(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        target = {"windowHandle": 42, "processId": 8, "processPath": "C:/app/Unity.exe"}
        controller._resolve_window = lambda params: controller._validate_window_identity(target, params)
        with self.assertRaisesRegex(DesktopExecutorError, "requires an action authorized"):
            controller.execute(
                {"params": {"operation": "focus_window", "windowHandle": 42, "_requiredUnityProcessId": 8}},
                lambda: False,
            )

    def test_runtime_owned_windows_are_excluded_independent_of_filename(self):
        import os
        controller = object.__new__(WindowsDesktopController)
        for identity in ({"processId": os.getpid()}, {"processId": os.getppid()},
                         {"rootOwnerProcessId": os.getppid(), "processPath": "msedgewebview2.exe"}):
            with self.subTest(identity=identity):
                controller._resolve_window = lambda _: identity
                with self.assertRaisesRegex(DesktopExecutorError, "blocked by policy") as blocked:
                    controller.execute({
                        "params": {"operation": "focus_window", "windowHandle": 42},
                        "_authorizeApplication": lambda *_: self.fail("Self-target must be blocked before approval"),
                    }, lambda: False)
                self.assertFalse(blocked.exception.mutation_started)

    def test_chord_rechecks_focus_before_next_key_down(self):
        controller = object.__new__(WindowsDesktopController)
        controller._focus_window = lambda *_: {"window": {"windowHandle": 42}}
        focus = [42]
        controller.user32 = SimpleNamespace(GetForegroundWindow=lambda: focus[0])
        delivered = []
        def record(key, *, key_up=False):
            delivered.append((key, key_up))
            focus[0] = 43
        controller._send_key = record
        with self.assertRaisesRegex(DesktopExecutorError, "lost foreground focus.*1 key-down"):
            controller._key_press({"key": "ctrl+enter"}, {}, lambda: False)
        self.assertEqual(delivered, [(0x11, False), (0x11, True)])

    def test_keyboard_stops_when_focus_changes_to_another_window(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._focus_window = lambda *_: {"window": {"windowHandle": 42}}
        focused = iter((42, 43))
        controller.user32 = SimpleNamespace(GetForegroundWindow=lambda: next(focused))
        typed = []
        controller._send_key = lambda _key, *, scan_code, **__: typed.append(scan_code)
        with self.assertRaisesRegex(DesktopExecutorError, "lost foreground focus.*1 UTF-16"):
            controller._type_text({"text": "ab", "windowHandle": 42}, {}, lambda: False)
        self.assertEqual(typed, [ord("a"), ord("a")])

    def test_secure_desktop_never_receives_input_and_open_handle_is_closed(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        closed = []
        controller.user32 = SimpleNamespace(
            OpenInputDesktop=lambda *_args: 10,
            GetThreadDesktop=lambda _: 11,
            CloseDesktop=lambda handle: closed.append(handle),
        )
        controller.kernel32 = SimpleNamespace(GetCurrentThreadId=lambda: 1)
        controller._desktop_name = lambda handle: "winlogon" if handle == 10 else "default"
        with self.assertRaisesRegex(DesktopExecutorError, "secure"):
            controller._require_interactive_desktop()
        self.assertEqual(closed, [10])

    def test_window_state_and_region_report_the_frame_time(self):
        controller = self._pixel_controller(hit_handle=43)
        controller._resolve_read_window = lambda _: controller.popup
        controller._observe_owned_menus = lambda *args, **kwargs: None
        controller._capture_bounds = lambda hwnd, rect, width, height: rect
        captured_at = "2026-12-13T14:37:56.123456+00:00"
        controller.capture = SimpleNamespace(capture_window=lambda *_: {"capturedAt": captured_at})
        with tempfile.TemporaryDirectory() as root:
            controller.capture_dir = Path(root)
            state = controller._window_state({"windowHandle": 43}, {}, lambda: False)
            self.assertEqual(state["screenshot"]["capturedAt"], captured_at)
            self.assertEqual(state["screenshots"][0]["capturedAt"], captured_at)
            controller._capture_bitmap = lambda *args, **kwargs: bytes(62)
            shot = controller._screenshot({"region": {"width": 2, "height": 1}}, {}, lambda: False)
            self.assertIsNotNone(datetime.fromisoformat(shot["capturedAt"]).tzinfo)

    def test_minimized_window_requests_restore_before_any_capture(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._resolve_read_window = lambda _params: {"windowHandle": 42, "minimized": True}
        with self.assertRaisesRegex(DesktopExecutorError, "restore it with focus_window"):
            controller._screenshot({"windowHandle": 42}, {}, lambda: False)

    def test_screenshot_capture_requires_a_broker_lease_when_guard_is_present(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._capture_screenshot = lambda *_args: (_ for _ in ()).throw(
            AssertionError("the capture implementation must not be entered")
        )
        with self.assertRaisesRegex(DesktopExecutorError, "blocked while user confirmation is pending"):
            controller._screenshot(
                {"windowHandle": 42},
                {"_captureGuard": lambda: None},
                lambda: False,
            )

    def test_window_state_implicit_screenshot_holds_the_broker_lease(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        entered = []

        class Lease:
            def __enter__(self):
                entered.append("enter")
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                entered.append("exit")
                return False

        controller._resolve_read_window = lambda _params: {
            "windowHandle": 42,
            "rect": {"left": 0, "top": 0, "width": 10, "height": 10},
        }
        controller._capture_screenshot = lambda *_args: (
            entered.append("capture")
            or {"operation": "screenshot", "artifactPath": "frame.png",
                "artifactRelativePath": "desktop-captures/frame.png", "width": 10, "height": 10}
        )
        controller._run_ocr_on_artifact = lambda *_args, **_kwargs: entered.append("ocr") or {"items": []}
        for screenshot_option in ({}, {"includeScreenshot": True}):
            with self.subTest(screenshot_option=screenshot_option):
                entered.clear()
                result = controller._window_state(
                    {"windowHandle": 42, "includeOcr": True, **screenshot_option},
                    {"_captureGuard": lambda: Lease()},
                    lambda: False,
                )
                self.assertEqual(result["operation"], "window_state")
                self.assertEqual(entered, ["enter", "capture", "exit", "ocr"])
                self.assertIn("screenshot", result)
                self.assertIn("ocr", result)

    def test_window_image_flags_reject_non_boolean_values_after_alias_normalization(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._resolve_window = lambda _params: {"windowHandle": 42}
        cases = (
            ("get_window_state", {"include_screenshot": "false"}),
            ("window_state", {"includeScreenshot": "false"}),
            ("inspect_window", {"include_ocr": "false"}),
        )
        for operation, options in cases:
            with self.subTest(operation=operation, options=options):
                params = canonical_desktop_params({
                    "operation": operation,
                    "windowHandle": 42,
                    **options,
                })
                with self.assertRaisesRegex(DesktopExecutorError, "must be a boolean"):
                    controller._validate_operation(controller._normalize_operation(params["operation"]), params)

    def test_sequence_rejects_string_image_flag_before_executing_any_step(self) -> None:
        class SequenceProbe(WindowsDesktopController):
            def __init__(self) -> None:
                self.effects: list[str] = []
                self._resolve_window = lambda _params: {"windowHandle": 42}

            def _execute_operation(self, operation, params, action, cancel_check):
                if operation == "sequence":
                    return super()._execute_operation(operation, params, action, cancel_check)
                self.effects.append(operation)
                return {"operation": operation}

        controller = SequenceProbe()
        with self.assertRaisesRegex(DesktopExecutorError, "must be a boolean"):
            controller.execute({
                "action": "computer_use",
                "params": {"operation": "sequence", "steps": [
                    {"operation": "list_apps"},
                    {"operation": "get_window_state", "windowHandle": 42,
                     "include_screenshot": "false"},
                ]},
            }, lambda: False)
        self.assertEqual(controller.effects, [])

    def test_window_state_light_read_uses_accessibility_without_capture(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        menu_capture_flags: list[bool] = []
        controller._resolve_read_window = lambda _params: {"windowHandle": 83, "minimized": False}
        controller._self_target_reason = lambda _window: None
        controller._inspect_window = lambda *_args, **_kwargs: {
            "focusedElementText": "Selected option", "selectedElementTexts": [],
            "selectedText": "", "documentText": "",
        }
        controller._observe_owned_menus = lambda _result, _params, _action, _cancel, *, capture_allowed: menu_capture_flags.append(capture_allowed)
        controller._screenshot = lambda *_args: self.fail("a light read must not capture an image")

        result = controller._window_state(
            {"windowHandle": 83, "includeScreenshot": False, "includeText": True},
            {},
            lambda: False,
        )

        self.assertIsNone(result["screenshot"])
        self.assertEqual(result["accessibility"]["focused_element"], "Selected option")
        self.assertNotIn("ocr", result)
        self.assertEqual(menu_capture_flags, [False])

    def test_window_state_reports_ocr_skipped_when_screenshot_is_explicitly_disabled(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        captured: list[str] = []
        controller._resolve_read_window = lambda _params: {"windowHandle": 42, "minimized": False}
        controller._screenshot = lambda *_args: captured.append("capture") or {
            "operation": "screenshot", "artifactPath": "frame.png", "width": 10, "height": 10,
        }
        controller._observe_owned_menus = lambda *_args, **_kwargs: None

        result = controller._window_state(
            {"windowHandle": 42, "includeScreenshot": False, "includeOcr": True},
            {},
            lambda: False,
        )

        self.assertEqual(captured, [], "a contradictory light-read request must not capture an image")
        self.assertIsNone(result["screenshot"])
        self.assertFalse(result["includeScreenshot"])
        self.assertEqual(
            result["ocrUnavailableReason"],
            "includeScreenshot=false; OCR was not run and no screenshot was captured.",
        )

    def test_desktop_capture_trigger_matrix_for_operations_and_aliases(self) -> None:
        cases = (
            ({"operation": "window_state"}, True),
            ({"operation": "window_state", "includeScreenshot": False}, False),
            ({"operation": "get_window_state", "include_screenshot": False}, False),
            ({"operation": "inspect_window"}, False),
            ({"operation": "inspect_window", "includeScreenshot": True}, True),
            ({"operation": "screenshot"}, True),
            ({"operation": "ocr_screenshot"}, True),
            ({"operation": "ocr", "screenshot_id": "frame.png"}, False),
            ({"operation": "read_snapshot", "snapshotId": "snap-1"}, False),
            ({"operation": "sequence", "steps": [
                {"operation": "get_window_state", "include_screenshot": False},
                {"operation": "inspect_window"},
            ]}, False),
        )
        for params, expected in cases:
            with self.subTest(params=params):
                self.assertEqual(DesktopComputerUseService.desktop_action_captures(params), expected)

    def test_uac_on_the_regular_desktop_is_also_blocked(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        def process_id(_hwnd, pid):
            pid._obj.value = 19
            return 33
        controller.user32 = SimpleNamespace(
            OpenInputDesktop=lambda *_args: 10,
            GetThreadDesktop=lambda _: 11,
            CloseDesktop=lambda _handle: True,
            GetForegroundWindow=lambda: 42,
            GetWindowThreadProcessId=process_id,
        )
        controller.kernel32 = SimpleNamespace(GetCurrentThreadId=lambda: 1)
        controller._desktop_name = lambda _handle: "default"
        controller._process_path = lambda _pid: "C:/Windows/System32/consent.exe"
        with self.assertRaisesRegex(DesktopExecutorError, "security or sign-in prompt"):
            controller._require_interactive_desktop()

    @staticmethod
    def _pixel_controller(*, hit_handle: int):
        class FakeUser32:
            def __init__(self):
                self.moves = []

            def GetForegroundWindow(self):
                return 42

            def WindowFromPoint(self, point):
                return hit_handle

            def GetAncestor(self, hwnd, _flag):
                return hwnd

            def GetWindowThreadProcessId(self, hwnd, process_id):
                process_id._obj.value = 9 if hwnd in (42, 43) else 10
                return 7

            def SetCursorPos(self, x, y):
                self.moves.append((x, y))
                return True

        controller = object.__new__(WindowsDesktopController)
        controller.user32 = FakeUser32()
        rect = {"left": 100, "top": 200, "width": 150, "height": 100, "right": 250, "bottom": 300}
        owner = {"windowHandle": 42, "processId": 9, "processPath": "C:/EditorFixture/Unity.exe", "rootOwnerWindowHandle": 42}
        controller.popup = {**owner, "windowHandle": 43, "ownerWindowHandle": 42, "rect": rect}
        controller._resolve_input_window = lambda _params: controller.popup
        controller._window_info = lambda hwnd: owner if hwnd == 42 else (
            controller.popup if hwnd == 43 else {"windowHandle": hwnd, "processId": 10}
        )
        controller._virtual_screen_rect = lambda: {"left": 0, "top": 0, "right": 1024, "bottom": 768}
        controller._focus_window = lambda *_args: (_ for _ in ()).throw(AssertionError("An active popup must keep its owner in focus"))
        controller._require_interactive_desktop = lambda: None
        controller._cache_screenshot_state("frame.png", controller.popup, {"left": 102, "top": 202, "width": 146, "height": 96})
        controller.sent_mouse = []
        controller._send_mouse = controller.sent_mouse.append
        return controller

    def test_protected_windows_key_is_rejected_before_input(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        with self.assertRaisesRegex(DesktopExecutorError, "does not allow Windows"):
            controller._key_press(
                {"operation": "key_press", "keys": "Win+r", "windowHandle": 42},
                {},
                lambda: False,
            )

    def test_official_key_chord_is_split_from_key_field(self) -> None:
        assert WindowsDesktopController._key_names_from_params({"key": "Control_L + Shift_L + period"}) == [
            "Control_L",
            "Shift_L",
            "period",
        ]
        assert WindowsDesktopController._key_names_from_params({"keys": ["Control_L+a", "Return"]}) == [
            "Control_L",
            "a",
            "Return",
        ]

    def test_protected_process_is_rejected_as_an_automation_target(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._resolve_window = lambda _params: {
            "windowHandle": 42,
            "processPath": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "className": "HwndWrapper[fixture]",
        }
        with self.assertRaisesRegex(DesktopExecutorError, "protected application"):
            controller._resolve_input_window({"windowHandle": 42})

    def test_vrcforge_self_target_is_read_only(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._resolve_window = lambda _params: {
            "windowHandle": 42,
            "processPath": r"D:\VRCForge\VRCForge.exe",
            "className": "Tauri Window",
        }

        with self.assertRaisesRegex(DesktopExecutorError, "cannot control or inspect VRCForge"):
            controller._resolve_read_window({"windowHandle": 42})
        with self.assertRaisesRegex(DesktopExecutorError, "cannot control or inspect VRCForge"):
            controller._resolve_input_window({"windowHandle": 42})

    def test_text_fallback_click_uses_resolved_bounds_without_reusing_element_selector(self) -> None:
        class FakeUia:
            @staticmethod
            def execute(_request, _cancel_check):
                return {
                    "performed": "keyboard_replace_required",
                    "element": {"rect": {"left": 130, "top": 240, "width": 200, "height": 40}},
                }

        controller = object.__new__(WindowsDesktopController)
        controller.uia = FakeUia()
        controller._focus_window = lambda *_args: None
        controller._resolve_input_window = lambda _params: {
            "windowHandle": 42,
            "rect": {"left": 100, "top": 200, "width": 500, "height": 400},
        }
        controller._observed_element_expectations = lambda _window, _params: {}
        calls: list[tuple[str, dict[str, Any]]] = []
        controller._send_pointer_click = lambda window, x, y, button, count, interval, cancel: calls.append(
            ("click", {"window": window["windowHandle"], "x": x, "y": y, "button": button, "count": count})
        )
        controller._key_press = lambda params, _action, _cancel: calls.append(("key", params)) or {}
        controller._type_text = lambda params, _action, _cancel: calls.append(("type", params)) or {}

        result = controller._uia_action(
            {"operation": "set_value", "windowHandle": 42, "elementIndex": 7, "value": "replacement"},
            {},
            lambda: False,
        )

        self.assertEqual(result["performed"], "keyboard_replace")
        self.assertEqual(calls[0][1], {"window": 42, "x": 230, "y": 260, "button": "left", "count": 1})
        self.assertEqual(calls[1][1]["key"], "Control_L+a")
        self.assertEqual(calls[2][1]["text"], "replacement")

    def test_sequence_validates_every_step_before_side_effects(self) -> None:
        class SequenceProbe(WindowsDesktopController):
            def __init__(self) -> None:
                self.effects: list[str] = []

            def _validate_operation_params(self, operation: str, params: dict[str, Any]) -> None:
                if params.get("invalid"):
                    raise DesktopExecutorError("invalid later step")

            def _execute_operation(self, operation, params, action, cancel_check):
                if operation == "sequence":
                    return super()._execute_operation(operation, params, action, cancel_check)
                self.effects.append(operation)
                return {"operation": operation}

        controller = SequenceProbe()
        with self.assertRaisesRegex(DesktopExecutorError, "invalid later step"):
            controller.execute(
                {
                    "action": "computer_use",
                    "params": {
                        "operation": "sequence",
                        "steps": [
                            {"operation": "click", "x": 1, "y": 1},
                            {"operation": "type_text", "text": "x", "invalid": True},
                        ],
                    },
                },
                lambda: False,
            )
        self.assertEqual(controller.effects, [])

    def test_ambiguous_window_title_requires_a_precise_target(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._enumerate_windows = lambda **_kwargs: [
            {"windowHandle": 1, "title": "Editor - A", "processId": 10},
            {"windowHandle": 2, "title": "Editor - B", "processId": 20},
        ]
        with self.assertRaisesRegex(DesktopExecutorError, "ambiguous"):
            controller._resolve_window({"titleContains": "Editor"})
        selected = controller._resolve_window({"titleContains": "Editor", "processId": 20})
        self.assertEqual(selected["windowHandle"], 2)

    def test_desktop_screenshot_is_analyzed_and_observed_by_planner(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            capture_dir = root / "audit" / "desktop-captures"
            capture_dir.mkdir(parents=True)
            pixels = bytes((0, 0, 255, 0, 0, 255, 0, 0, 255, 0, 0, 0, 255, 255, 255, 0))
            dib = struct.pack("<IiiHHIIiiII", 40, 2, -2, 1, 32, 0, len(pixels), 0, 0, 0, 0)
            bmp = struct.pack("<2sIHHI", b"BM", 14 + len(dib) + len(pixels), 0, 0, 14 + len(dib)) + dib + pixels
            path = capture_dir / "screen.bmp"
            path.write_bytes(bmp)
            png_buffer = io.BytesIO()
            Image.new("RGB", (2, 2), (20, 40, 60)).save(png_buffer, format="PNG")
            png_path = capture_dir / "screen.png"
            png_path.write_bytes(png_buffer.getvalue())
            popup_path = capture_dir / "popup.png"
            Image.new("RGB", (2, 2), (80, 50, 20)).save(popup_path, format="PNG")
            metadata_path = capture_dir / "metadata.png"
            Image.new("RGB", (2, 2), (1, 1, 1)).save(metadata_path, format="PNG")
            gateway = AgentGateway(root / "config.json", root / "audit")
            seen: list[dict[str, Any]] = []
            prompts: list[str] = []

            def analyze(message: str, images: list[dict[str, Any]]) -> dict[str, Any]:
                prompts.append(message)
                seen.extend(images)
                return {"status": "analyzed", "text": "A settings window is visible."}

            gateway.turns.vision_analyze_fn = analyze
            for screenshot_path in (path, png_path):
                result = {"status": "completed", "result": {"operation": "screenshot", "artifactPath": str(screenshot_path), "width": 2, "height": 2}}
                vision = gateway.desktop.desktop_action_vision_analysis("inspect settings", result)
                self.assertEqual(vision["status"], "analyzed")
                self.assertTrue(seen[-1]["dataUrl"].startswith("data:image/png;base64,"))
            window_state = {"status": "completed", "result": {
                "operation": "window_state",
                "screenshot": {"operation": "screenshot", "artifactPath": str(png_path), "id": "main.png",
                               "windowHandle": 42, "width": 2, "height": 2, "capturedAt": "2026-12-13T14:37:56Z"},
                "screenshots": [{"operation": "screenshot", "artifactPath": str(png_path), "width": 2, "height": 2}],
                "menus": [{"facts": {"windowHandle": 43, "screenshot": {
                    "operation": "screenshot", "artifactPath": str(popup_path), "id": "popup.png",
                    "windowHandle": 43, "width": 2, "height": 2,
                }}}],
                "metadata": {"unrelatedImage": {
                    "operation": "screenshot", "artifactPath": str(metadata_path), "id": "metadata.png",
                }},
            }}
            vision = gateway.desktop.desktop_action_vision_analysis(
                "Inspect settings", window_state
            )
            self.assertEqual(vision["status"], "analyzed")
            self.assertEqual(len(prompts), 3, "one captured image should cause one vision request")
            main_attachment = desktop_screenshot_attachment(png_path, allowed_root=capture_dir)
            self.assertEqual(seen[-1]["id"], main_attachment["id"], "the main window image must remain primary")
            prompt = prompts[-1]
            self.assertIn("Inspect settings\n", prompt)
            self.assertIn("windowHandle=42", prompt)
            self.assertIn("screenshotId=main.png", prompt)
            self.assertIn("2026-12-13T14:37:56Z", prompt)
            self.assertIn("2026-12-13T14:37:56Z", gateway.desktop.desktop_action_observation(window_state))
            self.assertIn("1-3 lines", prompt)
            self.assertIn("visible facts, blockers", prompt)
            self.assertIn("Coordinates use image pixels", prompt)
            self.assertIn("uncertainty", prompt)
            self.assertIn("Full detail if requested", prompt)

            popup_inspection = {"status": "completed", "result": {
                "operation": "inspect_window",
                "menus": [{"facts": {"windowHandle": 43, "screenshot": {
                    "operation": "screenshot", "artifactPath": str(popup_path),
                    "id": "popup.png", "windowHandle": 43, "width": 2, "height": 2,
                }}}],
                "metadata": {"unrelatedImage": {
                    "operation": "screenshot", "artifactPath": str(metadata_path), "id": "metadata.png",
                }},
            }}
            popup_request = "Inspect the open popup in detail and give pixel coordinates."
            popup_vision = gateway.desktop.desktop_action_vision_analysis(popup_request, popup_inspection)
            self.assertEqual(popup_vision["status"], "analyzed")
            self.assertEqual(len(prompts), 4, "a generated owned-popup image should reach vision once")
            popup_attachment = desktop_screenshot_attachment(popup_path, allowed_root=capture_dir)
            self.assertEqual(seen[-1]["id"], popup_attachment["id"])
            self.assertIn("windowHandle=43", prompts[-1])
            self.assertIn("screenshotId=popup.png", prompts[-1])
            self.assertEqual(prompts[-1].splitlines()[0], popup_request)
            for request in (prompt, prompts[-1]):
                with self.subTest(request=request.splitlines()[0]):
                    self.assertIn("each object's own edge", request)
                    self.assertIn("not just its container", request)
                    self.assertIn("Adjacent regions", request)
                    self.assertIn("modal evidence", request)
                    self.assertIn("only relevant text", request)
                    self.assertIn("coordinates only on request", request)

            unbound_menu = {"status": "completed", "result": {
                "operation": "inspect_window",
                "menus": [{"facts": {"windowHandle": 43, "screenshot": {
                    "operation": "screenshot", "artifactPath": str(popup_path), "id": "popup.png",
                    "windowHandle": 44, "width": 2, "height": 2,
                }}}],
            }}
            self.assertIsNone(gateway.desktop.desktop_action_vision_analysis("Inspect popup", unbound_menu))
            self.assertEqual(len(prompts), 4, "unbound popup pixels must not be presented as another window")

            sequence_review = {"status": "completed", "result": {
                "operation": "sequence",
                "steps": [
                    {"operation": "screenshot", "result": {
                        "operation": "screenshot", "artifactPath": str(png_path), "id": "main.png",
                        "windowHandle": 42, "width": 2, "height": 2,
                    }},
                    {"operation": "inspect_window", "result": popup_inspection["result"]},
                ],
                "metadata": {"unrelatedImage": {
                    "operation": "screenshot", "artifactPath": str(metadata_path), "id": "metadata.png",
                }},
            }}
            sequence_vision = gateway.desktop.desktop_action_vision_analysis("Review the current popup", sequence_review)
            self.assertEqual(sequence_vision["status"], "analyzed")
            self.assertEqual(len(prompts), 5)
            self.assertEqual(seen[-1]["id"], popup_attachment["id"], "sequence uses its last valid, identity-bound image")

            steps = sequence_review["result"]["steps"]
            for last in ({"operation": "screenshot"}, {"operation": "window_state", "screenshot": None},
                         {"operation": "window_state", "includeScreenshot": True, "screenshot": None}):
                steps.append({"operation": last["operation"], "result": last})
                missing = gateway.desktop.desktop_action_vision_analysis("Review", sequence_review)
                self.assertEqual(missing["status"], "error")
                self.assertEqual(len(prompts), 5)
                steps.pop()

            light_read = {"status": "completed", "result": {
                "operation": "window_state", "includeScreenshot": False, "screenshot": None,
                "accessibility": {"documentText": ""},
            }}
            self.assertIsNone(gateway.desktop.desktop_action_vision_analysis("read controls", light_read))
            steps.append({"operation": "window_state", "result": light_read["result"]})
            self.assertIsNone(gateway.desktop.desktop_action_vision_analysis("read controls", sequence_review))
            unavailable = gateway.desktop.desktop_action_vision_analysis("inspect settings", {
                "status": "completed", "result": {
                    "operation": "screenshot", "artifactPath": str(root / "outside.png"),
                },
            })
            self.assertEqual(unavailable["status"], "error")
            self.assertEqual(unavailable["reason"], "desktop_screenshot_unreadable")
            self.assertEqual(len(prompts), 5, "unavailable images must not trigger another vision request")
            planner = RuntimePlannerService(catalog=None, desktop=None)
            planner._desktop = SimpleNamespace(  # type: ignore[attr-defined]  # noqa: SLF001
                summarize_action_result=gateway.desktop.desktop_action_observation
            )
            observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, planner.projection,   # noqa: SLF001
                {"tool": "vrcforge_agent_desktop_action", "result": result, "desktopVision": vision}
            )

        self.assertEqual(len(seen), 5)
        self.assertIn("operation=screenshot", observation)
        self.assertIn("A settings window is visible", observation)

    def _app_screenshot_fixture(self, temp_dir: str, core_capture, *, execution_mode: str = "approval"):
        from backend.host import composition
        import vrchat_blendshape_agent
        from fastapi.testclient import TestClient

        root = Path(temp_dir)
        gateway = composition.AGENT_GATEWAY
        patches = ExitStack()
        patches.callback(configure_paths, gateway, gateway.external_config.path, gateway.audit_dir)
        configure_paths(gateway, root / "config.json", root / "audit")
        config = gateway.external_config.ensure_config()
        config.enabled = False
        config.execution_mode = execution_mode
        config.roslyn_risk_acknowledged = execution_mode == "roslyn_full_auto"
        gateway.external_config.save_config(config)
        token = "fixture-app-session-token"
        patches.enter_context(patch.object(composition.APP_AUTH, "required", True))
        patches.enter_context(patch.object(composition.APP_AUTH, "session_token", token))
        patches.enter_context(patch.object(vrchat_blendshape_agent, "UnityMcpCoreClient", core_capture))
        client = TestClient(composition.app)
        patches.callback(client.close)
        return gateway, client, token, patches

    @staticmethod
    def _fixture_core_capture(calls: list[dict[str, Any]], *, error: str = ""):
        class FixtureCoreClient:
            uses_previous_contract = False

            def __init__(self, _project_root: str, **_kwargs):
                pass

            def call_tool(self, tool_name: str, arguments: dict[str, Any], **_kwargs):
                calls.append({"tool": tool_name, "arguments": dict(arguments)})
                if error:
                    raise RuntimeError(error)
                output = Path(arguments["outputPath"])
                output.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (2, 2), (12, 34, 56)).save(output, format="PNG")
                return {"structuredContent": {"ok": True, "imagePath": str(output), "width": 2, "height": 2}}

        return FixtureCoreClient

    def _request_app_screenshot(self, client, token: str, project_path: str):
        response = client.post(
            "/api/app/agent/desktop-actions",
            json={
                "action": "screenshot",
                "projectPath": project_path,
                "projectRoot": project_path,
                "params": {"projectPath": project_path, "width": 256, "height": 256},
            },
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    @staticmethod
    def _create_fixture_unity_project(project_path: str) -> None:
        root = Path(project_path)
        for relative in (
            "Library/VRCForge/mcp-core.json",
            "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs",
            "Assets/VRCForge/Core/MCP/VRCForgeInputAttribute.cs",
            "Assets/VRCForge/Core/MCP/VRCForgeToolRegistry.cs",
            "Assets/VRCForge/Core/MCP/VRCForgeToolResult.cs",
            "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs",
        ):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("{}" if path.suffix == ".json" else "// isolated test fixture", encoding="utf-8")

    def _desktop_action_result(self, client, token: str, action_id: str):
        response = client.get(
            f"/api/app/agent/desktop-actions/{action_id}/result",
            headers={"Authorization": f"Bearer {token}"},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_app_owned_approved_screenshot_works_when_external_gateway_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            calls: list[dict[str, Any]] = []
            gateway, client, token, patches = self._app_screenshot_fixture(
                temp_dir, self._fixture_core_capture(calls)
            )
            try:
                self.assertEqual(
                    client.post("/api/app/agent/desktop-actions", json={"action": "screenshot"}).status_code,
                    401,
                )
                project_path = str(Path(temp_dir) / "project")
                self._create_fixture_unity_project(project_path)
                request = self._request_app_screenshot(client, token, project_path)
                self.assertEqual(request["status"], "pending_approval", request)
                self.assertEqual(request["actionId"], request["approvalId"])
                self.assertEqual(request["approvalId"], request["event"]["approvalId"])
                approval_id = request["approvalId"]
                self.assertEqual(calls, [], "Core transport must not run before explicit approval")

                approval_response = client.post(
                    f"/api/app/agent/approvals/{approval_id}/approve",
                    json={"expectedProjectRoot": project_path, "globalOnly": False},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(approval_response.status_code, 200, approval_response.text)
                approval_result = approval_response.json()
                self.assertTrue(approval_result["ok"], approval_result)
                self.assertEqual(len(calls), 1)
                terminal = self._desktop_action_result(client, token, request["actionId"])
                self.assertEqual(terminal["action"]["status"], "executed")
                self.assertTrue(terminal["resultAvailable"])
                image_url = terminal["result"]["imageUrl"]
                self.assertEqual(approval_result["desktopAction"]["result"]["imageUrl"], image_url)
                image = client.get(image_url)
                self.assertEqual(image.status_code, 200, image.text if not image.is_success else "")
                with Image.open(io.BytesIO(image.content)) as captured_image:
                    self.assertEqual(captured_image.getpixel((0, 0)), (12, 34, 56))
                with self.assertRaisesRegex(AgentGatewayError, "Gateway is disabled"):
                    gateway.tool_calls.call_tool("vrcforge_capture_screenshot", {"projectPath": project_path})
            finally:
                patches.close()

    def test_app_screenshot_uses_completed_receipt_in_full_permission_mode(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            calls: list[dict[str, Any]] = []
            _gateway, client, token, patches = self._app_screenshot_fixture(
                temp_dir, self._fixture_core_capture(calls), execution_mode="roslyn_full_auto",
            )
            with patches:
                project_path = str(Path(temp_dir) / "project")
                self._create_fixture_unity_project(project_path)
                action = self._request_app_screenshot(client, token, project_path)
                self.assertEqual(action["status"], "executed", action)
                self.assertTrue(action["result"]["imageUrl"])
                self.assertEqual(len(calls), 1)

    def test_app_screenshot_rejection_and_cancellation_never_call_core(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            calls: list[dict[str, Any]] = []
            _gateway, client, token, patches = self._app_screenshot_fixture(
                temp_dir, self._fixture_core_capture(calls)
            )
            try:
                project_path = str(Path(temp_dir) / "project")
                self._create_fixture_unity_project(project_path)
                rejected = self._request_app_screenshot(client, token, project_path)
                rejected_response = client.post(
                    f"/api/app/agent/approvals/{rejected['approvalId']}/reject",
                    json={"expectedProjectRoot": project_path, "globalOnly": False},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(rejected_response.status_code, 200, rejected_response.text)
                rejected_terminal = self._desktop_action_result(client, token, rejected["actionId"])
                self.assertEqual(rejected_terminal["action"]["status"], "rejected")

                cancelled = self._request_app_screenshot(client, token, project_path)
                cancel_response = client.post(
                    f"/api/app/agent/desktop-actions/{cancelled['actionId']}/cancel",
                    json={"reason": "fixture cancellation"},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(cancel_response.status_code, 200, cancel_response.text)
                cancelled_terminal = self._desktop_action_result(client, token, cancelled["actionId"])
                self.assertEqual(cancelled_terminal["action"]["status"], "cancelled")
                late_approval = client.post(
                    f"/api/app/agent/approvals/{cancelled['approvalId']}/approve",
                    json={"expectedProjectRoot": project_path, "globalOnly": False},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertFalse(late_approval.json()["ok"])
                self.assertEqual(calls, [])
            finally:
                patches.close()

    def test_app_screenshot_transport_exception_is_reported_after_approval(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            calls: list[dict[str, Any]] = []
            _gateway, client, token, patches = self._app_screenshot_fixture(
                temp_dir, self._fixture_core_capture(calls, error="fixture Core transport failure")
            )
            try:
                project_path = str(Path(temp_dir) / "project")
                self._create_fixture_unity_project(project_path)
                request = self._request_app_screenshot(client, token, project_path)
                response = client.post(
                    f"/api/app/agent/approvals/{request['approvalId']}/approve",
                    json={"expectedProjectRoot": project_path, "globalOnly": False},
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                execution = response.json()["execution"]
                self.assertTrue(execution.get("error") or execution.get("writeFailure"), execution)
                terminal = self._desktop_action_result(client, token, request["actionId"])
                self.assertEqual(terminal["action"]["status"], "failed")
                self.assertTrue(terminal["action"]["error"])
                self.assertFalse(terminal["resultAvailable"])
                self.assertEqual(len(calls), 1)
            finally:
                patches.close()

    def test_embedded_worker_executes_and_returns_full_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            gateway = AgentGateway(root / "config.json", root / "audit")
            controller = FakeDesktopController(root / "captures")
            worker = EmbeddedDesktopWorker(
                gateway.desktop,
                root / "captures",
                controller_factory=lambda _path: controller,
                poll_interval_seconds=0.01,
                heartbeat_interval_seconds=0.05,
            )
            worker.start()
            try:
                result = gateway.desktop.request_desktop_action_and_wait(
                    {
                        "action": "computer_use",
                        "prompt": "execute fake operation",
                        "params": {"operation": "echo", "value": "round-trip"},
                        "waitTimeoutMs": 3000,
                    }
                )
            finally:
                worker.stop()

        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["result"]["operation"], "echo")
        self.assertEqual(result["result"]["echo"], "round-trip")
        self.assertEqual(controller.calls[0]["params"]["value"], "round-trip")

    def test_embedded_worker_observes_broker_cancellation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            gateway = AgentGateway(root / "config.json", root / "audit")
            worker = EmbeddedDesktopWorker(
                gateway.desktop,
                root / "captures",
                controller_factory=FakeDesktopController,
                poll_interval_seconds=0.01,
                heartbeat_interval_seconds=0.05,
            )
            worker.start()
            try:
                requested = gateway.desktop.request_desktop_action(
                    {
                        "action": "computer_use",
                        "prompt": "wait until cancelled",
                        "params": {"operation": "wait_for_cancel"},
                    }
                )
                action_id = requested["actionId"]
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    row = gateway.desktop._desktop_action_rows_by_id().get(action_id)  # noqa: SLF001
                    if row and row.get("status") == "claimed":
                        break
                    time.sleep(0.01)
                gateway.desktop.request_desktop_action_cancel(action_id, {"reason": "test cancellation"})
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    row = gateway.desktop._desktop_action_rows_by_id().get(action_id)  # noqa: SLF001
                    if row and row.get("status") == "cancelled":
                        break
                    time.sleep(0.01)
            finally:
                worker.stop()

        self.assertIsNotNone(row)
        self.assertEqual(row["status"], "cancelled")
        self.assertIn("cancelled", str(row.get("error") or ""))

    def test_worker_stop_unregisters_bridge(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            gateway = AgentGateway(root / "config.json", root / "audit")
            worker = EmbeddedDesktopWorker(
                gateway.desktop,
                root / "captures",
                controller_factory=FakeDesktopController,
                poll_interval_seconds=0.01,
                heartbeat_interval_seconds=0.05,
            )
            worker.start()
            self.assertTrue(gateway.desktop.desktop_bridge_status()["connected"])
            worker.stop()
            self.assertFalse(gateway.desktop.desktop_bridge_status()["connected"])

    def test_interactive_text_and_bridge_credential_are_not_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            gateway = AgentGateway(root / "config.json", root / "audit")
            config = gateway.external_config.ensure_config()
            config.enabled = True
            config.execution_mode = "auto"
            gateway.external_config.save_config(config)
            gateway.register_tool(
                "vrcforge_agent_desktop_action",
                "test desktop action",
                "supervised-write",
                gateway.desktop.request_desktop_action_and_wait,
                write=True,
            )
            worker = EmbeddedDesktopWorker(
                gateway.desktop,
                root / "captures",
                controller_factory=FakeDesktopController,
                poll_interval_seconds=0.01,
                heartbeat_interval_seconds=0.05,
            )
            worker.start()
            credential = worker._bridge_credential  # noqa: SLF001
            secret_text = "DESKTOP_SECRET_TEXT_78421"
            scope = {"sessionId": "desktop-privacy", "clientTurnId": "desktop-privacy-1"}
            try:
                with gateway.desktop.runtime_turn_context(scope, desktop_foreground=True):
                    outcome = gateway.tool_calls.call_tool(
                        "vrcforge_agent_desktop_action",
                        {
                            "action": "computer_use",
                            "prompt": "type the supplied value",
                            "params": {"operation": "type_text", "text": secret_text},
                            "waitTimeoutMs": 3000,
                        },
                        agent_name="test-agent",
                    )
                result = outcome["result"]
            finally:
                worker.stop()
            action_log = gateway.desktop.desktop_action_log_path.read_text(encoding="utf-8")
            bridge_log = gateway.desktop.desktop_bridge_log_path.read_text(encoding="utf-8")
            tool_audit_log = gateway.audit.path.read_text(encoding="utf-8")

        self.assertEqual(result["status"], "completed")
        self.assertNotIn(secret_text, action_log)
        self.assertNotIn(credential, bridge_log)
        self.assertNotIn(secret_text, tool_audit_log)
        self.assertIn(f'"textLength": {len(secret_text)}', tool_audit_log)

    def test_inspect_observation_keeps_document_text_first_and_announces_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            gateway = AgentGateway(Path(temp_dir) / "config.json", Path(temp_dir) / "audit")
            document = "テクスチャ PNGファイルのみです。" + "本文" * 5000 + "レイヤーをコピーペーストして使ってください。"
            controls = [
                {"index": i, "name": f"element-{i}", "controlType": "Text", "enabled": True}
                for i in range(120)
            ]
            result = {
                "operation": "inspect_window",
                "count": 120,
                "controls": controls,
                "documentText": document,
                "truncated": True,
                "snapshotId": "snap-1114496-123456",
                "summary": "Inspected 120 UI Automation elements.",
            }
            observation = gateway.desktop.desktop_action_observation(result)

        self.assertLess(observation.index("documentText="), observation.index("elements="))
        self.assertIn("テクスチャ PNGファイルのみです。", observation)
        self.assertIn("snapshotId=snap-1114496-123456", observation)
        self.assertIn("truncationNotice=", observation)
        self.assertIn("documentText truncated to", observation)
        self.assertIn("read_snapshot snapshotId=snap-1114496-123456 textOffset=", observation)
        self.assertIn("elements truncated: shown 80 of 120 enumerated", observation)
        self.assertIn("UIA walk hit its limit", observation)
        self.assertIn("reads the same stable snapshot", observation)
        self.assertLessEqual(len(observation), gateway.desktop.OBSERVATION_TOTAL_BUDGET + 2000)

    def test_inspect_observation_returns_full_text_without_notice_when_it_fits(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            gateway = AgentGateway(Path(temp_dir) / "config.json", Path(temp_dir) / "audit")
            result = {
                "operation": "inspect_window",
                "count": 2,
                "controls": [
                    {"index": 0, "name": "OK", "controlType": "Button"},
                    {"index": 1, "name": "Cancel", "controlType": "Button"},
                ],
                "documentText": "短い本文",
                "truncated": False,
                "summary": "Inspected 2 UI Automation elements.",
            }
            observation = gateway.desktop.desktop_action_observation(result)

        self.assertIn("documentText=短い本文", observation)
        self.assertIn('"name":"OK"', observation)
        self.assertNotIn("truncationNotice=", observation)

    def test_read_snapshot_pages_elements_and_text_from_cached_snapshot(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {}
        elements = [{"index": i, "name": f"element-{i}"} for i in range(200)]
        snapshot_id = controller._cache_uia_snapshot(  # noqa: SLF001
            {"windowHandle": 123, "processId": 42, "title": "BOOTH"},
            elements,
            document_text="ご説明" * 4000,
            selected_text="",
            document_text_end_reached=True,
        )

        page_one = controller._read_snapshot({"snapshotId": snapshot_id}, {}, lambda: False)  # noqa: SLF001
        self.assertEqual(page_one["elementCount"], 200)
        self.assertEqual(len(page_one["elements"]), 80)
        self.assertEqual(page_one["nextElementOffset"], 80)
        self.assertEqual(page_one["documentTextLength"], 12000)
        self.assertEqual(page_one["nextTextOffset"], 9000)

        page_two = controller._read_snapshot(  # noqa: SLF001
            {"snapshotId": snapshot_id, "offset": 80, "textOffset": 9000}, {}, lambda: False
        )
        self.assertEqual(page_two["elements"][0]["index"], 80)
        self.assertEqual(page_two["documentText"], "ご説明" * 1000)
        self.assertIsNone(page_two["nextTextOffset"])

        # Snapshot paging is read-only against the cached copy: the same slice is
        # returned even though nothing live was touched in between.
        repeat = controller._read_snapshot({"snapshotId": snapshot_id, "offset": 80}, {}, lambda: False)  # noqa: SLF001
        self.assertEqual(repeat["elements"], page_two["elements"])

        with self.assertRaisesRegex(DesktopExecutorError, r"^snapshot_expired:"):
            controller._read_snapshot({"snapshotId": "snap-123-1"}, {}, lambda: False)  # noqa: SLF001

        # LRU eviction must surface the same explicit snapshot_expired code instead
        # of an empty completed page.
        controller._uia_snapshots.clear()
        with self.assertRaisesRegex(DesktopExecutorError, r"^snapshot_expired:"):
            controller._read_snapshot({"snapshotId": snapshot_id}, {}, lambda: False)  # noqa: SLF001

    def test_read_snapshot_continues_live_text_into_the_same_snapshot(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {}
        full_document = "先頭" * 4000 + "続報" * 1000 + "[END]"  # 8000 + 2005 chars
        with tempfile.TemporaryDirectory() as temp_dir:
            controller.capture_dir = Path(temp_dir)
            snapshot_id = controller._cache_uia_snapshot(  # noqa: SLF001
                {"windowHandle": 7, "processId": 9, "title": "large page"},
                [],
                document_text=full_document[:8000],  # captured prefix, more exists
                document_text_end_reached=False,
            )
            read_calls: list[dict[str, Any]] = []

            class ContinuingUia:
                def read_text(self, window_handle, *, text_offset, text_limit, cancel_check=None):
                    read_calls.append({"window_handle": window_handle, "text_offset": text_offset})
                    return {
                        "text": full_document[text_offset : text_offset + text_limit],
                        "endReached": True,
                    }

            controller.uia = ContinuingUia()

            page = controller._read_snapshot(  # noqa: SLF001
                {"snapshotId": snapshot_id, "textOffset": 9000, "textLimit": 1200}, {}, lambda: False
            )
            with Path(page["documentArtifactPath"]).open(encoding="utf-8", newline="") as handle:
                artifact = handle.read()

        self.assertEqual(artifact, controller._uia_snapshots[7]["documentText"], "the artifact is extended byte-faithfully")  # noqa: SLF001
        self.assertEqual(read_calls, [{"window_handle": 7, "text_offset": 8000 - 64}],
                         "continuation re-reads the captured tail seam before appending")
        self.assertEqual(page["documentTextLength"], len(full_document))
        self.assertTrue(page["documentText"].endswith("[END]"))
        self.assertIs(page["documentTextEndReached"], True, "live continuation reaches and reports the true end")
        snapshot = controller._uia_snapshots[7]  # noqa: SLF001
        self.assertEqual(snapshot["documentText"], full_document, "the seam match appends without duplication")
        self.assertIs(snapshot["documentTextEndReached"], True)

    def test_read_snapshot_refuses_append_when_the_live_seam_changed(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {}
        captured = "固定" * 100  # 200 chars captured
        live_changed = "別物" * 100 + "追加" * 50

        class DriftingUia:
            def read_text(self, _window_handle, *, text_offset, text_limit, cancel_check=None):
                return {"text": live_changed[text_offset : text_offset + text_limit], "endReached": True}

        controller.uia = DriftingUia()
        snapshot_id = controller._cache_uia_snapshot(  # noqa: SLF001
            {"windowHandle": 7, "processId": 9, "title": "drifting"},
            [],
            document_text=captured,
            document_text_end_reached=False,
        )
        page = controller._read_snapshot(  # noqa: SLF001
            {"snapshotId": snapshot_id, "textOffset": 0, "textLimit": 500}, {}, lambda: False
        )
        self.assertEqual(page["documentText"], captured, "a changed seam never appends into the snapshot")
        self.assertEqual(controller._uia_snapshots[7]["documentText"], captured)  # noqa: SLF001
        self.assertEqual(page["liveTextContinuation"], "stale")
        self.assertIn("snapshot is no longer valid", page["liveTextContinuationDetail"])
        self.assertIn("re-run inspect_window", page["liveTextContinuationDetail"])
        self.assertIs(page["documentTextEndReached"], False)

    def test_read_snapshot_live_continuation_failure_keeps_capture_and_says_so(self) -> None:
        from desktop_uia import DesktopUiaError

        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {}

        class FailingUia:
            def read_text(self, *_args, **_kwargs):
                raise DesktopUiaError("window is gone")

        controller.uia = FailingUia()
        snapshot_id = controller._cache_uia_snapshot(  # noqa: SLF001
            {"windowHandle": 7, "processId": 9, "title": "closed"},
            [],
            document_text="既存" * 10,
            document_text_end_reached=False,
        )
        page = controller._read_snapshot(  # noqa: SLF001
            {"snapshotId": snapshot_id, "textOffset": 0, "textLimit": 500}, {}, lambda: False
        )
        self.assertEqual(page["documentText"], "既存" * 10, "captured text is still served")
        self.assertIs(page["documentTextEndReached"], False, "a failed continuation is never reported as finished")
        self.assertEqual(page["liveTextContinuation"], "unavailable")
        self.assertIn("could not be read", page["liveTextContinuationDetail"])

    def test_inspect_window_passes_text_limit_and_carries_end_of_document_flag(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller.user32 = SimpleNamespace(EnumChildWindows=lambda *_args: True)
        controller._uia_snapshots = {}
        captured: dict[str, Any] = {}

        class FakeUia:
            def inspect(self, window_handle: int, *, limit: int, text_limit: int, cancel_check=None) -> dict[str, Any]:
                captured["limit"] = limit
                captured["text_limit"] = text_limit
                return {
                    "elements": [{"index": 0, "name": "body"}],
                    "documentText": "ご説明" * 3000,
                    "documentTextEndReached": False,
                    "truncated": False,
                }

        controller.uia = FakeUia()
        controller._resolve_read_window = lambda _params: {"windowHandle": 12, "processId": 3, "title": "BOOTH"}  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as temp_dir:
            controller.capture_dir = Path(temp_dir)
            result = controller._inspect_window({"textLimit": 5000}, {}, lambda: False)  # noqa: SLF001
            self.assertEqual(captured["text_limit"], 5000, "caller textLimit must reach the UIA helper")
            self.assertIs(result["documentTextEndReached"], False, "end-of-document flag must reach the model result")
            self.assertEqual(result["documentArtifactChars"], 9000, "the full capture lands in the durable artifact")
            with Path(result["documentArtifactPath"]).open(encoding="utf-8", newline="") as handle:
                self.assertEqual(handle.read(), "ご説明" * 3000)
        snapshot = controller._uia_snapshots[12]  # noqa: SLF001
        self.assertIs(snapshot["documentTextEndReached"], False)

    def test_inspect_window_captures_owned_menu_only_when_image_is_requested(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        editor = {
            "windowHandle": 42, "processId": 4242, "processPath": "Unity.exe",
            "className": "UnityContainerWndClass", "title": "Project",
        }
        popup = {
            **editor, "windowHandle": 43, "className": "#32768",
            "ownerWindowHandle": 42, "rootOwnerWindowHandle": 42,
        }
        windows = {42: editor, 43: popup}
        controller._resolve_window = lambda params: windows[params["windowHandle"]]
        controller._enumerate_windows = lambda **_: [popup, {**popup, "windowHandle": 95, "processId": 9900}]
        controller.user32 = SimpleNamespace(EnumChildWindows=lambda *_args: True)
        controller.uia = SimpleNamespace(inspect=lambda *_args, **_kwargs: {"elements": [{"name": "Project"}]})
        action = {"requiredUnityProcessId": 4242}
        params = {"operation": "inspect_window", "windowHandle": 42}
        screenshot = {"windowHandle": 43, "artifactPath": "popup.png", "width": 160, "height": 80}

        with patch("backend.desktop.native_menu.read_items", return_value=[{"text": ""}]) as read_items, \
                patch.object(controller, "_screenshot", return_value=screenshot) as capture, \
                patch.object(controller, "_run_ocr_on_artifact", return_value={"items": [{"text": "Import Package"}]}) as ocr:
            for screenshot_params in ({}, {"includeScreenshot": False}, {"includeScreenshot": True}):
                with self.subTest(screenshot_params=screenshot_params):
                    requested = {**params, **screenshot_params}
                    wants_image = screenshot_params.get("includeScreenshot") is True
                    self.assertEqual(DesktopComputerUseService.desktop_action_captures(requested), wants_image)
                    read_items.reset_mock()
                    capture.reset_mock()
                    ocr.reset_mock()
                    result = controller.execute({**action, "params": requested}, lambda: False)
                    menu, = result["menus"]
                    self.assertEqual(result["controls"], [{"name": "Project"}])
                    self.assertEqual(result["facts"]["menus"], [menu])
                    self.assertTrue(result["decision"]["nativePopupMenuOpen"])
                    self.assertEqual(menu["facts"]["windowHandle"], 43)
                    read_items.assert_called_once_with(43, 4242)
                    if wants_image:
                        capture.assert_called_once()
                        self.assertEqual(capture.call_args.args[0]["windowHandle"], 43)
                        ocr.assert_called_once()
                        self.assertEqual(ocr.call_args.args[0], Path("popup.png"))
                        self.assertEqual(menu["facts"]["screenshot"], screenshot)
                        self.assertEqual(menu["decision"]["textSource"], "ocr")
                    else:
                        capture.assert_not_called()
                        ocr.assert_not_called()
                        self.assertEqual(menu["decision"]["textSource"], "unavailable")

    def test_inspect_maps_unknown_end_flag_for_name_fallback_sources(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller.user32 = SimpleNamespace(EnumChildWindows=lambda *_args: True)
        controller._uia_snapshots = {}

        class NameFallbackUia:
            def inspect(self, _window_handle, *, limit, text_limit, cancel_check=None):
                return {
                    "elements": [{"index": 0, "name": "edit content"}],
                    "documentText": "edit content",
                    "documentTextEndReached": "unknown",
                    "truncated": False,
                }

        controller.uia = NameFallbackUia()
        controller._resolve_read_window = lambda _params: {"windowHandle": 12, "processId": 3, "title": "Edit"}  # type: ignore[method-assign]
        with tempfile.TemporaryDirectory() as temp_dir:
            controller.capture_dir = Path(temp_dir)
            result = controller._inspect_window({}, {}, lambda: False)  # noqa: SLF001

        self.assertIsNone(result["documentTextEndReached"], "a name-fallback source reports unknown, never finished")
        self.assertIsNone(controller._uia_snapshots[12]["documentTextEndReached"])  # noqa: SLF001

    def test_read_snapshot_propagates_unknown_end_flag(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {}

        class UnreadableUia:
            def read_text(self, *_args, **_kwargs):
                return {"text": "", "endReached": "unknown"}

        controller.uia = UnreadableUia()
        snapshot_id = controller._cache_uia_snapshot(  # noqa: SLF001
            {"windowHandle": 11, "processId": 1, "title": "edit window"},
            [],
            document_text="既知" * 50,
            document_text_end_reached=None,
        )
        page = controller._read_snapshot(  # noqa: SLF001
            {"snapshotId": snapshot_id, "textOffset": 0, "textLimit": 5000}, {}, lambda: False
        )
        self.assertIsNone(page["documentTextEndReached"], "unknown propagates; the model must not see finished")
        self.assertEqual(page["liveTextContinuation"], "unavailable")

    def test_read_snapshot_reports_whether_document_reading_is_finished(self) -> None:
        controller = object.__new__(WindowsDesktopController)
        controller._uia_snapshots = {}

        class EmptyUia:
            def read_text(self, *_args, **_kwargs):
                return {"text": "", "endReached": False}

        controller.uia = EmptyUia()
        incomplete_id = controller._cache_uia_snapshot(  # noqa: SLF001
            {"windowHandle": 11, "processId": 1, "title": "large"},
            [],
            document_text="ご説明" * 100,
            document_text_end_reached=False,
        )
        complete_id = controller._cache_uia_snapshot(  # noqa: SLF001
            {"windowHandle": 12, "processId": 1, "title": "small"},
            [],
            document_text="ご説明" * 100,
            document_text_end_reached=True,
        )

        # Nothing more is readable: the incomplete capture still must not
        # pretend the document ended.
        tail = controller._read_snapshot(  # noqa: SLF001
            {"snapshotId": incomplete_id, "textOffset": 250}, {}, lambda: False
        )
        self.assertEqual(tail["nextTextOffset"], 300,
                         "an unfinished capture points the next page at the frontier to continue reading")
        self.assertIs(tail["documentTextEndReached"], False, "an incomplete capture is never reported as finished")

        finished = controller._read_snapshot(  # noqa: SLF001
            {"snapshotId": complete_id, "textOffset": 250}, {}, lambda: False
        )
        self.assertIs(finished["documentTextEndReached"], True, "a proved-complete document at its tail reports finished")

    def test_observation_distinguishes_snapshot_paging_from_unfinished_document(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            gateway = AgentGateway(Path(temp_dir) / "config.json", Path(temp_dir) / "audit")
            unfinished = gateway.desktop.desktop_action_observation({
                "operation": "inspect_window",
                "count": 1,
                "controls": [{"index": 0, "name": "body", "controlType": "Text"}],
                "documentText": "短いが続きがある本文",
                "documentTextEndReached": False,
                "snapshotId": "snap-1-1",
                "documentArtifactPath": r"E:\audit\desktop-captures\documents\snap-1-1.txt",
                "documentArtifactChars": 9000,
                "summary": "Inspected 1 UI Automation elements.",
            })
            finished = gateway.desktop.desktop_action_observation({
                "operation": "inspect_window",
                "count": 1,
                "controls": [{"index": 0, "name": "body", "controlType": "Text"}],
                "documentText": "短くて完結な本文",
                "documentTextEndReached": True,
                "snapshotId": "snap-1-1",
                "documentArtifactPath": r"E:\audit\desktop-captures\documents\snap-1-1.txt",
                "documentArtifactChars": 8,
                "summary": "Inspected 1 UI Automation elements.",
            })
            paged = gateway.desktop.desktop_action_observation({
                "operation": "read_snapshot",
                "snapshotId": "snap-1-1",
                "documentText": "続きの本文",
                "documentTextLength": 20000,
                "nextTextOffset": 9000,
                "documentTextEndReached": False,
                "summary": "Snapshot page.",
            })
            unknown_source = gateway.desktop.desktop_action_observation({
                "operation": "inspect_window",
                "count": 1,
                "controls": [{"index": 0, "name": "edit content", "controlType": "Edit"}],
                "documentText": "要素名から読んだ本文",
                "documentTextEndReached": None,
                "snapshotId": "snap-1-1",
                "summary": "Inspected 1 UI Automation elements.",
            })
            unreadable = gateway.desktop.desktop_action_observation({
                "operation": "inspect_window",
                "count": 1,
                "controls": [{"index": 0, "name": "picture", "controlType": "Image"}],
                "documentText": "",
                "documentTextEndReached": None,
                "summary": "Inspected 1 UI Automation elements.",
            })

        self.assertIn("documentTextEndReached=unknown: the body text came from an element-name fallback", unknown_source)
        self.assertIn("cannot be proven", unknown_source)
        self.assertIn("documentTextEndReached=unknown: no readable body text was found in this window", unreadable)
        self.assertIn("unreadable rather than finished", unreadable)
        self.assertIn("documentTextEndReached=false: more text exists beyond this snapshot", unfinished)
        self.assertIn("continue with read_snapshot", unfinished)
        self.assertIn("full captured text saved at", unfinished)
        self.assertIn("vrcforge_read_text_file", unfinished)
        self.assertNotIn("more text exists beyond this snapshot", finished)
        self.assertNotIn("full captured text saved at", finished, "a finished read carries no artifact detour")
        self.assertIn("more text remains in this snapshot", paged)
        self.assertIn("textOffset=9000", paged)
        self.assertNotIn("beyond this snapshot", paged)

    def test_failed_desktop_action_envelope_surfaces_error_to_model(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            gateway = AgentGateway(Path(temp_dir) / "config.json", Path(temp_dir) / "audit")
            envelope = {
                "ok": False,
                "schema": "vrcforge.desktop_action.v1",
                "status": "failed",
                "actionId": "act-1",
                "result": {},
                "error": (
                    "snapshot_expired: Snapshot snap-1-1 is no longer cached (evicted or replaced); "
                    "call inspect_window again to capture a fresh snapshot and restart paging from offset 0."
                ),
            }
            observation = gateway.desktop.desktop_action_observation(envelope)

        self.assertIn("status=failed", observation)
        self.assertIn("snapshot_expired", observation)
        self.assertIn("call inspect_window again", observation)


if __name__ == "__main__":
    unittest.main()
