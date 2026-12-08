from backend.context import assembly as context_assembly
from backend.context import observations
from backend.context import prompt as legacy_prompt
import json

import pytest

from test_runtime_planner_service import service


@pytest.mark.parametrize("operation,status,loaded", [
    ("load", "loaded", ["core", "behavior/animator_parameters", "avatar_structure/hierarchy_components"]),
    ("unload", "unloaded", ["core", "avatar_structure/hierarchy_components"]),
])
def test_lifecycle_receipt_preserves_exact_block_and_result_snapshot(operation, status, loaded):
    step = {"tool": f"vrcforge_{operation}_internal_tool_block", "status": "executed",
            "actionId": "action_load_fixture", "outcome": {"status": "ok", "summary": "generic description"},
            "result": {"ok": True, "status": status, "block": "behavior/animator_parameters",
                       "loadedBlocks": loaded, "toolCount": 12, "privateDump": "do-not-project"}}
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, service().projection, step)
    fields = observation.split("toolBlockReceipt=", 1)[1]
    receipt, end = json.JSONDecoder().raw_decode(fields)
    assert json.loads(fields[end:].removeprefix("; canonicalOutcome=")) == {"status": "ok"}
    assert receipt["block"] == "behavior/animator_parameters"
    assert receipt["loadedBlocks"] == loaded
    assert receipt["status"] == status
    assert receipt["toolCount"] == 12
    assert receipt["snapshotScope"] == "after_this_action"
    assert "privateDump" not in observation
    assert "generic description" not in observation


def test_old_list_snapshot_is_labelled_historical_and_current_state_is_explicit():
    step = {"tool": "vrcforge_list_internal_tool_blocks", "result": {"loadedBlocks": ["core"]}}
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, service().projection, step)
    assert "snapshot at this action" in observation
    prompt = legacy_prompt.build_llm_plan_prompt(service().projection, "inspect active behavior", [], loop_state=[step],
        internal_tool_blocks=["core", "behavior/animator_parameters"])
    assert 'Current loaded tool blocks: ["behavior/animator_parameters","core"]' in prompt
    assert "historical snapshots" in prompt


def test_unity_selection_rule_uses_binding_inspection_without_hardcoded_tool_or_avatar():
    prompt = legacy_prompt.build_llm_plan_prompt(service().projection, "inspect", [], project_context_active=True)
    assert "current scene, component bindings, or Avatar behavior" in prompt
    assert "Distinguish configured bindings from observed behavior" in prompt
    assert "Use filesystem readers for file contents or locations." in prompt
    general = legacy_prompt.build_llm_plan_prompt(service().projection, "inspect", [], project_context_active=False)
    assert "current scene, component bindings, or Avatar behavior" not in general
