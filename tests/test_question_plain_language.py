"""The question contract reaches both aliases and both planner transports."""
from backend.context import native as native_context, prompt as legacy_prompt
import pytest

from backend.host.composition import AGENT_GATEWAY
from backend.tools.argument_validation import tool_argument_validator
from backend.tools.schemas import planner_tool_input_schema
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema
from tests.test_agent_question_service import HANDOFF
from tests.test_runtime_planner_service import service


@pytest.mark.parametrize("tool", ["vrcforge_ask_user", "vrcforge_call_user"])
def test_question_and_choices_explain_the_human_task(tool):
    schema = planner_tool_input_schema(tool)
    fields = schema["properties"]
    projected = canonical_unity_read_tool_input_schema(tool)
    assert projected["properties"] == fields and projected["required"] == schema["required"]
    if tool == "vrcforge_call_user":
        for contract in (schema, projected):
            validator = tool_argument_validator(contract)
            assert validator.is_valid({"question": "Review this?", "kind": "visual_checkpoint"})
            assert validator.is_valid({"question": "Can you finish this?", **HANDOFF})
            for key in HANDOFF:
                assert not validator.is_valid({"question": "Can you finish this?",
                                               **{k: v for k, v in HANDOFF.items() if k != key}})
        assert all(fields[name]["type"] == "string" for name in HANDOFF)
    instruction = fields["question"]["description"]
    assert "everyday language" in instruction
    assert "why the user's help is needed" in instruction
    assert "short numbered steps" in instruction
    assert "exact visible names" in instruction
    assert "diagnostic details" in instruction
    assert "user's language" in fields["header"]["description"]
    choice = fields["options"]["items"]["anyOf"][1]["properties"]
    assert "everyday language" in choice["label"]["description"]
    assert "consequence" in choice["description"]["description"]
    assert "exceptional human handoff" not in instruction


@pytest.mark.parametrize("layer", ["planning", "execution"])
@pytest.mark.parametrize("native", [False, True])
def test_actual_planner_request_guides_all_user_question_text(layer, native):
    if native:
        request, _ = native_context.build_native_plan_request(
            service().projection, [{"role": "user", "content": "Inspect the outfit"}],
            observe={}, exposure_layer=layer, project_context_active=False, project_path="",
            internal_tool_blocks=None, global_instructions="", project_instructions="",
        )
        prompt = request["instructions"]
    else:
        prompt = legacy_prompt.build_llm_plan_prompt(service().projection, "Inspect the outfit", [], exposure_layer=layer)
    assert "Use plain language" in prompt
    assert "Use ask_user for a missing decision only the user can supply" in prompt
    assert "Set blocking=false and continue independent work" in prompt
    assert "Leave only the dependent work pending" in prompt
    assert "do every step an available tool can perform" in prompt
    assert "If it needs approval, submit the tool request" in prompt
    assert "Use call_user only for the specific action or judgment that requires the user" in prompt
    assert "Keep questions short, specific and in the user's language" in prompt
    assert "Reuse existing question and approval cards" in prompt
    assert "do not repeat the card's question or choices" in prompt
    assert "ask again only for a distinct new decision" in prompt
    assert "Try an applicable authorized method before asking about a technical issue" in prompt
    assert "你想办法" in prompt
    assert "delegates similar technical decisions" in prompt
    assert "new permission, missing input, or preference that only the user can provide" in prompt


@pytest.mark.parametrize("tool", ["vrcforge_ask_user", "vrcforge_call_user"])
def test_registered_tool_description_carries_guidance_through_real_projection(tool):
    descriptor = AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(tool, write=False)
    assert "everyday language" in descriptor["description"]
    assert descriptor["whenToUse"] and descriptor["whenNotToUse"]
    assert "already known decisions" in descriptor["whenNotToUse"] if tool == "vrcforge_ask_user" else "routine checks" in descriptor["whenNotToUse"]
    assert "without inspecting the current project" not in descriptor["description"]
    assert "reuse the existing confirmation card" in descriptor["description"]
    assert "Try an applicable authorized method before asking about a technical issue" in descriptor["description"]
    assert "delegates similar technical decisions" in descriptor["description"]
    if tool == "vrcforge_call_user":
        assert "exceptional human handoff" in descriptor["whenToUse"]
        assert "inspect the screenshot" in descriptor["whenToUse"]
        assert "specific capability or permission gap" in descriptor["description"]
        assert "A failed tool call alone" in descriptor["description"]
        assert "confirm the requested control and action exist" in descriptor["description"]
        assert "routine technical checks" in descriptor["description"]
        assert "same unresolved issue" in descriptor["description"]
        assert "independent work" in descriptor["description"]
        external = next(row for row in AGENT_GATEWAY.build_external_mcp_tools() if row["name"] == tool)
        assert "specific capability or permission gap" in external["description"]
    else:
        assert "missing fact, preference, or decision" in descriptor["whenToUse"]
        assert "color they prefer" in descriptor["whenToUse"]
        assert "use the relevant tools to resolve factual uncertainty" in descriptor["whenToUse"]
        assert "capture and inspect current screenshots to identify clipping" in descriptor["description"]
        assert "If the user gives you a criterion, apply it yourself" in descriptor["description"]
