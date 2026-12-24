import json

import pytest

from package_install_workflow_service import PackageDetectionPorts, PackageDetectionService
from unity_dependency_preflight import build_unity_dependency_preflight_report, validation_project_type


@pytest.mark.parametrize(("metadata", "expected"), [
    ("vpm-manifest.json", "world"),
    ("manifest.json", "avatar"),
    ("packages-lock.json", "world"),
])
def test_validation_project_type_reads_vpm_and_upm_package_metadata(tmp_path, metadata, expected):
    packages = tmp_path / "Packages"
    packages.mkdir()
    package_id = "com.vrchat.worlds" if expected == "world" else "com.vrchat.avatars"
    value = ({"locked": {package_id: "3.10.7"}} if metadata == "vpm-manifest.json"
             else {"dependencies": {package_id: {"version": "3.10.7"}}})
    (packages / metadata).write_text(json.dumps(value), encoding="utf-8")
    assert validation_project_type(tmp_path) == expected


def test_validation_project_type_detects_sdk_package_directory_without_manifest(tmp_path):
    packages = tmp_path / "Packages"
    packages.mkdir()
    (packages / "com.vrchat.worlds").mkdir()
    assert validation_project_type(tmp_path) == "world"


def test_validation_project_type_classifies_plain_unity_manifest(tmp_path):
    packages = tmp_path / "Packages"
    packages.mkdir()
    (packages / "manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
    assert validation_project_type(tmp_path) == "unity"


def test_validation_project_type_ignores_non_object_manifest(tmp_path):
    packages = tmp_path / "Packages"
    packages.mkdir()
    (packages / "vpm-manifest.json").write_text("[]", encoding="utf-8")
    assert validation_project_type(tmp_path) == "unknown"


def test_sdk_template_reports_pending_until_unity_resolves_its_dependency(tmp_path):
    packages = tmp_path / "Packages"
    for name in ("com.vrchat.avatars", "com.vrchat.base"):
        package = packages / name
        package.mkdir(parents=True)
        dependencies = {"com.unity.nuget.newtonsoft-json": "3.2.1"} if name == "com.vrchat.base" else {}
        (package / "package.json").write_text(json.dumps({"name": name, "version": "3.10.6", "dependencies": dependencies}))
    (packages / "manifest.json").write_text('{"dependencies":{}}')
    detector = PackageDetectionService(PackageDetectionPorts(
        path_exists=lambda path: path.exists(), read_utf8_sig_text=lambda path: path.read_text(encoding="utf-8-sig"),
    ))
    before = build_unity_dependency_preflight_report(tmp_path, detect_package=detector.detect)
    assert before["status"] == "pending" and before["ready"] is None
    assert before["blockerCode"] == "" and before["missing"] == [] and before["pending"] == ["newtonsoft"]
    assert before["checks"]["vrchatSdk"]["status"] == "installed"
    assert before["checks"]["newtonsoft"]["title"] == "Newtonsoft JSON"
    (packages / "packages-lock.json").write_text('{"dependencies":{"com.unity.nuget.newtonsoft-json":{"version":"3.2.1","depth":1}}}')
    after = build_unity_dependency_preflight_report(tmp_path, detect_package=detector.detect)
    assert after["ready"] is True and after["pending"] == []


@pytest.mark.parametrize("package_id,key", [
    ("com.vrchat.avatars", "vrchatSdk"),
    ("com.vrchat.base", "vrchatSdk"),
    ("com.unity.nuget.newtonsoft-json", "newtonsoft"),
])
def test_unreadable_required_package_remains_unknown_with_actual_file_error(tmp_path, package_id, key):
    packages = tmp_path / "Packages"
    broken = packages / package_id / "package.json"
    broken.parent.mkdir(parents=True)
    broken.write_text("{broken", encoding="utf-8")
    dependencies = {name: "1.0.0" for name in (
        "com.vrchat.avatars", "com.vrchat.base", "com.unity.nuget.newtonsoft-json"
    ) if name != package_id}
    (packages / "manifest.json").write_text(json.dumps({"dependencies": dependencies}), encoding="utf-8")
    detector = PackageDetectionService(PackageDetectionPorts(
        path_exists=lambda path: path.exists(),
        read_utf8_sig_text=lambda path: path.read_text(encoding="utf-8-sig"),
    ))
    result = build_unity_dependency_preflight_report(tmp_path, detect_package=detector.detect)
    assert result["ready"] is None
    assert result["status"] == "unknown"
    assert result["missing"] == []
    assert result["blockerCode"] == ""
    assert result["checks"][key]["installed"] is None
    assert result["checks"][key]["readErrors"][0]["path"] == str(broken)
    assert result["checks"][key]["readErrors"][0]["error"]


@pytest.mark.parametrize("present", [True, False])
def test_readable_package_facts_keep_installed_and_missing_semantics(tmp_path, present):
    packages = tmp_path / "Packages"
    packages.mkdir()
    dependencies = {name: "1.0.0" for name in (
        "com.vrchat.avatars", "com.vrchat.base", "com.unity.nuget.newtonsoft-json"
    )} if present else {}
    (packages / "packages-lock.json").write_text(json.dumps({
        "dependencies": {name: {"version": version} for name, version in dependencies.items()}
    }), encoding="utf-8")
    detector = PackageDetectionService(PackageDetectionPorts(
        path_exists=lambda path: path.exists(),
        read_utf8_sig_text=lambda path: path.read_text(encoding="utf-8-sig"),
    ))
    result = build_unity_dependency_preflight_report(tmp_path, detect_package=detector.detect)
    assert result["ready"] is True
    assert result["status"] == "ok"
    assert result["unknown"] == []
    assert result["missing"] == []
    assert ("vrchat_sdk" in result["optionalMissing"]) is not present


def test_worlds_embedded_integrations_without_avatar_or_json(tmp_path):
    packages = tmp_path / "Packages"
    for name in ("com.vrchat.base", "com.vrchat.worlds"):
        path = packages / name
        path.mkdir(parents=True)
        (path / "package.json").write_text(json.dumps({"name": name, "version": "3.10.7"}))
    (packages / "packages-lock.json").write_text('{"dependencies":{}}')
    for name in ("UdonSharp/Runtime/UdonSharp.Runtime.asmdef", "ClientSim/Runtime/VRC.ClientSim.asmdef"):
        path = packages / "com.vrchat.worlds/Integrations" / name
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    detector = PackageDetectionService(PackageDetectionPorts(
        path_exists=lambda path: path.exists(), read_utf8_sig_text=lambda path: path.read_text()))
    result = build_unity_dependency_preflight_report(tmp_path, detect_package=detector.detect)
    assert result["ready"] and not result["blockerCode"]
    assert all(result["checks"][key]["installed"] for key in ("base", "worlds", "udonSharp", "clientSim"))
    assert result["checks"]["vrchatSdk"]["installed"] is False
