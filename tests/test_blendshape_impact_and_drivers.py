"""Registration and scoped evidence for the Unity BlendShape readers."""

from types import SimpleNamespace

import jsonschema
import pytest

from agent_progress_evidence import accepted_receipt
from tests.test_engram_graph_and_suspicion_loop import _record
from backend.host import composition as server
from backend.tools.contracts import AgentGatewayError
from backend.unity import inspection
from external_mcp_tool_blocks import EXTERNAL_MCP_READ_TOOL_BLOCKS
from internal_tool_blocks import canonical_tool_owner
from provider_tool_phases import PHASE_BY_TOOL
from tests.test_todo_dual_gates_and_epoch import AVATAR, CHANGE, RENDERER, step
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



@pytest.mark.parametrize("tool,result", [(DRIVERS, driver_scan()), (IMPACT, impact())])
def test_diagnostic_scan_cannot_replace_a_registered_shape_read(progress, tool, result):
    from backend.tasks.progress import ProgressEvidence

    domain, owner, _ = progress
    rule = {"tool": "vrcforge_scan_blendshapes", "arguments": {"avatarPath": AVATAR}}
    domain.update("a", {**SCOPE, "completionChecks": [rule]}, ProgressEvidence())
    domain.advance(*SCOPE.values(), [{"id": "diagnosis", "tool": tool, "arguments": rule["arguments"], "result": result}])
    with pytest.raises(AgentGatewayError, match="unverified completionChecks"):
        owner.update("a", {**SCOPE, "status": "completed"})


@pytest.mark.parametrize("invalid", [
    {"fxClipDrivers": [{}]}, {"fxClipDriversTruncated": True, "nextFxClipOffset": 2000},
    {"fxClipOffset": False}, {"driverScanComplete": False}, {"renderers": [{}]},
])
def test_registered_driver_scan_requires_complete_evidence(progress, invalid):
    from backend.tasks.progress import ProgressEvidence
    domain, _, _ = progress
    domain.update("a", {**SCOPE, "completionChecks": [{"tool": DRIVERS, "result": {"avatarPath": AVATAR}}]}, ProgressEvidence())
    for ref, result in (("partial", driver_scan(**invalid)), ("complete", driver_scan())):
        domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [
            {"id": ref, "tool": DRIVERS, "arguments": {}, "result": result}])
        assert domain.find("a", SCOPE)["completionEvidence"] == ({} if ref == "partial" else {"0": ref})


def test_measured_shape_region_and_name_do_not_generate_checks(progress):
    domain, _, _ = progress
    change = {**CHANGE, "blendshapeName": "ChestFit"}
    _record(domain, step(IMPACT, "observed", impact(shape="ChestFit")))
    _record(domain, step("vrcforge_apply_blendshapes", "write", {
        "appliedAdjustments": [change], "readbackVerified": True}, write=True))
    assert not domain.find("a", SCOPE).get("harnessChecks")


def driver_page(ref, offset, count, more, *, kind="read", **fields):
    result = driver_scan(
        observationMode="edit", scenePath="Assets/Test.unity", fxClipOffset=offset,
        fxClipDrivers=[{"rendererPath": RENDERER, "blendshapeName": f"Fit{i}"} for i in range(offset, offset + count)],
        fxClipDriversTruncated=more, nextFxClipOffset=offset + count if more else None,
        driverScanComplete=not offset and not more,
    )
    args = {"avatarPath": AVATAR, "fxClipOffset": offset}
    return accepted_receipt(DRIVERS, kind, ref, args, {**result, **fields}, {"status": "ok"}, status="executed")


def test_driver_scan_advances_across_reloaded_todo_pages(progress):
    from backend.tasks.progress import ProgressEvidence
    from tests.test_todo_lean_and_readonly import _domain
    domain, _, _ = progress
    check = {"tool": DRIVERS, "arguments": {"avatarPath": AVATAR},
             "result": {"driverScanComplete": True, "fxClipDriverCount": 4007}}
    domain.update("a", {**SCOPE, "completionChecks": [check]}, ProgressEvidence())
    first = driver_page("first", 0, 2000, True)
    second = driver_page("second", 2000, 2000, True)
    last = driver_page("last", 4000, 7, False)
    for page in (first, first, last, second, second, {**first, "id": "repeat"}):
        domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [page])
        domain = _domain(domain.log_path.parent)
        assert domain.find("a", SCOPE)["completionEvidence"] == {}
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [last])
    item = domain.find("a", SCOPE)
    assert item["status"] == "completed" and item["completionEvidence"] == {"0": "last"}
    chain, = item["completionPages"]["0"]
    assert chain["receiptIds"] == ["first", "second", "last"]
    assert chain["driverScanComplete"] and chain["fxClipDriverCount"] == 4007


@pytest.mark.parametrize("changes", [
    {"unreadableDriverSources": [{"source": "FX"}]}, {"observationMode": "play"},
    {"scenePath": "Assets/Other.unity"}, {"avatarPath": "Other"}, {"clipPaths": ["Assets/Other.anim"]},
    {"blendshapeNames": ["Other"]}, {"fxClipDrivers": [{"rendererPath": "Other/mesh"}]},
    {"blendshapeNames": ["Fit", "Fit"]},
    {"fxClipOffset": 3}, {"nextFxClipOffset": 4}, {"fxClipDrivers": []}, {"fxClipDriversTruncated": 0},
    {"renderers": [{"rendererPath": RENDERER, "totalBlendshapeCount": 9}]},
])
def test_driver_page_requires_continuous_same_query(changes):
    from agent_progress_evidence import matched_checks
    check = {"tool": DRIVERS, "arguments": {}, "result": {"avatarPath": AVATAR}}
    first = driver_page("first", 0, 2, True)
    last = driver_page("last", 2, 1, False, **changes)
    for key in ("clipPaths", "blendshapeNames"):
        if key in changes:
            last["arguments"][key] = changes[key]
    assert not matched_checks([check], {}, [first, last])


@pytest.mark.parametrize("kind", ["read", "skill"])
def test_driver_scan_goal_and_registration_use_actual_row_count(progress, kind):
    from agent_progress_evidence import goal_acceptance_receipt
    from backend.tasks.progress import ProgressEvidence, ProgressTurn
    domain, _, _ = progress
    check = {"tool": DRIVERS, "arguments": {"avatarPath": AVATAR}, "result": {"driverScanComplete": True}}
    first = driver_page("first", 0, 3, True, kind=kind)
    last = driver_page("last", 3, 1, False, kind=kind)
    pages = {}
    goal = {**check, "kind": "readback", "toolEffect": "read"}
    assert not goal_acceptance_receipt(goal, last, page_coverage=pages)
    assert not goal_acceptance_receipt(goal, {**first, "result": {**first["result"], "nextFxClipOffset": 4}},
                                       page_coverage=pages)
    assert not goal_acceptance_receipt(goal, first, page_coverage=pages)
    assert not goal_acceptance_receipt(goal, {**last, "id": "first"}, page_coverage=pages)
    assert goal_acceptance_receipt(goal, last, page_coverage=pages)
    turn = ProgressTurn(SCOPE["sessionId"], SCOPE["projectRoot"], "", None, (), completion_receipts=(first,))
    token = domain.turn.set(turn)
    try:
        domain.update("a", {**SCOPE, "completionChecks": [check]}, ProgressEvidence())
    finally:
        domain.turn.reset(token)
    domain.advance(SCOPE["sessionId"], SCOPE["projectRoot"], [last])
    assert domain.find("a", SCOPE)["completionEvidence"] == {"0": "last"}
