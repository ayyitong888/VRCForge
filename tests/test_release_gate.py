from __future__ import annotations

import json
import os
import stat
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from scripts import release_gate


def test_empty_known_failure_baseline_is_valid(tmp_path: Path) -> None:
    baseline = tmp_path / "known_failures.txt"
    baseline.write_text("# Zero known failures.\n", encoding="utf-8")
    assert release_gate.read_known_failures(baseline) == set()


def test_empty_allowlist_does_not_allow_any_test_failure() -> None:
    assert release_gate.compare_failure_sets(set(), set()).ok is True
    assert release_gate.compare_failure_sets(
        {"tests/test_example.py::test_failure"}, set()
    ).ok is False


def test_known_failure_whitelist_rejects_entry_without_own_reason(tmp_path: Path) -> None:
    whitelist = tmp_path / "known_failures.txt"
    whitelist.write_text("tests/test_example.py::test_failure\n", encoding="utf-8")

    try:
        release_gate.read_known_failures(whitelist)
    except ValueError as exc:
        assert "Allow reason" in str(exc)
    else:
        raise AssertionError("an unreasoned known failure was accepted")


def test_junit_failure_reader_preserves_exact_pytest_nodeids(tmp_path: Path) -> None:
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite")
    failed = ET.SubElement(
        suite,
        "testcase",
        classname="tests.test_agent_loop_p0.AgentLoopP0Tests",
        name="test_failure[param]",
    )
    ET.SubElement(failed, "failure", message="AssertionError: 0 != 1")
    passed = ET.SubElement(
        suite,
        "testcase",
        classname="tests.test_module",
        name="test_passed",
    )
    xml_path = tmp_path / "results.xml"
    ET.ElementTree(root).write(xml_path, encoding="utf-8", xml_declaration=True)

    assert release_gate.read_pytest_failures(xml_path) == {
        "tests/test_agent_loop_p0.py::AgentLoopP0Tests::test_failure[param]"
    }
    assert passed.find("failure") is None


def test_failure_ratchet_allows_only_removals() -> None:
    expected = {"tests/test_a.py::test_a", "tests/test_b.py::test_b"}

    added = release_gate.compare_failure_sets(expected | {"tests/test_c.py::test_c"}, expected)
    removed = release_gate.compare_failure_sets({"tests/test_a.py::test_a"}, expected)
    exact = release_gate.compare_failure_sets(expected, expected)

    assert added.ok is False
    assert "tests/test_c.py::test_c" in added.output
    assert "多出來的" in added.output
    assert removed.ok is True
    assert "tests/test_b.py::test_b" in removed.output
    assert "少掉的" in removed.output
    assert exact.ok is True


def test_full_ratchet_rejects_new_ids_even_when_failures_drop(tmp_path: Path) -> None:
    def inventory(filename: str, failed: list[str]) -> Path:
        counts = {lane: {"passed": 3} for lane in release_gate.FULL_TEST_LANES}
        counts["Python"] = {"passed": 5 - len(failed), "failure": len(failed)}
        report = {"counts": counts, "nonpass": [
            {"lane": "Python", "name": name, "status": "failure"} for name in failed
        ]}
        path = tmp_path / filename
        path.write_text(json.dumps(report), encoding="utf-8")
        return path

    baseline = inventory("baseline.json", ["old one", "old two"])
    recovered = inventory("recovered.json", ["old one"])
    swapped = inventory("swapped.json", ["new failure"])
    assert release_gate.full_ratchet_step(baseline, recovered).ok
    rejected = release_gate.full_ratchet_step(baseline, swapped)
    assert not rejected.ok
    assert "new failure" in rejected.output

    partial = json.loads(recovered.read_text(encoding="utf-8"))
    partial["counts"]["Python"] = {"passed": 3, "failure": 1, "skipped": 1}
    recovered.write_text(json.dumps(partial), encoding="utf-8")
    assert "Reduced test coverage" in release_gate.full_ratchet_step(baseline, recovered).output
    partial["counts"]["JS/Edge"] = {"incomplete": 1}
    recovered.write_text(json.dumps(partial), encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete"):
        release_gate.full_ratchet_step(baseline, recovered)


def test_added_runtime_files_require_both_staging_and_unity_identity(tmp_path: Path) -> None:
    package = tmp_path / "packaging"
    package.mkdir()
    build_backend = package / "build_backend.ps1"
    runtime_manifest = package / "release_runtime_manifest.json"
    manifest = package / "unitypackage_guid_manifest.json"
    build_backend.write_text('', encoding="utf-8")
    runtime_manifest.write_text(json.dumps({
        "files": [], "trees": [],
    }), encoding="utf-8")
    manifest.write_text('{"entries": []}', encoding="utf-8")
    scene = "Assets/VRCForge/Editor/New.cs"
    (tmp_path / scene).parent.mkdir(parents=True)
    (tmp_path / scene).write_text("// fixture", encoding="utf-8")
    (tmp_path / "runtime_probe.py").write_text("# fixture", encoding="utf-8")
    additions = {scene, "runtime_probe.py", "tests/test_probe.py"}
    errors = release_gate.packaging_registration_errors(tmp_path, additions)
    assert len(errors) == 2
    assert any("runtime_probe.py" in error and "staging" in error for error in errors)
    assert any(scene in error and ".meta" in error for error in errors)

    runtime_manifest.write_text(json.dumps({
        "files": ["runtime_probe.py"],
        "trees": [],
    }), encoding="utf-8")
    guid = "a" * 32
    manifest.write_text(json.dumps({"entries": [{"path": scene, "guid": guid}]}), encoding="utf-8")
    (tmp_path / f"{scene}.meta").write_text(f"guid: {'b' * 32}\n", encoding="utf-8")
    assert len(release_gate.packaging_registration_errors(tmp_path, additions)) == 1
    (tmp_path / f"{scene}.meta").write_text(f"guid: {guid}\n", encoding="utf-8")
    assert release_gate.packaging_registration_errors(tmp_path, additions) == []
    runtime_manifest.write_text(json.dumps({"files": [], "trees": []}), encoding="utf-8")
    build_backend.write_text("    --hidden-import runtime_probe `\n", encoding="utf-8")
    assert release_gate.packaging_registration_errors(tmp_path, additions) == []


def test_new_file_of_any_type_runs_packaging_regression(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(release_gate, "added_batch_paths", lambda base: {"tests/new-fixture.json"} if base == "start" else set())

    def run(command):
        calls.append(command)
        return release_gate.StepResult(True, "passed")

    monkeypatch.setattr(release_gate, "command_step", run)
    assert release_gate.targeted_packaging_step("empty").ok
    assert calls == []
    assert release_gate.targeted_packaging_step("start").ok
    assert len(calls) == 1 and tuple(calls[0][-3:]) == release_gate.PACKAGING_TESTS


def test_release_gate_stops_immediately_after_first_failed_item(capsys) -> None:
    calls: list[str] = []

    def fail() -> release_gate.StepResult:
        calls.append("fail")
        return release_gate.StepResult(False, "raw assertion output\n")

    def must_not_run() -> release_gate.StepResult:
        calls.append("late")
        return release_gate.StepResult(True, "")

    exit_code = release_gate.execute_steps((('first', fail), ('late', must_not_run)))

    assert exit_code == 1
    assert calls == ["fail"]
    output = capsys.readouterr().out
    assert "raw assertion output" in output
    assert "FAIL: first" in output
    assert "late" not in calls


def test_packaging_scope_excludes_gate_and_test_infrastructure() -> None:
    assert release_gate._is_production_python_module("runtime_queue_port.py") is True
    assert release_gate._is_production_python_module("vrcforge/domain/port.py") is True
    assert release_gate._is_production_python_module("scripts/release_gate.py") is False
    assert release_gate._is_production_python_module("tests/test_release_gate.py") is False


def test_smoke_environment_redirects_every_writable_runtime_root(tmp_path: Path) -> None:
    environment = release_gate._smoke_environment(tmp_path)

    assert Path(environment["LOCALAPPDATA"]).is_relative_to(tmp_path)
    assert Path(environment["VRCFORGE_USER_DATA_DIR"]).is_relative_to(tmp_path)
    assert Path(environment["VRCFORGE_CONFIG_DIR"]).is_relative_to(tmp_path)
    assert Path(environment["VRCFORGE_CONFIG_PATH"]).is_relative_to(tmp_path)
    assert Path(environment["VRCFORGE_LOG_DIR"]).is_relative_to(tmp_path)
    assert Path(environment["VRCFORGE_ARTIFACTS_DIR"]).is_relative_to(tmp_path)
    assert Path(environment["VRCFORGE_SETTINGS_PATH"]).is_relative_to(tmp_path)


def test_tier_two_is_tier_one_followed_by_three_release_checks() -> None:
    tier_one_names = [name for name, _action in release_gate.tier_one_steps()]
    tier_two_names = [name for name, _action in release_gate.tier_two_steps()]

    assert tier_two_names[: len(tier_one_names)] == tier_one_names
    assert tier_two_names[len(tier_one_names) :] == [
        "Unity full compile (isolated project)",
        "Tauri full build (isolated source and target)",
        "isolated backend health and ordered-route smoke",
    ]


@pytest.mark.parametrize("mode", [("--targeted",), ("--tier", "1")])
def test_backend_guardrails_run_even_without_added_files(mode, monkeypatch) -> None:
    commands = []

    def record(command):
        commands.append(command)
        return release_gate.StepResult(True, "")

    monkeypatch.setattr(release_gate, "command_step", record)
    monkeypatch.setattr(release_gate, "added_batch_paths", lambda base: set())
    # Stop Tier 1 at the full-suite boundary after its always-on checks.
    monkeypatch.setattr(release_gate, "full_pytest_step", lambda: release_gate.StepResult(False, ""))
    result = release_gate.main([*mode, "--base-ref", "batch-base"])
    assert result == (0 if mode == ("--targeted",) else 1)
    expected = [["packaging/check_backend_growth.py", "--check", "--base-ref", "batch-base"]]
    if mode == ("--targeted",):
        expected.append(["-m", "pytest", "-q", "tests/test_backend_architecture_guardrails.py"])
    assert [command[1:] for command in commands] == expected


def test_cleanup_directory_retries_windows_readonly_files(tmp_path: Path) -> None:
    root = tmp_path / "cleanup"
    root.mkdir()
    locked = root / "readonly-object"
    locked.write_bytes(b"fixture")
    os.chmod(locked, stat.S_IREAD)

    assert release_gate.cleanup_directory(root) == ""
    assert not root.exists()


def test_unity_compile_gate_rejects_clean_exit_without_compiled_core(tmp_path, monkeypatch):
    template = tmp_path / "template"
    (template / "Packages").mkdir(parents=True)
    (template / "ProjectSettings").mkdir()
    monkeypatch.setattr(release_gate, "_find_unity_editor", lambda: tmp_path / "Unity.exe")
    monkeypatch.setattr(release_gate, "_find_unity_template_project", lambda: template)

    def run_unity(command, **_):
        project = Path(command[command.index("-projectPath") + 1])
        output = project / "Library" / "ScriptAssemblies"
        output.mkdir(parents=True)
        (output / "VRCForge.Setup.Editor.dll").write_bytes(b"setup")
        if compile_core:
            (output / "VRCForge.Editor.dll").write_bytes(b"core")
        return release_gate.CommandResult(0, "Exiting batchmode successfully now!")

    monkeypatch.setattr(release_gate, "run_command", run_unity)
    compile_core = False
    missing = release_gate.unity_compile_step()
    assert not missing.ok
    assert "VRCForge.Editor.dll" in missing.output

    compile_core = True
    assert release_gate.unity_compile_step().ok
