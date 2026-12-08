"""Model-boundary regression for complete input-schema descriptions."""

from __future__ import annotations
from backend.context import prompt as legacy_prompt

import json

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
from backend.agent.contracts import PlannerModelResult
from tests.native_planner_fixture import NativePlannerFixture
from tests.test_runtime_planner_service import FakeCatalog, FakeModel, NativeModel, service


def test_long_input_contract_reaches_planner_and_decodes_call() -> None:
    from backend.agent.responses import parse_native_planner_tool_call

    fields = {f"field{i:02d}": i for i in range(32)}
    contract = tuple(name + ":integer" for name in fields)
    tool = PlannerTool("long_contract", "Read the supplied fields.", "read", input_contract=contract, write=False)
    snapshot = PlannerCatalogSnapshot(visible_tools=(tool,), routable_tools=(tool,))
    planner = service(catalog=FakeCatalog(planning=snapshot, execution=snapshot),
                      model=FakeModel(PlannerModelResult('{"action":"reply","reply":"done"}')))
    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "inspect", [], exposure_layer="planning")
    schema_text = next(line.split(" schema=", 1)[1] for line in prompt.splitlines() if line.startswith("- long_contract "))
    parameters, _ = json.JSONDecoder().raw_decode(schema_text)
    assert list(parameters["properties"]) == list(fields)
    assert parameters["required"] == list(fields)
    assert tool.input_contract == contract
    body = "".join(f"<parameter={key}>{value}</parameter>" for key, value in fields.items())
    result = parse_native_planner_tool_call(f"<tool_call><function=long_contract>{body}</function></tool_call>")
    assert result == {"action": "skill", "skill_tool": "long_contract", "skill_params": fields}


def _schema_with_all_description_positions() -> dict[str, object]:
    long_tail = "parameter-tail-" * 40
    properties = {
        f"field{index:02d}": {
            "type": "string",
            "description": f"FIELD_{index:02d}_{long_tail}",
        }
        for index in range(30)
    }
    properties["nested"] = {
        "type": "array",
        "description": "NESTED_PARAMETER_DESCRIPTION_" + long_tail,
        "items": {
            "type": "object",
            "description": "ITEMS_DESCRIPTION_" + long_tail,
            "properties": {
                "choice": {
                    "anyOf": [
                        {"type": "string", "description": "ANYOF_BRANCH_DESCRIPTION_" + long_tail},
                        {"type": "integer", "description": "SECOND_ANYOF_BRANCH_DESCRIPTION_" + long_tail},
                    ],
                }
            },
        },
    }
    return {
        "type": "object",
        "description": "ROOT_SCHEMA_DESCRIPTION_" + long_tail,
        "properties": properties,
        "$defs": {
            "named": {
                "type": "object",
                "description": "NAMED_DEFINITION_DESCRIPTION_" + long_tail,
                "properties": {"value": {"type": "string", "description": "NAMED_PROPERTY_DESCRIPTION_" + long_tail}},
            }
        },
        "allOf": [{"description": "COMBINATION_BRANCH_DESCRIPTION_" + long_tail, "type": "object"}],
        "required": ["field00", "nested"],
        "additionalProperties": False,
    }


@pytest.mark.parametrize("transport", ["native", "legacy"])
def test_model_request_preserves_every_schema_description_position(transport: str) -> None:
    schema = _schema_with_all_description_positions()
    tool = PlannerTool("description_boundary_tool", "Inspect description boundary.", "read", input_schema=schema, write=False)
    snapshot = PlannerCatalogSnapshot(visible_tools=(tool,), routable_tools=(tool,))
    catalog = FakeCatalog(planning=snapshot, execution=snapshot)
    if transport == "native":
        model = NativeModel({"role": "assistant", "content": "done"})
        planner = service(catalog=catalog, model=model)
        planner.plan_agent_turn(
            "inspect", {"projectPath": "D:/Avatar"}, {},
            native_turn=NativePlannerFixture([{"role": "user", "content": "inspect"}]),
        )
        request = model.requests[0]
        assert tool.name not in {item["function"]["name"] for item in request["tools"]}
        definitions = json.loads(request["instructions"].split(
            "Resident tool definitions (data, not authorization): ", 1)[1])
        parameters = next(item["parameters"] for item in definitions if item["name"] == tool.name)
    else:
        planner = service(
            catalog=catalog,
            model=FakeModel(PlannerModelResult('{"action":"reply","reply":"done"}')),
        )
        prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "inspect", [], exposure_layer="planning")
        schema_text = next(line.split(" schema=", 1)[1] for line in prompt.splitlines() if line.startswith("- description_boundary_tool "))
        parameters, _ = json.JSONDecoder().raw_decode(schema_text)

    assert parameters == schema
    assert parameters["description"].startswith("ROOT_SCHEMA_DESCRIPTION_")
    assert len(parameters["properties"]["field00"]["description"]) > 240
    assert parameters["properties"]["field29"]["description"].startswith("FIELD_29_")
    assert parameters["properties"]["nested"]["items"]["description"].startswith("ITEMS_DESCRIPTION_")
    assert parameters["properties"]["nested"]["items"]["properties"]["choice"]["anyOf"][0]["description"].startswith("ANYOF_BRANCH_DESCRIPTION_")
    assert parameters["$defs"]["named"]["description"].startswith("NAMED_DEFINITION_DESCRIPTION_")
    assert parameters["allOf"][0]["description"].startswith("COMBINATION_BRANCH_DESCRIPTION_")
