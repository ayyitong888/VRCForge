from types import SimpleNamespace

import pytest
from jsonschema import Draft202012Validator

from backend.unity import build, job_status, observation
from tool_effect import ToolEffect
from unity_mcp_core_client import is_readonly_job_poll
from unity_mcp_core_auth import UnityMcpCoreConnectionError
from unity_mcp_tool_contract import is_direct_read_call
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS

PROJECT = "D:/Test"
SCENE = {"projectPath": PROJECT, "scenePath": "Assets/Room.unity"}
REQUEST = {**SCENE, "clientCount": 2}
JOB = {"projectPath": PROJECT, "buildTool": "vrc_build_test_world", "jobId": "a" * 32}
LANE = {"lane": "app_build_test_poll"}


@pytest.fixture
def host(monkeypatch):
    calls = []
    monkeypatch.setattr(build.UnityMcpCoreClient, "__init__", lambda *a, **k: None)
    settings = SimpleNamespace(unity_project_path=PROJECT)

    def invoke(settings, name, args, **kwargs):
        calls.append((name, args, kwargs))
        return SimpleNamespace(payload={**JOB, "status": "building"})

    for module in (build, observation):
        monkeypatch.setattr(module, "load_dashboard_settings", lambda _: settings, raising=False)
        monkeypatch.setattr(module, "invoke_unity_mcp", invoke)
    return calls


def test_world_approved_plan_and_poll_scope(host):
    schema = Draft202012Validator(EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_build_test_world"])
    assert schema.is_valid(REQUEST)
    assert not schema.is_valid({**REQUEST, "upload": True})
    for bad in [0, 9, -1, True, 1.5, "2"]:
        assert not schema.is_valid({**REQUEST, "clientCount": bad})
        with pytest.raises(ValueError):
            build.build_test_world_execution_plan({**REQUEST, "clientCount": bad})
    assert build.build_test_world_execution_plan(REQUEST) == [(build.WORLD_BUILD, REQUEST)]
    build.build_test_world_sync(REQUEST)
    assert host == [(build.WORLD_BUILD, REQUEST, {})]
    assert not is_direct_read_call(build.WORLD_BUILD, REQUEST)
    assert not is_readonly_job_poll(build.WORLD_BUILD, JOB, LANE)
    assert is_readonly_job_poll(build.WORLD_BUILD, {"jobId": JOB["jobId"]}, LANE)
    reader = SimpleNamespace(name=build.BUILD_TEST_STATUS_TOOL, polling=True, effective_effect=ToolEffect.READ)
    writer = job_status.AsyncJobWriter(build.build_test_world_sync, reader, build.WORLD_BUILD)
    receipt = writer.status_receipt(JOB, PROJECT, "s")
    assert receipt["arguments"] == JOB
    avatar = {"projectPath": PROJECT, "jobId": JOB["jobId"]}
    assert job_status.job_status_identity("s", reader.name, JOB) != job_status.job_status_identity("s", reader.name, avatar)


@pytest.mark.parametrize("signal", ["disconnect", "timed_out", "unavailable", "completed"])
def test_world_completion_reconnect_and_stop(host, monkeypatch, signal):
    result = {**JOB, "status": "failed", "sdkEnded": True, "error": "SDK failure"}

    def request(self, method, params, **kwargs):
        assert method == "server/wait-build-test" and params == {"jobId": JOB["jobId"]}
        if signal == "disconnect":
            raise UnityMcpCoreConnectionError("lost")
        return {"status": signal, "result": result}

    monkeypatch.setattr(build.UnityMcpCoreClient, "_request", request)
    payload = build.wait_build_test_status_sync(JOB)
    if signal == "completed":
        assert payload == result and host == []
    else:
        assert host == [(build.WORLD_BUILD, {"jobId": JOB["jobId"]}, {"execution_context": LANE})]
        assert payload["status"] == "building"


@pytest.mark.parametrize("wrong", [{"projectPath": "D:/Other"}, {"buildTool": build.AVATAR_BUILD}, {"jobId": "b" * 32}])
def test_world_rejects_crossed_completion(host, monkeypatch, wrong):
    monkeypatch.setattr(build.UnityMcpCoreClient, "_request", lambda *a, **k: {
        "status": "completed", "result": {**JOB, **wrong}})
    with pytest.raises(RuntimeError):
        build.wait_build_test_status_sync(JOB)


def test_world_reads_and_builder_selection(host):
    for name in ("vrcforge_build_test_readiness", "vrcforge_read_vrchat_sdk_builder_alerts"):
        validator = Draft202012Validator(UNITY_READ_TOOL_INPUT_SCHEMAS[name])
        assert validator.is_valid(SCENE)
        assert validator.is_valid({"projectPath": PROJECT, "avatarPath": "Avatar"})
        assert not validator.is_valid({**SCENE, "avatarPath": "Avatar"})
    build.read_vrchat_sdk_builder_alerts_sync(SCENE)
    assert host[0][0] == "vrc_world_build_readiness"
    for command in ("vrc_get_clientsim_state", "vrc_get_world_runtime_state"):
        assert is_direct_read_call(command, {})
        observation.world_observation_sync({**SCENE, "objectPath": "Room/Lamp", "fields": ["level"]}, command)
        assert host[-1][0] == command and host[-1][1]["fields"] == ["level"]


def test_world_sdk_job_stop_restore_and_retained_result(tmp_path):
    from pathlib import Path
    import subprocess

    root = Path(__file__).resolve().parents[1]
    core = root / "Assets/VRCForge/Core/MCP"
    files = [core / f"{name}.cs" for name in ("VRCForgeToolResult", "VRCForgeCommandAttribute", "VRCForgeInputAttribute")]
    files += [root / "Assets/VRCForge/Editor/World/WorldBuilderReadiness.cs",
              root / "Assets/VRCForge/Editor/World/WorldBuildTestTool.cs", root / "tests/fixtures/unity/WorldBuildReplay.cs"]
    sources = "".join(f'<Compile Include="{path}" />' for path in files)
    (tmp_path / "Replay.csproj").write_text(f"""<Project Sdk="Microsoft.NET.Sdk">
        <PropertyGroup><TargetFramework>net8.0</TargetFramework><OutputType>Exe</OutputType><DefineConstants>UDON</DefineConstants></PropertyGroup>
        <ItemGroup>{sources}<Reference Include="Newtonsoft.Json">
        <HintPath>$(MSBuildSDKsPath)/../Newtonsoft.Json.dll</HintPath></Reference></ItemGroup></Project>""", encoding="utf8")
    subprocess.run(["dotnet", "run", "--project", "Replay.csproj"], cwd=tmp_path, check=True, timeout=90)
