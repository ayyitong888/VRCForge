from backend.unity import build
from unittest.mock import Mock

import pytest

from backend.unity import validation
from backend.host import composition as dashboard


@pytest.mark.parametrize("available", [True, False])
def test_report_reads_sdk_once_and_keeps_panel_coverage_distinct(monkeypatch, available):
    sdk = Mock(return_value={
        "ok": True, "available": available, "exact": available,
        "authoritativeForCurrentCachedPanelAlerts": available,
        "sdkVersion": "3.10.5", "reasonCode": None if available else "sdk_panel_not_open",
        "alerts": [{"scope": "avatar", "category": "error", "severity": "blocking",
                    "blocker": True, "message": "Mesh Body must have Read/Write enabled.",
                    "target": {"hierarchyPath": "Avatar/Body"}}] if available else [],
    })
    monkeypatch.setattr(build, "read_vrchat_sdk_builder_alerts_sync", sdk)

    def source(name, callback):
        payload = callback() if name == "sdk_panel_alerts" else {"ok": True}
        return {"ok": True, "payload": payload}

    monkeypatch.setattr(validation, "_run_validation_source", source)
    result = dashboard.VALIDATION_DIAGNOSTICS.build_validation_report_sync({
        "avatarPath": "Avatar", "projectPath": "D:/Project",
        "includeReadiness": False, "includeQuest": False,
    })
    sdk.assert_called_once()
    assert result["sdkControlPanelAlertCoverage"]["status"] == ("read" if available else "unknown")
    assert result["authoritativeForSdkPanelAlerts"] is available
    assert result["gate"]["status"] == ("blocked" if available else "incomplete")
    assert result["summary"]["gateStatus"] == result["gate"]["status"]
    if available:
        finding = next(row for row in result["findings"] if "Read/Write" in row["message"])
        assert finding["severity"] == "Error"
        assert finding["detail"]["target"] == {"hierarchyPath": "Avatar/Body"}
    else:
        assert result["gate"]["checksStatus"] == "pass"
        assert "coverage is unknown" in result["gate"]["message"]


@pytest.mark.parametrize(("world_sdk", "expected_gate"), [(True, "pass"), (False, "blocked")])
@pytest.mark.parametrize("samples", [None, {}], ids=["single", "batch"])
def test_world_validation_uses_worlds_sdk_and_skips_avatar_sources(tmp_path, monkeypatch, world_sdk, expected_gate, samples):
    project = tmp_path / "World"
    (project / "Packages").mkdir(parents=True)
    (project / "Packages" / "vpm-manifest.json").write_text(
        '{"dependencies":{"com.vrchat.base":{"version":"~3.10.x"},'
        '"com.vrchat.worlds":{"version":"~3.10.x"}}}', encoding="utf-8")
    calls = []
    service = dashboard.VALIDATION_DIAGNOSTICS
    monkeypatch.setattr(service, "validation_dependency_status_sync", lambda _: {
        "ok": True, "projectConfigured": True, "projectReadable": True,
        "packages": {
            "worlds_sdk": {"installed": world_sdk, "status": "installed" if world_sdk else "missing"},
            "vrchat_sdk": {"installed": False, "status": "missing"},
            "modular_avatar": {}, "vrcfury": {},
        },
    })

    def source(name, runner):
        calls.append(name)
        payload = runner() if name == "worlds_sdk" else {"ok": True}
        return {"ok": True, "payload": payload}

    monkeypatch.setattr(validation, "_run_validation_source", source)
    with validation.bind_validation_batch(samples):
        report = service.build_validation_report_sync({"projectPath": str(project), "includeReadiness": True})
    assert report["projectType"] == "world"
    assert "avatarPath" not in report or report["avatarPath"] == ""
    assert not set(calls) & {"sdk_panel_alerts", "parameters", "menu", "fx", "wardrobe",
                             "performance_pc", "performance_quest", "avatar_items", "dependencies",
                             "animation_bindings"}
    assert "worlds_sdk" in calls
    assert report["gate"]["status"] == expected_gate
    if world_sdk:
        assert report["summary"]["failedSourceCount"] == 0
    assert not any("VRChat Avatar SDK not detected" in finding["title"] for finding in report["findings"])
    if world_sdk:
        assert any(finding["title"] == "VRChat Worlds SDK detected" for finding in report["findings"])
    else:
        assert any(finding["title"] == "VRChat Worlds SDK not detected" for finding in report["findings"])


def test_plain_unity_validation_does_not_require_either_vrchat_sdk(tmp_path, monkeypatch):
    project = tmp_path / "Unity"
    (project / "Packages").mkdir(parents=True)
    (project / "Packages" / "manifest.json").write_text('{"dependencies":{"com.unity.test-framework":"1.1.0"}}',
                                                           encoding="utf-8")
    calls = []
    monkeypatch.setattr(validation, "_run_validation_source",
                        lambda name, runner: (calls.append(name) or {"ok": True, "payload": {"ok": True}}))
    report = dashboard.VALIDATION_DIAGNOSTICS.build_validation_report_sync({"projectPath": str(project)})
    assert report["projectType"] == "unity"
    assert not set(calls) & {"dependencies", "worlds_sdk", "sdk_panel_alerts", "parameters", "menu", "fx",
                             "wardrobe", "performance_pc", "performance_quest", "avatar_items",
                             "animation_bindings"}
    assert not any("SDK not detected" in finding["title"] for finding in report["findings"])
    assert report["gate"]["status"] == "pass"
