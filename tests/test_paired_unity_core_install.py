from __future__ import annotations
from backend.context.observations import RuntimePlannerDesktopObservation

import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from backend.workspace import projects as workspace_projects
from backend.tools import contracts as tool_contracts
from tests.app_turn_fixture import bind_tool_blocks
from backend.host import composition
from backend.unity import core_install
from backend.workspace import processes as workspace_processes
import vrcforge_runtime_paths as runtime_paths
from backend.host.gateway import AgentGateway
from external_mcp_tool_blocks import EXTERNAL_MCP_WRITE_TOOL_BLOCKS
from unity_mcp_tool_contract import CORE_UPDATE_REQUIRED_CAUSE, TOOL_CONTRACT_VERSION


def _write_verified_payload(root: Path, *, integrity_valid: bool = True) -> Path:
    desktop = root / "VRCForge.exe"
    backend = root / "backend" / "vrcforge_backend.exe"
    source = root / "unity_plugin" / "Assets" / "VRCForge"
    mcp_root = source / "Editor" / "MCP"
    backend.parent.mkdir(parents=True)
    mcp_root.mkdir(parents=True)
    desktop.write_bytes(b"paired desktop")
    backend.write_bytes(b"paired backend")
    desktop_sha256 = hashlib.sha256(desktop.read_bytes()).hexdigest()
    backend_sha256 = hashlib.sha256(backend.read_bytes()).hexdigest()
    (mcp_root / "VRCForgeMcpToolContract.cs").write_text(
        'internal const string CoreIdentity = "vrcforge.unity-core";\n'
        'internal const string HandshakeProtocol = "vrcforge.core-handshake.v1";\n'
        'internal const string ProductVersion = "1.7.10";\n'
        'internal const string ToolContractVersion = "73";\n',
        encoding="utf-8",
    )
    (mcp_root / "VRCForgeMcpCoreServer.cs").write_text(
        'private const string MinimumProtocolVersion = "2026-07-28";\n'
        'private const string MaximumProtocolVersion = "2026-07-28";\n',
        encoding="utf-8",
    )
    (source / "new-core.txt").write_text("new", encoding="utf-8")
    (root / "payload-integrity.json").write_text(
        json.dumps(
            {
                "schema": "vrcforge.payload-integrity.v1",
                "files": {
                    "desktop": {
                        "relativePath": "VRCForge.exe",
                        "sha256": desktop_sha256,
                    },
                    "backend": {
                        "relativePath": "backend/vrcforge_backend.exe",
                        "sha256": backend_sha256 if integrity_valid else "0" * 64,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return source


def _write_project(root: Path) -> Path:
    (root / "Assets" / "VRCForge").mkdir(parents=True)
    (root / "Assets" / "VRCForge" / "old-core.txt").write_text("old", encoding="utf-8")
    (root / "Packages").mkdir()
    (root / "Packages" / "manifest.json").write_text('{"dependencies":{}}', encoding="utf-8")
    (root / "ProjectSettings").mkdir()
    (root / "ProjectSettings" / "ProjectVersion.txt").write_text(
        "m_EditorVersion: 2022.3.22f1\n",
        encoding="utf-8",
    )
    return root


def test_native_avatar_task_can_bootstrap_core_without_a_unity_connection(monkeypatch, tmp_path):
    from backend.agent.planner import RuntimePlannerService
    from tests.test_native_permission_modes import _set_mode
    from tests.test_native_runtime_gateway import NativeModel, NativeTurn, call, finish

    payload = tmp_path / "app"
    _write_verified_payload(payload)
    (payload / "VERSION").write_text("1.10.12\n", encoding="utf-8")
    project = _write_project(tmp_path / "project")
    old_asset = project / "Assets" / "VRCForge" / "old-core.txt"
    old_asset.rename(project / "Assets" / "user-asset.txt")
    old_asset.parent.rmdir()
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    model = NativeModel([])
    monkeypatch.setattr(composition, "AGENT_GATEWAY", gateway)
    composition.register_agent_gateway_tools()
    gateway.bind_runtime_planner(RuntimePlannerService(
        catalog=composition.create_runtime_planner_catalog(),
        desktop=RuntimePlannerDesktopObservation(composition.AGENT_GATEWAY.desktop.desktop_action_observation),
        model=model,
        turn=NativeTurn(),
    ))
    bind_tool_blocks(monkeypatch, composition, gateway)
    _set_mode(gateway, "roslyn_full_auto")
    project_path = project.as_posix()
    args = {"projectPath": project_path}
    status_name = "unity_core_upgrade_status"
    install_name = "unity_install_unity_core"

    def load(request):
        # The production guidance names both host-side operations and their
        # common leaf; its wording can change without changing the workflow.
        for route in (status_name, install_name, "project_environment/assets_packages"):
            assert route in request["instructions"]
        return call("load", "load_internal_tool_block", {
            "block": "project_environment/assets_packages", "tools": [status_name, install_name],
        })

    def install(request):
        assert "core_not_installed" in next(item["content"] for item in request["messages"]
                                            if item.get("tool_call_id") == "diagnose")
        return call("install", install_name, args)

    model.replies = iter([load, call("diagnose", status_name, args), install, finish])
    result = gateway.turns.run_turn({
        "message": "帮我看看头像", "sessionId": "fresh-project", "clientTurnId": "avatar-work",
        "projectRoot": project_path, "maxAgenticTurns": 8,
    })

    assert result.get("write", {}).get("status") == "done", (
        result.get("plan"), [(step.get("tool"), step.get("status")) for step in result.get("steps", [])],
    )
    assert (project / "Assets" / "VRCForge" / "new-core.txt").is_file()
    assert (project / "Assets" / "user-asset.txt").read_text(encoding="utf-8") == "old"


def test_verified_unity_core_install_retains_previous_tree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import unity_editor_refresh

    payload = tmp_path / "payload"
    _write_verified_payload(payload)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )

    def refresh_after_copy(project_root: Path) -> int:
        assert project_root == project.resolve()
        assert (project_root / "Assets/VRCForge/new-core.txt").read_text(encoding="utf-8") == "new"
        return 47

    monkeypatch.setattr(unity_editor_refresh, "resolve_unity_project_process_id", refresh_after_copy)
    monkeypatch.setattr(unity_editor_refresh, "_request_assets_refresh", lambda pid: pid == 47)

    result = core_install.install_verified_unity_core_sync(
        {"projectPath": str(project)}
    )

    assert result["ok"] is True
    assert result["committed"] is True
    assert result["commitState"] == "complete"
    assert result["readbackVerified"] is True
    if os.name == "nt":
        assert result["details"]["refreshSignal"]["editorRequest"] == {
            "status": "refresh_requested", "unityProcessId": 47, "nextAction": "check_core_upgrade_status"
        }
    assert result["restoreRequiresApproval"] is True
    assert (project / "Assets" / "VRCForge" / "new-core.txt").read_text(encoding="utf-8") == "new"
    signal_path = project / result["details"]["refreshSignal"]["assetPath"]
    source_signal_path = payload / "unity_plugin" / "Assets" / "VRCForge" / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs"
    assert result["details"]["refreshSignal"]["contentChanged"] is False
    assert signal_path.stat().st_mtime_ns > source_signal_path.stat().st_mtime_ns
    backup = Path(result["backupPath"])
    assert backup.is_dir()
    assert (backup / "old-core.txt").read_text(encoding="utf-8") == "old"


def test_verified_unity_core_install_preserves_generated_and_unmanaged_project_assets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    _write_verified_payload(payload)
    project = _write_project(tmp_path / "project")
    generated = project / "Assets" / "VRCForge" / "Generated"
    generated.mkdir()
    (generated / "FinalAvatar_BaseFX.controller").write_text("user generated FX", encoding="utf-8")
    (generated / "FinalAvatar_BaseFX.controller.meta").write_text("guid: 1" * 32, encoding="utf-8")
    user_extension = project / "Assets" / "VRCForge" / "Editor" / "UserExtension.txt"
    user_extension.parent.mkdir(exist_ok=True)
    user_extension.write_text("keep me", encoding="utf-8")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )

    result = core_install.install_verified_unity_core_sync({"projectPath": str(project)})

    assert result["ok"] is True
    assert (generated / "FinalAvatar_BaseFX.controller").read_text(encoding="utf-8") == "user generated FX"
    assert (generated / "FinalAvatar_BaseFX.controller.meta").read_text(encoding="utf-8") == "guid: 1" * 32
    assert user_extension.read_text(encoding="utf-8") == "keep me"
    preservation = result["details"]["unmanagedPreservation"]
    assert preservation["schema"] == "vrcforge.unity_core_unmanaged_preservation.v1"
    assert "Generated/FinalAvatar_BaseFX.controller" in preservation["paths"]
    assert "Generated/FinalAvatar_BaseFX.controller.meta" in preservation["paths"]
    assert "Editor/UserExtension.txt" in preservation["paths"]


def test_backend_payload_hash_drift_does_not_block_core_install(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    _write_verified_payload(payload, integrity_valid=False)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )

    result = core_install.install_verified_unity_core_sync({"projectPath": str(project)})
    assert result["ok"] is True
    assert result["sourceIdentity"]["compiledIdentity"]["coreVersion"] == "1.7.10"
    assert (Path(result["backupPath"]) / "old-core.txt").read_text(encoding="utf-8") == "old"


def test_packaged_generic_project_install_ignores_backend_payload_hash_drift(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    _write_verified_payload(payload, integrity_valid=False)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)

    result = core_install.install_vrcforge_into_unity_project(project, require_verified_source=True)
    assert result["backups"]["vrcforge"]
    assert (project / "Assets" / "VRCForge" / "new-core.txt").read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("metadata", [None, "invalid json"])
def test_core_identity_does_not_require_executable_integrity_metadata(monkeypatch, tmp_path, metadata):
    source = _write_verified_payload(tmp_path)
    manifest = tmp_path / "payload-integrity.json"
    if metadata is None:
        manifest.unlink()
    else:
        manifest.write_text(metadata, encoding="utf-8")
    (tmp_path / "VRCForge.exe").unlink()
    (tmp_path / "backend/vrcforge_backend.exe").unlink()
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", tmp_path)
    identity = core_install._verified_unity_core_source_identity(source)
    assert identity["compiledIdentity"]["coreVersion"] == "1.7.10"
    assert len(identity["coreTree"]["sha256"]) == 64


def test_core_identity_accepts_compact_const_formatting(monkeypatch, tmp_path):
    source = _write_verified_payload(tmp_path)
    contract = source / "Editor/MCP/VRCForgeMcpToolContract.cs"
    contract.write_text(
        contract.read_text().replace('internal const string CoreIdentity = "vrcforge.unity-core";',
                                     'internal const string CoreIdentity="compact-core";'),
        encoding="utf-8",
    )
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", tmp_path)
    identity = core_install._verified_unity_core_source_identity(source)
    assert identity["compiledIdentity"]["coreIdentity"] == "compact-core"


def test_missing_core_version_is_rejected_before_project_write(monkeypatch, tmp_path):
    payload = tmp_path / "payload"
    source = _write_verified_payload(payload, integrity_valid=False)
    contract = source / "Editor/MCP/VRCForgeMcpToolContract.cs"
    contract.write_text(contract.read_text().replace('internal const string ProductVersion = "1.7.10";', ""))
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(workspace_projects, "resolve_target_project", lambda value: str(Path(value).resolve()))
    with pytest.raises(RuntimeError, match="missing ProductVersion"):
        core_install.install_verified_unity_core_sync({"projectPath": str(project)})

    assert (project / "Assets" / "VRCForge" / "old-core.txt").read_text(encoding="utf-8") == "old"
    assert not (project / ".vrcforge").exists()


def test_verified_unity_core_install_is_one_external_project_write() -> None:
    handler = composition.AGENT_GATEWAY._write_handlers[  # noqa: SLF001
        "vrcforge_install_unity_core"
    ]
    assert handler.risk_level == "high"
    assert handler.handler is core_install.install_verified_unity_core_sync
    assert handler.request_preparer is core_install.prepare_verified_unity_core_install_request
    assert "vrcforge_install_unity_core" in EXTERNAL_MCP_WRITE_TOOL_BLOCKS["project"]


def test_failed_core_install_restores_previous_tree_and_retains_backup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    source = _write_verified_payload(payload)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )
    original_copy = core_install._copy_tree_clean_with_meta
    calls = 0

    def fail_first_install_copy(source_path: Path, destination_path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1 and source_path.resolve() == source.resolve():
            destination_path.mkdir(parents=True, exist_ok=True)
            (destination_path / "partial.txt").write_text("partial", encoding="utf-8")
            raise RuntimeError("simulated install copy failure")
        original_copy(source_path, destination_path)

    monkeypatch.setattr(core_install, "_copy_tree_clean_with_meta", fail_first_install_copy)
    result = core_install.install_verified_unity_core_sync({"projectPath": str(project)})

    assert result["ok"] is False
    assert result["commitState"] == "rolled_back"
    assert result["checkpointRecoveryRequired"] is False
    assert (project / "Assets" / "VRCForge" / "old-core.txt").read_text(encoding="utf-8") == "old"
    retained = list((project / ".vrcforge" / "backups").glob("VRCForge_*"))
    assert retained
    assert any((candidate / "old-core.txt").is_file() for candidate in retained)


def test_manual_core_restore_requires_exact_receipt_and_preserves_safety_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    _write_verified_payload(payload)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )
    install = core_install.install_verified_unity_core_sync({"projectPath": str(project)})

    restored = core_install.restore_unity_core_sync(
        {
            "projectPath": str(project),
            "backupPath": install["backupPath"],
            "backupSha256": install["backupSha256"],
            "installedSha256": install["installedSha256"],
        }
    )

    assert restored["ok"] is True
    assert restored["commitState"] == "complete"
    assert restored["readbackVerified"] is True
    assert (project / "Assets" / "VRCForge" / "old-core.txt").read_text(encoding="utf-8") == "old"
    safety = Path(restored["safetyBackupPath"])
    assert (safety / "new-core.txt").read_text(encoding="utf-8") == "new"
    assert Path(install["backupPath"]).is_dir()


def test_manual_core_restore_refuses_changed_installed_tree_without_writing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    _write_verified_payload(payload)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )
    install = core_install.install_verified_unity_core_sync({"projectPath": str(project)})
    (project / "Assets" / "VRCForge" / "later-user-change.txt").write_text("keep", encoding="utf-8")

    with pytest.raises(tool_contracts.AgentGatewayError, match="changed after the receipt"):
        core_install.restore_unity_core_sync(
            {
                "projectPath": str(project),
                "backupPath": install["backupPath"],
                "backupSha256": install["backupSha256"],
                "installedSha256": install["installedSha256"],
            }
        )

    assert (project / "Assets" / "VRCForge" / "later-user-change.txt").read_text(encoding="utf-8") == "keep"
    assert not list((project / ".vrcforge" / "backups").glob("VRCForgePreRestore_*"))


def test_failed_manual_core_restore_compensates_from_its_own_safety_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = tmp_path / "payload"
    _write_verified_payload(payload)
    project = _write_project(tmp_path / "project")
    monkeypatch.setattr(runtime_paths, "ROOT_DIR", payload)
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )
    install = core_install.install_verified_unity_core_sync({"projectPath": str(project)})
    backup = Path(install["backupPath"]).resolve()
    target = (project / "Assets" / "VRCForge").resolve()
    original_copy = core_install._copy_tree_clean_with_meta
    failed = False

    def fail_selected_backup_copy(source_path: Path, destination_path: Path) -> None:
        nonlocal failed
        if not failed and source_path.resolve() == backup and destination_path.resolve() == target:
            failed = True
            core_install._remove_path_with_meta(destination_path)
            destination_path.mkdir(parents=True)
            (destination_path / "partial.txt").write_text("partial", encoding="utf-8")
            raise RuntimeError("simulated restore copy failure")
        original_copy(source_path, destination_path)

    monkeypatch.setattr(core_install, "_copy_tree_clean_with_meta", fail_selected_backup_copy)
    result = core_install.restore_unity_core_sync(
        {
            "projectPath": str(project),
            "backupPath": install["backupPath"],
            "backupSha256": install["backupSha256"],
            "installedSha256": install["installedSha256"],
        }
    )

    assert result["ok"] is False
    assert result["commitState"] == "rolled_back"
    assert result["manualRecoveryRequired"] is False
    assert (target / "new-core.txt").read_text(encoding="utf-8") == "new"
    assert Path(result["safetyBackupPath"]).is_dir()
    assert backup.is_dir()


def test_manual_core_restore_is_one_high_risk_external_project_write() -> None:
    handler = composition.AGENT_GATEWAY._write_handlers[  # noqa: SLF001
        "vrcforge_restore_unity_core"
    ]
    assert handler.risk_level == "high"
    assert handler.handler is core_install.restore_unity_core_sync
    assert "vrcforge_restore_unity_core" in EXTERNAL_MCP_WRITE_TOOL_BLOCKS["project"]


@pytest.mark.parametrize(
    ("runtime_version", "is_compiling", "error_count", "expected_status"),
    [
        ("1.7.10", False, 0, "ready"),
        ("1.7.8", True, 0, "compiling"),
        ("1.7.8", False, 1, "compile_failed_old_assembly_retained"),
    ],
)
def test_core_upgrade_status_distinguishes_reload_wait_from_compile_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    runtime_version: str,
    is_compiling: bool,
    error_count: int,
    expected_status: str,
) -> None:
    project = _write_project(tmp_path / "project")
    descriptor = project / "Library" / "VRCForge" / "mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text("{}", encoding="utf-8")
    expected = {
        "coreIdentity": "vrcforge.unity-core",
        "coreVersion": "1.7.10",
        "handshakeProtocol": "vrcforge.core-handshake.v1",
        "toolContractVersion": "73",
        "protocolRange": {"minimum": "2026-07-28", "maximum": "2026-07-28"},
        "versionSource": "compiled_constant",
    }
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )
    monkeypatch.setattr(core_install, "_resolve_install_source_assets", lambda: tmp_path / "source")
    monkeypatch.setattr(
        core_install,
        "_unity_core_compiled_identity",
        lambda _source: expected,
    )
    monkeypatch.setattr(
        core_install,
        "probe_unity_mcp_core_diagnostics",
        lambda *_args, **_kwargs: {
            "coreInfo": {
                **expected,
                "coreVersion": runtime_version,
            },
            "compileResult": {
                "isError": False,
                "structuredContent": {
                    "data": {
                        "ok": True,
                        "isCompiling": is_compiling,
                        "captureComplete": not is_compiling,
                        "errorCount": error_count,
                        "warningCount": 0,
                        "capturedAt": "2026-08-22T00:00:02+00:00",
                        "source": "compilation_pipeline",
                        "errors": [{"message": "error CS0165"}] if error_count else [],
                        "warnings": [],
                    }
                }
            },
            "transportError": "",
            "handshakeError": None,
            "handshakeVerified": True,
            "compileReplyReceived": True,
        },
    )

    result = core_install.core_upgrade_status_sync(
        {
            "projectPath": str(project),
            "installedAt": "2026-08-22T00:00:01+00:00",
        }
    )

    assert result["status"] == expected_status
    assert result["ready"] is (expected_status == "ready")
    assert result["runtimeIdentityMatchesTarget"] is (runtime_version == "1.7.10")
    assert result["consoleErrorCount"] == error_count


@pytest.mark.parametrize("installed_revision", ["198", TOOL_CONTRACT_VERSION])
def test_core_upgrade_status_offers_install_only_when_old_contract_is_still_installed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, installed_revision: str,
) -> None:
    project = _write_project(tmp_path / "project")
    descriptor = project / "Library" / "VRCForge" / "mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text("{}", encoding="utf-8")
    source = tmp_path / "source"
    expected = {
        "coreIdentity": "vrcforge.unity-core", "coreVersion": "1.12.0-next.2",
        "protocolRange": {"minimum": "2026-07-28", "maximum": "2026-07-28"},
        "versionSource": "compiled_constant", "toolContractVersion": TOOL_CONTRACT_VERSION,
    }
    monkeypatch.setattr(core_install, "_resolve_install_source_assets", lambda: source)
    monkeypatch.setattr(core_install, "_unity_core_compiled_identity", lambda path: (
        expected if path == source else {**expected, "toolContractVersion": installed_revision}
    ))
    monkeypatch.setattr(workspace_processes, "_unity_editor_process_state", lambda _root: "running")
    monkeypatch.setattr(core_install, "probe_unity_mcp_core_diagnostics", lambda *_args, **_kwargs: {
        "coreInfo": {**expected, "toolContractVersion": "198"}, "handshakeVerified": True,
        "compileReplyReceived": True,
        "compileResult": {"isError": False, "structuredContent": {"data": {"ok": True, "isCompiling": False}}},
    })

    result = core_install.core_upgrade_status_sync({"projectPath": str(project)})

    assert result["ok"] and not result["ready"]
    if installed_revision == "198":
        assert result["status"] == CORE_UPDATE_REQUIRED_CAUSE
        assert result["reason"] == "这是破坏性升级。请同步更新 Unity 插件，导入与当前 App 配套的 VRCForge.unitypackage。"
        assert result["nextAction"] == {"tool": "unity_install_unity_core", "arguments": {"projectPath": result["projectPath"]}}
    else:
        assert result["status"] == "waiting_for_domain_reload"
        assert result["nextAction"]["tool"] == "unity_core_upgrade_status"


def test_core_upgrade_status_reports_descriptor_missing_without_throwing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    project = _write_project(tmp_path / "project")
    expected = {
        "coreIdentity": "vrcforge.unity-core",
        "coreVersion": "1.7.10",
        "handshakeProtocol": "vrcforge.core-handshake.v1",
        "toolContractVersion": "73",
        "protocolRange": {"minimum": "2026-07-28", "maximum": "2026-07-28"},
        "versionSource": "compiled_constant",
    }
    core_source = project / "Assets" / "VRCForge" / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs"
    core_source.parent.mkdir(parents=True)
    core_source.write_text("// fixture", encoding="utf-8")
    monkeypatch.setattr(
        workspace_projects,
        "resolve_target_project",
        lambda value: str(Path(value).resolve()),
    )
    monkeypatch.setattr(core_install, "_resolve_install_source_assets", lambda: tmp_path / "source")
    monkeypatch.setattr(
        core_install,
        "_unity_core_compiled_identity",
        lambda _source: expected,
    )
    monkeypatch.setattr(
        core_install,
        "_latest_vrcforge_core_startup_diagnostic",
        lambda: {
            "schema": "vrcforge.core_startup_diagnostic.v1",
            "message": "InvalidOperationException: exact lane mismatch",
            "source": "unity_editor_log",
        },
    )
    monkeypatch.setattr(
        core_install,
        "probe_unity_mcp_core_diagnostics",
        lambda *_args, **_kwargs: pytest.fail("descriptor-missing status must not route Core diagnostics"),
    )

    result = core_install.core_upgrade_status_sync({"projectPath": str(project)})

    assert result["ok"] is True
    assert result["status"] == "core_start_failed"
    assert result["ready"] is False
    assert result["runtimeCoreInfo"] is None
    assert result["consoleCaptureComplete"] is False
    assert result["diagnostics"]["descriptorPresent"] is False
    assert result["diagnostics"]["coreSourcePresent"] is True
    assert result["diagnostics"]["startupDiagnostic"]["message"] == (
        "InvalidOperationException: exact lane mismatch"
    )
    assert result["diagnostics"]["toolRoutingStarted"] is False
    assert result["diagnostics"]["mutationStarted"] is False
    assert result["diagnostics"]["commitState"] == "not_started"

    core_source.unlink()
    result = core_install.core_upgrade_status_sync({"projectPath": str(project)})
    assert result["status"] == "core_not_installed"
    assert result["diagnostics"]["startupDiagnostic"] is None


def test_core_status_does_not_read_install_tree_hashes(monkeypatch, tmp_path):
    source = runtime_paths.ROOT_DIR / "Assets" / "VRCForge"
    monkeypatch.setattr(workspace_projects, "resolve_target_project", lambda _: str(tmp_path))
    monkeypatch.setattr(core_install, "_resolve_install_source_assets", lambda: source)
    monkeypatch.setattr(
        core_install, "_unity_core_tree_identity",
        lambda *_: pytest.fail("read-only Core status must not hash the installation tree"),
    )

    result = core_install.core_upgrade_status_sync({"projectPath": str(tmp_path)})

    assert result["status"] == "core_not_installed"
    assert result["expectedCompiledIdentity"]["versionSource"] == "compiled_constant"
    assert result["expectedCompiledIdentity"]["coreVersion"]


@pytest.mark.parametrize(
    ("editor_state", "installed_version", "expected_action"),
    [
        ("closed", "1.7.10", "open_matching_unity_editor"),
        ("running", "1.7.10", "recheck_core_after_editor_startup"),
        ("unknown", "1.7.10", "verify_editor_state"),
        ("closed", "1.7.9", "diagnose_installed_core_mismatch"),
    ],
)
def test_core_upgrade_status_routes_refused_connection(
    monkeypatch, tmp_path, editor_state, installed_version, expected_action
):
    project = _write_project(tmp_path / "project")
    source = _write_verified_payload(tmp_path / "bundle")
    installed = project / "Assets" / "VRCForge"
    shutil.copytree(source, installed, dirs_exist_ok=True)
    contract = installed / "Editor" / "MCP" / "VRCForgeMcpToolContract.cs"
    contract.write_text(
        contract.read_text(encoding="utf-8").replace("1.7.10", installed_version),
        encoding="utf-8",
    )
    descriptor = project / "Library" / "VRCForge" / "mcp-core.json"
    descriptor.parent.mkdir(parents=True)
    descriptor.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(core_install, "_resolve_install_source_assets", lambda: source)
    monkeypatch.setattr(
        core_install,
        "probe_unity_mcp_core_diagnostics",
        lambda *_args, **_kwargs: {"transportError": "[WinError 10061] Connection refused"},
    )
    processes = {
        "closed": [{"commandLine": f'Unity.exe -projectPath "{tmp_path / "other"}"'}],
        "running": [{"commandLine": f'Unity.exe -projectPath "{project}"'}],
        "unknown": [{"commandLine": "Unity.exe"}],
    }
    monkeypatch.setattr(
        workspace_processes, "list_running_unity_processes",
        lambda *, require_discovery_evidence: processes[editor_state],
    )
    monkeypatch.setattr(
        core_install, "install_vrcforge_into_unity_project",
        lambda *_args, **_kwargs: pytest.fail("Core status must not write"),
    )
    monkeypatch.setattr(
        workspace_processes, "launch_unity_subprocess",
        lambda *_args, **_kwargs: pytest.fail("Core status must not launch an editor"),
    )

    installed_at = "2026-11-19T11:55:41.014275+00:00"
    result = core_install.core_upgrade_status_sync(
        {"projectPath": str(project), "installedAt": installed_at},
    )

    assert result["status"] == "core_unreachable"
    assert result["diagnostics"]["transportError"].startswith("[WinError 10061]")
    assert result["recommendedAction"] == expected_action
    assert result["installedCoreIdentity"]["coreVersion"] == installed_version
    if expected_action == "open_matching_unity_editor":
        assert result["nextAction"] == {
            "tool": "unity_open_project",
            "arguments": {"projectPath": result["projectPath"]},
        }
    elif editor_state == "running":
        assert result["nextAction"] == {
            "tool": "unity_core_upgrade_status",
            "arguments": {"projectPath": result["projectPath"], "installedAt": installed_at},
        }
    else:
        assert "nextAction" not in result
