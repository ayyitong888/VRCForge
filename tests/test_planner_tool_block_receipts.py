from backend.context import assembly as context_assembly
from backend.context import observations
from backend.context import prompt as legacy_prompt
import json
from copy import deepcopy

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


def test_native_search_keeps_candidates_without_claiming_a_loaded_snapshot():
    result = {
        "ok": True,
        "status": "ok",
        "schema": "vrcforge.internal_tool_search.v1",
        "hasMore": False,
        "matches": [{
            "leafPath": "behavior/animator_parameters",
            "toolNames": ["inspect_rate"],
            "requiredTools": [],
            "sameLeafToolNames": ["inspect_rate", "set_rate"],
            "alreadyLoadedTools": [],
            "reuse": False,
            "loadCall": {"block": "behavior/animator_parameters", "tools": ["inspect_rate"]},
        }],
    }
    step = {
        "tool": "vrcforge_load_internal_tool_block",
        "status": "executed",
        "actionId": "action_search_fixture",
        "outcome": {"status": "ok"},
        "result": result,
    }

    native = observations.native_result_observation(context_assembly.complete_model_information, None, step)
    legacy = observations.llm_loop_step_observation(
        context_assembly.complete_model_information, None, dict(step), native_contract=False,
    )

    assert "sameLeafToolNames" not in native["toolSearch"]["matches"][0]
    assert native["toolSearch"]["matches"][0]["loadCall"] == result["matches"][0]["loadCall"]
    assert "sameLeafToolNames" in result["matches"][0]
    assert "toolBlockReceipt=" not in native["observation"]
    assert "sourceCompleteness=" in native["observation"]
    assert "actionId=action_search_fixture" in native["observation"]
    assert "canonicalOutcome=" in native["observation"]
    assert "toolSearch=" in legacy and "inspect_rate" in legacy and "set_rate" not in legacy
    assert result["matches"][0]["loadCall"] == {
        "block": "behavior/animator_parameters", "tools": ["inspect_rate"]
    }


@pytest.mark.parametrize(
    "matches,result_scope,expected_result_scope,expected_match_scopes",
    [
        pytest.param(
            [{"leafPath": "motion/phase_rate", "requiredTools": [], "companionScope": "same-leaf preview/write pair"}],
            None, None, [None], id="omit-inapplicable",
        ),
        pytest.param(
            [{"leafPath": "motion/phase_rate", "requiredTools": ["preview_set_phase_rate", "set_phase_rate"],
              "companionScope": "same-leaf preview/write pair"}],
            None, None, ["same-leaf preview/write pair"], id="keep-single-applicable",
        ),
        pytest.param(
            [{"leafPath": "motion/phase_rate", "requiredTools": ["preview_set_phase_rate", "set_phase_rate"],
              "companionScope": "same-leaf preview/write pair"},
             {"leafPath": "simulation/spring_damping", "requiredTools": ["preview_set_spring_damping", "set_spring_damping"],
              "companionScope": "same-leaf preview/write pair"}],
            None, "same-leaf preview/write pair", [None, None], id="lift-repeated-applicable",
        ),
        pytest.param(
            [{"leafPath": "motion/phase_rate", "requiredTools": ["preview_set_phase_rate", "set_phase_rate"],
              "companionScope": "phase rate pair"},
             {"leafPath": "simulation/spring_damping", "requiredTools": ["preview_set_spring_damping", "set_spring_damping"],
              "companionScope": "spring damping pair"}],
            None, None, ["phase rate pair", "spring damping pair"], id="keep-distinct-notes",
        ),
        pytest.param(
            [{"leafPath": "motion/phase_rate", "requiredTools": ["preview_set_phase_rate", "set_phase_rate"],
              "companionScope": "same-leaf preview/write pair"},
             {"leafPath": "simulation/spring_damping", "requiredTools": ["preview_set_spring_damping", "set_spring_damping"],
              "companionScope": "same-leaf preview/write pair"}],
            "existing result guidance", "existing result guidance",
            ["same-leaf preview/write pair", "same-leaf preview/write pair"], id="respect-existing-result-note",
        ),
        pytest.param(
            [{"leafPath": "motion/phase_rate", "companionScope": "same-leaf preview/write pair"}],
            None, None, ["same-leaf preview/write pair"], id="missing-required-is-not-empty",
        ),
        pytest.param(
            [{"leafPath": "motion/phase_rate", "requiredTools": ["preview_set_phase_rate", "set_phase_rate"],
              "companionScope": ""},
             {"leafPath": "simulation/spring_damping", "requiredTools": ["preview_set_spring_damping", "set_spring_damping"],
              "companionScope": ""}],
            None, None, ["", ""], id="do-not-merge-empty-notes",
        ),
    ],
)
def test_native_search_companion_scope_projection_preserves_candidates_and_source(
    matches, result_scope, expected_result_scope, expected_match_scopes,
):
    result = {
        "ok": True,
        "status": "ok",
        "schema": "vrcforge.internal_tool_search.v1",
        "hasMore": False,
        "matches": [],
    }
    if result_scope is not None:
        result["companionScope"] = result_scope
    for match in matches:
        row = {
            **match,
            "toolNames": ["inspect_phase_rate", *match.get("requiredTools", [])],
            "sameLeafToolNames": ["inspect_phase_rate", *match.get("requiredTools", [])],
            "alreadyLoadedTools": [],
            "reuse": False,
            "loadCall": {"block": match["leafPath"], "tools": ["inspect_phase_rate"]},
        }
        result["matches"].append(row)
    original = deepcopy(result)
    step = {
        "tool": "vrcforge_load_internal_tool_block",
        "status": "executed",
        "actionId": "action_companion_scope_fixture",
        "outcome": {"status": "ok"},
        "result": result,
    }

    projected = observations.native_result_observation(context_assembly.complete_model_information, None, step)
    search = projected["toolSearch"]

    assert result == original
    assert search.get("companionScope") == expected_result_scope
    assert [row.get("companionScope") for row in search["matches"]] == expected_match_scopes
    for before, after in zip(original["matches"], search["matches"]):
        for key in ("leafPath", "requiredTools", "toolNames", "alreadyLoadedTools", "reuse", "loadCall"):
            assert after.get(key) == before.get(key)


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
