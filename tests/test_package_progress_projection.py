import json
import pytest

from agent_tool_result_reader import MAX_PAGE_CHARS, retain_model_information
from backend.context import assembly, observations


@pytest.mark.parametrize("tool,phase", [
    ("vrcforge_package_manager_status", "downloading"),
    ("vrcforge_package_install_request", "done"),
    ("vrcforge_install_vpm_package", "failed"),
])
@pytest.mark.parametrize("paged", [False, True])
def test_package_progress_visible_in_first_observation(tool, phase, paged):
    progress = {"phase": phase, "packages": ["com.fixture.item@1.0"], "completed": 0, "total": 1,
                "lastPhase": "resolving", "downloadedBytes": 128, "downloaded": [], "cached": []}
    result = {"managers": ["fixture-manager"] * (MAX_PAGE_CHARS if paged else 1),
              "packageProgress": progress, "ok": phase != "failed"}
    step = {"index": 0, "tool": tool, "kind": "skill", "status": "executed", "result":
            {"result": result} if tool == "vrcforge_package_install_request" else result}
    preview = assembly.complete_model_information(None, step, native_contract=True)
    step.update(retain_model_information("package-session", "package-turn", "", step, {"text": preview},
                                         observations.sanitize_planner_observation_text))
    page = step["modelInformationRead"]["page"]
    assert page["hasMore"] == paged
    message = observations.native_result_observation(assembly.complete_model_information, None, step)["observation"]
    if paged:
        assert "modelInformationContinuation=" in message
        visible_page, _ = json.JSONDecoder().raw_decode(message.split("modelInformationPage=", 1)[1])
        message = visible_page["items"][0]["value"]
    prefix = message.split("; ", 1)[0]
    assert prefix.startswith("packageProgress=")
    assert json.loads(prefix.removeprefix("packageProgress=")) == progress


def test_inline_progress_is_scoped_and_bounded():
    progress = {"phase": "downloading", "packages": [f"com.fixture.{i}" for i in range(17)],
                "requestId": "private-event-id", "sessionId": "private-session"}
    step = {"tool": "vrcforge_package_manager_status", "result": {"packageProgress": progress}}
    prefix = assembly.complete_model_information(None, step).split("; ", 1)[0]
    assert json.loads(prefix.removeprefix("packageProgress=")) == {
        "phase": "downloading", "packages": progress["packages"][:12],
    }
    step["tool"] = "vrcforge_package_install_request"
    assert not assembly.complete_model_information(None, step).startswith("packageProgress=")
    step["tool"] = "vrcforge_unrelated_tool"
    assert not assembly.complete_model_information(None, step).startswith("packageProgress=")
