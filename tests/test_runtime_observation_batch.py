"""The same approved observation owns all requested states, views and geometry."""
from pathlib import Path

import pytest

import runtime_observation as observation
from test_runtime_observation import args, complete_receipt


def batch_args():
    values = args()
    view = {key: values[key] for key in ("cameraPosition", "targetPosition", "upVector", "fieldOfView")}
    view["cameraPosition"] = {"x": 3, "y": 1, "z": 0}
    return {**values, "frameCount": 2, "parameterSteps": [{"timeSeconds": 0, "parameterName": "Test", "value": 0}],
            "stateBatch": {"additionalViews": [view], "regions": [
                {"gameObjectPath": "Root/Avatar/Mesh", "componentIndex": 0, "boneRegion": "hand_left"}]}}


@pytest.mark.parametrize("count", [None, 9])
def test_batch_is_exposed_prepared_and_claimed_in_one_write(tmp_path, count):
    from backend.host import composition
    from jsonschema import Draft202012Validator

    gateway = composition.AGENT_GATEWAY
    name = "vrcforge_start_runtime_observation"
    schema = next(tool["inputSchema"] for tool in gateway.build_external_mcp_tools("execution", ["*"])
                  if tool["name"] == name)
    values = batch_args()
    values["projectPath"] = str(tmp_path)
    values.pop("frameCount")
    if count is not None:
        values["frameCount"] = count
    Draft202012Validator(schema).validate(values)
    prepared = observation.prepare_request(values, tmp_path)
    assert prepared["stateBatch"] == values["stateBatch"]
    [(command, claimed)] = gateway._write_handlers[name].approved_execution_plan_builder(prepared)
    assert command == "vrc_start_runtime_observation"
    assert claimed["stateBatch"] == values["stateBatch"]
    assert claimed["frameCount"] == prepared["frameCount"] == 2
    values.pop("stateBatch")
    values.pop("frameCount", None)
    assert not Draft202012Validator(schema).is_valid(values)
    with pytest.raises(ValueError, match="frameCount"):
        observation.prepare_request(values, tmp_path)


def test_batch_budget_counts_all_views_including_baseline(tmp_path):
    values = batch_args()
    values["stateBatch"]["additionalViews"] *= 11
    with pytest.raises(ValueError):
        observation.prepare_request(values, tmp_path)


def test_batch_publication_reads_each_png_once_and_rejects_missing_or_changed_views(tmp_path, monkeypatch):
    from backend.unity import observation as route
    from mcp_resource_registry import McpResourceRegistry
    from PIL import Image
    import hashlib
    import runtime_frame_resources

    request, receipt = complete_receipt(tmp_path)
    batch = {"additionalViews": batch_args()["stateBatch"]["additionalViews"]}
    request["stateBatch"] = receipt["stateBatch"] = batch
    receipt.update(width=128, height=128, restoration=[dict(parameterName="Test", restored=True, initialValue=0, actualValue=0)])
    request["parameterSteps"] = receipt["parameterSteps"] = batch_args()["parameterSteps"]
    receipt["stepReceipts"] = [dict(parameterName="Test", timeSeconds=0, actualElapsedSeconds=.25, unityFrame=2,
                                    requestedValue=0, beforeValue=1, afterValue=0, status="applied")]
    root = Path(request["outputDirectory"])
    for i, frame in enumerate(receipt["frames"]):
        frame["parameters"] = [dict(parameterName="Test", actual=i % 2, expected=i % 2)]
        frame["additionalViews"] = [{}]
        for j, picture in enumerate((frame, frame["additionalViews"][0])):
            path = root / f"{2*i+j:03d}.png"
            Image.new("RGB", (128, 128), (i, j, 30)).save(path)
            picture.update(imagePath=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest(), viewIndex=j)
    read = runtime_frame_resources._checked_bytes
    calls = []
    def checked(data):
        calls.append(data["fileIndex"])
        return read(data)
    monkeypatch.setattr(runtime_frame_resources, "_checked_bytes", checked)
    monkeypatch.setattr(observation, "core_artifact_root", lambda: tmp_path)
    monkeypatch.setattr(route, "load_dashboard_settings", lambda _: None)
    monkeypatch.setattr(route, "build_agent_connection_request", lambda _: {})
    monkeypatch.setattr(route, "invoke_unity_mcp", lambda *a, **kw: receipt)
    monkeypatch.setattr(route.backend_values, "extract_tool_result_payload", lambda value: value)
    monkeypatch.setattr(route, "resource_registry", McpResourceRegistry(tmp_path / "registry"), raising=False)
    monkeypatch.setattr(route.unity_results, "DASHBOARD_ARTIFACTS_DIR", tmp_path / "dashboard")
    monkeypatch.setattr(route, "to_artifact_url", lambda path, _: str(path), raising=False)
    result = route.runtime_observation_status_raw(request)
    assert calls == list(range(6))
    pictures = list(observation.frame_images(result["frames"]))
    assert len({image["resourceUri"] for image in pictures}) == 6
    path.write_bytes((root / "000.png").read_bytes())
    with pytest.raises(ValueError, match="drifted"):
        route.resource_registry.read(pictures[-1]["resourceUri"])
    receipt["frames"][-1]["additionalViews"].clear()
    with pytest.raises(ValueError, match="view coverage"):
        observation.validate_result(receipt, request)


@pytest.mark.parametrize("acknowledged", [True, False])
def test_active_turn_stop_uses_the_owning_project_after_acknowledgement(tmp_path, monkeypatch, acknowledged):
    from backend.unity import build
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    owner = dict(session_id="session", turn_id="turn", client_turn_id="client")
    assert gateway.runtime_sessions.begin_turn(**owner)
    gateway.runtime_runs.append(dict(event="runtime_turn_started", status="running", projectRoot=str(tmp_path),
                                     sessionId="session", turnId="turn", clientTurnId="client"))
    assert gateway.runtime_sessions.admit_core_dispatch(**owner, write=True, settlement_read=False)
    calls, cleanup = [], []
    from types import SimpleNamespace
    monkeypatch.setattr(build, "UnityMcpCoreClient", lambda root, **_: SimpleNamespace(
        stop_build_test=lambda **ids: calls.append((root, ids)) or acknowledged))
    result = gateway.turns.cancellation.try_signal_owned_stop(owner, defer_cleanup=lambda fn, event: cleanup.append((fn, event)))
    assert result["dispatchStopped"] and not calls
    [(fn, event)] = cleanup
    fn(event)
    assert calls == [(str(tmp_path), owner)]
    event, = gateway.runtime_runs.read_events(session_id="session", limit=1, contains="unityStopAcknowledged")
    assert event["unityStopRequested"] and event["unityStopAcknowledged"] is acknowledged
    assert "restoration" not in event
