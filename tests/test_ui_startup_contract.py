"""Native lifecycle and packaged latency probe contracts only.

The browser replays exercise the actual entry and components. Startup paint, lazy
assets and locale requests run in test_startup_splash_browser. Refresh ownership,
Skills and the editor menu run in test_bootstrap_silent_refresh_browser. Project
restoration and workbench scope run in test_sidebar_project_navigation_ui and
test_project_type_contract. Runtime scope and graceful quit are exercised by
test_runtime_snapshot_browser and test_tray_and_quit_browser.
"""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def test_main_window_close_hides_to_tray_while_explicit_quit_stops_backend() -> None:
    source = _read("src-tauri/src/main.rs")
    close_start = source.index(".on_window_event")
    close_end = source.index(".run(tauri::generate_context!())", close_start)
    close_handler = source[close_start:close_end]

    assert "CloseRequested { api, .. }" in close_handler
    assert "api.prevent_close();" in close_handler
    assert "window.hide()" in close_handler
    assert "shutdown_managed_backend" not in close_handler
    assert "app.exit" not in close_handler

    quit_start = source.index('"quit" => {')
    quit_end = source.index("_ => {}", quit_start)
    quit_handler = source[quit_start:quit_end]
    assert "#[cfg(windows)]" in quit_handler
    assert "force_exit_desktop();" in quit_handler
    windows_quit, other_quit = quit_handler.split("#[cfg(not(windows))]")
    assert "app.emit" not in windows_quit
    assert 'app.emit("vrcforge-app-quit-requested", ())' in other_quit
    force_start = source.index("fn force_exit_desktop() -> !")
    force_end = source.index("fn shutdown_and_exit_app", force_start)
    force_exit = source[force_start:force_end]
    assert "TerminateProcess(GetCurrentProcess(), 0)" in force_exit
    assert "std::process::exit(0)" in force_exit
    assert "shutdown_managed_backend" not in force_exit
    assert "thread::" not in force_exit
    assert ".lock()" not in force_exit
    backend = _read("src-tauri/src/backend.rs")
    assert "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK" in backend
    assert "AssignProcessToJobObject(handle, child.as_raw_handle() as HANDLE)" in backend
    assert "CreateJobObjectW(std::ptr::null(), std::ptr::null())" in backend
    prepare_start = source.index("fn prepare_app_quit")
    prepare_end = source.index("fn confirm_app_quit", prepare_start)
    prepare_command = source[prepare_start:prepare_end]
    assert "AppQuitReceipt { accepted: true }" in prepare_command
    assert "shutdown_and_exit_app" not in prepare_command
    confirm_start = prepare_end
    confirm_end = source.index("fn shutdown_and_exit_app", confirm_start)
    confirm_command = source[confirm_start:confirm_end]
    assert "shutdown_and_exit_app(&app)" in confirm_command
    lifecycle_start = source.index("fn shutdown_and_exit_app")
    lifecycle_end = source.index("#[cfg(test)]", lifecycle_start)
    lifecycle = source[lifecycle_start:lifecycle_end]
    assert "begin_managed_backend_shutdown(&state)" in lifecycle
    cleanup_start = lifecycle.index("thread::spawn(move ||")
    cleanup = lifecycle[cleanup_start:]
    assert cleanup.index("shutdown_managed_backend(&app)") < cleanup.index("app.exit(0)")
    assert "if !begin_managed_backend_shutdown(&state)" in lifecycle
    assert "prepare_app_quit," in source
    assert "confirm_app_quit," in source
    assert "window.hide()" in source[source.index("fn confirm_app_quit"):source.index("fn shutdown_and_exit_app")]
    quit_commands = source[prepare_start:lifecycle_end]
    assert "Duration::from_millis" not in quit_commands
    assert "thread::sleep" not in quit_commands


def test_main_window_restore_clears_native_minimized_state_before_showing() -> None:
    source = _read("src-tauri/src/main.rs")
    helper_start = source.index("fn restore_main_window")
    helper_end = source.index("fn show_main_window", helper_start)
    helper = source[helper_start:helper_end]

    assert "window.is_minimized().unwrap_or(false)" in helper
    assert helper.index("window.unminimize()") < helper.index("window.show()")
    assert helper.index("window.show()") < helper.index("window.set_focus()")

    setup_start = source.index(".setup(|app|")
    setup_end = source.index(".invoke_handler(", setup_start)
    setup = source[setup_start:setup_end]
    assert setup.index("WebviewWindowBuilder::from_config") < setup.index("restore_main_window(&window)")

    show_start = source.index("fn show_main_window", helper_end)
    show_end = source.index("/// Acknowledge an app-local Quit request", show_start)
    show = source[show_start:show_end]
    assert "restore_main_window(&window)" in show
    assert "window.show()" not in show
    assert "window.set_focus()" not in show


def test_packaged_latency_probe_retains_startup_budgets() -> None:
    probe_source = _read("scripts/diagnose_packaged_latency.mjs")
    assert "window.__vrcforgeStartupMetrics || {}" in probe_source
    assert "performance.timeOrigin" in probe_source
    assert 'performance.getEntriesByType("paint")' in probe_source
    assert "STARTUP_SHELL_BUDGET_MS = 100" in probe_source
    assert "BACKEND_INVOKE_BUDGET_MS = 100" in probe_source
    assert "CACHED_BOOTSTRAP_BUDGET_MS = 100" in probe_source
    assert "metrics.centerUsableMs <= metrics.sidebarsRequestedMs" in probe_source
    assert "metrics.sidebarsRequestedMs <= metrics.sidebarsMountedMs" in probe_source
    assert "process.exitCode = 1" in probe_source


def test_native_bootstrap_forwards_deferred_catalog_request() -> None:
    commands = _read("src-tauri/src/commands.rs")
    assert "defer_agent_catalog: Option<bool>" in commands
    assert 'query.push("deferAgentCatalog=true")' in commands


def test_native_setup_starts_the_owned_backend_before_webview_hydration() -> None:
    main_rs = (ROOT / "src-tauri" / "src" / "main.rs").read_text(encoding="utf-8")
    backend_rs = (ROOT / "src-tauri" / "src" / "backend.rs").read_text(encoding="utf-8")
    helper = main_rs[
        main_rs.index("fn start_managed_backend_early") : main_rs.index("fn main()")
    ]
    setup = main_rs[main_rs.index(".setup(|app|") : main_rs.index(".invoke_handler(")]
    start_command = backend_rs[
        backend_rs.index("pub fn start_backend(") : backend_rs.index("pub(crate) fn begin_backend_start")
    ]

    assert "app.state::<BackendState>()" in helper
    assert "begin_backend_start(&state)?" in helper
    assert "thread::spawn(move || run_backend_start_worker(app_handle))" in helper
    assert setup.index("start_managed_backend_early(app.handle())") < setup.index(
        "WebviewWindowBuilder::from_config"
    )
    assert start_command.index("ready_backend_start_result(") < start_command.index(
        "claim_backend_start(&mut status, retry.unwrap_or(false))"
    )
    assert "backend_session_verify_cache_valid()" in start_command


def test_runtime_session_probe_keeps_busy_backend_distinct_from_replacement() -> None:
    backend_rs = (ROOT / "src-tauri" / "src" / "backend.rs").read_text(encoding="utf-8")
    verification = backend_rs[
        backend_rs.index("pub(crate) fn ensure_backend_session_verified") :
        backend_rs.index("pub(crate) fn backend_session_verify_cache")
    ]

    assert "BackendSessionProbe::Accepted" in verification
    assert "BackendSessionProbe::Unavailable" in verification
    assert "runtime_session_busy_error()" in verification
    assert "runtime_session_verification_error()" in verification


def test_startup_latency_probe_is_manifest_bound_profile_isolated_and_providerless() -> None:
    source = _read("scripts/diagnose_packaged_latency.mjs")

    assert 'args.includes("--startup-only")' in source
    assert 'args.includes("--allow-unpushed")' in source
    assert 'args.indexOf("--profile-root")' in source
    assert 'if (!selfTest && !explicitProfileRoot)' in source
    assert "production chat and runtime stores must never be used as probe state" in source
    assert 'args.indexOf("--sample")' in source
    assert 'relative(startupProfilesRoot, profileRoot)' in source
    assert 'profileRelative.startsWith("..") || isAbsolute(profileRelative)' in source
    assert 'startupSample === "cold" && profileExistedBefore' in source
    assert 'startupSample === "warm" && !profileExistedBefore' in source
    assert "requireWarmStartupPairMarker(releaseBinding)" in source
    assert "writeColdStartupPairMarker(releaseBinding)" in source
    assert "manifestCommit: releaseBinding.manifestCommit" in source
    assert "portableSha256: releaseBinding.portableSha256" in source
    assert "profilePreparedForWarm: true" in source
    assert "prepareStartupPackage()" in source
    assert "manifestCommit !== headCommit || !worktreeClean" in source
    assert "portableSha256 !== String(portable.sha256).toLowerCase()" in source
    assert "ExtractToDirectory" in source
    assert "startupLaunchEnvironment()" in source
    assert "env: startupLaunchEnvironment()" in source
    assert "...process.env," not in source[source.index("const child = spawn(exe"):source.index("trackedChild = child")]
    for key in (
        "VRCFORGE_USER_DATA_DIR",
        "VRCFORGE_CONFIG_DIR",
        "VRCFORGE_CONFIG_PATH",
        "VRCFORGE_SETTINGS_PATH",
        "VRCFORGE_LOG_DIR",
        "VRCFORGE_ARTIFACTS_DIR",
        "APPDATA",
        "LOCALAPPDATA",
        "WEBVIEW2_USER_DATA_FOLDER",
    ):
        assert key in source
    assert '!key.toUpperCase().startsWith("VRCFORGE_")' in source
    assert "inheritedEnvironmentIsSensitive(key)" in source
    startup_branch = source.index("if (startupOnly) {", source.index("const startupMetrics"))
    input_path = source.index("const inputText =")
    assert startup_branch < input_path
    assert "providerRequestCount: providerRequests.length" in source[startup_branch:input_path]
    assert "firstNativeWindowVisible" in source[startup_branch:input_path]
    assert "nativeVisibilityEvidenceOk(nativeWindow)" in source[startup_branch:input_path]
    assert "visibleAtMs: Date.now() - launchedAt" in source
    assert "readFirstRunUiState(cdp)" in source[startup_branch:input_path]
    assert '"first-run-center-surface-under-onboarding"' in source[startup_branch:input_path]
    assert "prepareColdProfileForWarm(cdp, firstRunUiState)" in source[startup_branch:input_path]
    assert "requestPackagedAppQuit(cdp)" in source[startup_branch:input_path]
    assert "async function waitForOwnedCdpListener(identity, timeoutMs = 15000)" in source
    assert "await waitForOwnedCdpListener(trackedLaunchIdentity)" in source
    assert "forcedCleanupUsed: false" in source[startup_branch:input_path]
    assert "providerRequests.length === 0" in source[startup_branch:input_path]
    assert "sidebarMountsRecorded" in source
    assert "firstContentfulPaintRecorded" in source
    assert 'evaluateStartupBudget(startupMetrics, startupSample)' in source[startup_branch:input_path]
    assert 'sample === "cold"' in source
    assert '"startupShellRecorded"' in source
    assert '"cachedBootstrap"' not in source[source.index('sample === "cold"'):source.index(': Object.keys(checks)')]
    startup_report_write = source.index('await writeFile(outPath, `${JSON.stringify(output, null, 2)}\\n`, "utf8")', startup_branch)
    cold_marker_write = source.index("await writeColdStartupPairMarker(releaseBinding)", startup_branch)
    assert startup_report_write < cold_marker_write < input_path
