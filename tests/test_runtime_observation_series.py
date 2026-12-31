"""Bounded, same-Play observation tasks and frame evidence."""
from itertools import product

import pytest
from jsonschema import Draft202012Validator

import runtime_observation as domain
from backend.unity import observation
from test_runtime_observation import args


def series(n=4, **kw):
    return dict(avatarPath="Root/Avatar", stateBatch={"states": [
        {"parameterName": "Selector", "value": i} for i in range(n)]}, **kw)


def test_execution_schema_directory_and_one_approved_command(tmp_path):
    from backend.host import composition
    from backend.context.directory import _rows
    from dataclasses import replace
    gateway = composition.AGENT_GATEWAY
    name = "vrcforge_start_runtime_observation"
    tool = next(t for t in gateway.build_external_mcp_tools("execution", ["*"]) if t["name"] == name)
    schema = tool["inputSchema"]
    values = series(projectPath=str(tmp_path))
    Draft202012Validator(schema).validate(values)
    catalog = replace(composition.create_runtime_planner_catalog(), desktop_invocable=lambda _: False,
                      vision_capability=lambda: {}, mcp_tools=tuple)
    entry = next(t for t in catalog.read_tools("execution").visible_tools if t.runtime_name == name)
    Draft202012Validator(dict(entry.input_schema)).validate(values)
    assert "stateBatch" in _rows([entry])[entry.name][1]
    prepared, preview = observation.prepare_runtime_observation_request(values, None)
    [(command, claimed)] = gateway._write_handlers[name].approved_execution_plan_builder(prepared)
    assert command == "vrc_start_runtime_observation"
    assert claimed["observationTasks"] == preview["request"]["observationTasks"]
    assert (claimed["width"], claimed["height"]) == (512, 768)


@pytest.mark.parametrize("n,width,height,count", [(4,512,768,2), (4,960,1280,6), (10,128,128,2)])
def test_each_pair_and_original_view_survives_capacity_splits(tmp_path, n, width, height, count):
    request = domain.prepare_request(series(n, width=width, height=height), tmp_path)
    tasks = [request, *request["observationTasks"]]
    assert len(tasks) == len({t["jobId"] for t in tasks}) == count
    seen = []
    for t in tasks:
        batch = t["stateBatch"]
        states, views = batch["stateIndices"], batch["viewIndices"]
        assert t["frameCount"] == 2 * len(states)
        assert [t["value"], *(s["value"] for s in t["parameterSteps"])] == states
        images = (t["frameCount"] + 1) * len(views)
        assert images <= 33 and images * width * height * 3 <= 24*1024**2
        assert t["durationSeconds"] <= 10
        seen.extend(product(states, views))
    assert sorted(seen) == list(product(range(n), range(3)))


def test_manual_views_and_separate_parameter_baselines(tmp_path):
    values = series(2, width=800, height=1000)
    view = {k: args()[k] for k in ("cameraPosition", "targetPosition", "upVector", "fieldOfView")}
    values.update(view)
    values["stateBatch"]["additionalViews"] = [view]
    values["stateBatch"]["states"][1]["parameterName"] = "Other"
    request = domain.prepare_request(values, tmp_path)
    assert [t["parameterName"] for t in [request, *request["observationTasks"]]] == ["Selector", "Other"]
    assert request["stateBatch"]["additionalViews"] == [view]


def test_four_states_three_simultaneous_views_fit_in_one_play_with_dynamic_durations(tmp_path):
    values = {"avatarPath": "Root/Avatar", "stateBatch": {"states": [
        {"parameterName": "MilltinaOutfit", "value": value} for value in (1, 2, 3, 0)]}}
    request = domain.prepare_request(values, tmp_path)
    tasks = [request, *request["observationTasks"]]
    assert len(tasks) <= 8
    assert all((task["width"], task["height"]) == (512, 768) for task in tasks)
    assert len(tasks) == 2
    assert [task["stateBatch"]["stateIndices"] for task in tasks] == [[0, 1, 2], [3]]
    assert all(task["stateBatch"]["viewIndices"] == [0, 1, 2] for task in tasks)
    assert [task["durationSeconds"] for task in tasks] == [4.05, 1.35]
    assert [step["timeSeconds"] for step in tasks[0]["parameterSteps"]] == [1.1, 2.2]


def test_state_batch_custom_delay_reaches_every_core_task_and_review(tmp_path):
    request = domain.prepare_request(series(3, settleDelaySeconds=.7), tmp_path)
    assert [step["timeSeconds"] for step in request["parameterSteps"]] == [.7, 1.4]
    assert request["durationSeconds"] == 2.85
    assert observation.observation_core_arguments(request)["settleDelaySeconds"] == .7
    slower = domain.prepare_request(series(3, settleDelaySeconds=2.0), tmp_path)
    assert [step["timeSeconds"] for step in slower["parameterSteps"]] == [2.0, 4.0]
    assert slower["durationSeconds"] == 6.75
    multiple = domain.prepare_request(series(4, settleDelaySeconds=.7), tmp_path)
    assert all(t["settleDelaySeconds"] == .7 for t in [multiple, *multiple["observationTasks"]])
    assert domain.prepare_request(series(1, settleDelaySeconds=10), tmp_path)["durationSeconds"] == 10


@pytest.mark.parametrize("path", [" Root/Avatar", "Root/Avatar "])
def test_observation_paths_reject_outer_whitespace_before_approval(tmp_path, path):
    for request in (series(), args()):
        with pytest.raises(ValueError, match="whitespace"):
            domain.prepare_request({**request, "avatarPath": path}, tmp_path)


def test_reject_unrepresentable_inputs_before_any_write(tmp_path):
    for values in (series(0), series(1, width=2048, height=2048), series(1, frameCount=2),
                   series(1, observationTasks=[]), series(1, cameraPosition=args()["cameraPosition"]),
                   series(100), dict(args(), stateBatch={"stateIndices":[1]})):
        with pytest.raises(ValueError):
            domain.prepare_request(values, tmp_path)


def test_status_publishes_verified_pairs_with_next_task_and_diagnostic_roles(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path
    from PIL import Image
    from mcp_resource_registry import McpResourceRegistry

    request = domain.prepare_request(series(1, width=960, height=1280), tmp_path)
    tasks = [request, *request["observationTasks"]]
    assert len(tasks) == 2
    receipts = [dict(taskIndex=i, status="completed", jobId=t["jobId"],
                     stateIndices=t["stateBatch"]["stateIndices"], viewIndices=t["stateBatch"]["viewIndices"])
                for i, t in enumerate(tasks)]
    raw = dict(schema="vrcforge.runtime_observation.v1", jobId=request["jobId"], avatarPath=request["avatarPath"],
               observationRunId=request["jobId"], coreIdentity="editor", avatarInstanceId=17, animatorInstanceId=13,
               managerPath="Manager", taskIndex=0, taskCount=len(tasks), taskReceipts=receipts, runStatus="completed",
               status="completed", verified=True, coverageComplete=True, parameterName="Selector", requestedValue=0,
               width=960, height=1280, stateBatch=request["stateBatch"], requestedFrameCount=2,
               sampledFrameCount=2, undersampled=False, frames=[], stepReceipts=[],
               restoration=[dict(parameterName="Selector", initialValue=1, actualValue=1, restored=True)])
    root = Path(request["outputDirectory"])
    root.mkdir(parents=True)

    def image(file_index, view):
        path = root / f"{file_index:03d}.png"
        Image.new("RGB", (960,1280), (file_index, 100, 18)).save(path)
        return dict(imagePath=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
                    viewIndex=view, sourceViewIndex=view, viewRegion=("full","upper")[view], projectionVerified=True)

    for i, elapsed in enumerate((0, .15, 1.25)):
        value = int(i == 0)
        frame = dict(image(2*i,0), additionalViews=[image(2*i+1,1)], sampleIndex=i-1, unityFrame=i+7,
                     parameterValue=value, actualElapsedSeconds=elapsed, stability="no_transition_observed_stability_unconfirmed",
                     states=[dict(controllerIndex=0, layerIndex=0, stateHash=1, inTransition=False)],
                     parameters=[dict(parameterName="Selector", expected=value, actual=value, matches=True)])
        if i:
            frame.update(stateIndex=0, triggerElapsedSeconds=.01)
        raw["frames"].append(frame)

    monkeypatch.setattr(domain, "core_artifact_root", lambda: tmp_path)
    monkeypatch.setattr(observation, "load_dashboard_settings", lambda _: None)
    monkeypatch.setattr(observation, "build_agent_connection_request", lambda _: {})
    monkeypatch.setattr(observation, "invoke_unity_mcp", lambda *a, **kw: raw)
    monkeypatch.setattr(observation.backend_values, "extract_tool_result_payload", lambda value: value)
    monkeypatch.setattr(observation, "resource_registry", McpResourceRegistry(tmp_path / "registry"), raising=False)
    monkeypatch.setattr(observation.unity_results, "DASHBOARD_ARTIFACTS_DIR", tmp_path / "dashboard")
    monkeypatch.setattr(observation, "to_artifact_url", lambda path, _: str(path), raising=False)
    result = observation.runtime_observation_status_sync(dict(jobId=request["jobId"], avatarPath=request["avatarPath"],
                                                              projectPath=str(tmp_path)))
    assert result["nextTaskRequest"]["arguments"]["jobId"] == tasks[1]["jobId"]
    assert result["coverageComplete"] is True and result["coverageScope"] == "current_task_only"
    assert result["settledSampleIndices"] == [1]
    assert "outfitClipping" not in result
    assert len({image["resourceUri"] for image in domain.frame_images(result["frames"])}) == 6
    assert all(frame["statesResourceUri"] for frame in result["frames"])
    from backend.unity.observation_series import review_pairs
    raw["frames"][-1]["actualElapsedSeconds"] = .9
    assert review_pairs(raw) == []
    raw["settleDelaySeconds"] = .7
    assert review_pairs(raw) == [1]
    raw["frames"][-1]["actualElapsedSeconds"] = 1.25
    raw["frames"][-1]["states"][0]["stateHash"] = 2
    assert review_pairs(raw) == []
    raw["frames"][-1]["stateIndex"] = 1
    with pytest.raises(ValueError, match="state anchor"):
        domain.validate_result(raw, request)


def test_detail_clip_truncation_does_not_discard_other_stable_pairs(tmp_path):
    from backend.unity.observation_series import review_pairs
    raw = {"runStatus": "completed", "requestedFrameCount": 4,
           "stateBatch": {"stateIndices": [0, 1]}, "truncated": True,
           "frames": [
               {"sampleIndex": -1},
               {"sampleIndex": 0, "stateIndex": 0, "triggerElapsedSeconds": 0,
                "actualElapsedSeconds": 0, "stability": "no_transition_observed_stability_unconfirmed",
                "parameters": [{"matches": True}], "states": [{"controllerIndex": 0, "layerIndex": 0,
                    "stateHash": 7, "inTransition": False,
                    "currentClips": {"clips": [], "truncated": True}}]},
               {"sampleIndex": 1, "stateIndex": 0, "triggerElapsedSeconds": 0,
                "actualElapsedSeconds": 1.1, "stability": "no_transition_observed_stability_unconfirmed",
                "parameters": [{"matches": True}], "states": [{"controllerIndex": 0, "layerIndex": 0,
                    "stateHash": 7, "inTransition": False,
                    "currentClips": {"clips": [], "truncated": True}}]},
               {"sampleIndex": 2, "stateIndex": 1, "triggerElapsedSeconds": 1.2,
                "actualElapsedSeconds": 1.2, "stability": "no_transition_observed_stability_unconfirmed",
                "parameters": [{"matches": True}], "states": [{"controllerIndex": 0, "layerIndex": 0,
                    "stateHash": 7, "inTransition": False,
                    "currentClips": {"clips": [], "truncated": True}}]},
           ]}
    assert review_pairs(raw) == [1]
