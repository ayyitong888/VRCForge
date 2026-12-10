"""Registration and scoped evidence for the Unity BlendShape readers."""

from types import SimpleNamespace

import jsonschema
import pytest

from agent_progress_evidence import accepted_receipt
from backend.agent.todo_gate_hooks import attach_write_checks
from backend.host import composition as server
from backend.tools.contracts import AgentGatewayError
from backend.unity import inspection
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS
from internal_tool_blocks import canonical_tool_owner
from provider_tool_phases import PHASE_BY_TOOL
from tests.test_todo_dual_gates_and_epoch import AVATAR, CHANGE, RENDERER, apply, attach, attempt, step
from tests.test_todo_dual_gates_and_epoch import progress as progress
from tests.test_todo_lean_and_readonly import SCOPE
from tests.test_unity_mcp_core_client import (
    FakeCore, TRANSPORT_SCHEMA, _discovery_result, _read_line, _tool_entry, _write_descriptor, _write_line,
)
from tests.test_unity_mcp_core_client import core_files as core_files
from unity_mcp_core_client import UnityMcpCoreClient, UnityMcpCoreError
from unity_mcp_tool_contract import (
    BLENDSHAPE_FACT_TOOL_NAMES, CORE_UPDATE_REQUIRED_CAUSE, EXPECTED_TOOL_NAMES, PLANNING_TOOL_NAMES,
    TOOL_CONTRACT_VERSION, is_direct_read_call,
)
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS


DRIVERS = "vrcforge_scan_blendshape_drivers"
IMPACT = "vrcforge_inspect_blendshape_impact"
KIND = "sibling_and_driver_check"


@pytest.mark.parametrize("exposure_layer", ["planning", "execution"])
@pytest.mark.parametrize("revision", ["198", TOOL_CONTRACT_VERSION])
def test_catalogue_requires_the_current_blendshape_revision(core_files, revision, exposure_layer):
    project, descriptor_path, descriptor = core_files
    names = PLANNING_TOOL_NAMES if exposure_layer == "planning" else EXPECTED_TOOL_NAMES

    def handler(connection, seen):
        discovery = _read_line(connection)
        seen.append(discovery)
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": discovery["message"]["id"],
            "result": _discovery_result(discovery, tool_contract_version=revision),
        }})
        if revision == "198":
            with pytest.raises(RuntimeError, match="connection closed"):
                _read_line(connection)
            return
        request = _read_line(connection)["message"]
        seen.append(request)
        assert request["method"] == "tools/list" and request["params"]["exposureLayer"] == exposure_layer
        _write_line(connection, {"schema": TRANSPORT_SCHEMA, "message": {
            "jsonrpc": "2.0", "id": request["id"],
            "result": {"resultType": "complete", "tools": [_tool_entry(name) for name in sorted(names)]},
        }})

    core = FakeCore(handler)
    _write_descriptor(descriptor_path, descriptor, core.port)
    try:
        client = UnityMcpCoreClient(project)
        if revision == "198":
            with pytest.raises(UnityMcpCoreError) as exc:
                client.list_tools(exposure_layer=exposure_layer)
            assert exc.value.cause_code == CORE_UPDATE_REQUIRED_CAUSE
            assert exc.value.request_sent is False
            assert exc.value.details["toolContractVersion"] == "198"
        else:
            discovered = {tool["name"] for tool in client.list_tools(exposure_layer=exposure_layer)}
            assert discovered == names
            assert BLENDSHAPE_FACT_TOOL_NAMES <= discovered
    finally:
        core.close()


@pytest.mark.parametrize("tool,core,options", [
    (DRIVERS, "vrc_scan_blendshape_drivers", {"rendererPaths": [RENDERER], "clipPaths": ["Assets/Motion.anim"], "fxClipOffset": 3}),
    (IMPACT, "vrc_inspect_blendshape_impact", {"blendshapeNames": ["Fit"], "offset": 1, "limit": 2}),
])
def test_registered_reader_uses_exact_core_contract(monkeypatch, tool, core, options):
    definition = server.AGENT_GATEWAY._tools[tool]
    arguments = {"projectPath": "D:/UnityFixture", "avatarPath": AVATAR, **options}
    schema = UNITY_READ_TOOL_INPUT_SCHEMAS[tool]
    jsonschema.validate(arguments, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**arguments, "apply": True}, schema)
    assert not definition.write
    assert all(label in definition.description for label in ("When to use", "When NOT to use", "Negative example"))
    assert tool in EXTERNAL_MCP_READ_TOOL_BLOCKS["avatar"]
    assert canonical_tool_owner("avatar", tool) == "avatar_structure/mesh_shape_data"
    assert PHASE_BY_TOOL[tool] == PHASE_BY_TOOL["vrcforge_scan_blendshapes"]
    assert core in EXPECTED_TOOL_NAMES and is_direct_read_call(core, options)

    calls = []
    monkeypatch.setattr(inspection, "load_dashboard_settings", lambda request: request)

    def read(settings, name, params, *, preserve_tool_error):
        calls.append((settings.project_path, name, params, preserve_tool_error))
        return SimpleNamespace(payload={"structuredContent": {"success": True, "data": {"ok": True, "avatarPath": AVATAR}}})

    monkeypatch.setattr(inspection, "invoke_unity_mcp", read)
    assert definition.handler(arguments) == {"avatarPath": AVATAR, "ok": True}
    assert calls == [(arguments["projectPath"], core, {"avatarPath": AVATAR, **options}, True)]


@pytest.mark.parametrize("core", ["vrc_inspect_blendshape_impact", "vrc_scan_blendshape_drivers"])
@pytest.mark.parametrize("payload", [{}, {"avatarPath": AVATAR}, {"ok": "true"}])
def test_fact_reader_requires_a_boolean_outcome(monkeypatch, core, payload):
    monkeypatch.setattr(inspection, "load_dashboard_settings", lambda request: request)
    monkeypatch.setattr(inspection, "invoke_unity_mcp", lambda *args, **kwargs: SimpleNamespace(
        payload={"structuredContent": {"success": True, "data": payload}}))
    receipt = inspection.read_blendshape_facts_sync(core, {"projectPath": "D:/UnityFixture", "avatarPath": AVATAR})
    assert receipt["ok"] is False and receipt["errorCode"] == "blendshape_fact_receipt_incomplete"


def impact(*, renderer=RENDERER, shape="Fit", region="forearm_left", complete=True):
    return {"analyses": [{"rendererPath": renderer, "shapeName": shape,
                          "affectedRegions": [{"region": region, "vertexCount": 42}]}],
            "rendererCoverage": [{"rendererPath": renderer, "activeSiblingsComplete": complete}]}


def driver_scan(**changes):
    return {"ok": True, "avatarPath": AVATAR,
            "renderers": [{"rendererPath": RENDERER, "totalBlendshapeCount": 4}],
            "staticNonZero": [], "fxClipDrivers": [], "maShapeChangers": [], "maBlendshapeSyncs": [],
            "aaoMeshRemovers": [], "blendshapeNames": [], "clipPaths": [], "fxClipOffset": 0,
            "fxClipDriversTruncated": False, "nextFxClipOffset": None, "driverScanComplete": True,
            "unreadableDriverSources": [], **changes}


@pytest.mark.parametrize("tool,result", [
    (DRIVERS, driver_scan()),
    (IMPACT, impact()),
])
def test_new_readers_satisfy_the_exact_post_write_diagnosis(progress, tool, result):
    domain, owner, _ = progress
    attach(domain, KIND)
    scan = step(tool, "scoped-diagnosis", result)
    with pytest.raises(AgentGatewayError, match=KIND):
        attempt(domain, owner, [scan, apply()])
    done = attempt(domain, owner, [apply(), step(tool, "scoped-diagnosis", result)])
    assert done["harnessChecks"][0]["evidenceRef"] == "scoped-diagnosis"


@pytest.mark.parametrize("tool,result", [
    (DRIVERS, driver_scan(blendshapeNames=["Fit"])),
    (DRIVERS, driver_scan(fxClipOffset=2000)),
    (IMPACT, impact(renderer="Avatar/OtherMesh")),
    (IMPACT, impact(shape="Sibling")),
    (IMPACT, impact(complete=False)),
])
def test_selective_or_wrong_mesh_receipt_does_not_complete_diagnosis(progress, tool, result):
    domain, owner, _ = progress
    attach(domain, KIND)
    with pytest.raises(AgentGatewayError, match=KIND):
        attempt(domain, owner, [apply(), step(tool, "insufficient", result)])


@pytest.mark.parametrize("field", ["fxClipDrivers", "maShapeChangers", "maBlendshapeSyncs", "aaoMeshRemovers",
                                   "fxClipOffset", "fxClipDriversTruncated", "nextFxClipOffset", "driverScanComplete"])
def test_missing_driver_evidence_keeps_harness_check_open(progress, field):
    domain, owner, _ = progress
    attach(domain, KIND)
    receipt = driver_scan()
    del receipt[field]
    with pytest.raises(AgentGatewayError, match=KIND):
        attempt(domain, owner, [apply(), step(DRIVERS, "missing-evidence", receipt)])


@pytest.mark.parametrize("invalid", [
    {"renderers": [{"rendererPath": RENDERER, "totalBlendshapeCount": "4"}]},
    {"fxClipDrivers": [{}]},
    {"fxClipOffset": False},
    {"fxClipDriversTruncated": True, "nextFxClipOffset": 2000},
    {"driverScanComplete": False, "unreadableDriverSources": [{"source": "MA", "field": "Value"}]},
])
def test_invalid_or_partial_driver_evidence_keeps_harness_check_open(progress, invalid):
    domain, owner, _ = progress
    attach(domain, KIND)
    with pytest.raises(AgentGatewayError, match=KIND):
        attempt(domain, owner, [apply(), step(DRIVERS, "partial-evidence", driver_scan(**invalid))])


def test_measured_shape_region_overrides_name_when_attaching_checks(progress):
    domain, _, _ = progress
    change = {**CHANGE, "blendshapeName": "ChestFit"}
    write = accepted_receipt("vrcforge_apply_blendshapes", "write", "write", {},
                             {"avatarPath": AVATAR, "appliedAdjustments": [change]}, {"status": "done"}, status="applied")
    matching = step(IMPACT, "observed", impact(shape="ChestFit"))
    unrelated = step(IMPACT, "other", impact(shape="ChestFit", region="chest"))
    unrelated["result"]["avatarPath"] = "DifferentAvatar"
    attach_write_checks(domain, SCOPE["sessionId"], SCOPE["projectRoot"], write, [matching, unrelated])
    checks = domain.find("a", SCOPE)["harnessChecks"]
    assert {check["region"] for check in checks} == {"forearm_left"}
