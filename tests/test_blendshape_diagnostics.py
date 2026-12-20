"""Tests for BlendShape anti-blindspot diagnostics, nonZeroOnly queries, and fact cache."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import jsonschema
import pytest

from avatar_tuning_workflow_service import AvatarTuningPreparedService, AvatarTuningUndoStore
from backend.host import composition as server
from backend.unity import blendshape_diagnostics as diag, tuning
from test_avatar_tuning_state_service import _stores
from avatar_tuning_workflow_service import AvatarTuningLiveContext, AvatarTuningPreparedPorts
from threading import Lock
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS

TOOL = "vrcforge_scan_blendshapes"
PREVIEW_TOOL = "vrcforge_preview_blendshape_apply"
AVATAR = "Scene/HeroAvatar"


def _make_export(renderers: list[dict]) -> dict:
    return {
        "generatedAtUtc": "2026-12-09T00:00:00Z",
        "summary": {
            "avatarCount": 1,
            "rendererCount": len(renderers),
            "blendshapeCount": sum(len(r["blendshapes"]) for r in renderers),
        },
        "avatars": [{"avatarPath": AVATAR, "avatarName": "HeroAvatar", "renderers": renderers}],
    }


def _renderer(name: str, shapes: list[tuple[str, float]]) -> dict:
    return {
        "rendererPath": f"{AVATAR}/{name}",
        "rendererName": name,
        "meshName": f"{name}Mesh",
        "blendshapes": [
            {"name": shape, "index": idx, "currentWeight": float(weight), "normalizedWeight": float(weight) / 100.0}
            for idx, (shape, weight) in enumerate(shapes)
        ],
    }


@pytest.fixture
def scan_fixture(monkeypatch):
    renderers = [
        _renderer("BodyMesh", [
            ("(Wear bra)Chest_Wide", 100.0),
            ("(Wear bra)Chest_Full", 0.0),
            ("Shrink_Outer_on", 100.0),
            ("Option_Glasses_on", 100.0),
            ("NeutralKey", 0.0),
        ]),
        _renderer("DressMesh", [("Chest_Wide", 100.0), ("Chest_Full", 0.0), ("Skirt_set", 100.0)]),
        _renderer("FaceMesh", [("Smile", 25.0), ("Blink", 0.0)]),
    ]
    export = _make_export(renderers)
    calls = {"exports": 0}
    selected = SimpleNamespace(avatar_name="HeroAvatar", avatar_path=AVATAR, scene_name="Main", renderer_count=3, blendshape_count=10)

    def load_export(_settings, _request):
        calls["exports"] += 1
        return export, "unit-test", False

    monkeypatch.setattr(tuning, "load_dashboard_settings", lambda req: SimpleNamespace(unity_project_path="D:/FakeProject"))
    monkeypatch.setattr(tuning.unity_results, "load_dashboard_export_payload", load_export)
    monkeypatch.setattr(tuning, "resolve_avatar_selection", lambda payload, avatar: selected)
    monkeypatch.setattr(tuning, "remember_loaded_avatar", lambda *args: None)

    def invoke(**params):
        jsonschema.validate(params, UNITY_READ_TOOL_INPUT_SCHEMAS[TOOL])
        return server.AGENT_GATEWAY._tools[TOOL].handler(params)

    return invoke, export, calls


def test_filtered_scan_reports_active_siblings_without_pairing_names_or_exporting_twice(scan_fixture):
    invoke, _export, calls = scan_fixture
    result = invoke(avatarPath=AVATAR, scope="all", blendshapeNames=["(Wear bra)Chest_Full", "Chest_Full"])

    assert calls["exports"] == 1
    assert [(r["rendererName"], r["blendshapeName"]) for r in result["blendshapes"]] == [
        ("BodyMesh", "(Wear bra)Chest_Full"),
        ("DressMesh", "Chest_Full"),
    ]
    other_by_renderer = {entry["rendererPath"]: entry for entry in result["otherActiveBlendshapes"]}
    assert set(other_by_renderer) == {f"{AVATAR}/BodyMesh", f"{AVATAR}/DressMesh"}
    assert {s["name"]: s["currentWeight"] for s in other_by_renderer[f"{AVATAR}/BodyMesh"]["blendshapes"]} == {
        "(Wear bra)Chest_Wide": 100.0,
        "Shrink_Outer_on": 100.0,
        "Option_Glasses_on": 100.0,
    }
    assert {s["name"]: s["currentWeight"] for s in other_by_renderer[f"{AVATAR}/DressMesh"]["blendshapes"]} == {
        "Chest_Wide": 100.0,
        "Skirt_set": 100.0,
    }
    assert "siblingActiveWarnings" not in result

    no_match = invoke(avatarPath=AVATAR, scope="all", blendshapeNames=["NonExistent"])
    assert no_match["matchStatus"] == "no_matches"
    assert no_match["otherActiveBlendshapes"] == []


def test_filtered_renderer_scan_with_face_scope_still_surfaces_active_non_face_shapes(scan_fixture):
    invoke, _export, _calls = scan_fixture
    result = invoke(avatarPath=AVATAR, scope="face", rendererPaths=[f"{AVATAR}/BodyMesh"])
    assert result["blendshapes"] == []
    assert len(result["otherActiveBlendshapes"]) == 1
    assert result["otherActiveBlendshapes"][0]["otherNonZeroCount"] == 3


def test_non_zero_only_groups_by_renderer_and_collapses_when_above_limit(monkeypatch):
    small_export = _make_export([
        _renderer("BodyMesh", [("ShapeA", 50.0), ("ShapeZero", 0.0), ("ShapeB", -1e-7)]),
        _renderer("EmptyMesh", [("ZeroOnly", 0.0)]),
    ])
    selected = SimpleNamespace(avatar_name="HeroAvatar", avatar_path=AVATAR, scene_name="Main", renderer_count=2, blendshape_count=4)
    monkeypatch.setattr(tuning, "load_dashboard_settings", lambda req: SimpleNamespace(unity_project_path="D:/FakeProject"))
    monkeypatch.setattr(tuning.unity_results, "load_dashboard_export_payload", lambda *_: (small_export, "unit-test", False))
    monkeypatch.setattr(tuning, "resolve_avatar_selection", lambda payload, avatar: selected)
    monkeypatch.setattr(tuning, "remember_loaded_avatar", lambda *args: None)

    result = server.AGENT_GATEWAY._tools[TOOL].handler({
        "avatarPath": AVATAR, "nonZeroOnly": True, "scope": "face_static", "blendshapeNames": ["ShapeA"],
    })
    assert result["filterScope"] == "all"
    assert result["nonZeroOnly"] is True
    assert result["nonZeroTotalCount"] == 2
    assert result["nonZeroRendererCount"] == 1
    assert result["collapsedToCountsOnly"] is False
    assert result["staticScopeNotice"] == diag.STATIC_SCOPE_NOTICE
    assert diag.STATIC_SCOPE_NOTICE in result["filterNote"]
    assert result["nonZeroByRenderer"] == [{
        "rendererPath": f"{AVATAR}/BodyMesh",
        "nonZeroCount": 2,
        "totalBlendshapeCount": 3,
        "nonZeroBlendshapes": [{"name": "ShapeA", "currentWeight": 50.0}, {"name": "ShapeB", "currentWeight": -1e-7}],
    }]
    assert result["summary"] == {"avatarCount": 1, "rendererCount": 1, "blendshapeCount": 2}

    large_shapes = [(f"Active_{i}", float((i % 90) + 1)) for i in range(65)]
    large_export = _make_export([_renderer("DenseMesh", large_shapes), _renderer("SmallMesh", [("Trim", 20.0)])])
    monkeypatch.setattr(tuning.unity_results, "load_dashboard_export_payload", lambda *_: (large_export, "unit-test", False))

    collapsed = server.AGENT_GATEWAY._tools[TOOL].handler({"avatarPath": AVATAR, "nonZeroOnly": True})
    assert collapsed["collapsedToCountsOnly"] is True
    assert collapsed["nonZeroTotalCount"] == 66
    assert collapsed["blendshapes"] == []
    assert collapsed["avatars"][0]["renderers"] == []
    assert all("nonZeroBlendshapes" not in entry for entry in collapsed["nonZeroByRenderer"])
    assert collapsed["nextRequest"]["arguments"]["rendererPaths"][0] == f"{AVATAR}/DenseMesh"

    expanded = server.AGENT_GATEWAY._tools[TOOL].handler({
        "avatarPath": AVATAR, "nonZeroOnly": True, "rendererPaths": [f"{AVATAR}/DenseMesh"],
    })
    assert expanded["collapsedToCountsOnly"] is False
    assert len(expanded["blendshapes"]) == 65
    assert len(expanded["nonZeroByRenderer"][0]["nonZeroBlendshapes"]) == 65

    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"nonZeroOnly": "yes"}, UNITY_READ_TOOL_INPUT_SCHEMAS[TOOL])


def test_preview_and_supervised_apply_report_co_active_weights_without_auto_zeroing(monkeypatch, tmp_path: Path):
    export = _make_export([
        _renderer("BodyMesh", [("(Wear bra)Chest_Wide", 100.0), ("(Wear bra)Chest_Full", 0.0), ("Shrink_Outer_on", 100.0)]),
        _renderer("DressMesh", [("Chest_Wide", 100.0), ("Chest_Full", 0.0)]),
    ])
    selected = SimpleNamespace(avatar_name="HeroAvatar", avatar_path=AVATAR, scene_name="Main", renderer_count=2, blendshape_count=5)
    monkeypatch.setattr(tuning, "load_dashboard_settings", lambda req: SimpleNamespace(unity_project_path=str(tmp_path)))
    monkeypatch.setattr(tuning.unity_results, "load_dashboard_export_payload", lambda _s, req, **kwargs: (export, "unit-test", bool(getattr(req, "mock_execute", False))))
    monkeypatch.setattr(tuning, "resolve_avatar_selection", lambda payload, avatar: selected)
    monkeypatch.setattr(tuning, "remember_loaded_avatar", lambda *args: None)

    adjustments = [
        {"renderer_path": f"{AVATAR}/BodyMesh", "blendshape_name": "(Wear bra)Chest_Full", "target_weight": 100.0},
        {"renderer_path": f"{AVATAR}/DressMesh", "blendshape_name": "Chest_Full", "target_weight": 100.0},
    ]
    preview = server.AGENT_GATEWAY._tools[PREVIEW_TOOL].handler({
        "projectPath": str(tmp_path), "avatarPath": AVATAR, "adjustments": adjustments,
    })
    assert len(preview["coActiveNonZeroOnTouchedRenderers"]) == 2
    assert "coActiveOverlapWarnings" not in preview
    assert preview["adjustmentCount"] == 2
    assert export["avatars"][0]["renderers"][0]["blendshapes"][0]["currentWeight"] == 100.0

    # Prepared supervised apply path (AvatarTuningPreparedService)
    stores, _logs = _stores(tmp_path)
    undo = AvatarTuningUndoStore({}, Lock())
    allowed = tuning.build_allowed_blendshape_index(export, AVATAR)
    prepared_service = AvatarTuningPreparedService(
        stores=stores, undo=undo,
        ports=AvatarTuningPreparedPorts(
            parse_manual_arguments=lambda args: dict(args),
            parse_mock_execute=lambda args: False,
            make_prepare_error=lambda detail, code: RuntimeError(detail),
            resolve_write_settings=lambda args: SimpleNamespace(unity_project_path=str(tmp_path)),
            resolve_live_context=lambda args, hint: AvatarTuningLiveContext(
                settings=SimpleNamespace(), avatar_name="HeroAvatar", avatar_path=AVATAR,
                allowed_targets=allowed, locked_blendshapes=[], using_mock_execute=False,
            ),
            invoke_unity=lambda *_args: {"status": "ok"},
            serialize_result=lambda r: r,
            serialize_avatar=lambda ctx: {"avatarPath": ctx.avatar_path, "avatarName": ctx.avatar_name},
            verify_live_changes=lambda _ctx, changes: [{**c, "verified": True, "verificationStatus": "verified"} for c in changes],
            remember_avatar=lambda *_args: None,
            prepare_face_state=lambda *_: None,
            face_adjustments_from_plan=lambda *_: ({}, []),
            render_face_summary=lambda *_: "",
            save_face_artifacts=lambda *_: {},
            save_face_history=lambda *_: {},
        ),
    )
    prepared, prep_preview = prepared_service.prepare_manual_apply({"avatar": AVATAR, "adjustments": adjustments}, None)
    assert len(prep_preview["coActiveNonZeroOnTouchedRenderers"]) == 2
    receipt = prepared_service.execute_manual_apply(prepared)
    assert len(receipt["appliedAdjustments"]) == 2
    assert len(receipt["coActiveNonZeroOnTouchedRenderers"]) == 2
    assert receipt["coActiveNonZeroOnTouchedRenderers"] == preview["coActiveNonZeroOnTouchedRenderers"]

    # Manual mock-execute preview adapter also surfaces co-active diagnostics and updates cache
    from dashboard_api_models import ManualBlendshapeApplyRequest
    manual_result = tuning._preview_manual_blendshapes_adapter(ManualBlendshapeApplyRequest(
        avatar=AVATAR, projectPath=str(tmp_path), source_mode="unity_live_export", mock_execute=True,
        adjustments=[{"renderer_path": f"{AVATAR}/BodyMesh", "blendshape_name": "(Wear bra)Chest_Full", "target_weight": 80.0}],
    ))
    assert manual_result["ok"] is True
    siblings = manual_result["coActiveNonZeroOnTouchedRenderers"][0]["blendshapes"]
    assert {row["name"] for row in siblings} == {"(Wear bra)Chest_Wide", "Shrink_Outer_on"}


def test_exact_query_counts_sorted_companions_only_on_resolved_matches(scan_fixture):
    invoke, export, calls = scan_fixture
    body = _renderer("Body", [("Target", 0), ("negative", -1), ("tie1", 10), ("tie2", 10),
                              ("higher", 20), ("zero", 0)] + [(f"minus{i}", -i) for i in range(2, 7)])
    dress = _renderer("Dress", [("Target", -3), ("DressOnly", 7)])
    body["blendshapes"][2:4] = reversed(body["blendshapes"][2:4])
    export["avatars"][0]["renderers"] = [body, dress]

    def read(name):
        return invoke(avatarPath=AVATAR, scope="all", rendererPaths=[body["rendererPath"], dress["rendererPath"]],
                      blendshapeNames=[name])

    result = read("Target")
    assert [row["currentWeight"] for row in result["blendshapes"]] == [0, -3]
    first, second = result["otherActiveBlendshapes"]
    assert [row["name"] for row in first["blendshapes"]] == [
        "higher", "tie1", "tie2", "negative", "minus2", "minus3", "minus4", "minus5"]
    assert first["otherNonZeroCount"] == 9 and first["omittedCount"] == 1
    assert second["blendshapes"] == [{"name": "DressOnly", "currentWeight": 7}]
    assert read("Absent")["otherActiveBlendshapes"] == []
    dress["rendererPath"] = body["rendererPath"]
    duplicate = invoke(avatarPath=AVATAR, scope="all", blendshapeNames=["Target"])
    assert duplicate["otherActiveBlendshapes"] == [{"rendererPath": body["rendererPath"], "status": "unknown"}]
    assert calls["exports"] == 3
