"""Both planner protocols must retain read-only evidence limitations."""
from backend.context import native as native_context
from backend.context import prompt as legacy_prompt

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot
from backend.agent.planner import RuntimePlannerService


class Catalog:
    def read(self, *args, **kwargs):
        return PlannerCatalogSnapshot()


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("project", [True, False])
def test_inspection_claims_follow_visible_evidence_scope(native, project):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    kwargs = dict(observe={}, exposure_layer="planning",
                  project_context_active=project, internal_tool_blocks=["core"],
                  project_path="C:/fixture" if project else None,
                  global_instructions="", project_instructions="")
    if native:
        request, _ = native_context.build_native_plan_request(planner.projection, [], **kwargs)
        prompt = request["instructions"]
    else:
        prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect only", [], **kwargs)
    removed_checks_summary = (
        "In the final summary list each removedCompletionChecks entry with its original TODO, exact condition, "
        "whether evidence matched before removal and any scopeChange quote. Removal does not establish acceptance."
    )
    assert prompt.count(removed_checks_summary) == 1
    for rule in (
        "Read a retained result page only if it contains evidence the task still needs",
        "Distinguish configured bindings from observed behavior",
    ):
        assert (rule in prompt) is project


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("project", [True, False])
def test_troubleshooting_guidance_reaches_both_runtime_protocols(native, project):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    kwargs = dict(observe={}, exposure_layer="planning", project_context_active=project,
                  internal_tool_blocks=["core"], project_path="C:/fixture" if project else None,
                  global_instructions="", project_instructions="")
    if native:
        request, _ = native_context.build_native_plan_request(planner.projection, [], **kwargs)
        prompt = request["instructions"]
    else:
        prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Diagnose the reported failure", [], **kwargs)
    assert "Start from the actual error and existing receipts" in prompt
    assert "when it can resolve a concrete uncertainty" in prompt
    assert "smallest targeted check" in prompt
    assert "verify the original case and related callers" in prompt
    assert "Inspect the latest state before retrying a failed call or a possibly completed write" in prompt
    for rule in (
        "Stay curious and skeptical.",
        "question your assumptions first",
        "seek fresh evidence against your view",
        "Log inquiries and evidence in the active item's investigation.",
        "and no finding challenges it, reply with that evidence",
    ):
        assert prompt.count(rule) == 1
    assert "every requested fact, reply immediately" not in prompt
