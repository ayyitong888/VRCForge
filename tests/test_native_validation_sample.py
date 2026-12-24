"""One native response may inspect the same avatar from multiple validation views."""
from collections import Counter
from dataclasses import replace
from functools import partial

from backend.host import composition
from backend.unity import validation
from optimization_service import OPTIMIZATION_TOOL_BY_EXTERNAL
from tests.test_native_multi_call_admission import _receipt
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


def test_validation_and_optimization_share_one_sample_per_native_read_group(tmp_path, monkeypatch):
    scope = {"avatarPath": "Avatar", "projectPath": str(tmp_path)}
    report = "unity_run_validation_report"
    texture = "unity_optimization_texture_vram_audit"
    mesh = "unity_optimization_mesh_triangle_audit"
    first = _receipt(call("report", report, scope), call("texture", texture, scope), call("mesh", mesh, scope),
                     call("other", report, {**scope, "avatarPath": "Other"}))
    gateway, model, _ = setup_gateway(tmp_path, [first, call("again", texture, scope), finish])
    mesh_scans = []
    mesh_ports = replace(
        composition.OPTIMIZATION._ports,
        scan_mesh_triangles=lambda params: mesh_scans.append(params) or {
            "ok": True, "summary": {"rendererCount": 0, "triangleCount": 0}, "rows": [],
            "paging": {"total": 0, "offset": 0, "returned": 0, "remaining": 0, "nextOffset": None, "hasMore": False},
        },
    )
    monkeypatch.setattr(composition.OPTIMIZATION, "_ports", mesh_ports)
    # Use production capabilities and parameter contracts for all three tools.
    gateway.turns.runtime_planner._catalog = composition.create_runtime_planner_catalog()
    diagnostics = composition.VALIDATION_DIAGNOSTICS
    reports = []

    def observed(args):
        result = diagnostics.build_validation_report_sync(args)
        reports.append(result)
        return result

    gateway.register_tool("vrcforge_run_validation_report", "Inspect the avatar.", "read/debug", observed, write=False)
    gateway.runtime_sessions.load_internal_tool_block("native-session", "diagnostics_build/validation_performance")
    for name in ("optimization.texture-vram-audit", "optimization.mesh.triangle-audit"):
        definition = OPTIMIZATION_TOOL_BY_EXTERNAL[name]
        gateway.register_tool(definition["gatewayName"], definition["description"], definition["category"],
                              partial(composition.OPTIMIZATION.build_tool, name), write=False)
    gateway.runtime_sessions.load_internal_tool_block("native-session", "appearance/textures_visual_properties")
    gateway.runtime_sessions.load_internal_tool_block("native-session", "avatar_structure/mesh_shape_data")

    counts = Counter()

    def sample(name, read):
        counts[name] += 1
        return {"ok": True, "payload": {"ok": True, "available": False, "sample": counts[name]}}

    monkeypatch.setattr(validation, "_run_validation_source", sample)
    result = run(gateway, tmp_path, maxAgenticTurns=3)
    assert result["plan"]["nextStep"] == "done"
    assert [m["tool_call_id"] for m in model.requests[-1]["messages"] if m["role"] == "tool"] == [
        "report", "texture", "mesh", "other", "again",
    ]
    assert [report["avatarPath"] for report in reports] == ["Avatar", "Other"]
    assert "payload" not in reports[0]["sources"]["materials"]
    assert len(mesh_scans) == 1
    assert mesh_scans[0]["avatarPath"] == "Avatar"
    assert counts["compile"] == counts["performance_quest"] == 2
    assert counts["materials"] == 3

    # Unrelated calls, including an explicit retry, are fresh observations.
    for n in (3, 4):
        fresh = diagnostics.build_validation_report_sync({**scope, "includeSources": True})
        assert fresh["sources"]["compile"]["payload"]["sample"] == n
