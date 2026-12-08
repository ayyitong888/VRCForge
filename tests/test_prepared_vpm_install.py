from __future__ import annotations

from backend.unity import write_contract
from pathlib import Path

import pytest

from backend.host import composition
from package_install_workflow_service import (
    PackageDetectionService,
    PackageInstallApprovedWriteHandler,
    PackageInstallWorkflowService,
    PackageManagerDiscoveryService,
    VpmPackageInstallExecutor,
    VpmPackageInstallPreparer,
    resolve_project_path,
    select_sealed_vpm_version,
)
from prepared_unity_execution import install_prepared_calls


ROOT = Path(__file__).parents[1]


def test_dashboard_composes_typed_package_lifecycle_and_approved_handler() -> None:
    assert isinstance(
        composition.PACKAGE_MANAGER_DISCOVERY,
        PackageManagerDiscoveryService,
    )
    assert isinstance(composition.PACKAGE_DETECTION, PackageDetectionService)
    assert isinstance(
        composition.PACKAGE_INSTALL_WORKFLOWS,
        PackageInstallWorkflowService,
    )
    assert isinstance(
        composition.VPM_PACKAGE_INSTALL_PREPARER,
        VpmPackageInstallPreparer,
    )
    assert isinstance(
        composition.VPM_PACKAGE_INSTALL_EXECUTOR,
        VpmPackageInstallExecutor,
    )
    assert isinstance(
        composition.PACKAGE_INSTALL_APPROVED_WRITE,
        PackageInstallApprovedWriteHandler,
    )

    handler = composition.AGENT_GATEWAY._write_handlers[  # noqa: SLF001
        "vrcforge_install_vpm_package"
    ]
    assert (
        handler.request_preparer
        is composition.PACKAGE_INSTALL_APPROVED_WRITE.prepare
    )
    assert handler.requires_approved_execution_context is False
    assert (
        "vrcforge_install_vpm_package"
        not in write_contract.VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS
    )


def test_dashboard_has_no_package_lifecycle_facade_or_monkeypatch_seam() -> None:
    source = (ROOT / "backend/host/composition.py").read_text(encoding="utf-8")
    for forbidden in (
        "VPM_PACKAGE_ID_RE",
        "KNOWN_VPM_CLI_NAMES",
        "_SEMVER_RE",
        "def detect_addon_package(",
        "def locate_vpm_package_managers(",
        "def package_manager_status_sync(",
        "def _select_package_install_strategy(",
        "def package_install_plan_sync(",
        "def request_package_install_sync(",
        "def prepare_vpm_package_install_request(",
        "def install_vpm_package_sync(",
        "def diagnose_package_install_errors_sync(",
        "def _classify_package_install_symptoms(",
        "def _build_package_install_fix_suggestions(",
    ):
        assert forbidden not in source
    assert "def detect_unity_project_package(" not in source
    assert "def _is_unity_project_root(" in (ROOT / "backend/unity/import_jobs.py").read_text(encoding="utf-8")


def test_public_project_path_resolution_preserves_explicit_path_priority() -> None:
    assert resolve_project_path({"projectPath": "E:/explicit"}, "E:/selected") == "E:/explicit"
    assert resolve_project_path({"project_path": "E:/snake"}, "E:/selected") == "E:/snake"
    assert resolve_project_path({}, "E:/selected") == "E:/selected"


def test_sealed_vpm_cli_identity_is_a_read_source_not_an_outside_project_write(
    tmp_path: Path,
) -> None:
    project = tmp_path / "UnityProject"
    project.mkdir()
    cli = tmp_path / "managed-tools" / "vrc-get.exe"
    cli.parent.mkdir()
    cli.write_bytes(b"sealed-cli")
    arguments = install_prepared_calls(
        {
            "projectRoot": str(project),
            "projectPath": str(project),
            "packageId": "nadena.dev.modular-avatar",
            "legacyBaselineArchive": str(tmp_path / "official.unitypackage"),
        },
        [
            (
                "external.vpm.install",
                {
                    "argv": [str(cli), "install", "-p", str(project)],
                    "cwd": str(project),
                    "timeoutSeconds": 300,
                },
            )
        ],
        {
            "binary": {
                "identity": {"path": str(cli), "size": cli.stat().st_size},
                "sha256": "fixed-test-digest",
            },
            "project": {"path": str(project)},
            "legacyBaseline": {"archive": {"identity": {"path": str(tmp_path / "official.unitypackage")}}},
        },
    )

    reason = composition.AGENT_GATEWAY.approval_transactions._write_auto_manual_approval_reason(  # noqa: SLF001
        "vrcforge_install_vpm_package",
        arguments,
        {"projectPath": str(project)},
    )

    assert reason == ""
    assert "outside the selected project" in (
        composition.AGENT_GATEWAY.approval_transactions._write_auto_manual_approval_reason(  # noqa: SLF001
            "vrcforge_install_vpm_package",
            {**arguments, "outputPath": str(tmp_path / "outside.asset")},
            {"projectPath": str(project)},
        )
    )


def test_vpm_semver_selection_preserves_stable_and_exact_prerelease_policy() -> None:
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
