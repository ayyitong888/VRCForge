from __future__ import annotations

from jsonschema import Draft202012Validator

from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


class FakeDesktopService:
    def request_desktop_action(self, payload: dict) -> dict:
        assert payload["action"] == "computer_use"
        assert payload["params"]["operation"] == "list_apps"
        return {"status": "ok", "operation": payload["params"]["operation"], "apps": []}


def test_native_visible_desktop_schema_declares_two_level_call_shape() -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_agent_desktop_action")
    assert schema["required"] == ["action"]
    assert schema["properties"]["action"]["enum"] == [
        "computer_use", "screenshot", "annotation", "browser", "desktop_rescue",
    ]
    operation = schema["properties"]["params"]["properties"]["operation"]
    assert "list_apps" in operation["enum"]
    Draft202012Validator(schema).validate(
        {"action": "computer_use", "params": {"operation": "list_apps"}}
    )


def test_window_state_image_flags_match_default_and_light_read_contract() -> None:
    schema = canonical_unity_read_tool_input_schema("vrcforge_agent_desktop_action")
    params = schema["properties"]["params"]
    properties = params["properties"]
    assert properties["includeScreenshot"]["type"] == "boolean"
    assert properties["includeText"]["type"] == "boolean"
    assert properties["includeOcr"]["type"] == "boolean"
    validator = Draft202012Validator(schema)

    # Original shape: the screenshot option is omitted, so window_state keeps
    # its documented image-capture default while OCR is requested.
    validator.validate({
        "action": "computer_use",
        "params": {"operation": "window_state", "windowHandle": 17, "includeOcr": True},
    })
    # Generalized shape: an operation alias with a different target explicitly
    # requests accessibility text without an image.
    validator.validate({
        "action": "computer_use",
        "params": {"operation": "get_window_state", "windowHandle": 83,
                    "includeScreenshot": False, "includeText": True},
    })
    # A caller may ask for OCR while disabling capture. The executor returns a
    # skipped reason without capturing behind that explicit request.
    validator.validate({
        "action": "computer_use",
        "params": {"operation": "window_state", "windowHandle": 17,
                    "includeScreenshot": False, "includeOcr": True},
    })
    assert not validator.is_valid({
        "action": "computer_use",
        "params": {"operation": "window_state", "windowHandle": 17,
                    "includeScreenshot": "false"},
    })


def test_read_only_list_apps_shape_reaches_desktop_service() -> None:
    payload = {"action": "computer_use", "params": {"operation": "list_apps"}}
    assert FakeDesktopService().request_desktop_action(payload) == {
        "status": "ok", "operation": "list_apps", "apps": [],
    }


def test_desktop_description_documents_outer_action_and_read_only_example() -> None:
    from backend.agent.planner import RuntimePlannerService
    from backend.host.composition import create_runtime_planner_catalog
    from tests.test_native_resident_prefix import build
    from tests.test_native_tool_ordering import resident_definitions

    planner = RuntimePlannerService(catalog=create_runtime_planner_catalog(), desktop=None)
    request = build(planner, layer="execution")
    desktop = next(row for row in resident_definitions(request) if row["name"] == "agent_desktop_action")
    guidance = desktop["description"]
    assert "action=computer_use" in guidance and "params.operation=window_state" in guidance
    assert "list_apps finds applications and list_windows identifies windows by windowHandle." in guidance
    assert "inspect_window reports controls and menu items." in guidance
