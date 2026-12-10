from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from desktop_computer_use_service import DesktopComputerUseService
from desktop_executor import DesktopExecutorError, WindowsDesktopController
from desktop_ocr import WindowsMediaOcrAdapter
from desktop_operations import canonical_desktop_operation, canonical_desktop_params


def _load_test_font(size: int) -> ImageFont.ImageFont:
    for candidate in (
        r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arial.ttf",
        r"C:\Windows\Fonts\tahoma.ttf",
    ):
        if Path(candidate).is_file():
            return ImageFont.truetype(candidate, size=size)
    return ImageFont.load_default()


class DesktopOcrTests(unittest.TestCase):
    def test_ocr_child_keeps_windows_root_and_drive_with_a_minimal_environment(self) -> None:
        parent = {"WINDIR": r"E:\Windows", "VRCFORGE_FIXTURE_SECRET": "private"}
        with (
            patch.dict("desktop_ocr.os.environ", parent, clear=True),
            patch("desktop_ocr.sys.platform", "win32"),
            patch("desktop_ocr.subprocess.Popen") as launch,
        ):
            launch.return_value.returncode = 0
            launch.return_value.communicate.return_value = ('{"ok":true}', "")
            WindowsMediaOcrAdapter()._run_powershell_ocr(Path("fixture.png"), language="", cancel_check=None)

        child = launch.call_args.kwargs["env"]
        self.assertEqual(child.get("SystemRoot"), r"E:\Windows")
        self.assertEqual(child.get("SystemDrive"), "E:")
        self.assertNotIn("VRCFORGE_FIXTURE_SECRET", child)

    def test_windows_media_ocr_on_dark_unity_frame_and_click_backmap(self) -> None:
        font = _load_test_font(22)
        labels = {
            "Hierarchy": (80, 120),
            "Main Camera": (100, 180),
            "Inspector": (1520, 120),
            "Assets": (520, 740),
            "Console": (840, 740),
            "Clear   Collapse   Pause": (860, 790),
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "unity_mock_1080p.png"
            img = Image.new("RGB", (1920, 1080), (56, 56, 56))
            draw = ImageDraw.Draw(img)
            boxes: dict[str, tuple[int, int, int, int]] = {}
            for text, (x, y) in labels.items():
                bbox = draw.textbbox((x, y), text, font=font)
                draw.text((x, y), text, fill=(224, 224, 224), font=font)
                boxes[text] = bbox
            img.save(image_path, format="PNG")

            adapter = WindowsMediaOcrAdapter()
            result = adapter.recognize(
                image_path,
                capture_width=1920,
                capture_height=1080,
                language="ja",
            )
            self.assertEqual(result["schema"], "vrcforge.desktop_ocr.v1")
            self.assertEqual((result["captureWidth"], result["captureHeight"]), (1920, 1080))
            self.assertEqual((result["visionWidth"], result["visionHeight"]), (1280, 720))

            items_text = "\n".join(item["text"] for item in result["items"])
            for expected in ("Hierarchy", "Main Camera", "Assets", "Console", "Pause"):
                self.assertIn(expected, items_text)
            self.assertTrue("Inspector" in items_text or "lnspector" in items_text, items_text)

            # Verify search narrows to word-level anchor inside multi-word line
            collapse = adapter.recognize(
                image_path,
                capture_width=1920,
                capture_height=1080,
                language="ja",
                search="Collapse",
            )
            self.assertGreaterEqual(collapse["total"], 1)
            collapse_item = collapse["items"][0]
            self.assertEqual(collapse_item["level"], "word")
            self.assertIn("Collapse", collapse_item["text"])

            # Verify visionCenter back-maps through WindowsDesktopController._click into the rendered label bbox
            hierarchy_match = adapter.recognize(
                image_path,
                capture_width=1920,
                capture_height=1080,
                search="Hierarchy",
            )
            self.assertGreaterEqual(hierarchy_match["total"], 1)
            anchor = hierarchy_match["items"][0]

            class FakeUser32:
                def __init__(self) -> None:
                    self.moves: list[tuple[int, int]] = []

                def WindowFromPoint(self, _point):
                    return 43

                def GetAncestor(self, hwnd, _flag):
                    return hwnd

                def GetWindowThreadProcessId(self, _hwnd, process_id):
                    process_id._obj.value = 9
                    return 7

                def SetCursorPos(self, x, y):
                    self.moves.append((x, y))
                    return True

            controller = object.__new__(WindowsDesktopController)
            controller.user32 = FakeUser32()
            rect = {"left": 0, "top": 0, "width": 1920, "height": 1080, "right": 1920, "bottom": 1080}
            window = {"windowHandle": 43, "processId": 9, "processPath": "C:/Unity/Unity.exe", "rect": rect}
            controller._resolve_input_window = lambda _params: window
            controller._virtual_screen_rect = lambda: {"left": 0, "top": 0, "right": 1920, "bottom": 1080}
            controller._focus_pointer_window = lambda *_args: None
            controller._require_interactive_desktop = lambda: None
            controller._cache_screenshot_state(
                "frame.png", window, {"left": 0, "top": 0, "width": 1920, "height": 1080}, artifact_path=image_path
            )
            controller.sent_mouse = []
            controller._send_mouse = controller.sent_mouse.append

            controller._click(
                {
                    "windowHandle": 43,
                    "screenshotId": "frame.png",
                    "x": anchor["visionCenter"]["x"],
                    "y": anchor["visionCenter"]["y"],
                },
                {},
                lambda: False,
            )
            self.assertEqual(len(controller.user32.moves), 1)
            click_x, click_y = controller.user32.moves[0]
            bx0, by0, bx1, by1 = boxes["Hierarchy"]
            self.assertTrue(bx0 - 6 <= click_x <= bx1 + 6, f"{click_x} not near [{bx0}, {bx1}]")
            self.assertTrue(by0 - 6 <= click_y <= by1 + 6, f"{click_y} not near [{by0}, {by1}]")

            # Verify region crop in vision space maps coordinates back to full window
            cropped = adapter.recognize(
                image_path,
                capture_width=1920,
                capture_height=1080,
                region={"left": 330, "top": 470, "width": 160, "height": 80},
                region_space="vision",
                search="Assets",
            )
            self.assertGreaterEqual(cropped["total"], 1)
            assets_item = cropped["items"][0]
            ax0, ay0, ax1, ay1 = boxes["Assets"]
            self.assertTrue(ax0 - 6 <= assets_item["captureRect"]["centerX"] <= ax1 + 6)
            self.assertTrue(ay0 - 6 <= assets_item["captureRect"]["centerY"] <= ay1 + 6)

    def test_ocr_screenshot_enforces_pixel_observation_and_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "sample.png"
            font = _load_test_font(22)
            img = Image.new("RGB", (1280, 720), (48, 48, 48))
            draw = ImageDraw.Draw(img)
            for idx in range(4):
                draw.text((60, 80 + idx * 60), f"PanelRow{idx}", fill=(230, 230, 230), font=font)
            img.save(image_path, format="PNG")

            controller = object.__new__(WindowsDesktopController)
            controller.ocr = WindowsMediaOcrAdapter()
            rect = {"left": 0, "top": 0, "width": 1280, "height": 720}
            window = {"windowHandle": 77, "processId": 11, "processPath": "C:/Unity/Unity.exe", "rect": dict(rect)}
            controller._resolve_input_window = lambda _params: window
            controller._cache_screenshot_state(
                "s1.png", window, {"left": 0, "top": 0, "width": 1280, "height": 720}, artifact_path=image_path
            )

            paged = controller._ocr_screenshot(
                {"windowHandle": 77, "screenshotId": "s1.png", "offset": 1, "limit": 2},
                {},
                lambda: False,
            )
            self.assertEqual(paged["operation"], "ocr_screenshot")
            self.assertEqual(paged["total"], 4)
            self.assertEqual(len(paged["items"]), 2)
            self.assertTrue(paged["hasMore"])
            self.assertEqual(paged["nextOffset"], 3)

            # Moving the window invalidates the screenshotId for OCR too
            window["rect"] = {"left": 10, "top": 0, "width": 1280, "height": 720}
            with self.assertRaisesRegex(DesktopExecutorError, "moved or resized"):
                controller._ocr_screenshot(
                    {"windowHandle": 77, "screenshotId": "s1.png"},
                    {},
                    lambda: False,
                )

    def test_operation_normalization_and_observation_projection(self) -> None:
        self.assertEqual(canonical_desktop_operation("ocr"), "ocr_screenshot")
        params = canonical_desktop_params({"operation": "ocr", "id": 55, "include_ocr": True, "ocr_search": "Play"})
        self.assertEqual(params["windowHandle"], 55)
        self.assertTrue(params["includeOcr"])
        self.assertEqual(params["ocrSearch"], "Play")

        self.assertTrue(DesktopComputerUseService.desktop_action_captures({"operation": "ocr_screenshot"}))
        self.assertFalse(
            DesktopComputerUseService.desktop_action_captures({"operation": "ocr_screenshot", "screenshotId": "s1.png"})
        )

        service = object.__new__(DesktopComputerUseService)
        service._text = lambda val, limit=240: str(val or "")[:limit]
        service.OBSERVATION_TEXT_BUDGET = 4000
        service.OBSERVATION_TOTAL_BUDGET = 12000
        observation = service.desktop_action_observation({
            "status": "completed",
            "result": {
                "operation": "ocr_screenshot",
                "ocrEngine": "windows_media_ocr",
                "language": "en-US",
                "total": 1,
                "items": [
                    {
                        "index": 0,
                        "text": "Hierarchy",
                        "visionCenter": {"x": 80, "y": 90},
                        "visionRect": {"left": 50, "top": 80, "width": 60, "height": 20},
                        "xRatio": 0.06,
                        "yRatio": 0.12,
                    }
                ],
            },
        })
        self.assertIn("ocrEngine=windows_media_ocr", observation)
        self.assertIn("ocrAnchors=", observation)
        self.assertIn("Hierarchy", observation)


if __name__ == "__main__":
    unittest.main()
