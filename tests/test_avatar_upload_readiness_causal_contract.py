from __future__ import annotations

import pytest

from backend.common import values as backend_values
from backend.unity import build
from backend.host import composition
from agent_tool_result_contract import normalize_agent_tool_result


def test_readiness_reports_only_measured_thumbnail_bytes(tmp_path):
    from pathlib import Path
    from test_curve_fx_authoring_runtime_contract import method
    from test_fx_authoritative_state_preview import compile_probe

    source = (Path(__file__).parents[1] / "Assets/VRCForge/Editor/Avatar/VrchatBuildTestTool.cs").read_text("utf8")
    program = """using System; using Newtonsoft.Json.Linq;
class VRCAvatarDescriptor {}
class Probe {
""" + method(source, "internal sealed class Readiness") + """
    static void Main() {
        var kept = new Readiness { ThumbnailMode = "keep" }.ToPayload();
        var replaced = new Readiness { ThumbnailMode = "replace", ThumbnailSizeBytes = 123 }.ToPayload();
        if (kept["thumbnail"]["sizeBytes"].Type != JTokenType.Null ||
            (long)replaced["thumbnail"]["sizeBytes"] != 123 || (bool)replaced["mutationStarted"])
            throw new Exception("Incorrect thumbnail measurement");
        Console.WriteLine("PASS thumbnail measurement");
    }
}"""
    compile_probe(tmp_path, program, 1)


def readiness_payload(
    *,
    ready: bool,
    blockers: list[str],
    builder_available: bool = True,
) -> dict[str, object]:
    return {
        "ok": True,
        "schema": "vrcforge.vrchat_avatar_upload_readiness.v1",
        "ready": ready,
        "sdkUserId": "" if blockers else "usr_owner",
        "canPublishAvatars": not blockers,
        "platform": "StandaloneWindows64",
        "requestedPlatforms": ["StandaloneWindows64"],
        "builderAvailable": builder_available,
        "builderBuildState": "Idle" if builder_available else "",
        "builderUploadState": "Idle" if builder_available else "",
        "blockingReasons": blockers,
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
    }


def test_upload_schema_binds_account_and_pipeline_without_aggregate_digest() -> None:
    from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS

    schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_build_and_upload_avatar"]
    assert "readinessDigest" not in schema["required"] and "readinessDigest" not in schema["properties"]
    keys = {"expectedSdkUserId": "usr_owner", "expectedCurrentPipelineId": "avtr_original"}
    assert keys.keys() <= set(schema["required"])
    from pathlib import Path
    core = (Path(__file__).resolve().parents[1] / "Assets/VRCForge/Editor/Avatar/VrchatBuildTestTool.cs").read_text(encoding="utf8")
    assert "The upload thumbnail changed after readiness was inspected." not in core
    assert 'RequireExact(raw, "expectedSdkUserId"' in core and 'RequireExactAllowEmpty(raw, "expectedCurrentPipelineId"' in core
    assert build._avatar_upload_core_request(keys) == keys
    assert "SDK user" in build._with_avatar_upload_readiness_cause(
        readiness_payload(ready=True, blockers=[]))["nextAction"]


def test_blocked_readiness_gives_agents_exact_causes_and_recovery() -> None:
    blockers = [
        "Unity Play Mode must be stopped before upload.",
        "The VRChat SDK has no authenticated current user.",
    ]
    raw = build._with_avatar_upload_readiness_cause(
        readiness_payload(ready=False, blockers=blockers),
        request={"platforms": ["StandaloneWindows64"]},
    )
    outcome = normalize_agent_tool_result(
        raw,
        fallback_summary="Avatar upload readiness inspected.",
        write=False,
    )

    assert outcome["status"] == "ok"
    assert "success" not in outcome
    assert outcome["ready"] is False
    assert outcome["blockingReasons"] == blockers
    assert outcome["failureLayer"] == "vrchat_sdk_upload_readiness"
    assert outcome["failureCause"]["reasons"] == blockers
    assert outcome["rootCause"]["blockingReasons"] == blockers
    assert [item["cause"] for item in outcome["causeChain"]] == blockers
    assert outcome["observed"]["playModeStopped"] is False
    assert outcome["observed"]["sdkUserAuthenticated"] is False
    assert outcome["expected"]["ready"] is True
    assert outcome["expected"]["blockingReasons"] == []
    assert outcome["delta"]["blockingReasonCount"] == 2
    assert outcome["recovery"]["required"] is False
    assert raw["observed"]["sdkUserAuthenticated"] is False
    assert outcome["nextAction"] == [
        "Stop Unity Play Mode, then rerun upload readiness.",
        "Authenticate the intended avatar owner in the VRChat SDK, then rerun upload readiness.",
    ]


def test_ready_result_keeps_success_facts_without_inventing_failure() -> None:
    raw = build._with_avatar_upload_readiness_cause(
        readiness_payload(ready=True, blockers=[]),
        request={"platforms": ["StandaloneWindows64"]},
    )
    outcome = normalize_agent_tool_result(
        raw,
        fallback_summary="Avatar upload readiness inspected.",
        write=False,
    )

    assert outcome["status"] == "ok"
    assert "success" not in outcome
    assert outcome["ready"] is True
    assert "blockingReasons" not in outcome
    assert "failureCause" not in outcome
    assert "rootCause" not in outcome
    assert outcome["observed"]["ready"] is True
    assert outcome["delta"]["blockingReasonCount"] == 0
    assert "SDK user" in raw["nextAction"] and "pipeline ID" in raw["nextAction"]


def test_platform_mismatch_preserves_original_request_and_exact_delta() -> None:
    blocker = "The requested platform must equal Unity's current active build target."
    raw = build._with_avatar_upload_readiness_cause(
        readiness_payload(ready=False, blockers=[blocker]),
        request={"platforms": ["Android"]},
    )

    assert raw["observed"]["activePlatform"] == "StandaloneWindows64"
    assert raw["observed"]["requestedPlatforms"] == ["Android"]
    assert raw["observed"]["platformRequestMatchesActiveTarget"] is False
    assert raw["expected"]["requestedPlatforms"] == ["StandaloneWindows64"]
    assert raw["expected"]["platformRequestMatchesActiveTarget"] is True
    assert raw["delta"]["platformRequestMismatch"] is True
    assert raw["delta"]["actualRequestedPlatforms"] == ["Android"]
    assert raw["delta"]["expectedRequestedPlatforms"] == ["StandaloneWindows64"]
    assert raw["nextAction"] == [
        "Set platforms to the active Unity build target (StandaloneWindows64), then rerun upload readiness."
    ]


def test_builder_can_be_unavailable_without_contradicting_ready_result() -> None:
    raw = build._with_avatar_upload_readiness_cause(
        readiness_payload(ready=True, blockers=[], builder_available=False),
        request={"platforms": ["StandaloneWindows64"]},
    )
    outcome = normalize_agent_tool_result(
        raw,
        fallback_summary="Avatar upload readiness inspected.",
        write=False,
    )

    assert outcome["status"] == "ok"
    assert "success" not in outcome
    assert outcome["ready"] is True
    assert outcome["observed"]["builderAvailable"] is False
    assert outcome["observed"]["builderBuildState"] == ""
    assert "builderAvailable" not in outcome["expected"]
    assert "builderBuildState" not in outcome["expected"]
    assert "builderUploadState" not in outcome["expected"]
    assert outcome["delta"]["blockingReasonCount"] == 0


def test_sync_uses_original_request_platforms_instead_of_core_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blocker = "The requested platform must equal Unity's current active build target."
    core_payload = readiness_payload(ready=False, blockers=[blocker])
    assert core_payload["requestedPlatforms"] == ["StandaloneWindows64"]

    monkeypatch.setattr(build, "build_agent_connection_request", lambda params: {})
    monkeypatch.setattr(build, "load_dashboard_settings", lambda request: object())
    monkeypatch.setattr(
        build,
        "invoke_unity_mcp",
        lambda settings, tool_name, request: core_payload,
    )
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda payload: payload)

    result = composition.AGENT_GATEWAY._tools["vrcforge_avatar_upload_readiness"].handler(
        {"platforms": ["Android"]}
    )

    assert result["observed"]["requestedPlatforms"] == ["Android"]
    assert result["observed"]["activePlatform"] == "StandaloneWindows64"
    assert result["delta"]["actualRequestedPlatforms"] == ["Android"]
    assert result["delta"]["expectedRequestedPlatforms"] == ["StandaloneWindows64"]
