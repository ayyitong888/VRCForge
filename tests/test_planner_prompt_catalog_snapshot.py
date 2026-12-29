"""Prompt construction reuses one scoped snapshot, never a global catalog cache."""
from __future__ import annotations
from backend.context import assembly as context_assembly
from backend.context import native as native_context
from backend.context import prompt as legacy_prompt

import copy
from dataclasses import dataclass, field

import pytest

from backend.tools.contracts import PlannerCatalogSnapshot, PlannerSkill, PlannerTool
from backend.agent.planner import RuntimePlannerService


@dataclass
class CountingCatalog:
    planning: PlannerCatalogSnapshot
    execution: PlannerCatalogSnapshot
    reads: list[tuple[str, bool]] = field(default_factory=list)

    def read(self, layer: str, *, project_context_active: bool = True):
        self.reads.append((layer, project_context_active))
        return self.execution if layer == "execution" else self.planning


def independent_context_read(operation):
    """Model the former independent catalog read for byte-for-byte parity."""
    def project(*args, **kwargs):
        kwargs.pop("catalog", None)
        return operation(*args, **kwargs)
    return project


def _catalog():
    reader = PlannerTool("read_installed_skill", "Read a guide.", "read",
                         runtime_name="vrcforge_read_installed_skill", block="core", write=False)
    read = PlannerTool("read_asset", "Read an asset.", "read", block="core",
                       input_schema={"type": "object", "properties": {"path": {"type": "string"}}}, write=False)
    write = PlannerTool("write_asset", "Write an asset.", "write", write=True, block="core")
    guide = PlannerSkill("asset-guide", title="Asset Guide", source="user", skill_type="package",
                         description="Inspect the selected asset.")
    hidden = PlannerSkill("hidden-guide", source="user", skill_type="package", enabled=False)
    return CountingCatalog(
        PlannerCatalogSnapshot(visible_tools=(reader, read), routable_tools=(reader, read, write),
                               skills=(guide, hidden)),
        PlannerCatalogSnapshot(visible_tools=(reader, read, write), routable_tools=(reader, read, write),
                               skills=(guide, hidden)),
    )


OBSERVE = {
    "turn": {"attachments": [{"name": "note", "text": "Exact attachment fact."}]},
    "memory": {"items": [{"scope": "user", "kind": "fact", "text": "Exact memory fact."}]},
    "goals": {"items": [{"status": "active", "title": "Inspect asset", "summary": "Read only."}]},
}


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("layer", ["planning", "execution"])
def test_legacy_prompt_uses_one_snapshot_and_preserves_context_and_schemas(active, layer, monkeypatch):
    catalog = _catalog()
    planner = RuntimePlannerService(catalog=catalog, desktop=object())
    reference_catalog = _catalog()
    reference = RuntimePlannerService(catalog=reference_catalog, desktop=object())
    arguments = dict(observe=copy.deepcopy(OBSERVE), exposure_layer=layer, project_context_active=active)

    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect", [], **arguments)
    with monkeypatch.context() as reference_patch:
        reference_patch.setattr(context_assembly, "message_with_runtime_context",
                                independent_context_read(context_assembly.message_with_runtime_context))
        expected = legacy_prompt.build_llm_plan_prompt(reference.projection, "Inspect", [], **arguments)

    assert catalog.reads == [(layer, active)]
    assert reference_catalog.reads == [(layer, active), (layer, active)]
    assert prompt == expected
    assert "asset-guide" in prompt and "hidden-guide" not in prompt
    assert "Exact attachment fact." in prompt and "Exact memory fact." in prompt
    assert "- read_asset schema=" in prompt
    assert ("- write_asset" in prompt) is (layer == "execution")


@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize("layer", ["planning", "execution"])
def test_native_snapshot_reuse_preserves_fixed_prefix_tools_and_history(active, layer, monkeypatch):
    catalog = _catalog()
    planner = RuntimePlannerService(catalog=catalog, desktop=object())
    reference = RuntimePlannerService(catalog=_catalog(), desktop=object())
    messages = [{"role": "user", "content": "Exact request\n  with spaces"}]
    original_messages = copy.deepcopy(messages)
    arguments = dict(observe=copy.deepcopy(OBSERVE), exposure_layer=layer, project_context_active=active,
                     project_path=None, internal_tool_blocks=None, global_instructions="",
                     project_instructions="")

    request, _ = native_context.build_native_plan_request(planner.projection, messages, **arguments)
    with monkeypatch.context() as reference_patch:
        reference_patch.setattr(context_assembly, "runtime_context_slot_texts",
                                independent_context_read(context_assembly.runtime_context_slot_texts))
        expected, _ = native_context.build_native_plan_request(reference.projection, messages, **arguments)

    assert catalog.reads == [(layer, active)]
    assert request == expected
    assert messages == original_messages and request["messages"][0] == original_messages[0]
    assert "write_asset" not in request["instructions"]
    assert {item["function"]["name"] for item in request["tools"]} == {
        "load_internal_tool_block", "unload_internal_tool_block", "call_tool", "call_batch", "vrcforge_runtime_action"}


def test_catalog_is_fresh_for_each_prompt_and_profile():
    catalog = _catalog()
    planner = RuntimePlannerService(catalog=catalog, desktop=object())
    first = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect", [], project_context_active=False)
    catalog.planning = PlannerCatalogSnapshot(
        visible_tools=(PlannerTool("new_read", "Read new data.", "read", block="core", write=False),),
        skills=(PlannerSkill("new-guide", source="user", skill_type="package"),),
    )
    second = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect", [], project_context_active=True)

    assert catalog.reads == [("planning", False), ("planning", True)]
    assert "asset-guide" in first and "new-guide" not in first
    assert "new-guide" in second and "asset-guide" not in second
    assert "- new_read" in second and "- read_asset" not in second


def test_standalone_context_still_reads_its_own_snapshot():
    catalog = _catalog()
    planner = RuntimePlannerService(catalog=catalog, desktop=object())

    context = context_assembly.complete_runtime_context_information(planner.projection, copy.deepcopy(OBSERVE), project_context_active=False)

    assert catalog.reads == [("planning", False)]
    assert "asset-guide" in context and "Exact attachment fact." in context


@pytest.mark.parametrize("active", [True, False])
def test_connection_guidance_exposes_the_readiness_tool_under_its_runtime_alias(active):
    readiness = PlannerTool("custom_readiness", "Inspect readiness.", "read", block="core",
                            runtime_name="vrcforge_know_yourself", write=False)
    snapshot = PlannerCatalogSnapshot(visible_tools=(readiness,))
    planner = RuntimePlannerService(catalog=CountingCatalog(snapshot, snapshot), desktop=object())

    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Connection failed", [], project_context_active=active)

    assert "- custom_readiness runtimeAlias=vrcforge_know_yourself: When to use: Inspect readiness." in prompt
    assert "discover and load the relevant read-only diagnostic tools" in prompt
    assert "Use visible diagnostics instead of host Shell for those logs" in prompt
    assert "For public web research, use web_search" in prompt
    assert "call custom_readiness before filesystem" not in prompt


@pytest.mark.parametrize("readiness", [
    None,
    PlannerTool("custom_readiness", "Inspect readiness.", "read", block="diagnostics",
                runtime_name="vrcforge_know_yourself", write=False),
    PlannerTool("custom_readiness", "Mutate readiness.", "write", write=True, block="core",
                runtime_name="vrcforge_know_yourself"),
])
def test_connection_guidance_never_invents_or_exposes_an_unavailable_readiness_tool(readiness):
    snapshot = PlannerCatalogSnapshot(visible_tools=(readiness,) if readiness else ())
    planner = RuntimePlannerService(catalog=CountingCatalog(snapshot, snapshot), desktop=object())

    prompt = legacy_prompt.build_llm_plan_prompt(planner.projection, "Inspect", [], internal_tool_blocks=["core"])

    assert "Readiness and connection diagnosis:" not in prompt
    assert "call custom_readiness before" not in prompt
    assert "先遵循上面的只读 readiness 路径" not in prompt
