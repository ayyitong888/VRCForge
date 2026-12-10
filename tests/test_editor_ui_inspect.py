from __future__ import annotations

import unittest
from unittest.mock import patch

from backend.host import composition
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS
from internal_tool_blocks import canonical_tool_owner
from mcp_tool_descriptor import identity_scope
from unity_editor_extension_tools import (
    EDITOR_UI_INSPECT_SCHEMA,
    editor_ui_inspect_request,
    enrich_editor_ui_with_window_handles,
)
from unity_mcp_tool_contract import EXPECTED_TOOL_NAMES, READ_ONLY_TOOL_NAMES, TOOL_CONTRACT_VERSION, is_direct_read_call
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


class EditorUiInspectTests(unittest.TestCase):
    def test_registered_reader_keeps_core_result_after_loading_typed_settings(self):
        from backend.common.values import McpResult
        from backend.unity import editor
        from vrchat_blendshape_agent import Settings

        def core(settings, tool, request):
            self.assertIsInstance(settings, Settings)
            self.assertEqual(request, {"windowTitle": "Test panel"})
            return McpResult(0, "", "", {"structuredContent": {"success": True, "data": {
                "ok": True, "unityPid": 42, "surfaces": [{"surfaceIndex": 0, "title": request["windowTitle"]}],
            }}})

        tool = composition.AGENT_GATEWAY._tools["vrcforge_inspect_editor_ui"]
        with patch.object(editor, "invoke_unity_mcp", core), patch(
            "unity_editor_extension_tools._enumerate_unity_process_window_rects", return_value=[]
        ):
            result = tool.handler({"projectPath": "D:/fixture", "windowTitle": "Test panel"})
        self.assertEqual(result["surfaces"], [{"surfaceIndex": 0, "title": "Test panel", "windowHandle": None}])

    def test_contract_and_schema_wiring(self) -> None:
        self.assertEqual(TOOL_CONTRACT_VERSION, "203")
        self.assertIn("vrc_inspect_editor_ui", EXPECTED_TOOL_NAMES)
        self.assertIn("vrc_inspect_editor_ui", READ_ONLY_TOOL_NAMES)
        self.assertTrue(is_direct_read_call("vrc_inspect_editor_ui", {}))
        self.assertIn("vrcforge_inspect_editor_ui", EXTERNAL_MCP_READ_TOOL_BLOCKS["project"])
        self.assertEqual(
            canonical_tool_owner("project", "vrcforge_inspect_editor_ui"),
            "project_environment/assets_packages",
        )
        self.assertEqual(identity_scope("vrcforge_inspect_editor_ui"), "project")
        self.assertIs(UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_inspect_editor_ui"], EDITOR_UI_INSPECT_SCHEMA)
        projected = canonical_unity_read_tool_input_schema("vrcforge_inspect_editor_ui")
        self.assertEqual(projected["required"], ["projectPath"])
        descriptor = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
            "vrcforge_inspect_editor_ui", write=False, exposure_layer="planning"
        )
        self.assertEqual(descriptor["name"], "vrcforge_inspect_editor_ui")

    def test_request_filtering_strips_unowned_fields(self) -> None:
        filtered = editor_ui_inspect_request({
            "projectPath": "D:/Proj",
            "windowTitle": "Scene",
            "search": "Play",
            "includeToolbar": True,
            "limit": 50,
            "unexpected": "ignored",
        })
        self.assertEqual(filtered, {
            "windowTitle": "Scene",
            "search": "Play",
            "includeToolbar": True,
            "limit": 50,
        })

    def test_enrich_maps_multi_dpi_and_1920x1080_to_vision_coordinates(self) -> None:
        payload = {
            "schema": "vrcforge.unity_editor_ui.v1",
            "unityPid": 4242,
            "fallbackPixelsPerPoint": 1.0,
            "surfaces": [
                {
                    "surfaceIndex": 0,
                    "surfaceKind": "toolbar",
                    "title": "Main Toolbar",
                    "pixelsPerPoint": 1.5,
                    "containerWindowRectPt": {"x": 100.0, "y": 50.0, "width": 1280.0, "height": 720.0},
                },
            ],
            "items": [
                {
                    "surfaceIndex": 0,
                    "role": "button",
                    "name": "Play",
                    "isImguiHost": False,
                    "pixelsPerPoint": 1.5,
                    "screenRectPt": {"x": 730.0, "y": 58.0, "width": 20.0, "height": 16.0},
                    "containerWindowRectPt": {"x": 100.0, "y": 50.0, "width": 1280.0, "height": 720.0},
                },
                {
                    "surfaceIndex": 0,
                    "role": "imgui-host",
                    "name": "HierarchyHost",
                    "isImguiHost": True,
                    "pixelsPerPoint": 1.5,
                    "screenRectPt": {"x": 110.0, "y": 90.0, "width": 200.0, "height": 400.0},
                    "containerWindowRectPt": {"x": 100.0, "y": 50.0, "width": 1280.0, "height": 720.0},
                },
            ],
        }
        fake_windows = [
            {
                "windowHandle": 9001,
                "title": "Unity 2022.3.22f1",
                "className": "UnityContainerWndClass",
                "rect": {"left": 150, "top": 75, "width": 1920, "height": 1080},
                "clientRect": {"left": 150, "top": 75, "width": 1920, "height": 1080},
            },
        ]
        enriched = enrich_editor_ui_with_window_handles(
            payload, "D:/Proj", window_enumerator=lambda _pid: fake_windows
        )
        self.assertEqual(enriched["surfaces"][0]["windowHandle"], 9001)
        self.assertEqual((enriched["surfaces"][0]["visionWidth"], enriched["surfaces"][0]["visionHeight"]), (1280, 720))

        play = enriched["items"][0]
        # screenRectPt=(730,58)*1.5 = (1095,87); minus window origin (150,75) = (945,12), size (30,24) -> center (960,24)
        self.assertEqual(play["windowHandle"], 9001)
        self.assertEqual(play["captureRect"], {"left": 945, "top": 12, "width": 30, "height": 24, "centerX": 960, "centerY": 24})
        # 1920x1080 -> 1280x720 (factor 2/3): (960,24) -> (640,16)
        self.assertEqual(play["visionCenter"], {"x": 640, "y": 16})
        self.assertAlmostEqual(play["xRatio"], 960 / 1919, places=5)
        self.assertAlmostEqual(play["yRatio"], 24 / 1079, places=5)

        imgui_host = enriched["items"][1]
        self.assertTrue(imgui_host["isImguiHost"])
        self.assertEqual(imgui_host["role"], "imgui-host")
        self.assertEqual(imgui_host["captureRect"]["left"], 15)
        self.assertEqual(imgui_host["captureRect"]["top"], 60)


if __name__ == "__main__":
    unittest.main()
