#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]
#![allow(unused_imports)]

use hmac::{Hmac, Mac};
use serde::{Deserialize, Serialize};
use sha2::Sha256;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::{
    env, fs,
    net::{TcpStream, ToSocketAddrs},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::Mutex,
    thread,
    time::{Duration, Instant},
};
use tauri::{
    menu::{Menu, MenuItem, PredefinedMenuItem},
    tray::{MouseButton, MouseButtonState, TrayIconBuilder, TrayIconEvent},
    Emitter, Manager, State,
};
use tungstenite::client::IntoClientRequest;
use tungstenite::http::HeaderValue;

mod approval_notification_windows;
mod backend;
#[cfg(windows)]
mod capture_helper;
mod chat_snapshot_paging;
mod chat_storage_diagnostics;
mod chat_file_open;
mod chatgpt_oauth;
mod commands;
mod event_bridge;
mod focused_webview_edit;
mod mcp_client;
mod renderer_recovery;
#[cfg(windows)]
mod restart_manager_windows;
mod sanitize;
mod telegram;
mod theme_background;
mod vsk_open;
#[cfg(windows)]
mod webview_chrome;

use approval_notification_windows::*;
use backend::*;
use chat_file_open::open_chat_file;
use chat_storage_diagnostics::{report_chat_storage_failure, ChatStorageLog};
use chatgpt_oauth::{
    chatgpt_oauth_activate, chatgpt_oauth_cancel, chatgpt_oauth_login, chatgpt_oauth_logout,
    chatgpt_oauth_models, chatgpt_oauth_status,
};
use commands::*;
use event_bridge::*;
use mcp_client::{fetch_mcp_client, update_mcp_client};
#[cfg(windows)]
use restart_manager_windows::*;
use sanitize::*;
use telegram::{
    telegram_configure, telegram_open_botfather, telegram_start, telegram_status, telegram_stop,
    telegram_test_connection,
};
use theme_background::*;
use vsk_open::PendingVskPaths;

const WEBVIEW2_ACCESSIBILITY_ARG: &str = "--force-renderer-accessibility";

fn webview2_args_with_accessibility(existing: Option<&str>) -> String {
    let existing = existing.unwrap_or_default().trim();
    if existing
        .split_ascii_whitespace()
        .any(|argument| argument == WEBVIEW2_ACCESSIBILITY_ARG)
    {
        existing.to_string()
    } else if existing.is_empty() {
        WEBVIEW2_ACCESSIBILITY_ARG.to_string()
    } else {
        format!("{existing} {WEBVIEW2_ACCESSIBILITY_ARG}")
    }
}

#[cfg(windows)]
fn configure_webview2_accessibility() {
    const KEY: &str = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS";
    let existing = env::var(KEY).ok();
    env::set_var(KEY, webview2_args_with_accessibility(existing.as_deref()));
}

/// Start the one managed backend while the WebView and React shell initialize.
///
/// Authority stays on the existing `BackendState`: it owns the exact child,
/// session token, and Windows Job for the full app lifetime. This worker only
/// performs the already-authenticated startup handshake and exits after
/// emitting readiness; the frontend may safely join the same in-flight start.
fn start_managed_backend_early(app: &tauri::AppHandle) -> Result<bool, String> {
    let state = app.state::<BackendState>();
    let started = begin_backend_start(&state)?;
    if started {
        let app_handle = app.clone();
        thread::spawn(move || run_backend_start_worker(app_handle));
    }
    Ok(started)
}

#[tauri::command]
fn take_pending_vsk_paths(state: State<'_, PendingVskPaths>) -> Vec<String> {
    state.take()
}

#[tauri::command]
fn take_renderer_recovery(state: State<'_, Mutex<renderer_recovery::RendererRecovery>>) -> bool {
    state.lock().unwrap_or_else(|e| e.into_inner()).take()
}

fn allow_main_webview_navigation(url: &tauri::Url) -> bool {
    match (url.scheme(), url.host_str(), url.port()) {
        ("http" | "https", Some("tauri.localhost"), None) | ("tauri", Some("localhost"), None) => true,
        ("about", None, None) => url.as_str() == "about:blank",
        #[cfg(debug_assertions)]
        ("http", Some("127.0.0.1" | "localhost"), Some(1420)) => true,
        _ => false,
    }
}

fn main() {
    #[cfg(windows)]
    if let Some(exit_code) = capture_helper::try_run_from_args() {
        std::process::exit(exit_code);
    }
    #[cfg(windows)]
    configure_webview2_accessibility();
    #[cfg(windows)]
    let _ = bind_approval_notification_identity();
    let backend_state = BackendState::new();
    let vsk_paths = PendingVskPaths::default();
    let cwd = env::current_dir().unwrap_or_else(|_| PathBuf::from("."));
    vsk_paths.enqueue_args(env::args().skip(1), &cwd);
    let builder = tauri::Builder::default();
    // Plugin owns its session-local window/mutex until App exit. Window messages
    // are not import authorization: untrusted paths only open a confirmation UI;
    // the actual import still uses the authenticated backend package checks.
    #[cfg(windows)]
    let builder = builder.plugin(tauri_plugin_single_instance::init(|app, args, cwd| {
        let pending = app.state::<PendingVskPaths>();
        pending.enqueue_args(args.into_iter().skip(1), Path::new(&cwd));
        if let Some(window) = app.get_webview_window("main") {
            restore_main_window(&window);
        }
        let _ = app.emit(vsk_open::EVENT_NAME, ());
    }));
    builder
        .plugin(tauri_plugin_deep_link::init())
        .plugin(tauri_plugin_notification::init())
        .manage(backend_state)
        .manage(Mutex::new(renderer_recovery::RendererRecovery::default()))
        .manage(vsk_paths)
        .manage(ChatStorageLog::default())
        .setup(|app| {
            start_managed_backend_early(app.handle()).map_err(std::io::Error::other)?;
            let config = app
                .config()
                .app
                .windows
                .iter()
                .find(|window| window.label == "main")
                .ok_or_else(|| std::io::Error::other("Main window configuration is missing"))?;
            let builder = tauri::WebviewWindowBuilder::from_config(app.handle(), config)?
                .on_navigation(allow_main_webview_navigation)
                // The Windows runtime marks NewWindowRequested handled for Deny.
                .on_new_window(|_, _| tauri::webview::NewWindowResponse::Deny);
            #[cfg(windows)]
            let background = saved_theme_background().unwrap_or((0x0f, 0x13, 0x1a));
            #[cfg(windows)]
            let builder = builder.background_color(tauri::window::Color(
                background.0,
                background.1,
                background.2,
                255,
            ));
            let window = builder.build()?;
            let _ = app.emit(vsk_open::EVENT_NAME, ());
            #[cfg(windows)]
            {
                webview_chrome::configure(&window, background)?;
                let _ = bind_main_window_taskbar_icon(&window);
                install_restart_manager_window_hook(&window).map_err(std::io::Error::other)?;
            }
            restore_main_window(&window);
            window.set_title(&app_window_title(&app.package_info().version.to_string()))?;
            let open_chat_item =
                MenuItem::with_id(app, "open_chat", "前往对话", true, None::<&str>)?;
            let show_item = MenuItem::with_id(app, "show", "显示主窗口", true, None::<&str>)?;
            let check_update_item =
                MenuItem::with_id(app, "check_update", "检查更新", true, None::<&str>)?;
            let separator = PredefinedMenuItem::separator(app)?;
            let quit_item = MenuItem::with_id(app, "quit", "退出 VRCForge", true, None::<&str>)?;
            let menu = Menu::with_items(
                app,
                &[
                    &open_chat_item,
                    &show_item,
                    &check_update_item,
                    &separator,
                    &quit_item,
                ],
            )?;
            let mut tray = TrayIconBuilder::new()
                .tooltip("VRCForge")
                .menu(&menu)
                .show_menu_on_left_click(false)
                .on_menu_event(|app, event| match event.id.as_ref() {
                    "open_chat" => {
                        show_main_window(app);
                        let _ = app.emit("vrcforge-tray-open-chat", ());
                    }
                    "show" => show_main_window(app),
                    "check_update" => {
                        let _ = app.emit("vrcforge-tray-check-update", ());
                    }
                    "quit" => {
                        #[cfg(windows)]
                        force_exit_desktop();
                        #[cfg(not(windows))]
                        let _ = app.emit("vrcforge-app-quit-requested", ());
                    }
                    _ => {}
                })
                .on_tray_icon_event(|tray, event| {
                    if let TrayIconEvent::Click {
                        button: MouseButton::Left,
                        button_state: MouseButtonState::Up,
                        ..
                    } = event
                    {
                        show_main_window(tray.app_handle());
                    }
                });
            if let Some(icon) = app.default_window_icon() {
                tray = tray.icon(icon.clone());
            }
            tray.build(app)?;
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![
            focused_webview_edit::edit_focused_webview,
            take_pending_vsk_paths,
            take_renderer_recovery,
            acknowledge_sub_agent_handoff,
            acknowledge_agent_goal_background_state,
            acknowledge_doctor_sidebar,
            abort_chat_attachment_upload,
            append_chat_attachment_upload,
            apply_adjustment_checkpoint,
            answer_agent_question,
            approve_agent_approval,
            show_approval_notification,
            show_background_goal_notification,
            show_agent_question_notification,
            begin_developer_options_challenge,
            begin_chat_attachment_upload,
            bind_agent_goal_owner,
            block_skill_package,
            cancel_developer_options_challenge,
            cancel_sub_agent,
            check_app_update,
            open_app_release_url,
            open_codex_chat_url,
            open_chat_web_link,
            open_support_feedback_url,
            check_skills,
            clear_agent_memory,
            clear_theme_background,
            sync_theme_appearance,
            authorize_theme_background,
            cancel_agent_desktop_action,
            cancel_agent_memory_review,
            chatgpt_oauth_activate,
            chatgpt_oauth_cancel,
            chatgpt_oauth_login,
            chatgpt_oauth_logout,
            chatgpt_oauth_models,
            chatgpt_oauth_status,
            telegram_configure,
            telegram_test_connection,
            telegram_open_botfather,
            telegram_start,
            telegram_status,
            telegram_stop,
            compact_agent_history,
            consume_session_handoff_context,
            create_adjustment_checkpoint,
            create_agent_goal,
            create_agent_memory,
            create_agent_progress,
            create_agent_question,
            create_skill,
            create_sub_agent,
            delete_adjustment_checkpoint,
            delete_agent_memory,
            delete_agent_progress,
            delete_chat_permanently,
            defer_agent_goal_delivery,
            delete_skill,
            desktop_runtime_snapshot,
            export_interrupted_apply_incident_bundle,
            export_skill_package,
            export_support_bundle,
            preview_support_feedback,
            preview_support_bundle,
            fetch_agent_approvals,
            fetch_agent_desktop_actions,
            fetch_agent_goals,
            fetch_agent_goal_background_state,
            fetch_recoverable_agent_goal_deliveries,
            fetch_agent_memory,
            fetch_agent_memory_review,
            fetch_due_agent_goals,
            fetch_agent_notes,
            fetch_agent_progress,
            fetch_agent_questions,
            fetch_agent_runs,
            fetch_agent_run_timeline,
            fetch_agent_run_detail,
            fetch_chat_tool_detail,
            fetch_agent_resource_image,
            fetch_provider_request_details,
            fetch_agent_turn_response,
            fetch_adjustment_checkpoints,
            fetch_advanced_settings,
            fetch_app_bootstrap,
            fetch_runtime_continuations,
            fetch_app_health,
            fetch_avatars,
            fetch_chats,
            generate_chat_title,
            generate_chat_input_prediction,
            validate_chat_input_prediction_model,
            cancel_chat_input_prediction,
            fetch_usage,
            fetch_data_root,
            fetch_diagnostics,
            report_chat_storage_failure,
            fetch_doctor,
            fix_doctor_check,
            fetch_external_agent_connectors,
            fetch_mcp_client,
            update_mcp_client,
            fetch_checkpoint_archive_usage,
            fetch_optimization_proof,
            fetch_optimization_proofs,
            fetch_optimization_plan,
            fetch_official_skill_signing_key,
            fetch_model_context_window,
            fetch_provider_models,
            fetch_reasoning_variants,
            fetch_checkpoints,
            fetch_interrupted_apply_recoveries,
            fetch_project_prefs,
            fetch_skill_packages,
            fetch_skills,
            fetch_sub_agent,
            fetch_sub_agents,
            fetch_workspace_diff,
            export_official_skill_signing_key,
            import_official_skill_signing_key,
            import_skill_package,
            import_legacy_theme_background,
            install_external_agent_connector,
            merge_sub_agent,
            mutate_agent_memory_review_candidate,
            materialize_agent_goal_delivery,
            overwrite_adjustment_checkpoint,
            plan_avatar_encryption,
            plan_outfit_import,
            pick_theme_background,
            preflight_skill_package,
            preview_path_to_skill,
            preview_interrupted_apply_recovery,
            recheck_interrupted_apply_recovery,
            preview_adjustment_checkpoint,
            preview_restore_checkpoint,
            record_agent_run_queued,
            list_agent_run_followups,
            cancel_agent_run_followup,
            reject_agent_approval,
            run_agent_memory_review,
            refresh_projects,
            refresh_unity_readiness,
            repair_unity_mcp_bridge,
            request_avatar_encryption_apply,
            request_agent_desktop_action,
            request_agent_run_cancel,
            request_approval_revision,
            request_optimization_apply,
            request_outfit_import,
            request_package_install,
            request_restore_checkpoint,
            request_restore_interrupted_apply_recovery,
            resolve_interrupted_apply_recovery,
            retry_sub_agent,
            resume_sub_agent,
            replace_agent_progress,
            revoke_skill_package_signer,
            save_agent_notes,
            session_handoff_action,
            save_chat_record,
            save_chats,
            select_unity_project,
            select_adjustment_checkpoint,
            set_skill_package_enabled,
            request_unity_tool_install,
            set_skill_package_safe_mode,
            send_agent_message,
            test_provider_capability,
            finish_chat_attachment_upload,
            trust_skill_package_signer,
            uninstall_skill_package,
            uninstall_external_agent_connector,
            update_adjustment_checkpoint,
            update_advanced_settings,
            update_agent_memory_review,
            update_agent_goal,
            update_agent_progress,
            wake_agent_goal,
            update_api_config,
            update_data_root,
            update_diagnostics,
            update_external_agent_gateway,
            update_model_context_window,
            update_permission_mode,
            prepare_app_quit,
            confirm_app_quit,
            update_vision_config,
            update_vertex_account,
            update_skill,
            save_project_prefs,
            fetch_project_create_options,
            create_unity_project,
            register_unity_project_managers,
            recycle_project,
            scan_project_index,
            start_backend,
            write_path_to_skill,
            ensure_agent_notes_file,
            open_folder,
            open_chat_file,
            open_local_folder,
            open_checkpoint_archive_folder,
            open_logs_folder,
            select_folder
        ])
        .on_window_event(|window, event| {
            if let tauri::WindowEvent::CloseRequested { api, .. } = event {
                #[cfg(windows)]
                if take_restart_manager_shutdown_request() {
                    shutdown_and_exit_app(window.app_handle());
                    return;
                }
                api.prevent_close();
                let _ = window.hide();
            }
        })
        .run(tauri::generate_context!())
        .expect("error while running VRCForge");
}

fn app_window_title(version: &str) -> String {
    format!("VRCForge {version}")
}

fn restore_main_window(window: &tauri::WebviewWindow) {
    if window.is_minimized().unwrap_or(false) {
        let _ = window.unminimize();
    }
    let _ = window.show();
    let _ = window.set_focus();
}

fn show_main_window(app: &tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        restore_main_window(&window);
    }
}

/// Acknowledge an app-local Quit request without starting shutdown yet.
///
/// Permission is limited to the local Tauri WebView IPC command registry; no
/// network endpoint or ambient process handle is added. The caller must first
/// receive this acknowledgement, then invoke `confirm_app_quit`; the confirmed
/// command owns a graceful shutdown; Windows tray Quit exits immediately.
#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct AppQuitReceipt {
    accepted: bool,
}

#[tauri::command]
fn prepare_app_quit() -> AppQuitReceipt {
    AppQuitReceipt { accepted: true }
}

#[tauri::command]
fn confirm_app_quit(app: tauri::AppHandle) {
    if let Some(window) = app.get_webview_window("main") {
        let _ = window.hide();
    }
    shutdown_and_exit_app(&app);
}

#[cfg(windows)]
fn force_exit_desktop() -> ! {
    use windows_sys::Win32::System::Threading::{GetCurrentProcess, TerminateProcess};

    // Explicit tray Quit must not wait on the WebView, a save, or a runtime lock.
    // Windows closes our non-inherited BackendJob handle on process exit;
    // KILL_ON_JOB_CLOSE terminates only the backend tree we started. An attached
    // backend has no owned job and is left running. Bypass Rust Drop as well,
    // because BackendState::drop performs the graceful shutdown used elsewhere.
    // Self-termination also bypasses DLL detach handlers on blocked UI threads.
    unsafe {
        TerminateProcess(GetCurrentProcess(), 0);
    }
    // Self-termination does not return on success.
    std::process::exit(0)
}

fn shutdown_and_exit_app(app: &tauri::AppHandle) {
    let state = app.state::<BackendState>();
    if !begin_managed_backend_shutdown(&state) {
        return;
    }
    let app = app.clone();
    thread::spawn(move || {
        shutdown_managed_backend(&app);
        app.exit(0);
    });
}

#[cfg(test)]
mod tests {
    use super::{
        advanced_settings_update_body, app_session_challenge_signature,
        app_session_challenge_signature_matches, app_window_title, approval_revision_body,
        approval_scope_body, begin_backend_start, begin_managed_backend_shutdown,
        developer_options_challenge_path, diagnostics_update_body, extract_challenge_signature,
        force_child_exit, hmac_sha256_hex, percent_encode_query_component, prepare_app_quit,
        prepare_runtime_files, provider_config_body,
        resolve_checkpoint_archive_folder, resolve_logs_folder, resolve_startup_logs_folder, runtime_session_busy_error, runtime_session_probe_error,
        runtime_session_verification_error, sanitize_backend_event, sanitize_text_for_webview,
        sanitize_webview_response, send_backend_graceful_shutdown_request_to,
        stop_managed_backend_child, tauri_ipc_bridge_proof, try_ensure_agent_notes_file,
        validate_local_folder_to_open,
        validate_project_folder_to_open, wait_for_child_exit, webview2_args_with_accessibility,
        webview_error_message, BackendSessionProbe, BackendState,
        DesktopAdvancedSettingsUpdateRequest, DesktopApprovalRevisionRequest,
        DesktopApprovalScopeRequest, DesktopDiagnosticsUpdateRequest,
        BACKEND_GRACEFUL_SHUTDOWN_METHOD, BACKEND_GRACEFUL_SHUTDOWN_PATH,
        DESKTOP_AGENT_MESSAGE_TIMEOUT_MS,
    };
    use std::{
        env, fs,
        io::{Read, Write},
        net::TcpListener,
        path::{Path, PathBuf},
        process::{self, Command},
        thread,
        time::{Duration, SystemTime, UNIX_EPOCH},
    };

    #[test]
    fn main_webview_navigation_allows_only_app_origins() {
        let allowed = |url| super::allow_main_webview_navigation(&tauri::Url::parse(url).unwrap());
        for url in [
            "http://tauri.localhost/",
            "https://tauri.localhost/index.html",
            "tauri://localhost/index.html",
            "about:blank",
        ] {
            assert!(allowed(url), "{url}");
        }
        for url in [
            "https://example.test/",
            "https://tauri.localhost.example.test/",
            "http://tauri.localhost:1420/",
            "tauri://example.test/",
            "https://127.0.0.1:1420/",
            "http://localhost:1421/",
            "about:srcdoc",
            "file:///fixture/report.html",
        ] {
            assert!(!allowed(url), "{url}");
        }
        for url in ["http://127.0.0.1:1420/", "http://localhost:1420/"] {
            assert_eq!(allowed(url), cfg!(debug_assertions), "{url}");
        }
    }

    fn test_dir(label: &str) -> PathBuf {
        let nonce = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("system clock should be after Unix epoch")
            .as_nanos();
        env::temp_dir().join(format!("vrcforge-{label}-{}-{nonce}", process::id()))
    }

    #[test]
    fn window_title_includes_the_packaged_app_version() {
        assert_eq!(
            app_window_title(env!("CARGO_PKG_VERSION")),
            format!("VRCForge {}", env!("CARGO_PKG_VERSION")),
        );
    }

    #[test]
    fn app_quit_prepare_returns_before_shutdown_confirmation() {
        assert!(prepare_app_quit().accepted);
    }

    #[test]
    fn early_backend_start_claims_the_single_managed_worker() {
        let state = BackendState::new();

        assert!(begin_backend_start(&state).expect("first backend start should claim ownership"));
        assert!(!begin_backend_start(&state).expect("second backend start should join ownership"));
    }

    fn create_dashboard(root: &Path) {
        let dashboard = root.join("dashboard");
        fs::create_dir_all(&dashboard).expect("dashboard directory should be created");
        fs::write(dashboard.join("index.html"), "test").expect("dashboard index should be created");
    }

    #[test]
    fn agent_notes_creation_creates_missing_parent_directories() {
        let base = test_dir("agent-notes-parent");
        let user_data = base.join("missing").join("nested");

        let path = try_ensure_agent_notes_file(&user_data)
            .expect("optional AGENTS.md should be created when its parent is missing");

        assert_eq!(path, user_data.join("AGENTS.md"));
        assert!(path.is_file());
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn runtime_preparation_ignores_optional_agent_notes_failure() {
        let base = test_dir("optional-agent-notes");
        let root = base.join("app");
        let user_data = base.join("user-data");
        create_dashboard(&root);
        fs::create_dir_all(user_data.join("AGENTS.md"))
            .expect("conflicting AGENTS.md directory should be created");

        let result = prepare_runtime_files(&root, &user_data);

        assert!(result.is_ok(), "optional AGENTS.md failure blocked runtime");
        assert!(user_data.join("config").join("settings.json").is_file());
        assert!(user_data.join("logs").is_dir());
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn runtime_preparation_reports_required_directory_failure() {
        let base = test_dir("required-runtime-dir");
        let root = base.join("app");
        let user_data = base.join("user-data");
        create_dashboard(&root);
        fs::create_dir_all(&user_data).expect("user data directory should be created");
        let logs_path = user_data.join("logs");
        fs::write(&logs_path, "not a directory").expect("logs conflict should be created");

        let error = prepare_runtime_files(&root, &user_data)
            .expect_err("required logs directory failure must block runtime");

        assert!(error.contains(&logs_path.display().to_string()));
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn hmac_sha256_matches_known_vector() {
        // RFC-style known vector: proves the RustCrypto-backed implementation
        // is byte-identical to the previous hand-rolled HMAC.
        assert_eq!(
            hmac_sha256_hex(b"key", b"The quick brown fox jumps over the lazy dog"),
            "f7bc83f430538424b13298e6aa6fb143ef4d59a14946175997479dbc2d1a3cd8",
        );
        assert_ne!(
            app_session_challenge_signature("session-token", "nonce-value"),
            app_session_challenge_signature("session-token", "other-nonce"),
        );
    }

    #[test]
    fn session_challenge_signature_match_uses_valid_hex_hmac() {
        let signature = app_session_challenge_signature("session-token", "nonce-value");

        assert!(app_session_challenge_signature_matches(
            "session-token",
            "nonce-value",
            &signature,
        ));
        assert!(app_session_challenge_signature_matches(
            "session-token",
            "nonce-value",
            &signature.to_uppercase(),
        ));
        assert!(!app_session_challenge_signature_matches(
            "session-token",
            "other-nonce",
            &signature,
        ));
        assert!(!app_session_challenge_signature_matches(
            "session-token",
            "nonce-value",
            "not-a-valid-hmac",
        ));
    }

    #[test]
    fn tauri_ipc_bridge_proof_binds_method_and_path() {
        let proof = tauri_ipc_bridge_proof("session-token", "post", "/api/app/diagnostics?view=1");
        assert_eq!(proof.len(), 64);
        assert_eq!(
            proof,
            tauri_ipc_bridge_proof("session-token", "POST", "/api/app/diagnostics?view=1")
        );
        assert_ne!(
            proof,
            tauri_ipc_bridge_proof("session-token", "GET", "/api/app/diagnostics?view=1")
        );
        assert_ne!(
            proof,
            tauri_ipc_bridge_proof("session-token", "POST", "/api/app/diagnostics?view=2")
        );
    }

    #[test]
    fn graceful_shutdown_request_uses_exact_authenticated_ipc_contract() {
        let listener = TcpListener::bind(("127.0.0.1", 0)).expect("test listener should bind");
        let endpoint = format!(
            "http://{}",
            listener
                .local_addr()
                .expect("test listener address should resolve")
        );
        let server = thread::spawn(move || {
            let (mut stream, _) = listener.accept().expect("shutdown request should connect");
            stream
                .set_read_timeout(Some(Duration::from_secs(2)))
                .expect("test read timeout should apply");
            let mut request = Vec::new();
            let mut chunk = [0u8; 1024];
            while !request.windows(4).any(|window| window == b"\r\n\r\n") {
                let count = stream
                    .read(&mut chunk)
                    .expect("request headers should be readable");
                assert!(count > 0, "request ended before its headers were complete");
                request.extend_from_slice(&chunk[..count]);
            }
            let body = br#"{"ok":true}"#;
            write!(
                stream,
                "HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n",
                body.len()
            )
            .expect("test response headers should be writable");
            stream
                .write_all(body)
                .expect("test response body should be writable");
            String::from_utf8(request).expect("request should be UTF-8 HTTP")
        });

        let token = "shutdown-test-session-token";
        assert!(send_backend_graceful_shutdown_request_to(&endpoint, token));
        let request = server.join().expect("test server should finish");
        let lower = request.to_ascii_lowercase();
        let proof = tauri_ipc_bridge_proof(
            token,
            BACKEND_GRACEFUL_SHUTDOWN_METHOD,
            BACKEND_GRACEFUL_SHUTDOWN_PATH,
        );
        assert!(request.starts_with(&format!(
            "{} {} HTTP/1.1\r\n",
            BACKEND_GRACEFUL_SHUTDOWN_METHOD, BACKEND_GRACEFUL_SHUTDOWN_PATH
        )));
        assert!(lower.contains("origin: tauri://localhost\r\n"));
        assert!(lower.contains("x-vrcforge-transport: tauri-ipc-bridge\r\n"));
        assert!(lower.contains(&format!("x-vrcforge-transport-proof: {proof}\r\n")));
        assert!(lower.contains(&format!("authorization: bearer {token}\r\n")));
    }

    #[test]
    fn empty_managed_backend_shutdown_is_idempotent() {
        let state = BackendState::new();

        stop_managed_backend_child(&state);
        stop_managed_backend_child(&state);

        assert!(state
            .child
            .lock()
            .expect("child lock should remain valid")
            .is_none());
        assert!(state
            .app_session_token
            .lock()
            .expect("token lock should remain valid")
            .is_none());
        #[cfg(windows)]
        assert!(state
            .job
            .lock()
            .expect("job lock should remain valid")
            .is_none());
    }

    #[test]
    fn managed_backend_shutdown_has_one_cleanup_owner() {
        let state = BackendState::new();

        assert!(begin_managed_backend_shutdown(&state));
        assert!(!begin_managed_backend_shutdown(&state));
    }

    #[cfg(windows)]
    #[test]
    fn managed_child_wait_and_force_fallback_are_bounded() {
        let mut graceful = Command::new("cmd")
            .args(["/C", "exit 0"])
            .spawn()
            .expect("short-lived child should start");
        assert!(wait_for_child_exit(&mut graceful, Duration::from_secs(2)));

        let mut stubborn = Command::new("powershell.exe")
            .args([
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Threading.Thread]::Sleep(5000)",
            ])
            .spawn()
            .expect("long-lived child should start");
        assert!(!wait_for_child_exit(
            &mut stubborn,
            Duration::from_millis(10)
        ));
        assert!(force_child_exit(&mut stubborn, Duration::from_secs(2)));
        assert!(matches!(stubborn.try_wait(), Ok(Some(_))));
    }

    #[test]
    fn session_challenge_signature_extraction_requires_string_field() {
        assert_eq!(
            extract_challenge_signature(&serde_json::json!({"signature": "abc123"})).as_deref(),
            Some("abc123"),
        );
        assert!(extract_challenge_signature(&serde_json::json!({"signature": 42})).is_none());
        assert!(extract_challenge_signature(&serde_json::json!({})).is_none());
        assert!(extract_challenge_signature(&serde_json::json!(null)).is_none());
    }

    #[test]
    fn runtime_session_verification_error_stays_frontend_detectable() {
        let error = runtime_session_verification_error();

        assert!(error.contains("runtime session verification failed"));
        assert!(error.contains("local runtime was replaced"));
    }

    #[test]
    fn runtime_session_busy_error_stays_transient() {
        let error = runtime_session_busy_error();

        assert!(error.contains("runtime is busy"));
        assert!(!error.contains("runtime session verification failed"));
        assert!(!error.contains("local runtime was replaced"));
        assert_eq!(
            runtime_session_probe_error(BackendSessionProbe::Unavailable),
            error
        );
        assert_eq!(
            runtime_session_probe_error(BackendSessionProbe::Rejected),
            runtime_session_verification_error()
        );
    }

    #[test]
    fn backend_event_sanitizer_only_forwards_safe_desktop_events() {
        let safe = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeRuns",
            "payload": {
                "runs": [],
                "secret": "should-not-reach-webview",
                "state": {"path": "C:\\Users\\Example\\AppData\\Local\\VRCForge"},
                "config": {"apiKey": "hidden"},
                "configPath": "C:\\Users\\Example\\AppData\\Local\\VRCForge\\settings.json",
                "logsDir": "C:\\Users\\Example\\AppData\\Local\\VRCForge\\logs"
            },
            "timestamp": 1.0
        }));
        assert_eq!(
            safe,
            Some(serde_json::json!({"type": "agentRuntimeRuns", "timestamp": 1.0}))
        );

        let advanced_settings = sanitize_backend_event(serde_json::json!({
            "type": "advancedSettings",
            "payload": {
                "developerOptionsEnabled": true,
                "secret": "should-not-reach-webview"
            },
            "timestamp": 2.0
        }));
        assert_eq!(
            advanced_settings,
            Some(serde_json::json!({"type": "advancedSettings", "timestamp": 2.0}))
        );

        let delta = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "sessionId": "sess-1",
            "turnId": "turn-1",
            "clientTurnId": "client-1",
            "textDelta": "hello",
            "phase": "running_tool",
            "timelineEvent": {
                "id": "timeline-turn-1-2",
                "sequence": 2,
                "timestamp": "2026-08-14T00:00:00Z",
                "kind": "tool_call",
                "payload": {
                    "tool": "vrcforge_list_directory",
                    "status": "started",
                    "actionId": "action-safe-1",
                    "arguments": {"path": "secret"},
                    "reasoning": "hidden"
                }
            },
            "label": "secret tool arguments",
            "done": false,
            "secret": "should-not-reach-webview",
            "configPath": "C:\\Users\\Example\\AppData\\Local\\VRCForge\\settings.json"
        }));
        assert_eq!(
            delta,
            Some(serde_json::json!({
                "type": "agentRuntimeDelta",
                "sessionId": "sess-1",
                "turnId": "turn-1",
                "clientTurnId": "client-1",
                "textDelta": "hello",
                "phase": "running_tool",
                "timelineEvent": {
                    "id": "timeline-turn-1-2",
                    "sequence": 2,
                    "timestamp": "2026-08-14T00:00:00Z",
                    "kind": "tool_call",
                    "payload": {
                        "tool": "vrcforge_list_directory",
                        "status": "started",
                        "actionId": "action-safe-1"
                    }
                },
                "done": false
            }))
        );

        let provider_refresh = sanitize_backend_event(serde_json::json!({
            "type": "config",
            "payload": {"apiConfig": {"api_key": "fixture-key"}}
        }));
        assert_eq!(provider_refresh, Some(serde_json::json!({"type": "config"})));

        for event_type in ["log", "state", "agentNotesUpdated"] {
            assert!(sanitize_backend_event(serde_json::json!({
                "type": event_type,
                "payload": {"secret": "should-not-reach-webview"}
            }))
            .is_none());
        }

        assert!(sanitize_backend_event(serde_json::json!({"payload": {}})).is_none());
    }

    #[test]
    fn agent_message_timeout_keeps_long_turns_usable() {
        assert!(DESKTOP_AGENT_MESSAGE_TIMEOUT_MS >= 600_000);
    }

    #[test]
    fn webview_accessibility_flag_preserves_existing_arguments() {
        assert_eq!(
            webview2_args_with_accessibility(Some("--remote-debugging-port=9343")),
            "--remote-debugging-port=9343 --force-renderer-accessibility"
        );
        assert_eq!(
            webview2_args_with_accessibility(Some("--force-renderer-accessibility")),
            "--force-renderer-accessibility"
        );
    }

    #[test]
    fn webview_response_sanitizer_removes_secrets_before_webview() {
        let sanitized = sanitize_webview_response(serde_json::json!({
            "configPath": "local-config-path",
            "apiConfig": {
                "provider": "gemini",
                "api_key": "main-secret",
                "apiKeyPresent": true,
                "Authorization": "Bearer main-secret"
            },
            "visionConfig": {
                "provider": "openai",
                "apiKey": "vision-secret",
                "apiKeyPresent": true
            },
            "lastConnectorAction": {
                "backupPath": "Q:/private/AppData/Local/VRCForge/backup.json"
            },
            "clientConfigs": {
                "claudeCode": {
                    "text": "{\"headers\":{\"Authorization\":\"Bearer ${CUSTOM_VRCFORGE_TOKEN}\"}}"
                }
            },
            "effective": {
                "model": "test-model",
                "message": "api_key=main-secret",
                "backupMarker": "backupPath=Q:/private/AppData/Local/VRCForge/backup.json",
                "markerText": "configPath=Q:/private/AppData/Local/VRCForge/config.json",
                "projectPath": "Q:/projects/avatar"
            }
        }));

        assert!(sanitized
            .get("apiConfig")
            .and_then(|value| value.get("Authorization"))
            .is_none());
        let text = sanitized.to_string();
        assert!(!text.contains("main-secret"));
        assert!(!text.contains("vision-secret"));
        assert_eq!(sanitized["configPath"], "local-config-path");
        assert_eq!(
            sanitized["lastConnectorAction"]["backupPath"], "Q:/private/AppData/Local/VRCForge/backup.json"
        );
        assert!(text.contains("[redacted]"));
        assert!(text.contains("Q:/projects/avatar"));
        assert!(text.contains("apiKeyPresent"));
        assert!(text.contains("CUSTOM_VRCFORGE_TOKEN"));
        assert!(text.contains("Bearer"));
    }

    #[test]
    fn webview_text_sanitizer_redacts_error_details() {
        assert_eq!(
            sanitize_text_for_webview(
                "request failed with Authorization: Bearer real-secret and api_key=real-secret"
            ),
            "[redacted]"
        );
        assert_eq!(
            sanitize_text_for_webview("request failed with Bearer real-secret"),
            "[redacted]"
        );
        assert_eq!(
            sanitize_text_for_webview("Remember API_KEY variable naming"),
            "[redacted]"
        );
        assert_eq!(
            sanitize_text_for_webview(
                "{\"headers\":{\"Authorization\":\"Bearer ${CUSTOM_VRCFORGE_TOKEN}\"}}"
            ),
            "{\"headers\":{\"Authorization\":\"Bearer ${CUSTOM_VRCFORGE_TOKEN}\"}}"
        );
        assert_eq!(
            webview_error_message(&serde_json::json!({
                "detail": {
                    "message": "Unity MCP bridge is offline",
                    "configPath": "Q:/private/AppData/Local/VRCForge/config.json"
                }
            })),
            "Unity MCP bridge is offline"
        );
        assert_eq!(
            webview_error_message(&serde_json::json!({
                "detail": {
                    "message": "request failed with Bearer real-secret"
                }
            })),
            "[redacted]"
        );
    }

    #[test]
    fn provider_config_body_preserves_omitted_key_semantics() {
        let without_key = provider_config_body(
            "gemini".to_string(),
            None,
            Some("https://example.test".to_string()),
            Some("model-a".to_string()),
            None,
            None,
        );
        assert!(without_key.get("api_key").is_none());
        assert!(without_key.get("api_type").is_none());

        let with_blank_key =
            provider_config_body("gemini".to_string(), Some(String::new()), None, None, None, None);
        assert_eq!(
            with_blank_key
                .get("api_key")
                .and_then(|value| value.as_str()),
            Some("")
        );

        let with_api_type = provider_config_body(
            "deepseek".to_string(),
            None,
            None,
            Some("deepseek-v4-flash".to_string()),
            Some("responses".to_string()),
            None,
        );
        assert_eq!(with_api_type["api_type"], "responses");
    }

    #[test]
    fn approval_scope_with_project_defaults_omitted_global_only_to_false() {
        let request: DesktopApprovalScopeRequest = serde_json::from_value(serde_json::json!({
            "approvalId": "approval-id",
            "expectedProjectRoot": r"E:\unity\Acceptance"
        }))
        .expect("approval scope should deserialize");
        let body = approval_scope_body(&request);
        assert_eq!(body["globalOnly"], false);
        assert_eq!(body["expectedProjectRoot"], r"E:\unity\Acceptance");
    }

    #[test]
    fn approval_scope_forwards_optional_future_category_permission() {
        let request: DesktopApprovalScopeRequest = serde_json::from_value(serde_json::json!({
            "approvalId": "approval-id",
            "expectedProjectRoot": r"E:\unity\Acceptance",
            "allowFutureCategory": true,
        }))
        .expect("approval scope should deserialize");

        let body = approval_scope_body(&request);
        assert_eq!(body["allowFutureCategory"], true);
    }

    #[test]
    fn approval_scope_without_project_is_forced_global() {
        for value in [
            serde_json::json!({"approvalId": "approval-id"}),
            serde_json::json!({"approvalId": "approval-id", "globalOnly": false}),
            serde_json::json!({
                "approvalId": "approval-id",
                "expectedProjectRoot": "   ",
                "globalOnly": false
            }),
        ] {
            let request: DesktopApprovalScopeRequest =
                serde_json::from_value(value).expect("approval scope should deserialize");
            let body = approval_scope_body(&request);
            assert_eq!(body["globalOnly"], true);
            assert_eq!(body["expectedProjectRoot"], serde_json::Value::Null);
        }
    }

    #[test]
    fn approval_revision_uses_the_same_normalized_scope() {
        let request: DesktopApprovalRevisionRequest = serde_json::from_value(serde_json::json!({
            "approvalId": "approval-id",
            "expectedProjectRoot": "   ",
            "globalOnly": false,
            "reason": "change requested",
        }))
        .expect("revision request should deserialize");
        let body = approval_revision_body(&request);
        assert_eq!(body["globalOnly"], true);
        assert_eq!(body["expectedProjectRoot"], serde_json::Value::Null);
        assert_eq!(body["reason"], "change requested");
        assert_eq!(body["note"], "");
    }

    #[test]
    fn query_component_encoding_handles_windows_paths() {
        assert_eq!(
            percent_encode_query_component(r"D:\VR Projects\Karin FT"),
            "D%3A%5CVR%20Projects%5CKarin%20FT",
        );
        assert_eq!(
            percent_encode_query_component("session_123-abc"),
            "session_123-abc",
        );
    }

    #[test]
    fn diagnostics_update_body_preserves_independent_optional_fields() {
        assert_eq!(
            diagnostics_update_body(Some("DEBUG".to_string()), None),
            serde_json::json!({"logLevel": "DEBUG"}),
        );
        assert_eq!(
            diagnostics_update_body(None, Some(false)),
            serde_json::json!({"debugLogging": false}),
        );
        assert_eq!(
            diagnostics_update_body(Some("WARNING".to_string()), Some(true)),
            serde_json::json!({"logLevel": "WARNING", "debugLogging": true}),
        );

        let _: DesktopDiagnosticsUpdateRequest =
            serde_json::from_value(serde_json::json!({"logLevel": "INFO"}))
                .expect("log-level-only requests must remain valid");
        let _: DesktopDiagnosticsUpdateRequest =
            serde_json::from_value(serde_json::json!({"debugLogging": true}))
                .expect("legacy debug-logging-only requests must remain valid");
    }

    #[test]
    fn diagnostics_commands_run_backend_io_off_the_ui_thread() {
        let source = include_str!("commands.rs");
        for signature in [
            "pub async fn fetch_diagnostics(",
            "pub async fn update_diagnostics(",
            "pub async fn export_support_bundle(",
        ] {
            assert!(
                source.contains(signature),
                "diagnostics backend I/O must stay asynchronous"
            );
        }
    }

    #[test]
    fn advanced_settings_body_only_adds_challenge_when_present() {
        assert_eq!(
            advanced_settings_update_body(
                true,
                Some(true),
                Some("challenge-123".to_string())
            ),
            serde_json::json!({
                "developerOptionsEnabled": true,
                "backgroundGoalNotificationsEnabled": true,
                "developerChallengeId": "challenge-123",
            }),
        );
        assert_eq!(
            advanced_settings_update_body(false, None, None),
            serde_json::json!({
                "developerOptionsEnabled": false,
            }),
        );

        let _: DesktopAdvancedSettingsUpdateRequest = serde_json::from_value(serde_json::json!({
            "developerOptionsEnabled": false,
        }))
        .expect("existing advanced-settings requests must not require a challenge ID");
    }

    #[test]
    fn developer_challenge_path_percent_encodes_opaque_ids() {
        assert_eq!(
            developer_options_challenge_path("challenge/with ?#")
                .expect("opaque challenge ID should be accepted"),
            "/api/app/advanced-settings/developer-challenge/challenge%2Fwith%20%3F%23",
        );
        assert!(developer_options_challenge_path("").is_err());
        assert!(developer_options_challenge_path(&"x".repeat(513)).is_err());
    }

    #[test]
    fn packaged_backend_launch_discards_raw_standard_streams() {
        let source = include_str!("backend.rs");
        for forbidden in [
            ["backend", "_stdout", ".log"].concat(),
            ["backend", "_stderr", ".log"].concat(),
            ["Stdio", "::from("].concat(),
        ] {
            assert!(
                !source.contains(&forbidden),
                "packaged backend launch must not use raw file redirection"
            );
        }
        assert!(source.contains(".stdout(Stdio::null())"));
        assert!(source.contains(".stderr(Stdio::null())"));
    }

    #[test]
    fn open_folder_validation_rejects_empty_and_relative_paths() {
        assert!(validate_project_folder_to_open("").is_err());
        assert!(validate_project_folder_to_open("Documents").is_err());
    }

    #[test]
    fn open_folder_validation_requires_unity_project_root() {
        let base = test_dir("open-folder-validation");
        let not_project = base.join("not-project");
        fs::create_dir_all(&not_project).expect("test directory should be created");

        let error = validate_project_folder_to_open(&not_project.display().to_string())
            .expect_err("non-project folder must be rejected");
        assert!(error.contains("Not a Unity project root"));

        let project = base.join("unity-project");
        fs::create_dir_all(project.join("Assets")).expect("Assets directory should be created");
        fs::create_dir_all(project.join("Packages")).expect("Packages directory should be created");
        fs::create_dir_all(project.join("ProjectSettings"))
            .expect("ProjectSettings directory should be created");

        let resolved = validate_project_folder_to_open(&project.display().to_string())
            .expect("Unity project root should be accepted");
        assert!(resolved.ends_with("unity-project"));
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn local_folder_validation_accepts_non_project_directory() {
        let base = test_dir("local-folder-validation");
        let folder = base.join("archives");
        fs::create_dir_all(&folder).expect("archive directory should be created");

        let resolved = validate_local_folder_to_open(&folder.display().to_string())
            .expect("non-project archive directory should be accepted");

        assert_eq!(resolved, folder.canonicalize().unwrap());
        assert!(validate_local_folder_to_open("").is_err());
        assert!(validate_local_folder_to_open("relative\\archives").is_err());
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn checkpoint_folder_creation_is_limited_to_the_active_default() {
        let root = test_dir("checkpoint-folder");
        fs::create_dir_all(&root).unwrap();
        let active = serde_json::json!({"path": root});
        let default = root.join("audit").join("checkpoint-archives");
        let usage = serde_json::json!({"directory": default, "defaultDirectory": default});
        assert!(validate_local_folder_to_open(default.to_str().unwrap()).is_err());
        let resolved = resolve_checkpoint_archive_folder(&usage, &active).unwrap();
        assert_eq!(resolved, default.canonicalize().unwrap());
        let custom = root.join("custom");
        let moved = serde_json::json!({"directory": custom, "defaultDirectory": default});
        let error = resolve_checkpoint_archive_folder(&moved, &active).unwrap_err();
        assert!(error.contains("custom") && !custom.exists());
        fs::create_dir(&custom).unwrap();
        assert_eq!(resolve_checkpoint_archive_folder(&moved, &active).unwrap(), custom.canonicalize().unwrap());
        fs::remove_dir(&default).unwrap();
        fs::write(&default, "occupied").unwrap();
        assert!(resolve_checkpoint_archive_folder(&usage, &active).is_err());
        assert_eq!(fs::read_to_string(default).unwrap(), "occupied");
        let _ = fs::remove_dir_all(root);
    }

    #[test]
    fn logs_folder_resolution_is_internal_and_does_not_launch_shell() {
        let base = test_dir("logs-folder-resolution");
        let logs = base.join("custom-data").join("logs");
        fs::create_dir_all(logs.parent().unwrap()).unwrap();

        let resolved = resolve_logs_folder(&serde_json::json!({"path": logs.parent(), "logPath": logs}))
            .expect("use the active log folder returned by the backend");

        assert!(resolved.is_dir());
        assert_eq!(resolved, logs.canonicalize().unwrap());
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn logs_folder_resolution_errors_do_not_expose_local_paths() {
        let base = test_dir("logs-folder-error");
        let user_data = base.join("user-data");
        fs::create_dir_all(&user_data).expect("user data directory should be created");
        fs::write(user_data.join("logs"), "not a directory")
            .expect("logs path conflict should be created");

        let error = resolve_logs_folder(&serde_json::json!({"path": user_data, "logPath": user_data.join("logs")}))
            .expect_err("a file at the logs path must block folder resolution");

        assert_eq!(error, "Unable to prepare the logs folder.");
        assert!(!error.contains(&base.display().to_string()));
        let _ = fs::remove_dir_all(base);
    }

    #[test]
    fn logs_folder_resolution_offline_reads_active_root_not_pending_target() {
        let base = test_dir("startup-logs-folder");
        let profile = base.join("profile");
        let active = base.join("active");
        let pending = base.join("pending");
        fs::create_dir_all(profile.join("config")).unwrap();
        fs::write(
            profile.join("config").join("data-root.json"),
            serde_json::json!({"path": active, "pendingPath": pending}).to_string(),
        ).unwrap();
        assert_eq!(resolve_startup_logs_folder(&profile).unwrap(), active.join("logs").canonicalize().unwrap());
        assert!(!pending.exists());
        let _ = fs::remove_dir_all(base);
    }
}
