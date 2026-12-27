import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_release_checklist_pins_complete_tool_results_and_unity_receipt_hotfix() -> None:
    checklist = (REPO_ROOT / "docs" / "RELEASE_CHECKLIST.md").read_text(encoding="utf-8")

    assert "result longer than 1000 characters" in checklist
    assert "internally scrolling card" in checklist
    assert "bind full stored results in occurrence order" in checklist
    assert "no first wheel-arrival bounce" in checklist
    assert "never renders the" in checklist
    assert "local identity-map alias list" in checklist
    assert "only" in checklist and "Developer page" in checklist
    assert "Assets/VRCForge/Core/MCP/VRCForgeApprovedObjectReceipt.cs" in checklist
    assert "c03999e57815100961016fab067f9c2b" in checklist
    assert "#if UNITY_EDITOR" in checklist
    assert "final-line `#endif`" in checklist
    assert "CS0103" in checklist
    assert "Assembly-CSharp.dll" in checklist
    assert "Editor and Player compilation have zero errors" in checklist
    assert "VRChat `Build & Test`" in checklist


def test_runtime_and_localized_about_versions_follow_release_version() -> None:
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()

    runtime_sources = (
        REPO_ROOT / "agent_mcp_2026.py",
        REPO_ROOT / "agent_mcp_standard.py",
        REPO_ROOT / "external_mcp_approval.py",
        REPO_ROOT / "tools" / "vrcforge_agent_mcp_stdio.py",
    )
    for path in runtime_sources:
        source = path.read_text(encoding="utf-8")
        assert (
            "server_version=read_vrcforge_version()" in source
            or "server_version: str = read_vrcforge_version()" in source
        )
    from dashboard_foundation import read_vrcforge_version
    assert read_vrcforge_version() == version

    for locale_name in ("en-US", "ja-JP", "zh-CN", "zh-TW"):
        locale = json.loads(
            (REPO_ROOT / "src" / "locales" / f"{locale_name}.json").read_text(
                encoding="utf-8"
            )
        )
        assert locale["settings"]["aboutProduct"] == "VRCForge {{version}}"


def test_tauri_manifest_selects_the_desktop_app_as_default_binary() -> None:
    manifest = tomllib.loads(
        (REPO_ROOT / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
    )

    assert manifest["package"]["default-run"] == "vrcforge-agentic-app"


def test_vite_dev_watcher_excludes_generated_and_evidence_trees() -> None:
    config = (REPO_ROOT / "vite.config.ts").read_text(encoding="utf-8")

    assert '"**/artifacts/**"' in config
    assert '"**/src-tauri/target/**"' in config


def test_external_stdio_import_closure_survives_packaging(tmp_path: Path) -> None:
    """No source-root imports may hide a missing packaged bridge dependency."""
    payload = tmp_path / "payload"
    manifest = json.loads((REPO_ROOT / "packaging" / "release_runtime_manifest.json").read_text(encoding="utf-8"))
    for tree in manifest["trees"]:
        shutil.copytree(REPO_ROOT / tree, payload / tree)
    bridge = payload / "tools" / "vrcforge_agent_mcp_stdio.py"
    shutil.copyfile(REPO_ROOT / "VERSION", payload / "VERSION")
    for relative in manifest["files"]:
        target = payload / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_ROOT / relative, target)
    environment = {key: value for key, value in os.environ.items() if key.upper() != "PYTHONPATH"}
    # Isolated mode and a clean environment ensure source-root imports cannot mask
    # a missing file in the staged package.
    result = subprocess.run(
        [sys.executable, "-I", str(bridge), "--help"],
        cwd=payload, env=environment, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert "--protocol-profile" in result.stdout
    # Loading the bridge catalogue must not pull in the memory runtime merely
    # to classify three tool names. -I also excludes environment import paths.
    import_probe = subprocess.run(
        [
            sys.executable, "-I", "-c",
            f"import runpy, sys; runpy.run_path({str(bridge)!r}, run_name='_packaged_import_probe'); "
            "assert 'agent_memory_tool_contract' in sys.modules; "
            "assert not {'agent_memory_tools', 'memory_consolidation_sources', 'memory_safety'} & sys.modules.keys()",
        ],
        cwd=payload, env=environment, capture_output=True, text=True, timeout=30,
    )
    assert import_probe.returncode == 0, import_probe.stderr
    initialize_request = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": "2025-11-25", "capabilities": {},
            "clientInfo": {"name": "packaged-smoke", "version": "1"},
        },
    }) + "\n"
    initialize_env = {
        key: value for key, value in environment.items()
        if not key.upper().startswith("VRCFORGE_")
    }
    initialize_env["LOCALAPPDATA"] = str(tmp_path / "local-app-data")
    initialize_env["APPDATA"] = str(tmp_path / "app-data")
    initialize_env["USERPROFILE"] = str(tmp_path / "user-profile")
    initialized_notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    browse = {
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "vrcforge_list_tool_blocks", "arguments": {}},
    }
    invalid_query = {**browse, "id": 3, "params": {**browse["params"], "arguments": {"query": ""}}}
    requests = initialize_request + "".join(
        json.dumps(message) + "\n" for message in (initialized_notification, browse, invalid_query)
    )
    session = subprocess.run(
        [
            sys.executable, "-I", str(bridge),
            "--base-url", "http://127.0.0.1:1",
            "--config", str(payload / "missing-config.json"),
            "--protocol-profile", "mcp-1x", "--exposure-layer", "planning",
        ],
        cwd=payload, env=initialize_env, input=requests,
        capture_output=True, text=True, timeout=30,
    )
    assert session.returncode == 0, session.stderr
    messages = [json.loads(line) for line in session.stdout.splitlines()]
    responses = {msg["id"]: msg for msg in messages if "id" in msg}
    assert responses[1]["result"]["serverInfo"]["version"] == (payload / "VERSION").read_text(encoding="utf-8").strip()
    assert "result" in responses[2], json.dumps(responses[2])
    result = responses[2]["result"]
    assert result["isError"] is False, result
    assert result["structuredContent"]["tree"]["name"] == "capabilities"
    assert responses[3]["result"]["isError"] is True
    assert responses[3]["result"]["structuredContent"]["issues"][0]["path"] == "query"


def test_desktop_project_selection_is_confirmed_before_unity_readiness() -> None:
    commands = (REPO_ROOT / "src-tauri" / "src" / "commands.rs").read_text(
        encoding="utf-8"
    )
    api = (REPO_ROOT / "src" / "lib" / "api" / "app.ts").read_text(
        encoding="utf-8"
    )
    hook = (
        REPO_ROOT / "src" / "app" / "navigation" / "use-dashboard-project-selection.ts"
    ).read_text(encoding="utf-8")

    assert '"/api/state".to_string()' in commands
    assert 'serde_json::json!({"projectPath": request.project_path})' in commands
    assert '"select_unity_project"' in api
    assert hook.index("await selectUnityProject(endpoint, projectPath)") < hook.index(
        "await refreshUnityReadiness(endpoint)"
    )
    assert "state.selectedProjectPath" in hook
    # General and empty workspaces are exercised by test_dashboard_project_selection_browser.mjs.
    assert "confirmedProjectPath" in hook
    assert "normalizeProjectPathKey(confirmedProjectPath)" in hook
    assert "normalizedConfirmedProjectPath === normalizedProjectPath" in hook


def test_desktop_restores_authoritative_project_without_guessing_first_item() -> None:
    app = (REPO_ROOT / "src" / "App.tsx").read_text(encoding="utf-8")
    types = (REPO_ROOT / "src" / "lib" / "api" / "types.ts").read_text(encoding="utf-8")

    restored = app.index("bootstrap?.health.state?.selectedProjectPath")
    applied = app.index("setActiveProjectPath(authoritativeSelectedProjectPath)")
    assert restored < applied
    assert "activeMcpProjects.length === 1" not in app
    assert "setActiveProjectPath(projectKey(projectItems[0]))" not in app
    assert "state?: ProjectSelectionState" in types


def test_user_requested_temporary_chat_is_not_overwritten_by_authoritative_project() -> None:
    app = (REPO_ROOT / "src" / "App.tsx").read_text(encoding="utf-8")

    helper = app.index("function openTemporaryChat()")
    marks_initialization_complete = app.index("projectInitRef.current = true;", helper)
    clears_project_scope = app.index("newTemporaryChat();", marks_initialization_complete)
    restore_guard = app.index(
        "if (projectInitRef.current || activeProjectPath || !authoritativeSelectedProjectPath)"
    )
    authoritative_restore = app.index("setActiveProjectPath(authoritativeSelectedProjectPath)")

    assert helper < marks_initialization_complete < clears_project_scope
    assert restore_guard < authoritative_restore
    assert "onNewTemporaryChat={openTemporaryChat}" in app


def test_app_approval_actions_keep_the_pending_items_exact_project_scope() -> None:
    hook = (
        REPO_ROOT / "src" / "features" / "approvals" / "use-approval-execution.ts"
    ).read_text(encoding="utf-8")

    assert "const approvalScope = scopeForApproval(approval.id);" in hook
    assert "const approvalScope = scopeForApproval(approvalId, allowFutureCategory);" in hook
    assert hook.count("const approvalScope = scopeForApproval(approvalId);") == 1
    assert "approveAgentApproval(endpoint, approvalId, approvalScope)" in hook
    assert "rejectAgentApproval(endpoint, approvalId, approvalScope)" in hook
    assert "? approval.projectRoot?.trim() || \"\"" in hook
    assert ": activeRuntimeProjectPath.trim();" in hook
    assert "expectedProjectRoot: projectRoot || undefined" in hook


def test_approval_allow_split_button_keeps_allow_once_primary_and_future_scoped() -> None:
    split_button = (
        REPO_ROOT / "src" / "components" / "approvals" / "approval-allow-split-button.tsx"
    ).read_text(encoding="utf-8")
    scoped_card = (
        REPO_ROOT / "src" / "components" / "approvals" / "scoped-pending-approval-card.tsx"
    ).read_text(encoding="utf-8")
    pending_strip = (
        REPO_ROOT / "src" / "components" / "approvals" / "pending-approvals-strip.tsx"
    ).read_text(encoding="utf-8")

    assert 'onClick={() => onApprove(approvalId)}' in split_button
    assert "onApprove(approvalId, true);" in split_button
    assert 'aria-haspopup="menu"' in split_button
    assert "ApprovalAllowSplitButton" in scoped_card
    assert "ApprovalAllowSplitButton" in pending_strip


def test_tauri_approval_command_moves_blocking_backend_request_off_the_ui_thread() -> None:
    commands = (REPO_ROOT / "src-tauri" / "src" / "commands.rs").read_text(encoding="utf-8")
    approval_start = commands.index("pub async fn approve_agent_approval(")
    approval_end = commands.index("\n#[tauri::command]", approval_start + 1)
    approval_command = commands[approval_start:approval_end]

    assert "blocking_backend_json_request(move ||" in approval_command
    assert "backend_json_request(" in approval_command
    assert ".await" in approval_command


def _build_script() -> str:
    return (REPO_ROOT / "packaging" / "build_release.ps1").read_text(encoding="utf-8")


def test_release_build_runs_unity_csharp_syntax_gate_before_building_payload() -> None:
    source = _build_script()
    gate = "VRCForge.CSharpSyntaxGate\\VRCForge.CSharpSyntaxGate.csproj"

    assert gate in source
    assert 'throw "Unity C# syntax gate failed. No release payload was built."' in source
    assert source.index(gate) < source.index("Build-TauriDesktopApp -DestinationExe")
    resolver = source[source.index("function Resolve-DotNetExe") : source.index("function Resolve-NpmExe")]
    assert '--list-sdks 2>$null' in resolver
    assert '[int]$Matches["major"] -ge 8' in resolver


@pytest.mark.skipif(os.name != "nt", reason="the release builder uses Windows PowerShell")
@pytest.mark.parametrize("shell", ["powershell.exe"] + (["pwsh.exe"] if shutil.which("pwsh.exe") else []))
def test_release_dotnet_commands_do_not_inherit_path_opt_in(tmp_path: Path, shell: str) -> None:
    dotnet = tmp_path / "dotnet.cmd"
    dotnet.write_text(
        '@echo off\n'
        'if not "%DOTNET_ADD_GLOBAL_TOOLS_TO_PATH%"=="false" exit /b 41\n'
        'if "%~1"=="--list-sdks" (echo 8.0.421 [fixture] & exit /b 0)\n'
        'if "%~1"=="publish" goto publish\n'
        'echo %~1\nexit /b 0\n'
        ':publish\necho %*\nexit /b 7\n',
        encoding="ascii",
    )
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        r"""
$ErrorActionPreference = "Stop"
$source = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:VRCFORGE_RELEASE_TEST_SCRIPT, [ref]$null, [ref]$null)
foreach ($definition in $source.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -in @("Invoke-ReleaseDotNet", "Resolve-DotNetExe")
}, $false)) {
    . ([scriptblock]::Create($definition.Extent.Text))
}
$executable = Resolve-DotNetExe
if ($executable -ne $env:VRCFORGE_RELEASE_TEST_DOTNET) { throw "Wrong SDK fixture" }
if ($env:DOTNET_ADD_GLOBAL_TOOLS_TO_PATH -cne "true") { throw "SDK probe changed the caller environment" }
if ((Invoke-ReleaseDotNet $executable run --project example.csproj) -cne "run" -or $LASTEXITCODE -ne 0) {
    throw "Run did not receive the protected environment and preserve its result"
}
$publish = $source.Find({
    param($node)
    $node -is [System.Management.Automation.Language.CommandAst] -and
        $node.GetCommandName() -eq "Invoke-ReleaseDotNet" -and $node.CommandElements[2].Value -eq "publish"
}, $false)
$dotnetExe = $executable
$Configuration = "Release"
$Version = "1.2.3-test"
$legacyLauncherBuildRoot = "output"
$received = & ([scriptblock]::Create($publish.Extent.Text))
$expected = 'publish .\launcher\VRCForge.Launcher\VRCForge.Launcher.csproj -c Release -r win-x64 ' +
    '-p:Platform=x64 -p:Version=1.2.3-test -p:DebugType=none -p:DebugSymbols=false -o output'
if ($received -cne $expected -or $LASTEXITCODE -ne 7) {
    throw "Unexpected publish arguments or exit code: $received (exit $LASTEXITCODE)"
}
if ($env:DOTNET_ADD_GLOBAL_TOOLS_TO_PATH -cne "true") { throw "Release command changed the caller environment" }
exit 0
""",
        encoding="ascii",
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        cwd=tmp_path,
        env=os.environ | {
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "DOTNET_ADD_GLOBAL_TOOLS_TO_PATH": "true",
            "VRCFORGE_RELEASE_TEST_SCRIPT": str(REPO_ROOT / "packaging" / "build_release.ps1"),
            "VRCFORGE_RELEASE_TEST_DOTNET": str(dotnet),
        },
        text=True,
        errors="replace",
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_unity_csharp_syntax_gate_rejects_invalid_source(tmp_path: Path, installed_tools_appdata: Path) -> None:
    def has_net8_sdk(candidate: str) -> bool:
        output = subprocess.run(
            [candidate, "--list-sdks"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        return any(
            version.split(".", 1)[0].isdigit() and int(version.split(".", 1)[0]) >= 8
            for line in output.splitlines()
            if (version := line.strip().split(" ", 1)[0])
        )

    candidates = [
        shutil.which("dotnet"),
        str(installed_tools_appdata / "Microsoft" / "dotnet" / "dotnet.exe"),
    ]
    dotnet = next(
        (
            candidate
            for candidate in candidates
            if candidate and Path(candidate).is_file() and has_net8_sdk(candidate)
        ),
        None,
    )
    if dotnet is None:
        pytest.skip("A .NET SDK is required for the Unity C# syntax gate fixture.")

    source_root = tmp_path / "Assets" / "VRCForge"
    source_root.mkdir(parents=True)
    (source_root / "Invalid.cs").write_text(
        "internal static class Invalid { private static bool Check(bool value) { if (value)) return true; return false; } }\n",
        encoding="utf-8",
    )
    project = REPO_ROOT / "packaging" / "VRCForge.CSharpSyntaxGate" / "VRCForge.CSharpSyntaxGate.csproj"
    result = subprocess.run(
        [dotnet, "run", "--project", str(project), "--configuration", "Release", "--", str(source_root)],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 1
    assert "Unity C# syntax gate failed" in result.stderr
    assert "Invalid.cs" in result.stderr


def test_smoke_flavor_is_compile_time_scoped_and_cannot_enter_release_build() -> None:
    release_build = _build_script()
    publish = (REPO_ROOT / "packaging" / "publish_release.ps1").read_text(encoding="utf-8")

    # The normal build/publish paths do not accept the smoke compiler token or
    # smoke output names, so a smoke binary cannot become a release-manifest asset.
    assert "SMOKE_ID" not in release_build
    assert "VRCFORGE_SMOKE_BUILD" not in release_build
    assert "VRCForge-Smoke-" not in release_build
    assert "SMOKE_ID" not in publish
    assert "VRCFORGE_SMOKE_BUILD" not in publish
    assert "VRCForge-Smoke-" not in publish

    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        source = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8")
        assert '!error "SMOKE_ID cannot be supplied directly' in source
        assert "!ifdef VRCFORGE_SMOKE_BUILD" in source
        system_command = source.split("!system", 1)[1].split("= 0", 1)[0]
        assert "${SMOKE_ID}" not in system_command
        assert "VRCFORGE_NSIS_SMOKE_ID" not in system_command
        assert "ValidateNsisSmokeIdentity.ps1" in system_command
        assert '!define SMOKE_ID "$%VRCFORGE_NSIS_SMOKE_ID%"' in source

        assert '!define INSTALL_LEAF "VRCForge-Smoke-${SMOKE_ID}"' in source
        assert '!define UNINSTALL_KEY "VRCForge-Smoke-${SMOKE_ID}"' in source
        assert '!define INSTALLER_LANGUAGE_KEY "Software\\VRCForge\\InstallerSmoke\\${SMOKE_ID}"' in source
        assert '!define START_MENU_GROUP "VRCForge Smoke ${SMOKE_ID}"' in source
        assert '!define DESKTOP_SHORTCUT "VRCForge Smoke ${SMOKE_ID}.lnk"' in source
        assert '!define USER_DATA_RELATIVE "VRCForge\\installer-smoke\\${SMOKE_ID}"' in source
        assert "!else" in source
        assert '!define INSTALL_LEAF "VRCForge"' in source
        assert 'InstallDir "$PROGRAMFILES64\\${INSTALL_LEAF}"' in source
        assert "Function ${Prefix}ValidateScopedInstallDir" in source
        assert 'StrCmp "$INSTDIR" "$PROGRAMFILES64\\${INSTALL_LEAF}"' in source
        assert "Call ValidateScopedInstallDir" in source
        assert "Call un.ValidateScopedInstallDir" in source
        assert '-ExpectedInstallLeaf "${INSTALL_LEAF}" -StateTag "${STATE_TAG}"' in source
        assert 'DeleteRegKey HKLM "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${UNINSTALL_KEY}"' in source
        assert 'DeleteRegKey /ifempty HKCU "${INSTALLER_LANGUAGE_KEY}"' in source
        assert '!define APP_USER_MODEL_ID "app.vrcforge.agentic"' in source
        assert '!include "VRCForge_InstallFinalization.nsh"' in source
        assert "!insertmacro VrcForgeFinishInstallation" in source
        finalization = (REPO_ROOT / "installer/VRCForge_InstallFinalization.nsh").read_text(encoding="utf-8")
        assert 'WriteRegStr HKCU "Software\\Classes\\AppUserModelId\\${APP_USER_MODEL_ID}" "DisplayName" "VRCForge"' in finalization
        assert 'WriteRegStr HKCU "Software\\Classes\\AppUserModelId\\${APP_USER_MODEL_ID}" "IconUri" "$INSTDIR\\VRCForge.png"' in finalization
        assert 'DeleteRegKey HKCU "Software\\Classes\\AppUserModelId\\${APP_USER_MODEL_ID}"' in source

    validator = (REPO_ROOT / "installer" / "ValidateNsisSmokeIdentity.ps1").read_text(encoding="utf-8")
    assert '[Environment]::GetEnvironmentVariable("VRCFORGE_NSIS_SMOKE_ID", "Process")' in validator
    assert '$smokeId -cnotmatch "^[a-f0-9]{32}$"' in validator


def test_installer_smoke_documentation_uses_the_exact_isolated_identity() -> None:
    source = (REPO_ROOT / "packaging" / "README.md").read_text(encoding="utf-8")

    assert '$smokeId = [guid]::NewGuid().ToString("N")' in source
    assert "compiler-scoped smoke flavor" in source
    assert "Never point this command at `dist\\release`" in source
    assert "artifacts\\installer-smoke-build\\$smokeId\\VRCForge_Offline_Installer_x64.exe" in source
    assert "--installer dist\\release\\VRCForge_Offline_Installer_x64.exe" not in source
    assert "--smoke-id $smokeId" in source
    assert '--install-dir "$env:ProgramFiles\\VRCForge-Smoke-$smokeId"' in source
    assert '--user-data-root "$env:LOCALAPPDATA\\VRCForge\\installer-smoke\\$smokeId"' in source
    assert "--scope production-clean" in source
    assert "--production-clean-confirmation I-OWN-THIS-DISPOSABLE-WINDOWS-ENVIRONMENT" in source
    assert '--upgrade-installer "<downloaded official v1.6.0 offline installer>"' in source
    assert "Do not run `production-clean` on a normal workstation" in source
    assert "--upgrade-from-installer-sha256 853dfce74830e73098cc55240abf1e23162d66e579225d16f5b13d44089ca2d4" in source


def test_installers_bind_shortcuts_to_the_installed_icon_and_working_directory() -> None:
    expected_shortcuts = (
        'CreateShortCut "$DESKTOP\\${DESKTOP_SHORTCUT}" "$INSTDIR\\VRCForge.exe" "" "$INSTDIR\\VRCForge.ico" 0',
        'CreateShortCut "$SMPROGRAMS\\${START_MENU_GROUP}\\VRCForge.lnk" "$INSTDIR\\VRCForge.exe" "" "$INSTDIR\\VRCForge.ico" 0',
    )
    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        source = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8")
        assert '!include "VRCForge_InstallFinalization.nsh"' in source
        assert "!insertmacro VrcForgeFinishInstallation" in source
        source = (REPO_ROOT / "installer/VRCForge_InstallFinalization.nsh").read_text(encoding="utf-8")
        shortcuts_start = source.index('CreateDirectory "$SMPROGRAMS\\${START_MENU_GROUP}"')
        shortcuts_end = source.index("!ifndef VRCFORGE_SMOKE_BUILD", shortcuts_start)
        shortcut_block = source[shortcuts_start:shortcuts_end]

        assert 'SetOutPath "$INSTDIR"' in shortcut_block
        for expected in expected_shortcuts:
            assert expected in shortcut_block


def test_elevated_installers_never_launch_the_desktop_app_from_the_finish_page() -> None:
    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        source = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8")

        assert "RequestExecutionLevel admin" in source
        assert "MUI_FINISHPAGE_RUN" not in source
        assert "LangString RunText" not in source
        assert "would inherit administrator integrity" in source


def test_installers_gracefully_close_only_the_installed_app_before_atomic_activation() -> None:
    helper = (REPO_ROOT / "installer" / "VRCForge_WebPayload.ps1").read_text(encoding="utf-8")
    extract = helper[helper.index("function Invoke-Extract") :]

    assert "function Request-InstalledAppExit" in helper
    assert '[VrcForgeInstaller.RestartManagerNative]::RmStartSession' in helper
    assert '[VrcForgeInstaller.RestartManagerNative]::RmRegisterResources' in helper
    assert '[VrcForgeInstaller.RestartManagerNative]::RmShutdown' in helper
    assert "RmForceShutdown" not in helper
    assert 'Join-Path $root "VRCForge.exe"' in helper
    assert 'Join-Path $root "backend\\vrcforge_backend.exe"' in helper
    assert "function Get-ExactInstalledProcessTargets" in helper
    assert "function Stop-ExactInstalledProcessTargets" in helper
    assert "$process.StartTime.ToFileTimeUtc()" in helper
    assert "$process.MainModule.FileName" in helper
    assert "return $targets.ToArray()" in helper
    assert "$process.Kill()" in helper
    assert "GetProcessesByName" not in helper
    assert extract.index("Assert-InstalledPayload $installStage") < extract.index(
        "Request-InstalledAppExit $destination"
    )
    assert extract.index("Request-InstalledAppExit $destination") < extract.index(
        "Assert-InstallNotRunning $destination"
    )

    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        installer = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8")
        assert "$(ClosingRunningAppText)" in installer
        assert "$(ActivationFailedText)" in installer
        assert "Please close any running VRCForge instance first" not in installer
        assert "taskkill" not in installer


def test_nsis_message_boxes_have_silent_default_and_keep_error_abort_paths() -> None:
    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        lines = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8").splitlines()
        message_box_indexes = [index for index, line in enumerate(lines) if "MessageBox " in line]

        assert message_box_indexes
        for index in message_box_indexes:
            if "MB_RETRYCANCEL" in lines[index]:
                assert "/SD IDCANCEL IDRETRY " in lines[index]
                assert lines[index + 1].strip() == "SetErrorLevel 2"
                assert lines[index + 2].strip() == "Abort"
            else:
                assert lines[index].rstrip().endswith(" /SD IDOK")
            if "MB_ICONSTOP" in lines[index] and "MB_RETRYCANCEL" not in lines[index]:
                assert lines[index + 1].strip() == "Abort"


def test_installer_busy_preflight_and_activation_retry_stay_in_same_installation() -> None:
    helper = (REPO_ROOT / "installer/VRCForge_WebPayload.ps1").read_text(encoding="utf-8")
    assert '"CheckNotRunning"' in helper
    busy_check = helper[helper.index("function Assert-InstallNotRunning"):helper.index("function Get-ExactInstalledProcessTargets")]
    assert "Get-ExactInstalledProcessTargets $resources" in busy_check
    assert busy_check.index("Get-ExactInstalledProcessTargets") < busy_check.index("New-Object IO.FileStream")
    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        source = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8")
        section = source[source.index('Section "Install"'):source.index('Section "Uninstall"')]
        assert section.index("install_retry:") < section.index("-Action CheckNotRunning")
        assert section.index("-Action CheckNotRunning") < section.index("-Action Extract")
        assert '"$(CloseRunningAppText)" /SD IDCANCEL IDRETRY install_retry' in section
        assert r'"$(ActivationFailedText)$\r$\n$InstallErrorDetail" /SD IDCANCEL IDRETRY install_retry' in section
        assert section.count("IDRETRY install_retry") == 2
        if "Web_Installer" in name:
            # Extract consumes the verified download stage even after failure.
            # Retry must prepare a fresh stage, never reuse the deleted one.
            assert section.index("install_retry:") < section.index("-Action Prepare")
            assert section.index("FileClose $0") < section.index('Delete "$PayloadStatePath"') < section.index("-Action Extract")


def test_installers_scope_powershell_module_path_to_both_process_entrypoints() -> None:
    expected_call = (
        'System::Call \'kernel32::SetEnvironmentVariable(t "PSModulePath", '
        't "$WINDIR\\System32\\WindowsPowerShell\\v1.0\\Modules") i .r0\''
    )
    for name in ("VRCForge_Offline_Installer_x64.nsi", "VRCForge_Web_Installer_x64.nsi"):
        source = (REPO_ROOT / "installer" / name).read_text(encoding="utf-8")
        assert source.count(expected_call) == 2
        for function_name in ("Function .onInit", "Function un.onInit"):
            block = source[source.index(function_name) : source.index("FunctionEnd", source.index(function_name))]
            assert expected_call in block
            call_index = block.index(expected_call)
            compare_index = block.index("StrCmp $0 0 0 +2", call_index)
            assert block.index("Abort", compare_index) > compare_index
        assert "WriteReg" not in source[source.index("Function .onInit") : source.index("FunctionEnd", source.index("Function .onInit"))]
        assert "WriteReg" not in source[source.index("Function un.onInit") : source.index("FunctionEnd", source.index("Function un.onInit"))]


def test_desktop_cooperates_with_restart_manager_without_changing_normal_close_to_tray() -> None:
    main = (REPO_ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    lifecycle = (
        REPO_ROOT / "src-tauri" / "src" / "restart_manager_windows.rs"
    ).read_text(encoding="utf-8")

    assert "mod restart_manager_windows;" in main
    assert "install_restart_manager_window_hook(&window)" in main
    close_handler = main[main.index(".on_window_event") : main.index(".run(", main.index(".on_window_event"))]
    assert close_handler.index("take_restart_manager_shutdown_request()") < close_handler.index(
        "api.prevent_close()"
    )
    assert "shutdown_and_exit_app(window.app_handle())" in close_handler
    assert "WM_QUERYENDSESSION" in lifecycle
    assert "WM_ENDSESSION" in lifecycle
    assert "ENDSESSION_CLOSEAPP" in lifecycle
    assert "SetWindowSubclass" in lifecycle
    assert "PostMessageW(hwnd, WM_CLOSE" in lifecycle

    smoke = (
        REPO_ROOT / "scripts" / "smoke_restart_manager_shutdown.ps1"
    ).read_text(encoding="utf-8")
    assert 'Join-Path $packageRoot "VRCForge.exe"' in smoke
    assert 'Join-Path $packageRoot "backend\\vrcforge_backend.exe"' in smoke
    assert "[VrcForgeRmSmoke]::RmShutdown($sessionHandle, 0" in smoke
    assert "GetProcessesByName" not in smoke


def test_payload_helper_accepts_only_the_exact_compiled_scope_identity() -> None:
    source = (REPO_ROOT / "installer" / "VRCForge_WebPayload.ps1").read_text(encoding="utf-8")

    assert '[string]$ExpectedInstallLeaf = "VRCForge"' in source
    assert '[string]$StateTag = "VRCForge"' in source
    assert '$ExpectedInstallLeaf -cne $StateTag' in source
    assert "$ExpectedInstallLeaf -cmatch '^VRCForge-Smoke-[a-f0-9]{32}$'" in source
    assert '[string]::Equals([IO.Path]::GetFileName($destination), $ExpectedInstallLeaf, [StringComparison]::Ordinal)' in source
    assert '"VRCForge Installer Staging-$ExpectedInstallLeaf"' in source
    assert '"$script:InstallSiblingPrefix-$Kind-"' in source


def test_release_python_resolver_supports_the_windows_launcher() -> None:
    source = _build_script()
    resolver = source[
        source.index("function Resolve-PythonExe") : source.index("\n}", source.index("function Resolve-PythonExe"))
    ]

    assert "Get-Command python.exe" in resolver
    assert "Get-Command python" in resolver
    assert "Get-Command py.exe" in resolver
    assert resolver.index("Get-Command python.exe") < resolver.index("Get-Command py.exe")


def test_release_packaged_backend_smoke_reuses_resolved_python() -> None:
    source = _build_script()

    assert "$pythonExe = Resolve-PythonExe" in source
    assert "& $pythonExe .\\scripts\\smoke_packaged_backend.py" in source
    assert "& python .\\scripts\\smoke_packaged_backend.py" not in source
    assert source.index("$pythonExe = Resolve-PythonExe") < source.index(
        "& $pythonExe .\\scripts\\smoke_packaged_backend.py"
    )


def test_backend_packaging_collects_and_verifies_approval_services() -> None:
    source = (REPO_ROOT / "packaging" / "build_backend.ps1").read_text(encoding="utf-8")

    assert "--collect-submodules backend" in source
    required = source.split("$requiredRuntimeModules = @(", 1)[1].split(")", 1)[0]
    assert "'backend.approval.recovery'" in required
    assert "'backend.approval.transactions'" in required


def test_backend_packaging_installs_listed_library_versions_first() -> None:
    source = (REPO_ROOT / "packaging" / "build_backend.ps1").read_text(encoding="utf-8")

    install = source.index('-m pip install --disable-pip-version-check -r (Join-Path $repoRoot "requirements.txt")')
    assert install < source.index("& $pyinstaller.Source `")


def test_backend_packaging_collects_skill_registry_service() -> None:
    source = (REPO_ROOT / "packaging" / "build_backend.ps1").read_text(encoding="utf-8")

    assert "--hidden-import agent_skill_registry" in source


def test_backend_packaging_collects_and_verifies_winpty_runtime_files() -> None:
    source = (REPO_ROOT / "packaging" / "build_backend.ps1").read_text(encoding="utf-8")

    assert "--hidden-import winpty" in source
    assert "--collect-data winpty" in source
    assert '"_internal\\winpty\\OpenConsole.exe"' in source
    assert '"_internal\\winpty\\winpty-agent.exe"' in source
    assert "PyInstaller did not collect required PTY runtime file" in source


def test_publish_path_only_accepts_strict_release_policy() -> None:
    source = (REPO_ROOT / "packaging" / "publish_release.ps1").read_text(encoding="utf-8")

    assert '[string]$buildPolicy.mode -ne "strict"' in source
    assert "$buildPolicy.releaseEligible -ne $true" in source


@pytest.mark.skipif(os.name != "nt", reason="the release publisher uses Windows PowerShell")
@pytest.mark.parametrize("shell", ["powershell.exe"] + (["pwsh.exe"] if shutil.which("pwsh.exe") else []))
def test_draft_release_flags_follow_the_prerelease_suffix(tmp_path: Path, shell: str) -> None:
    probe = tmp_path / "draft_flags.ps1"
    probe.write_text(
        r"""
param([string]$Publisher)
$ErrorActionPreference = "Stop"
$source = [System.Management.Automation.Language.Parser]::ParseFile($Publisher, [ref]$null, [ref]$null)
$assignments = $source.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.AssignmentStatementAst]
}, $false)
$classify = $assignments | Where-Object { $_.Left.VariablePath.UserPath -eq "expectedPrerelease" }
$create = $assignments | Where-Object { $_.Left.VariablePath.UserPath -eq "createArgs" } | Select-Object -First 1
# Run only the classifier and argument construction, never the upload command.
$arguments = $create.Parent.Statements | Where-Object {
    $_ -is [System.Management.Automation.Language.AssignmentStatementAst] -or
    $_ -is [System.Management.Automation.Language.IfStatementAst]
}
$buildArgs = [scriptblock]::Create((@($classify.Extent.Text) + $arguments.Extent.Text) -join [Environment]::NewLine)
foreach ($Version in $args) {
    . $buildArgs
    [pscustomobject]@{
        version = $Version
        draft = $createArgs -contains "--draft"
        prerelease = $createArgs -contains "--prerelease"
        expectedPrerelease = $expectedPrerelease
    } | ConvertTo-Json -Compress
}
""",
        encoding="ascii",
    )
    versions = {
        "2.0.0-next.1": True, "1.12.0-next.4": True, "2.0.0-preview.3": True,
        "2.0.0-alpha": True, "2.0.0-beta.2": True, "2.0.0-rc.1": True,
        "2.0.0": False, "2.0.0+beta-build": False,
    }
    result = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe),
         str(REPO_ROOT / "packaging" / "publish_release.ps1"), *versions],
        cwd=tmp_path, text=True, errors="replace", capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert [json.loads(line) for line in result.stdout.splitlines()] == [
        dict(version=version, draft=True, prerelease=pre, expectedPrerelease=pre)
        for version, pre in versions.items()
    ]


def test_publish_path_stops_after_verified_draft_and_never_publishes_it() -> None:
    source = (REPO_ROOT / "packaging" / "publish_release.ps1").read_text(encoding="utf-8")

    assert '"--draft"' in source
    assert re.search(r"\bdraft\s*=\s*false\b", source, re.IGNORECASE) is None
    assert re.search(r"-ExpectedDraft\s+\$false\b", source, re.IGNORECASE) is None
    assert re.search(r"--method\s+PATCH\b", source, re.IGNORECASE) is None
    assert [value.lower() for value in re.findall(r"-ExpectedDraft\s+\$(true|false)\b", source, re.IGNORECASE)] == ["true"]

    final_verification = source.rindex("Assert-GitHubReleaseSnapshot `")
    final_tail = source[final_verification:]
    assert "-ExpectedDraft $true `" in final_tail
    assert "-ExpectedDraft $false" not in final_tail
    assert "Get-GitHubReleaseSnapshot" not in final_tail
    assert 'Write-Host "Created, uploaded, and verified Draft GitHub Release $tag. It remains unpublished."' in final_tail


@pytest.mark.skipif(
    os.name != "nt",
    reason="the regression is specific to Windows PowerShell native stderr",
)
@pytest.mark.parametrize(
    ("stderr_text", "allow_missing", "expected_returncode"),
    (
        ("gh: Not Found (HTTP 404)", True, 0),
        ("gh: authentication failed (HTTP 401)", True, 1),
    ),
)
def test_publish_release_readback_only_tolerates_an_expected_missing_release(
    tmp_path: Path,
    stderr_text: str,
    allow_missing: bool,
    expected_returncode: int,
) -> None:
    source = (REPO_ROOT / "packaging" / "publish_release.ps1").read_text(
        encoding="utf-8"
    )
    start = source.index("function Get-GitHubReleaseSnapshot {")
    end = source.index("function Assert-RemoteTagTarget {", start)
    function_source = source[start:end]

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    escaped_stderr = stderr_text.replace("(", "^(").replace(")", "^)")
    (fake_bin / "gh.cmd").write_text(
        f"@echo {escaped_stderr} 1>&2\r\n@exit /b 1\r\n",
        encoding="utf-8",
    )
    allow_missing_switch = "-AllowMissing" if allow_missing else ""
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "function Get-RequiredProperty { throw 'not reached' }\n"
        f"{function_source}\n"
        f"$result = Get-GitHubReleaseSnapshot -ReleaseId 367539040 {allow_missing_switch}\n"
        "if ($null -ne $result) { throw 'expected a null missing-release result' }\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PATH"] = str(fake_bin) + os.pathsep + environment.get("PATH", "")
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(probe),
        ],
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == expected_returncode, completed.stdout + completed.stderr
    if expected_returncode:
        assert "Unable to read back GitHub Release id 367539040" in completed.stderr


@pytest.mark.skipif(
    os.name != "nt",
    reason="the release publisher runs under Windows PowerShell",
)
def test_publish_release_readback_finds_an_existing_draft_by_exact_tag(
    tmp_path: Path,
) -> None:
    source = (REPO_ROOT / "packaging" / "publish_release.ps1").read_text(
        encoding="utf-8"
    )
    required_start = source.index("function Get-RequiredProperty {")
    required_end = source.index("function Get-StreamSha256 {", required_start)
    snapshot_start = source.index("function Get-GitHubReleaseSnapshot {")
    snapshot_end = source.index("function Assert-RemoteTagTarget {", snapshot_start)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    draft_record = {
        "id": 367539040,
        "tag_name": "v1.5.0",
        "target_commitish": "3169dfe8a8a8bc102fa222e8b1397f18b2cd75cb",
        "name": "VRCForge 1.5.0",
        "body": "Draft notes",
        "draft": True,
        "prerelease": False,
        "assets": [],
    }
    slurped_pages = json.dumps([[draft_record]], separators=(",", ":"))
    (fake_bin / "gh.cmd").write_text(
        f"@echo {slurped_pages}\r\n@exit /b 0\r\n",
        encoding="utf-8",
    )
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        f"{source[required_start:required_end]}\n"
        f"{source[snapshot_start:snapshot_end]}\n"
        "$result = Get-GitHubReleaseSnapshot -Tag 'v1.5.0'\n"
        "$result | ConvertTo-Json -Depth 5 -Compress\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["PATH"] = str(fake_bin) + os.pathsep + environment.get("PATH", "")
    completed = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(probe),
        ],
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    snapshot = json.loads(completed.stdout)
    assert snapshot["id"] == 367539040
    assert snapshot["tagName"] == "v1.5.0"
    assert snapshot["targetCommitish"] == "3169dfe8a8a8bc102fa222e8b1397f18b2cd75cb"
    assert snapshot["isDraft"] is True
    assert snapshot["isPrerelease"] is False


def test_publish_path_requires_version_bound_release_notes_and_reads_them_back() -> None:
    source = (REPO_ROOT / "packaging" / "publish_release.ps1").read_text(encoding="utf-8")
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    notes = (REPO_ROOT / "docs" / f"RELEASE_NOTES_{version}.md").read_text(encoding="utf-8")

    assert "function Get-VersionBoundReleaseNotes" in source
    assert '"${Target}:docs/RELEASE_NOTES_$Version.md"' in source
    assert "Get-VersionBoundReleaseNotes -Version $Version -Target $target" in source
    assert "Missing version-bound release notes in target commit:" in source
    assert "ReadAllText($releaseNotesPath" not in source
    assert '$stagedReleaseNotesPath = Join-Path $stagingRoot "release-notes.md"' in source
    assert '[System.IO.File]::WriteAllText($stagedReleaseNotesPath, $releaseNotes' in source
    assert '"--notes-file", $stagedReleaseNotesPath' in source
    assert "-ExpectedBody $releaseNotes" in source
    assert "MCP 2.0 (`2026-07-28`)" in notes
    assert "not code-signed" in notes


def test_release_payload_bundles_public_docs_and_requires_all_license_notices() -> None:
    source = _build_script()
    payload_smoke = (
        REPO_ROOT / "scripts" / "smoke_payload_zip_unpack.py"
    ).read_text(encoding="utf-8")
    web_payload = (REPO_ROOT / "installer" / "VRCForge_WebPayload.ps1").read_text(
        encoding="utf-8"
    )
    notification_icon = (REPO_ROOT / "src-tauri" / "icons" / "icon.png").read_bytes()

    for document in ("README.md", "USER_MANUAL.md", "DEPENDENCIES.md"):
        assert (
            f'Copy-Item -LiteralPath .\\{document} '
            f'-Destination (Join-Path $payloadRoot "{document}") -Force'
        ) in source

    assert (
        'Copy-Item -LiteralPath .\\src-tauri\\icons\\icon.ico '
        '-Destination (Join-Path $payloadRoot "VRCForge.ico") -Force'
    ) in source
    assert (
        'Copy-Item -LiteralPath .\\src-tauri\\icons\\icon.png '
        '-Destination (Join-Path $payloadRoot "VRCForge.png") -Force'
    ) in source
    assert notification_icon[:8] == b"\x89PNG\r\n\x1a\n"
    width = int.from_bytes(notification_icon[16:20], "big")
    height = int.from_bytes(notification_icon[20:24], "big")
    assert width == height and width >= 256
    assert 'relativePath = "VRCForge.png"' in source
    assert '"notificationIcon"' in web_payload
    assert '"VRCForge.png"' in web_payload

    for required_member in (
        "README.md",
        "USER_MANUAL.md",
        "DEPENDENCIES.md",
        "payload-integrity.json",
        "VRCForge.png",
        "licenses/VRCForge-GPL-3.0.txt",
        "licenses/VRCForge-NOTICE.txt",
        "licenses/uv-LICENSE-MIT.txt",
        "licenses/uv-LICENSE-APACHE-2.0.txt",
        "licenses/uv-DISTRIBUTION-NOTES.txt",
    ):
        assert f'"{required_member}"' in payload_smoke


def test_windows_desktop_binds_the_large_taskbar_icon_from_its_executable() -> None:
    main_source = (REPO_ROOT / "src-tauri" / "src" / "main.rs").read_text(
        encoding="utf-8"
    )
    notification_source = (
        REPO_ROOT / "src-tauri" / "src" / "approval_notification_windows.rs"
    ).read_text(encoding="utf-8")

    assert "bind_main_window_taskbar_icon(&window)" in main_source
    assert "ExtractIconExW" in notification_source
    assert "WM_SETICON" in notification_source
    assert "ICON_BIG" in notification_source


def test_packaged_public_docs_track_current_release_identity() -> None:
    version = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    english = (REPO_ROOT / "README.en.md").read_text(encoding="utf-8")
    user_manual = (REPO_ROOT / "USER_MANUAL.md").read_text(encoding="utf-8")
    packaging_guide = (REPO_ROOT / "packaging" / "README.md").read_text(encoding="utf-8")
    release_notes = (REPO_ROOT / "docs" / f"RELEASE_NOTES_{version}.md").read_text(encoding="utf-8")

    # Public download identity is distinct from the source development target.
    # Keep both localized entry points consistent without requiring obsolete
    # English marketing sentences in the Chinese README.
    stable = re.search(r"Latest published stable release: `([0-9.]+)`", user_manual)
    assert stable is not None
    published = stable.group(1)
    for document in (readme, english):
        assert f"releases/tag/v{published}" in document
        assert f"docs/RELEASE_NOTES_{published}.md" in document
        assert f"v{version}" in document
    if published != version:
        assert "尚未正式发布" in readme
        assert "has not been formally" in english
        assert f"Current source / target release: `{version}`" in user_manual
        assert f"current source / target package is `{version}`" in packaging_guide
        assert f"`{published}` remains the latest published stable package" in packaging_guide
    assert f"-Version {version}" in packaging_guide
    assert f"releases/download/v{version}/VRCForge_Windows_x64_{version}.zip" in packaging_guide
    assert f"# VRCForge {version}" in release_notes
    assert "Windows x64" in release_notes


def test_release_pairs_unity_core_with_exact_desktop_and_backend_payloads() -> None:
    source = _build_script()

    desktop_hash = source.index("$trustedDesktopSha256 =")
    backend_hash = source.index("$trustedBackendSha256 =")
    package_build = source.index(
        "-SourceAssetsPath $vrcforgeCorePayloadRoot -OutputPath $UnityPackagePath"
    )
    manifest = source.index('$payloadIntegrityManifest = [ordered]@{')

    assert desktop_hash < package_build < manifest
    assert backend_hash < package_build
    assert "$trustedReleaseDataPath" not in source
    assert 'schema = "vrcforge.payload-integrity.v1"' in source
    assert "$trustedReleaseSourcePath" not in source
    assert "sha256 = $trustedDesktopSha256" in source
    assert "sha256 = $trustedBackendSha256" in source
    assert '-SourceAssetsPath "Assets\\VRCForge"' not in source


def test_release_pairs_portable_core_root_meta_with_the_unitypackage() -> None:
    source = _build_script()

    assert '$portableCoreRootMeta = Join-Path $unityPluginRoot "Assets\\VRCForge.meta"' in source
    assert "-RootMetaOutputPath $portableCoreRootMeta" in source
    assert source.index("$portableCoreRootMeta =") < source.index("-RootMetaOutputPath $portableCoreRootMeta")
    assert '$rootGuidEntry = @($guidManifest.entries | Where-Object { $_.path -ceq "Assets/VRCForge" })[0]' in source


@pytest.mark.skipif(os.name != "nt", reason="the release directory reset uses Windows paths")
def test_release_package_reuse_recovers_output_directory_after_tauri_clears_dist(
    tmp_path: Path,
) -> None:
    source = _build_script()
    build_start = source.index(
        "    Build-TauriDesktopApp -DestinationExe (Join-Path $payloadRoot \"VRCForge.exe\")"
    )
    build_end_marker = "    New-Item -ItemType Directory -Force -Path $releaseRoot | Out-Null"
    build_end = source.index(build_end_marker, build_start) + len(build_end_marker)
    build_block = source[build_start:build_end]

    copy_start_marker = '    $releaseUnityPackage = Join-Path $releaseRoot "VRCForge.unitypackage"'
    copy_start = source.index(copy_start_marker, build_end)
    copy_end_marker = (
        '    Copy-Item -LiteralPath $UnityPackagePath -Destination '
        '(Join-Path $unityPluginRoot "VRCForge.unitypackage") -Force'
    )
    copy_end = source.index(copy_end_marker, copy_start) + len(copy_end_marker)
    package_copy_block = source[copy_start:copy_end]

    probe = tmp_path / "recreate-release-root.ps1"
    probe.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$repoRoot = $env:VRCFORGE_RELEASE_TEST_ROOT\n"
        "$payloadRoot = Join-Path $repoRoot 'dist\\VRCForge_Windows_x64'\n"
        "$releaseRoot = Join-Path $repoRoot 'dist\\release'\n"
        "$unityPluginRoot = Join-Path $payloadRoot 'unity_plugin'\n"
        "$sourceRoot = Join-Path $repoRoot 'source'\n"
        "$UnityPackagePath = Join-Path $sourceRoot 'VRCForge.unitypackage'\n"
        "New-Item -ItemType Directory -Force -Path $payloadRoot,$releaseRoot,$unityPluginRoot,$sourceRoot | Out-Null\n"
        "[System.IO.File]::WriteAllText($UnityPackagePath, 'existing Core package')\n"
        "function Build-TauriDesktopApp {\n"
        "    param([string]$DestinationExe)\n"
        "    Remove-Item -LiteralPath (Join-Path $repoRoot 'dist') -Recurse -Force\n"
        "    New-Item -ItemType Directory -Force -Path $payloadRoot | Out-Null\n"
        "    [System.IO.File]::WriteAllText($DestinationExe, 'built desktop')\n"
        "}\n"
        f"{build_block}\n"
        "New-Item -ItemType Directory -Force -Path $unityPluginRoot | Out-Null\n"
        "$reuseUnityPackage = $true\n"
        f"{package_copy_block}\n"
        "if (-not (Test-Path -LiteralPath (Join-Path $releaseRoot 'VRCForge.unitypackage'))) { throw 'release package was not copied' }\n"
        "if (-not (Test-Path -LiteralPath (Join-Path $unityPluginRoot 'VRCForge.unitypackage'))) { throw 'payload package was not copied' }\n",
        encoding="utf-8",
    )
    environment = os.environ.copy()
    environment["VRCFORGE_RELEASE_TEST_ROOT"] = str(tmp_path)
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        cwd=tmp_path,
        env=environment,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.skipif(os.name != "nt", reason="the release backend branch uses Windows paths")
def test_release_backend_directory_reuse_skips_build_and_default_still_builds(tmp_path: Path) -> None:
    source = _build_script()
    start = source.index('    $backendOutputDirectory = Join-Path $payloadRoot "backend"')
    end_marker = '    & .\\packaging\\build_alcom_litedb_reader.ps1'
    end = source.index(end_marker, start)
    backend_block = source[start:end]

    packaging = tmp_path / "packaging"
    packaging.mkdir()
    (packaging / "build_backend.ps1").write_text(
        "param([string]$OutputDir)\n"
        "$repoRoot = Split-Path -Parent $PSScriptRoot\n"
        "[System.IO.File]::WriteAllText((Join-Path $repoRoot 'backend-build-called'), 'yes')\n"
        "New-Item -ItemType Directory -Force -Path $OutputDir | Out-Null\n"
        "[System.IO.File]::WriteAllText((Join-Path $OutputDir 'vrcforge_backend.exe'), 'rebuilt backend')\n"
        "$global:LASTEXITCODE = 0\n",
        encoding="utf-8",
    )
    probe = tmp_path / "probe-backend-reuse.ps1"
    probe.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path\n"
        "$BackendDirectory = Join-Path $repoRoot 'frozen-backend'\n"
        "$payloadRoot = Join-Path $repoRoot 'payload-reuse'\n"
        "New-Item -ItemType Directory -Force -Path $BackendDirectory,$payloadRoot | Out-Null\n"
        "New-Item -ItemType Directory -Force -Path (Join-Path $BackendDirectory 'support') | Out-Null\n"
        "[System.IO.File]::WriteAllText((Join-Path $BackendDirectory 'vrcforge_backend.exe'), 'accepted backend')\n"
        "[System.IO.File]::WriteAllText((Join-Path $BackendDirectory 'support\\bundle.txt'), 'backend data')\n"
        "$reuseBackend = $true\n"
        f"{backend_block}\n"
        "if (Test-Path -LiteralPath (Join-Path $repoRoot 'backend-build-called')) { throw 'reuse branch rebuilt backend' }\n"
        "if ([System.IO.File]::ReadAllText((Join-Path $payloadRoot 'backend\\vrcforge_backend.exe')) -cne 'accepted backend') { throw 'reuse branch did not copy backend' }\n"
        "if ([System.IO.File]::ReadAllText((Join-Path $payloadRoot 'backend\\support\\bundle.txt')) -cne 'backend data') { throw 'reuse branch lost backend directory contents' }\n"
        "$payloadRoot = Join-Path $repoRoot 'payload-default'\n"
        "New-Item -ItemType Directory -Force -Path $payloadRoot | Out-Null\n"
        "$BackendDirectory = ''\n"
        "$reuseBackend = $false\n"
        "$global:LASTEXITCODE = 0\n"
        f"{backend_block}\n"
        "if (-not (Test-Path -LiteralPath (Join-Path $repoRoot 'backend-build-called'))) { throw 'default branch skipped backend build' }\n"
        "if ([System.IO.File]::ReadAllText((Join-Path $payloadRoot 'backend\\vrcforge_backend.exe')) -cne 'rebuilt backend') { throw 'default branch did not build backend' }\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
