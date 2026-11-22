"""Repair feedback must retain the complete rule and exact property path."""
import pytest

from runtime_planner_service import validate_planner_tool_arguments


@pytest.mark.parametrize("kind", ["const", "pattern", "property"])
def test_schema_repair_feedback_retains_full_information(kind):
    text = "a" * 180 + "distinct_tail"
    if kind == "property":
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
        value = {text: 1}
        field, expected = "path", text
    else:
        expected = text if kind == "const" else "^" + text + "$"
        schema = {"type": "object", "properties": {"value": {"type": "string", kind: expected}}}
        value = {"value": "wrong"}
        field = "expected"
    issues = validate_planner_tool_arguments(schema, value)["issues"]
    assert len(issues) == 1
    assert issues[0][field] == expected


def test_schema_repair_feedback_keeps_all_invalid_properties():
    names = [f"field_{index}" for index in range(25)]
    issues = validate_planner_tool_arguments(
        {"type": "object", "properties": {}, "additionalProperties": False},
        dict.fromkeys(names, 1),
    )["issues"]
    assert [issue["path"] for issue in issues] == names
