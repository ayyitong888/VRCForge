from __future__ import annotations

import json
import io
from pathlib import Path
import sys
import tarfile
import zipfile
from typing import Any

import pytest


from backend.tools.contracts import AgentGatewayError, AgentWriteHandler
from backend.workspace.package_progress import PackageProgress, PackageTransfers, installer_diagnostics
from bounded_process import BoundedProcessResult, run_bounded_process
from package_install_workflow_service import (
    PackageDetectionPorts,
    PackageDetectionService,
    PackageInstallApprovedWriteHandler,
    PackageInstallWorkflowPorts,
    PackageInstallWorkflowService,
    PackageManagerDiscoveryPorts,
    PackageManagerDiscoveryService,
    VpmPackageInstallExecutionPorts,
    VpmPackageInstallExecutor,
    VpmPackageInstallPreparationPorts,
    VpmPackageInstallPreparer,
    select_sealed_vpm_version,
)
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    prepared_call,
    prepared_evidence,
)


def _process_result(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
    *,
    stdout_truncated: bool = False,
    stderr_truncated: bool = False,
) -> BoundedProcessResult:
    return BoundedProcessResult(
        returncode,
        stdout,
        stderr,
        stdout_truncated,
        stderr_truncated,
    )


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "Packages" / "manifest.json").write_text(
        '{"dependencies":{}}',
        encoding="utf-8",
    )
    return project


def _set_installed_package(project: Path, package_id: str, version: str) -> None:
    package = project / "Packages" / package_id
    package.mkdir()
    (package / "package.json").write_text(
        json.dumps({"name": package_id, "version": version}),
        encoding="utf-8",
    )


def _set_assets_package(
    project: Path, package_id: str, version: str, *, archive: Path | None = None
) -> Path:
    package_root = project / "Assets" / package_id
    package_root.mkdir(parents=True)
    (package_root / "package.json").write_text(
        json.dumps({"name": package_id, "version": version}),
        encoding="utf-8",
    )
    (package_root / "package.json.meta").write_text(
        "fileFormatVersion: 2\n", encoding="utf-8"
    )
    if archive is not None:
        relative = "Editor/Legacy.cs"
        (package_root / relative).parent.mkdir(parents=True)
        (package_root / relative).write_bytes(b"legacy")
        with tarfile.open(archive, "w:gz") as bundle:
            package_json = (package_root / "package.json").read_bytes()
            entries = (
                ("package-json/pathname", f"Assets/{package_id}/package.json".encode()),
                ("package-json/asset", package_json),
                ("package-json/asset.meta", b"fileFormatVersion: 2\n"),
                ("package/pathname", f"Assets/{package_id}/{relative}".encode()),
                ("package/asset", b"legacy"),
                ("package/asset.meta", b"fileFormatVersion: 2\n"),
            )
            for name, data in entries:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                bundle.addfile(member, io.BytesIO(data))
    return package_root


def _detection() -> PackageDetectionService:
    return PackageDetectionService(
        PackageDetectionPorts(
            path_exists=lambda path: path.exists(),
            read_utf8_sig_text=lambda path: path.read_text(encoding="utf-8-sig"),
        )
    )


def _workflow(
    project: Path,
    manager: dict[str, Any],
    detection: PackageDetectionService,
    **overrides,
) -> PackageInstallWorkflowService:
    return PackageInstallWorkflowService(
        PackageInstallWorkflowPorts(
            selected_project_path=lambda: str(project),
            locate_managers=lambda: [manager],
            detect_package=detection.detect,
            addon_frameworks={},
            optimizer_dependencies=[],
            summarize_debug=lambda value: value,
            read_compile_errors=lambda _params: {"ok": True, "errors": []},
            redact_support=lambda value: value,
            create_apply_request=lambda params, **_kwargs: params,
            **overrides,
        )
    )


def _preparer(
    project: Path,
    cli: Path,
    detection: PackageDetectionService,
    probe_calls: list[tuple[list[str], dict[str, Any]]],
    *,
    versions: list[Any] | None = None,
    turn_context=dict,
) -> VpmPackageInstallPreparer:
    manager = {
        "name": "vrc-get",
        "path": str(cli),
        "kind": "managed-cli",
        "source": "vrcforge-managed",
        "supportsCommandInstall": True,
        "supportsUiHandoff": False,
    }
    workflow = _workflow(project, manager, detection)

    def run_probe(argv: list[str], **kwargs: Any) -> BoundedProcessResult:
        probe_calls.append((list(argv), dict(kwargs)))
        if argv[-1] == "--version":
            return _process_result(stdout="1.9.1\n")
        return _process_result(
            stdout=json.dumps(
                {
                    "versions": versions
                    if versions is not None
                    else [{"version": "1.2.3"}]
                }
            )
        )

    return VpmPackageInstallPreparer(
        VpmPackageInstallPreparationPorts(
            resolve_project_path=lambda params: str(
                params.get("projectPath") or project
            ),
            locate_managers=lambda: [manager],
            select_strategy=workflow.select_strategy,
            detect_package=detection.detect,
            process_environment=lambda: {
                "SystemRoot": "C:/Windows",
                "HTTPS_PROXY": "http://proxy.invalid",
                "UNRELATED_SECRET": "must-not-be-inherited",
            },
            run_probe_process=run_probe,
            turn_context=turn_context,
            creationflags=64,
        )
    )


def test_manager_discovery_preserves_priority_shape_and_never_starts_a_process(
    tmp_path: Path,
) -> None:
    managed = tmp_path / "managed" / "vrc-get.exe"
    managed.parent.mkdir()
    managed.write_bytes(b"managed")
    local_app_data = tmp_path / "LocalAppData"
    vcc = (
        local_app_data
        / "Programs"
        / "VRChat Creator Companion"
        / "CreatorCompanion.exe"
    )
    vcc.parent.mkdir(parents=True)
    vcc.write_bytes(b"vcc")
    path_vpm = tmp_path / "PATH" / "vpm.exe"
    path_vpm.parent.mkdir()
    path_vpm.write_bytes(b"vpm")
    environment = {
        "VRCFORGE_VRC_GET_PATH": str(managed),
        "LOCALAPPDATA": str(local_app_data),
        "ProgramFiles": str(tmp_path / "ProgramFiles"),
        "ProgramFiles(x86)": str(tmp_path / "ProgramFilesX86"),
    }
    discovery = PackageManagerDiscoveryService(
        PackageManagerDiscoveryPorts(
            get_environment_value=lambda key: environment.get(key, ""),
            find_executable=lambda name: str(path_vpm) if name == "vpm" else None,
            is_file=lambda path: path.is_file(),
        )
    )

    managers = discovery.locate()

    assert [(item["name"], item["kind"]) for item in managers] == [
        ("vrc-get", "managed-cli"),
        ("vpm", "cli"),
        ("vcc", "app"),
    ]
    assert managers[0]["source"] == "vrcforge-managed"
    assert managers[0]["supportsCommandInstall"] is True
    assert managers[1]["name"] == "vpm"
    assert managers[1]["supportsCommandInstall"] is False
    assert managers[-1]["supportsUiHandoff"] is True
    assert all("\\" not in item["path"] for item in managers)


def test_package_detection_keeps_embedded_vpm_upm_precedence(tmp_path: Path) -> None:
    project = _project(tmp_path)
    detection = _detection()
    package_id = "com.example.package"
    upm = project / "Packages" / "manifest.json"
    upm.write_text(
        json.dumps({"dependencies": {package_id: "1.0.0"}}),
        encoding="utf-8",
    )
    vpm = project / "Packages" / "vpm-manifest.json"
    vpm.write_text(
        json.dumps(
            {
                "dependencies": {package_id: "2.0.0"},
                "locked": {package_id: {"version": "2.1.0"}},
            }
        ),
        encoding="utf-8",
    )

    locked = detection.detect(project, [package_id])
    assert locked["installed"] is False and locked["resolution"] == "restore_required"
    assert locked["lockedVersion"] == "2.1.0" and locked["source"] == "vpm"

    embedded = project / "Packages" / "My embedded package" / "package.json"
    embedded.parent.mkdir()
    embedded.write_text(json.dumps({"name": package_id, "version": "3.0.0"}), encoding="utf-8")
    assert detection.detect(project, [package_id])["source"] == "embedded"
    assert detection.detect(project, [package_id])["version"] == "3.0.0"
    assert detection.detect(None, [package_id])["warning"].startswith(
        "No Unity project selected"
    )


def test_preparer_freezes_version_argv_identity_and_bounded_probe_policy(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    probe_calls: list[tuple[list[str], dict[str, Any]]] = []
    preparer = _preparer(project, cli, detection, probe_calls)

    prepared, preview = preparer.prepare(
        {"projectPath": str(project), "packageId": "com.example.package"},
        None,
    )
    tool_name, call = prepared_call(prepared)
    evidence = prepared_evidence(prepared)

    assert tool_name == "external.vpm.install"
    assert call["argv"][-2:] == ["com.example.package", "1.2.3"]
    assert call["timeoutSeconds"] == 300
    assert prepared["packageVersion"] == "1.2.3"
    assert evidence["packageVersion"] == "1.2.3"
    assert preview["processPolicy"] == {
        "scope": "one synchronous child owned by this approved request",
        "timeoutSeconds": 300,
        "maxOutputBytesPerStream": 4194304,
        "shell": False,
        "projectOnly": True,
        "authentication": "CLI existing local user configuration only",
    }
    assert [call[0][1:] for call in probe_calls] == [
        ["--version"],
        ["info", "package", "--no-update", "--json-format", "1", "com.example.package"],
    ]
    for _argv, kwargs in probe_calls:
        assert kwargs["max_output_bytes"] == 4194304
        assert kwargs["creationflags"] == 64
        assert kwargs["env"]["PATH"] == str(cli.parent.resolve())
        assert "UNRELATED_SECRET" not in kwargs["env"]


def test_curated_gesture_manager_uses_the_default_source_without_a_repo_argument(tmp_path: Path) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    manager = {"name": "vrc-get", "path": str(cli), "supportsCommandInstall": True}
    package_id = "vrchat.blackstartx.gesture-manager"
    plan = _workflow(project, manager, detection).plan_install({"packageId": package_id})
    assert plan["canCreateInstallRequest"] and plan["repository"] == ""
    assert plan["defaultRepositories"][0]["id"] == "com.vrchat.repos.curated"
    calls = []
    preparer = _preparer(project, cli, detection, calls, versions=[
        {"version": "3.9.9", "is_yanked": False},
        {"version": "4.0.0", "is_yanked": True},
    ])
    prepared, _ = preparer.prepare({"projectPath": str(project), "packageId": package_id}, None)
    assert prepared_call(prepared)[1]["argv"][-2:] == [package_id, "3.9.9"]
    assert prepared_evidence(prepared)["repository"] == ""


def test_locked_package_without_files_restores_only_this_exact_version(tmp_path: Path) -> None:
    project = _project(tmp_path)
    name = "com.example.package"
    (project / "Packages/vpm-manifest.json").write_text(json.dumps({"locked": {name: {"version": "1.2.3"}}}))
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detector = _detection()
    preparer = _preparer(project, cli, detector, [], versions=[{"version": "1.2.3"}, {"version": "2.0.0"}])
    prepared, preview = preparer.prepare({"projectPath": str(project), "packageId": name}, None)
    assert preview["compatibilityAction"] == "restore_locked"
    assert preview["packageVersion"] == "1.2.3"
    assert prepared_call(prepared)[1]["argv"][1:] == ["reinstall", "-p", str(project), "-y", name]

    _set_installed_package(project, name, "1.1.0")
    state = detector.detect(project, [name])
    assert state["resolution"] == "version_mismatch" and state["lockedVersion"] == "1.2.3"
    with pytest.raises(AgentGatewayError, match="versions differ"):
        preparer.prepare({"projectPath": str(project), "packageId": name}, None)


def test_preparer_rejects_reserved_repository_and_unavailable_prerelease(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(
        project,
        cli,
        detection,
        [],
        versions=[{"version": "1.2.3-beta.1"}],
    )
    with pytest.raises(RuntimeError, match="reserved"):
        preparer.prepare(
            {
                "projectPath": str(project),
                "packageId": "com.example.package",
                PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: {},
            },
            None,
        )
    args = {"projectPath": str(project), "packageId": "com.example.package"}
    for field in ("repository", "vpmRepository"):
        with pytest.raises(AgentGatewayError, match=field) as repository_error:
            preparer.prepare({**args, field: "https://example.invalid"}, None)
        assert repository_error.value.status_code == 403
        assert repository_error.value.cause_code == "vpm_repository_input_unsupported"
        assert repository_error.value.external_error["mutationStarted"] is False
        assert repository_error.value.external_error["committed"] is False
    with pytest.raises(RuntimeError, match="includePrerelease=true"):
        preparer.prepare(args, None)
    prepared, _ = preparer.prepare({**args, "includePrerelease": True}, None)
    assert prepared_evidence(prepared)["packageVersion"] == "1.2.3-beta.1"


def test_installed_package_preparer_requires_runtime_incompatibility_evidence(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    package_id = "com.example.package"
    _set_installed_package(project, package_id, "1.2.3")
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    preparer = _preparer(
        project,
        cli,
        _detection(),
        [],
        versions=[{"version": "1.3.0"}],
    )

    with pytest.raises(AgentGatewayError, match="installed package version must be tried first"):
        preparer.prepare(
            {"projectPath": str(project), "packageId": package_id},
            None,
        )


def test_installed_package_rejects_caller_supplied_upgrade_evidence(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    package_id = "com.example.package"
    installed_version = "1.2.3"
    _set_installed_package(project, package_id, installed_version)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    preparer = _preparer(
        project,
        cli,
        _detection(),
        [],
        versions=[{"version": "1.2.3"}, {"version": "1.3.0"}],
    )

    with pytest.raises(AgentGatewayError) as captured:
        preparer.prepare(
            {
                "projectPath": str(project),
                "packageId": package_id,
                "runtimeCompatibilityFailure": {
                    "schema": "vrcforge.package_runtime_compatibility_failure.v1",
                    "kind": "runtime_incompatibility",
                    "operation": "configure_optimizer",
                    "packageId": package_id,
                    "installedVersion": installed_version,
                    "originalError": "caller supplied",
                    "originalErrorSha256": "0" * 64,
                },
            },
            None,
        )

    assert captured.value.status_code == 409
    assert "caller-supplied upgrade evidence" in str(captured.value)


def test_vpm_installed_package_explicit_upgrade_does_not_require_legacy_baseline(
    tmp_path: Path,
) -> None:
    """A package already managed by VPM must use the ordinary upgrade lane."""
    project = _project(tmp_path)
    package_id = "com.example.package"
    _set_installed_package(project, package_id, "1.2.3")
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    preparer = _preparer(
        project,
        cli,
        _detection(),
        [],
        versions=[{"version": "1.2.3"}, {"version": "1.3.0"}],
    )

    prepared, preview = preparer.prepare(
        {
            "projectPath": str(project),
            "packageId": package_id,
            "packageVersion": "1.3.0",
            "upgrade": True,
        },
        None,
    )

    evidence = prepared_evidence(prepared)
    assert preview["compatibilityAction"] == "upgrade"
    assert prepared["packageVersion"] == "1.3.0"
    assert evidence["upgrade"] is True
    assert "legacyBaseline" not in evidence


def test_assets_upgrade_mismatch_requires_explicit_preservation_opt_in(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    package_id = "com.example.package"
    archive = tmp_path / "legacy.unitypackage"
    package_root = _set_assets_package(project, package_id, "1.2.3", archive=archive)
    (package_root / "untracked-custom.hlsl").write_text("keep", encoding="utf-8")
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()

    without_opt_in = _preparer(project, cli, detection, [], versions=[{"version": "1.3.0"}])
    with pytest.raises(AgentGatewayError, match="Legacy baseline mismatch"):
        without_opt_in.prepare(
            {
                "projectPath": str(project),
                "packageId": package_id,
                "packageVersion": "1.3.0",
                "upgrade": True,
                "legacyBaselineArchive": str(archive),
                "legacyBaselineAssetsRoot": str(package_root),
            },
            None,
        )

    with_opt_in = _preparer(project, cli, detection, [], versions=[{"version": "1.3.0"}])
    prepared, _preview = with_opt_in.prepare(
        {
            "projectPath": str(project),
            "packageId": package_id,
            "packageVersion": "1.3.0",
            "upgrade": True,
            "preserveLegacyFiles": True,
            "legacyBaselineArchive": str(archive),
            "legacyBaselineAssetsRoot": str(package_root),
        },
        None,
    )
    evidence = prepared_evidence(prepared)
    assert evidence["preserveLegacyFiles"] is True
    assert evidence["legacyBaseline"]["unknown"] == ["untracked-custom.hlsl"]


def test_preserved_assets_upgrade_aborts_when_source_drifts_before_cli(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    package_id = "com.example.package"
    archive = tmp_path / "legacy.unitypackage"
    package_root = _set_assets_package(project, package_id, "1.2.3", archive=archive)
    (package_root / "untracked-custom.hlsl").write_text("keep", encoding="utf-8")
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(project, cli, detection, [], versions=[{"version": "1.3.0"}])
    prepared, _preview = preparer.prepare(
        {
            "projectPath": str(project),
            "packageId": package_id,
            "packageVersion": "1.3.0",
            "upgrade": True,
            "preserveLegacyFiles": True,
            "legacyBaselineArchive": str(archive),
            "legacyBaselineAssetsRoot": str(package_root),
        },
        None,
    )
    (package_root / "untracked-custom.hlsl").write_text("changed", encoding="utf-8")
    child_calls: list[list[str]] = []

    def forbidden_process(argv: list[str], **_kwargs: Any) -> BoundedProcessResult:
        child_calls.append(argv)
        raise AssertionError("install child must not start after source drift")

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=dict,
            run_install_process=forbidden_process,
        )
    )
    result = executor.execute(prepared)

    assert result["ok"] is False
    assert "drifted" in result["error"]
    assert child_calls == []
    assert result["mutationStarted"] is False
    assert result["committed"] is False
    assert result["commitState"] == "not_started"
    assert result["recovery"] == {
        "checkpointMustBeRestoredOnlyIfUserChooses": False,
        "committed": False,
        "commitState": "not_started",
    }


def test_preserved_assets_upgrade_creates_verified_backup_before_cli(
    tmp_path: Path,
) -> None:
    """Preservation is durable and complete before the package manager runs."""
    project = _project(tmp_path)
    package_id = "com.example.package"
    archive = tmp_path / "legacy.unitypackage"
    package_root = _set_assets_package(project, package_id, "1.2.3", archive=archive)
    unknown = package_root / "untracked-custom.hlsl"
    unknown.write_bytes(b"custom bytes that must survive")
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(project, cli, detection, [], versions=[{"version": "1.3.0"}])
    prepared, _preview = preparer.prepare(
        {
            "projectPath": str(project),
            "packageId": package_id,
            "packageVersion": "1.3.0",
            "upgrade": True,
            "preserveLegacyFiles": True,
            "legacyBaselineArchive": str(archive),
            "legacyBaselineAssetsRoot": str(package_root),
        },
        None,
    )
    observed: dict[str, Any] = {}

    def run_install(argv: list[str], **_kwargs: Any) -> BoundedProcessResult:
        backups = list((project / ".vrcforge" / "package-backups").glob("*.zip"))
        assert len(backups) == 1
        with zipfile.ZipFile(backups[0]) as bundle:
            observed["payload"] = bundle.read(
                f"tree/{package_root.name}/untracked-custom.hlsl"
            )
        observed["source"] = unknown.read_bytes()
        (project / "Packages" / "vpm-manifest.json").write_text(
            json.dumps(
                {
                    "dependencies": {package_id: "1.3.0"},
                    "locked": {package_id: {"version": "1.3.0"}},
                }
            ),
            encoding="utf-8",
        )
        _set_installed_package(project, package_id, "1.3.0")
        return _process_result(stdout="upgraded")

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=dict,
            run_install_process=run_install,
        )
    )
    result = executor.execute(prepared)

    assert result["ok"] is True
    assert observed == {
        "payload": b"custom bytes that must survive",
        "source": b"custom bytes that must survive",
    }
    assert result["legacyPreservation"]["ok"] is True


def test_approved_executor_owns_one_child_and_requires_exact_readback(
    tmp_path: Path,
) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    owner = {"sessionId": "session-1", "clientTurnId": "turn-1", "private": "not-for-rendering"}
    preparer = _preparer(project, cli, detection, [], turn_context=lambda: owner)
    prepared, preview = preparer.prepare(
        {"projectPath": str(project), "packageId": "com.example.package"},
        None,
    )
    assert preview["packageProgressOwner"] == {"sessionId": "session-1", "clientTurnId": "turn-1"}
    owner.clear()  # The approval can be applied later, outside the originating turn.
    events = []
    transfers = PackageTransfers(lambda kind, state: events.append(state))
    workflow = _workflow(project, {}, detection, active_transfers=transfers.read)
    install_calls: list[tuple[list[str], dict[str, Any]]] = []

    def run_install(argv: list[str], **kwargs: Any) -> BoundedProcessResult:
        emit = kwargs["on_line"]
        prefix = "[DEBUG vrc_get_vpm::environment::package_installer] "
        emit("stderr", prefix + "using cache for com.example.package@1.2.3")
        status = workflow.package_manager_status()["packageProgress"]
        assert status["phase"] == "cached"
        assert status["packages"] == ["com.example.package@1.2.3"]
        assert "packageProgress" not in workflow.package_manager_status(project_path=str(tmp_path))
        emit("stderr", prefix + "Extracting zip file for com.example.package@1.2.3")
        emit("stderr", prefix + "Extracted zip file for com.example.package@1.2.3")
        install_calls.append((list(argv), dict(kwargs)))
        (project / "Packages" / "vpm-manifest.json").write_text(
            json.dumps(
                {
                    "dependencies": {"com.example.package": "1.2.3"},
                    "locked": {
                        "com.example.package": {"version": "1.2.3"}
                    },
                }
            ),
            encoding="utf-8",
        )
        _set_installed_package(project, "com.example.package", "1.2.3")
        return _process_result(stdout="installed", stderr="warning")

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=lambda: {"TEMP": "C:/Temp", "SECRET": "no"},
            run_install_process=run_install,
            creationflags=128,
            progress_for=transfers.publisher,
        )
    )
    handlers = PackageInstallApprovedWriteHandler(
        prepare=preparer.prepare,
        execute=executor.execute,
    )

    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    tool = "vrcforge_install_vpm_package"
    result = gateway.approval_transactions._call_write_handler(
        AgentWriteHandler(tool, "install", "medium", handlers.execute), tool, "approval-1",
        None, prepared, "", {}, {}, {}, approval={"preview": preview},
    )

    assert result["ok"] is True
    assert result["packageProgress"]["phase"] == "done"
    assert result["packageProgress"]["cached"] == ["com.example.package@1.2.3"]
    assert "packageProgress" not in workflow.package_manager_status()
    assert all(r["scope"] == "agent" and r["requestId"] == "approval-1" and r["sessionId"] == "session-1"
               and r["clientTurnId"] == "turn-1" and "private" not in r for r in events)
    assert [r["phase"] for r in events] == ["resolving", "cached", "extracting", "verifying", "done"]
    assert result["stdoutSummary"] == "installed"
    assert result["stderrSummary"] == "warning"
    assert len(install_calls) == 1
    assert install_calls[0][1]["timeout_seconds"] == 300
    assert install_calls[0][1]["max_output_bytes"] == 4194304
    assert install_calls[0][1]["creationflags"] == 128
    assert "SECRET" not in install_calls[0][1]["env"]
    readback = result["vpmManifestReadback"]
    assert readback["packageId"] == readback["embeddedPackage"]["name"] == "com.example.package"
    assert readback["version"] == readback["embeddedPackage"]["version"] == "1.2.3"
    assert readback["source"] == "vpm-manifest.locked"


def test_prestate_drift_blocks_before_install_child(tmp_path: Path) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(project, cli, detection, [])
    prepared, _preview = preparer.prepare(
        {"projectPath": str(project), "packageId": "com.example.package"},
        None,
    )
    (project / "Packages" / "manifest.json").write_text(
        '{"dependencies":{"drift":"1.0.0"}}',
        encoding="utf-8",
    )

    def forbidden_process(*_args: Any, **_kwargs: Any) -> BoundedProcessResult:
        raise AssertionError("install child must not start")

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=dict,
            run_install_process=forbidden_process,
        )
    )
    result = executor.execute(prepared)

    assert result["ok"] is False
    assert result["recovery"] == {
        "checkpointMustBeRestoredOnlyIfUserChooses": False,
        "committed": False,
        "commitState": "not_started",
    }


def test_unlaunchable_sealed_cli_never_started_install(tmp_path: Path) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"invalid executable")
    detection = _detection()
    prepared, _ = _preparer(project, cli, detection, []).prepare(
        {"projectPath": str(project), "packageId": "com.example.package"}, None,
    )
    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(detection.detect, dict, run_bounded_process)
    )
    result = executor.execute(prepared)

    assert result["error"]
    assert result["ok"] is result["verified"] is False
    assert result["processStarted"] is False
    assert result["mutationStarted"] is result["mutationApplied"] is result["committed"] is False
    assert result["commitState"] == result["recovery"]["commitState"] == "not_started"
    assert result["unityRefreshRequired"] is False
    assert "readback" not in result


def test_nonzero_child_exit_is_unknown_and_recoverable(tmp_path: Path) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(project, cli, detection, [])
    prepared, _preview = preparer.prepare(
        {"projectPath": str(project), "packageId": "com.example.package"},
        None,
    )
    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=dict,
            run_install_process=lambda _argv, **kwargs: run_bounded_process(
                [sys.executable, "-c", "raise SystemExit(7)"], **kwargs,
            ),
        )
    )

    result = executor.execute(prepared)

    assert result["ok"] is False
    assert result["exitCode"] == 7
    assert result["committed"] is None
    assert result["processStarted"] is True and result["mutationStarted"] is None
    assert result["targetSatisfied"] is False and result["readback"]["changed"] == []
    assert result["readback"]["verified"] is False
    assert result["nextAction"]["arguments"]["packageVersion"] == "1.2.3"
    assert result["recovery"] == {
        "checkpointMustBeRestoredOnlyIfUserChooses": True,
        "committed": None,
        "commitState": "unknown",
    }


@pytest.mark.parametrize("already_satisfied", [False, True])
def test_failed_cli_with_exact_package_keeps_exit_target_and_mutation_separate(
    tmp_path: Path, already_satisfied: bool,
) -> None:
    project = _project(tmp_path)
    cli = Path(sys.executable)
    detection = _detection()
    package_id = "com.example.package"
    if already_satisfied:
        _set_installed_package(project, package_id, "1.2.3")
        (project / "Packages" / "vpm-manifest.json").write_text(
            json.dumps({"locked": {package_id: "1.2.3"}}), encoding="utf-8",
        )
        # Exercise a prepared request whose discovery missed an already-satisfied target.
        detection.detect = lambda *_args: {"installed": False}
    prepared, _ = _preparer(project, cli, detection, []).prepare(
        {"projectPath": str(project), "packageId": package_id}, None,
    )
    # The sealed command is Python "install -p ... <id> <version>". A project-local
    # script named install exercises the exact production child-process port and argv.
    script = project / "install"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "pid, version = sys.argv[-2:]\n"
        "path = Path('Packages') / pid\n"
        "if not path.exists():\n"
        "    path.mkdir()\n"
        "    (path / 'package.json').write_text(json.dumps({'name': pid, 'version': version}))\n"
        "    (path.parent / 'vpm-manifest.json').write_text(json.dumps({'locked': {pid: version}}))\n"
        "sys.exit(7)\n",
        encoding="utf-8",
    )

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(detection.detect, dict, run_bounded_process)
    )
    result = executor.execute(prepared)
    assert result["exitCode"] == 7 and result["ok"] is False
    assert result["readback"]["embeddedPackage"]["name"] == package_id
    assert result["verified"] is result["targetSatisfied"] is result["processStarted"] is True
    assert result["readback"]["before"]["targetSatisfied"] is already_satisfied
    if already_satisfied:
        assert result["readback"]["changed"] == []
        assert result["mutationStarted"] is result["mutationApplied"] is result["committed"] is None
        assert result["commitState"] == result["recovery"]["commitState"] == "unknown"
    else:
        assert result["readback"]["changed"] == ["lockedVersion", "embeddedPackage"]
        assert result["mutationStarted"] is result["mutationApplied"] is result["committed"] is True
        assert result["commitState"] == result["recovery"]["commitState"] == "committed"


def test_timeout_after_child_start_is_unknown_and_recoverable(tmp_path: Path) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(project, cli, detection, [])
    prepared, _preview = preparer.prepare(
        {"projectPath": str(project), "packageId": "com.example.package"},
        None,
    )

    transfers = PackageTransfers(lambda *_: None)

    def timeout(_argv: list[str], **kwargs: Any) -> BoundedProcessResult:
        kwargs["timeout_seconds"] = 0.2
        return run_bounded_process([sys.executable, "-c", "import time; time.sleep(10)"], **kwargs)

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=dict,
            run_install_process=timeout,
            progress_for=transfers.publisher,
        )
    )

    result = executor.execute(prepared)

    assert result["ok"] is False
    assert "timed out" in result["error"]
    assert result["packageProgress"]["phase"] == "failed"
    assert transfers.read(project) is None
    assert result["processStarted"] is True
    assert result["mutationStarted"] is result["mutationApplied"] is None
    assert result["recovery"] == {
        "checkpointMustBeRestoredOnlyIfUserChooses": True,
        "committed": None,
        "commitState": "unknown",
    }


@pytest.mark.parametrize("readback_version", [None, "9.9.9", "1.2.3"])
def test_missing_or_wrong_readback_after_success_preserves_observed_partial_change(
    tmp_path: Path,
    readback_version: str | None,
) -> None:
    project = _project(tmp_path)
    cli = tmp_path / "vrc-get.exe"
    cli.write_bytes(b"fixed-cli")
    detection = _detection()
    preparer = _preparer(project, cli, detection, [])
    prepared, _preview = preparer.prepare(
        {"projectPath": str(project), "packageId": "com.example.package"},
        None,
    )

    def run_install(_argv: list[str], **_kwargs: Any) -> BoundedProcessResult:
        if readback_version is not None:
            (project / "Packages" / "vpm-manifest.json").write_text(
                json.dumps(
                    {
                        "dependencies": {
                            "com.example.package": readback_version,
                        },
                        "locked": {
                            "com.example.package": {
                                "version": readback_version,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
        return _process_result(stdout="installed")

    executor = VpmPackageInstallExecutor(
        VpmPackageInstallExecutionPorts(
            detect_package=detection.detect,
            process_environment=dict,
            run_install_process=run_install,
        )
    )

    result = executor.execute(prepared)

    assert result["ok"] is False
    assert result["exitCode"] == 0
    assert result["verified"] is False
    changed_lock = readback_version is not None
    assert result["mutationStarted"] is (True if changed_lock else None)
    assert result["readback"]["changed"] == (["lockedVersion"] if changed_lock else [])
    assert result["recovery"] == {
        "checkpointMustBeRestoredOnlyIfUserChooses": True,
        "committed": True if changed_lock else None,
        "commitState": "partial" if changed_lock else "unknown",
    }


def test_semver_selection_matches_stable_and_exact_prerelease_policy() -> None:
    info = {
        "versions": [
            {"version": "1.9.0-beta.2"},
            {"version": "1.9.0-beta.10"},
            {"version": "1.8.9"},
            {"version": "1.9.0", "yanked": True},
            {"version": "2.0"},
        ]
    }
    assert select_sealed_vpm_version(info, "", False) == "1.8.9"
    assert select_sealed_vpm_version(info, "", True) == "1.9.0-beta.10"
    assert (
        select_sealed_vpm_version(info, "1.9.0-beta.2", True)
        == "1.9.0-beta.2"
    )
    with pytest.raises(RuntimeError, match="unavailable"):
        select_sealed_vpm_version(info, "1.9.0-beta.2", False)


def test_package_progress_observes_only_install_plan_and_never_forwards_download_urls(tmp_path):
    events = []
    progress = PackageProgress()
    progress.start(["com.example.fixture@1.0.0"], events.append)
    progress.observe({"LOCALAPPDATA": str(tmp_path)})
    for line in (
        "You're installing the following packages:", "- com.example.fixture version 1.0.0",
        "- com.example.dependency version 2.0.0", "You're adding to dependencies:",
        "- com.example.other version 3.0.0",
    ):
        progress.on_line("stdout", line)
    message = "[DEBUG vrc_get_vpm::environment::package_installer] Download started for https://example.test/opaque?token=private"
    progress.on_line("stderr", message)
    assert events[-1] == {"phase": "downloading", "packages": [], "completed": 0, "total": 2}
    # A repository may use opaque URLs. Only a fresh, exact archive can identify the transfer.
    cache = tmp_path / "VRChatCreatorCompanion/Repos/com.example.dependency"
    cache.mkdir(parents=True)
    (cache / "vrc-get-com.example.dependency-2.0.0.zip").write_bytes(b"download")
    progress.on_tick()
    assert events[-1]["packages"] == ["com.example.dependency@2.0.0"]
    assert events[-1]["downloadedBytes"] == 8
    progress.on_line("stderr", message.replace("Download started for", "finished downloading"))
    prefix = "[DEBUG vrc_get_vpm::environment::package_installer] "
    for package in ("com.example.dependency@2.0.0", "com.example.fixture@1.0.0"):
        progress.on_line("stderr", prefix + "Extracting zip file for " + package)
    progress.on_line("stderr", prefix + "Extracted zip file for com.example.fixture@1.0.0")
    assert events[-1]["phase"] == "extracting" and events[-1]["completed"] == 1
    assert events[-1]["packages"] == ["com.example.dependency@2.0.0"]
    assert "private" not in str(events)
    assert installer_diagnostics(message + "\nwarning", False) == "warning"
    assert installer_diagnostics("private\nwarning", True) == "warning"
