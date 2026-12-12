#![allow(unused_imports)]

use crate::commands::*;
use crate::event_bridge::*;
use crate::sanitize::*;
use hmac::{Hmac, Mac};
use serde::{Deserialize, Serialize};
use sha2::Sha256;
#[cfg(windows)]
use std::os::windows::io::AsRawHandle;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::{
    env, fs,
    io::{Read, Write},
    net::{TcpStream, ToSocketAddrs},
    path::{Path, PathBuf},
    process::{Child, Command, Stdio},
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex, OnceLock,
    },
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
#[cfg(windows)]
use windows_sys::Win32::{
    Foundation::{CloseHandle, HANDLE},
    System::JobObjects::{
        AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
        SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION,
        JOB_OBJECT_LIMIT_BREAKAWAY_OK, JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
    },
};

pub(crate) const BACKEND_HOST: &str = "127.0.0.1";
pub(crate) const BACKEND_PORT: u16 = 8757;
pub(crate) const BACKEND_ENDPOINT: &str = "http://127.0.0.1:8757";
pub(crate) const BACKEND_START_BACKGROUND_WAIT_SECONDS: u64 = 18;
const BACKEND_CHILD_CHECK_INTERVAL: Duration = Duration::from_millis(100);
const BACKEND_START_STATUS_EVENT: &str = "vrcforge-backend-start-status";
pub(crate) const DESKTOP_AGENT_MESSAGE_TIMEOUT_MS: u64 = 600_000;
pub(crate) const BACKEND_REQUEST_MAX_TIMEOUT_MS: u64 = 1_200_000;
pub(crate) const BACKEND_SESSION_VERIFY_WAIT: Duration = Duration::from_secs(5);
pub(crate) const BACKEND_SESSION_VERIFY_CACHE_TTL: Duration = Duration::from_secs(15);
pub(crate) const BACKEND_GRACEFUL_SHUTDOWN_METHOD: &str = "POST";
pub(crate) const BACKEND_GRACEFUL_SHUTDOWN_PATH: &str = "/api/app/runtime/shutdown";
pub(crate) const BACKEND_GRACEFUL_REQUEST_TIMEOUT: Duration = Duration::from_millis(1500);
pub(crate) const BACKEND_GRACEFUL_EXIT_WAIT: Duration = Duration::from_secs(5);
pub(crate) const BACKEND_FORCE_EXIT_WAIT: Duration = Duration::from_secs(2);
#[cfg(windows)]
pub(crate) const CREATE_NO_WINDOW: u32 = 0x08000000;

static BACKEND_SESSION_VERIFIED_UNTIL: OnceLock<Mutex<Option<Instant>>> = OnceLock::new();

pub(crate) fn bounded_backend_request_timeout(
    timeout_ms: Option<u64>,
    default_ms: u64,
) -> Duration {
    Duration::from_millis(
        timeout_ms
            .unwrap_or(default_ms)
            .clamp(1_000, BACKEND_REQUEST_MAX_TIMEOUT_MS),
    )
}

pub(crate) struct BackendState {
    pub(crate) child: Mutex<Option<Child>>,
    pub(crate) app_session_token: Mutex<Option<String>>,
    #[cfg(windows)]
    pub(crate) job: Mutex<Option<BackendJob>>,
    pub(crate) event_bridge_started: Mutex<bool>,
    startup_status: Mutex<BackendStartupStatus>,
    /// Ensures tray/IPC/restart shutdown requests share one cleanup owner.
    pub(crate) shutdown_started: AtomicBool,
}

impl BackendState {
    pub(crate) fn new() -> Self {
        Self {
            child: Mutex::new(None),
            app_session_token: Mutex::new(None),
            #[cfg(windows)]
            job: Mutex::new(None),
            event_bridge_started: Mutex::new(false),
            startup_status: Mutex::new(BackendStartupStatus::default()),
            shutdown_started: AtomicBool::new(false),
        }
    }
}

#[derive(Default)]
struct BackendStartupStatus {
    in_progress: bool,
    attempt: u64,
    sequence: u64,
    receipt: Option<serde_json::Value>,
}

#[cfg(windows)]
pub(crate) struct BackendJob {
    handle: HANDLE,
}

#[cfg(windows)]
unsafe impl Send for BackendJob {}

#[cfg(windows)]
impl BackendJob {
    fn assign(child: &Child) -> Result<Self, String> {
        unsafe {
            let handle = CreateJobObjectW(std::ptr::null(), std::ptr::null());
            if handle.is_null() {
                return Err(format!(
                    "unable to create backend job object: {}",
                    std::io::Error::last_os_error()
                ));
            }
            let mut limits: JOBOBJECT_EXTENDED_LIMIT_INFORMATION = std::mem::zeroed();
            limits.BasicLimitInformation.LimitFlags =
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
            if SetInformationJobObject(
                handle,
                JobObjectExtendedLimitInformation,
                &limits as *const _ as *const core::ffi::c_void,
                std::mem::size_of::<JOBOBJECT_EXTENDED_LIMIT_INFORMATION>() as u32,
            ) == 0
            {
                let error = std::io::Error::last_os_error();
                CloseHandle(handle);
                return Err(format!("unable to configure backend job object: {error}"));
            }
            if AssignProcessToJobObject(handle, child.as_raw_handle() as HANDLE) == 0 {
                let error = std::io::Error::last_os_error();
                CloseHandle(handle);
                return Err(format!("unable to assign backend to job object: {error}"));
            }
            Ok(Self { handle })
        }
    }
}

#[cfg(windows)]
impl Drop for BackendJob {
    fn drop(&mut self) {
        unsafe {
            if !self.handle.is_null() {
                CloseHandle(self.handle);
                self.handle = std::ptr::null_mut();
            }
        }
    }
}

impl Drop for BackendState {
    fn drop(&mut self) {
        stop_managed_backend_child(self);
    }
}

#[derive(Serialize)]
pub(crate) struct BackendStartResult {
    endpoint: String,
    started: bool,
    already_running: bool,
    mode: String,
    message: String,
    #[serde(rename = "startupStatus", skip_serializing_if = "Option::is_none")]
    startup_status: Option<serde_json::Value>,
}

fn ready_backend_start_result(
    already_running: bool,
    session_verified: bool,
) -> Option<BackendStartResult> {
    if !already_running || !session_verified {
        return None;
    }
    Some(BackendStartResult {
        endpoint: BACKEND_ENDPOINT.to_string(),
        started: false,
        already_running: true,
        mode: "ready".to_string(),
        message: "VRCForge runtime is ready.".to_string(),
        startup_status: None,
    })
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct AppApiResponse {
    status: u16,
    ok: bool,
    body: serde_json::Value,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct BackendJsonErrorEnvelope {
    error_type: &'static str,
    status: u16,
    detail: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    code: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    failure_channel: Option<&'static str>,
}

impl BackendJsonErrorEnvelope {
    pub(crate) fn transport(detail: impl AsRef<str>) -> Self {
        Self {
            error_type: "backendJsonError",
            status: 0,
            detail: bounded_backend_error_detail(detail.as_ref()),
            code: None,
            failure_channel: None,
        }
    }

    fn typed_transport(detail: String, hard_code: Option<&str>) -> Self {
        let mut error = Self::transport(detail);
        if let Some(code) = hard_code {
            error.code = Some(code.to_owned());
            error.failure_channel = Some("hardError");
        }
        error
    }
}

pub(crate) fn backend_json_error_from_response(
    status: u16,
    body: &serde_json::Value,
) -> BackendJsonErrorEnvelope {
    let detail = body.get("detail");
    let failure_channel = detail.and_then(|detail| {
        ["hardError", "businessStatus"].into_iter().find(|channel| detail[*channel]["code"].is_string())
    });
    let runtime_detail = failure_channel
        .and_then(|channel| detail.and_then(|detail| detail.get(channel)))
        .or_else(|| detail.filter(|detail| detail["schema"] == "vrcforge.runtime_error.v1"));
    let code = runtime_detail
        .and_then(|detail| detail["code"].as_str())
        .filter(|code| {
            code.len() <= 64
                && code.starts_with(|first: char| first.is_ascii_lowercase())
                && code
                    .bytes()
                    .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_')
        })
        .map(str::to_owned);
    let detail_message = runtime_detail.and_then(|detail| detail["message"].as_str())
        .map(bounded_backend_error_detail)
        .unwrap_or_else(|| bounded_backend_error_detail(&webview_error_message(body)));
    BackendJsonErrorEnvelope {
        error_type: "backendJsonError",
        status,
        detail: detail_message,
        code,
        failure_channel,
    }
}

pub(crate) fn bounded_backend_error_detail(detail: &str) -> String {
    let sanitized = sanitize_text_for_webview(detail.trim());
    let lower = sanitized.to_ascii_lowercase();
    let bytes = sanitized.as_bytes();
    let has_drive_path = bytes.windows(3).any(|window| {
        window[0].is_ascii_alphabetic() && window[1] == b':' && matches!(window[2], b'\\' | b'/')
    });
    let sensitive_markers = [
        "client_secret",
        "access_token",
        "api_key",
        "apikey",
        "authorization",
        "bearer ",
        "password=",
        "password:",
        "\"password\"",
        "credential=",
        "credential:",
        "\"credential\"",
        "token=",
        "token:",
        "\"token\"",
        "secret=",
        "secret:",
        "\"secret\"",
        "session=",
        "session_id",
        "sessionid",
        "cookie=",
        "\"cookie\"",
    ];
    if sanitized == "[redacted]"
        || contains_secret_key_prefix(&sanitized)
        || has_drive_path
        || sanitized.starts_with("\\\\")
        || lower.contains("\\users\\")
        || lower.contains("/users/")
        || lower.contains("/home/")
        || sensitive_markers
            .iter()
            .any(|marker| lower.contains(marker))
    {
        return "[redacted]".to_string();
    }
    let bounded = sanitized.chars().take(500).collect::<String>();
    if bounded.is_empty() {
        "VRCForge runtime request failed.".to_string()
    } else {
        bounded
    }
}

struct BackendRequestContext {
    agent: ureq::Agent,
    url: String,
    token: String,
    transport_proof: String,
}

impl BackendRequestContext {
    // This context owns one short-lived loopback request's token and proof.
    // It is intentionally not shared with the nonce handshake or websocket
    // event bridge, which have different lifetimes and wire contracts.
    fn authenticated_request(&self, method: &str) -> ureq::Request {
        self.agent
            .request(method, &self.url)
            .set("Accept", "application/json")
            .set("Origin", "tauri://localhost")
            .set("X-VRCForge-Transport", "tauri-ipc-bridge")
            .set("X-VRCForge-Transport-Proof", &self.transport_proof)
            .set("Authorization", &format!("Bearer {}", self.token))
    }
}

fn backend_request_context(
    method: &str,
    path: &str,
    timeout_ms: Option<u64>,
    default_timeout_ms: u64,
) -> Result<BackendRequestContext, String> {
    let user_data = user_data_dir()?;
    let token = ensure_app_session_token(&user_data)?;
    ensure_backend_session_verified(&token)?;
    let timeout = bounded_backend_request_timeout(timeout_ms, default_timeout_ms);
    let agent = ureq::builder()
        .timeout_connect(Duration::from_secs(2))
        .timeout(timeout)
        .redirects(0)
        .build();
    Ok(BackendRequestContext {
        agent,
        url: format!("{BACKEND_ENDPOINT}{path}"),
        transport_proof: tauri_ipc_bridge_proof(&token, method, path),
        token,
    })
}

fn authenticated_backend_response<F>(token: &str, send_once: F) -> Result<AppApiResponse, String>
where
    F: FnMut() -> Result<AppApiResponse, String>,
{
    authenticated_backend_response_with_probe(send_once, || {
        wait_for_backend_session_probe(token, BACKEND_SESSION_VERIFY_WAIT)
    })
}

fn authenticated_backend_response_with_probe<F, P>(
    mut send_once: F,
    mut probe: P,
) -> Result<AppApiResponse, String>
where
    F: FnMut() -> Result<AppApiResponse, String>,
    P: FnMut() -> BackendSessionProbe,
{
    let mut response = send_once()?;
    if matches!(response.status, 401 | 403) {
        clear_backend_session_verify_cache();
        match probe() {
            BackendSessionProbe::Accepted => {
                mark_backend_session_verified();
                response = send_once()?;
                if matches!(response.status, 401 | 403) {
                    clear_backend_session_verify_cache();
                }
            }
            probe => return Err(runtime_session_probe_error(probe)),
        }
    }
    Ok(response)
}

pub(crate) fn backend_json_request(
    method: &str,
    path: String,
    body: Option<serde_json::Value>,
    timeout_ms: Option<u64>,
) -> Result<serde_json::Value, String> {
    let context = backend_request_context(method, &path, timeout_ms, 30_000)?;
    let response = authenticated_backend_response(&context.token, || {
        let http_request = context.authenticated_request(method);
        let response = if let Some(body) = body.as_ref() {
            http_request
                .set("Content-Type", "application/json")
                .send_string(&body.to_string())
        } else {
            http_request.call()
        };
        // A user-opened detail may be larger than the ordinary JSON bridge
        // budget. Stream that single response into the parsed value directly.
        if path == "/api/app/agent/tool-detail" && method == "POST" {
            if let Ok(detail) = response {
                return app_tool_detail_from_response(detail);
            }
        }
        app_api_response_from_ureq(response)
    })?;
    if response.ok {
        Ok(response.body)
    } else {
        Err(webview_error_message(&response.body))
    }
}

pub(crate) async fn blocking_backend_json_request<F>(
    operation: F,
) -> Result<serde_json::Value, String>
where
    F: FnOnce() -> Result<serde_json::Value, String> + Send + 'static,
{
    tauri::async_runtime::spawn_blocking(operation)
        .await
        .map_err(|error| format!("VRCForge runtime worker failed: {error}"))?
}

/// Status-preserving variant used only by typed IPC surfaces that need to
/// distinguish a stale revision or a missing resource from transport failure.
/// The error envelope contains a bounded, sanitized `detail` string and an
/// optional runtime error code.
pub(crate) fn backend_json_request_with_error_envelope(
    method: &str,
    path: String,
    body: Option<serde_json::Value>,
    timeout_ms: Option<u64>,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    let context = backend_request_context(method, &path, timeout_ms, 30_000)
        .map_err(|detail| {
            // The fixed preflight message comes from the local socket probe,
            // before any request or backend-authored content was read.
            let connect_failed = detail == "Could not connect to the VRCForge runtime.";
            BackendJsonErrorEnvelope::typed_transport(detail, connect_failed.then_some("runtime_unreachable"))
        })?;
    let mut hard_transport_code = None;
    let response = authenticated_backend_response(&context.token, || {
        let http_request = context.authenticated_request(method);
        let response = if let Some(body) = body.as_ref() {
            http_request
                .set("Content-Type", "application/json")
                .send_string(&body.to_string())
        } else {
            http_request.call()
        };
        app_api_response_with_transport_code(response, &mut hard_transport_code)
    })
    .map_err(|detail| BackendJsonErrorEnvelope::typed_transport(detail, hard_transport_code))?;
    if response.ok {
        Ok(response.body)
    } else {
        Err(backend_json_error_from_response(
            response.status,
            &response.body,
        ))
    }
}

fn io_transport_error_code(kind: std::io::ErrorKind) -> Option<&'static str> {
    use std::io::ErrorKind;
    match kind {
        ErrorKind::TimedOut | ErrorKind::WouldBlock => Some("runtime_transport_timeout"),
        ErrorKind::ConnectionReset | ErrorKind::ConnectionAborted | ErrorKind::ConnectionRefused
        | ErrorKind::NotConnected | ErrorKind::BrokenPipe => Some("runtime_unreachable"),
        _ => None,
    }
}

fn request_transport_error_code(error: &ureq::Transport) -> Option<&'static str> {
    let mut source = std::error::Error::source(error);
    while let Some(cause) = source {
        if let Some(io) = cause.downcast_ref::<std::io::Error>() {
            if let Some(code) = io_transport_error_code(io.kind()) {
                return Some(code);
            }
        }
        source = cause.source();
    }
    matches!(error.kind(), ureq::ErrorKind::ConnectionFailed | ureq::ErrorKind::Dns | ureq::ErrorKind::ProxyConnect)
        .then_some("runtime_unreachable")
}

pub(crate) async fn blocking_backend_json_request_with_error_envelope<F>(
    operation: F,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope>
where
    F: FnOnce() -> Result<serde_json::Value, BackendJsonErrorEnvelope> + Send + 'static,
{
    tauri::async_runtime::spawn_blocking(operation)
        .await
        .map_err(|error| {
            BackendJsonErrorEnvelope::transport(format!("VRCForge runtime worker failed: {error}"))
        })?
}

#[cfg(test)]
mod memory_review_backend_error_tests {
    use super::{
        authenticated_backend_response_with_probe, backend_json_error_from_response,
        bounded_backend_error_detail, bounded_backend_request_timeout, request_transport_error_code, tauri_ipc_bridge_proof,
        AppApiResponse, BackendJsonErrorEnvelope, BackendRequestContext, BackendSessionProbe,
    };
    use std::time::Duration;

    #[test]
    fn typed_backend_transport_preserves_full_review_timeout() {
        assert_eq!(
            bounded_backend_request_timeout(Some(1_200_000), 30_000),
            Duration::from_millis(1_200_000)
        );
        assert_eq!(
            bounded_backend_request_timeout(Some(9_999_999), 30_000),
            Duration::from_millis(1_200_000)
        );
    }

    #[test]
    fn http_error_envelope_keeps_status_and_only_safe_detail() {
        let body = serde_json::json!({
            "detail": "stale revision",
            "response": "must-not-cross-ipc"
        });
        let envelope = backend_json_error_from_response(409, &body);
        let serialized = serde_json::to_value(&envelope).expect("error envelope should serialize");
        assert_eq!(serialized["errorType"], "backendJsonError");
        assert_eq!(serialized["status"], 409);
        assert_eq!(serialized["detail"], "stale revision");
        assert!(!serialized.to_string().contains("must-not-cross-ipc"));
    }

    #[test]
    fn http_error_envelope_preserves_the_explicit_error_channel() {
        for (status, channel, code) in [(404, "hardError", "provider_not_found"), (409, "businessStatus", "session_context_read_only")] {
            let body = serde_json::json!({"detail": {(channel): {"code": code, "message": "Typed terminal status."}}});
            let projected = serde_json::to_value(backend_json_error_from_response(status, &body)).unwrap();
            assert_eq!(projected["code"], code);
            assert_eq!(projected["detail"], "Typed terminal status.");
            assert_eq!(projected["failureChannel"], channel);
        }
    }

    #[test]
    fn request_transport_errors_use_io_kind_instead_of_message_text() {
        use std::io::ErrorKind;
        for (kind, expected) in [
            (ErrorKind::TimedOut, Some("runtime_transport_timeout")),
            (ErrorKind::ConnectionReset, Some("runtime_unreachable")),
            (ErrorKind::InvalidData, None),
        ] {
            let ureq::Error::Transport(error) = std::io::Error::new(kind, "runtime is not reachable").into() else {
                panic!("expected one transport error");
            };
            assert_eq!(request_transport_error_code(&error), expected);
        }
    }

    #[test]
    fn queue_commands_preserve_transport_rejections_across_tauri_ipc() {
        use crate::commands::{cancel_agent_run_followup, record_agent_run_queued};
        use serde_json::{from_value, json, Value};
        use std::io::ErrorKind;
        use tauri::ipc::InvokeResponse;

        // The enqueue future must carry the typed error. Do not send it to a live backend.
        fn typed_command(_: impl std::future::Future<Output = Result<Value, BackendJsonErrorEnvelope>>) {}
        typed_command(record_agent_run_queued(
            from_value(json!({"clientTurnId": "turn"})).unwrap(),
        ));
        let invalid = cancel_agent_run_followup(from_value(json!({"queueId": "", "sessionId": "s"})).unwrap());
        let InvokeResponse::Err(rejection) = InvokeResponse::from(tauri::async_runtime::block_on(invalid)) else {
            panic!("Tauri unexpectedly accepted an empty queue ID");
        };
        assert_eq!(rejection.0["errorType"], "backendJsonError");
        assert_eq!(rejection.0["detail"], "Invalid Agent follow-up queue ID.");

        let expected: Value = serde_json::from_str(include_str!("../../tests/fixtures/queue-ipc-errors.json")).unwrap();
        for (kind, key) in [
            (ErrorKind::TimedOut, "timeout"),
            (ErrorKind::WouldBlock, "timeout"),
            (ErrorKind::ConnectionReset, "disconnected"),
        ] {
            let result = tauri::async_runtime::block_on(super::blocking_backend_json_request_with_error_envelope(move || {
                let mut code = None;
                let body = Err(std::io::Error::new(kind, "Queue transport failed."));
                super::app_api_response_from_parts(200, body, &mut code)
                    .map(|response| response.body)
                    .map_err(|detail| BackendJsonErrorEnvelope::typed_transport(detail, code))
            }));
            let InvokeResponse::Err(rejection) = InvokeResponse::from(result) else {
                panic!("Tauri unexpectedly resolved the failed queue operation");
            };
            assert_eq!(rejection.0, expected[key]);
        }
    }

    #[test]
    fn project_conflict_error_envelope_preserves_code_after_redaction() {
        let body = serde_json::json!({
            "detail": {
                "schema": "vrcforge.runtime_error.v1",
                "code": "project_path_exists",
                "message": r"Target project already exists: D:\private\project"
            }
        });
        let serialized = serde_json::to_value(backend_json_error_from_response(409, &body))
            .expect("error envelope should serialize");
        assert_eq!(serialized["code"], "project_path_exists");
        assert!(!serialized["detail"].to_string().contains("private"));
    }

    #[test]
    fn transport_error_is_status_zero_bounded_and_sanitized() {
        let envelope = BackendJsonErrorEnvelope::transport(
            "Authorization: Bearer private-value that must not cross IPC",
        );
        let serialized = serde_json::to_value(&envelope).expect("error envelope should serialize");
        assert_eq!(serialized["status"], 0);
        assert_eq!(serialized["detail"], "[redacted]");

        let bare_secret_value = ["sk", "-test-value"].concat();
        let bare_secret = BackendJsonErrorEnvelope::transport(format!(
            "request rejected for {bare_secret_value}"
        ));
        let bare_secret =
            serde_json::to_value(&bare_secret).expect("secret error envelope should serialize");
        assert_eq!(bare_secret["detail"], "[redacted]");

        for sensitive in [
            r"failed while reading D:\private\project\config.json",
            "request failed at https://example.invalid/path?token=private-value",
            "password=private-value",
            "credential: private-value",
            "session=private-value",
            "cookie=private-value",
        ] {
            assert_eq!(
                bounded_backend_error_detail(sensitive),
                "[redacted]",
                "sensitive error detail crossed the IPC boundary: {sensitive}"
            );
        }
        assert_eq!(
            bounded_backend_error_detail("Memory Review revision changed."),
            "Memory Review revision changed."
        );
        assert_eq!(
            bounded_backend_error_detail("risk-level: medium"),
            "risk-level: medium"
        );
        assert_eq!(
            bounded_backend_error_detail(
                &["risk-level: medium; value=", "sk", "-private-value"].concat()
            ),
            "[redacted]"
        );

        let long = "x".repeat(800);
        assert_eq!(bounded_backend_error_detail(&long).chars().count(), 500);
    }

    #[test]
    fn shared_request_context_binds_method_path_proof_and_headers_without_network() {
        let token = "fixture-token".to_string();
        let method = "POST";
        let path = "/api/app/test?scope=fixture";
        let context = BackendRequestContext {
            agent: ureq::AgentBuilder::new().build(),
            url: format!(
                "{super_endpoint}{path}",
                super_endpoint = super::BACKEND_ENDPOINT
            ),
            transport_proof: tauri_ipc_bridge_proof(&token, method, path),
            token: token.clone(),
        };
        let request = context.authenticated_request(method);
        assert_eq!(request.method(), method);
        assert_eq!(request.url(), format!("{}{path}", super::BACKEND_ENDPOINT));
        assert_eq!(request.header("Accept"), Some("application/json"));
        assert_eq!(request.header("Origin"), Some("tauri://localhost"));
        assert_eq!(
            request.header("X-VRCForge-Transport"),
            Some("tauri-ipc-bridge")
        );
        assert_eq!(
            request.header("X-VRCForge-Transport-Proof"),
            Some(tauri_ipc_bridge_proof(&token, method, path).as_str())
        );
        assert_eq!(
            request.header("Authorization"),
            Some("Bearer fixture-token")
        );
        assert_ne!(
            tauri_ipc_bridge_proof(&token, "GET", path),
            tauri_ipc_bridge_proof(&token, method, path)
        );
        assert_ne!(
            tauri_ipc_bridge_proof(&token, method, "/api/app/other"),
            tauri_ipc_bridge_proof(&token, method, path)
        );
    }

    #[test]
    fn shared_response_path_reverifies_once_for_401_and_403_then_resends() {
        for rejected_status in [401, 403] {
            let mut attempts = 0;
            let response = authenticated_backend_response_with_probe(
                || {
                    attempts += 1;
                    if attempts == 1 {
                        Ok(AppApiResponse {
                            status: rejected_status,
                            ok: false,
                            body: serde_json::json!({"detail": "stale session"}),
                        })
                    } else {
                        Ok(AppApiResponse {
                            status: 200,
                            ok: true,
                            body: serde_json::json!({"ok": true}),
                        })
                    }
                },
                || BackendSessionProbe::Accepted,
            )
            .expect("accepted reverify should resend once");
            assert_eq!(attempts, 2);
            assert_eq!(response.status, 200);
            assert!(response.ok);
        }
    }

    #[test]
    fn shared_response_path_bounds_reverify_and_skips_probe_when_not_needed() {
        let mut attempts = 0;
        let mut probes = 0;
        let response = authenticated_backend_response_with_probe(
            || {
                attempts += 1;
                Ok(AppApiResponse {
                    status: 401,
                    ok: false,
                    body: serde_json::json!({"detail": "still rejected"}),
                })
            },
            || {
                probes += 1;
                BackendSessionProbe::Accepted
            },
        )
        .expect("the bounded retry should return the second rejection");
        assert_eq!(attempts, 2);
        assert_eq!(probes, 1);
        assert_eq!(response.status, 401);

        let mut rejected_attempts = 0;
        let mut rejected_probes = 0;
        let response = authenticated_backend_response_with_probe(
            || {
                rejected_attempts += 1;
                Ok(AppApiResponse {
                    status: 403,
                    ok: false,
                    body: serde_json::json!({"detail": "rejected"}),
                })
            },
            || {
                rejected_probes += 1;
                BackendSessionProbe::Rejected
            },
        )
        .err()
        .expect("rejected probe should stop before a resend");
        assert_eq!(rejected_attempts, 1);
        assert_eq!(rejected_probes, 1);
        assert!(response.contains("verification failed"));

        let mut ordinary_probes = 0;
        let response = authenticated_backend_response_with_probe(
            || {
                Ok(AppApiResponse {
                    status: 500,
                    ok: false,
                    body: serde_json::json!({"detail": "server error"}),
                })
            },
            || {
                ordinary_probes += 1;
                BackendSessionProbe::Accepted
            },
        )
        .expect("ordinary HTTP errors should pass through");
        assert_eq!(response.status, 500);
        assert_eq!(ordinary_probes, 0);

        let mut transport_probes = 0;
        let error = authenticated_backend_response_with_probe(
            || Err("transport failed".to_string()),
            || {
                transport_probes += 1;
                BackendSessionProbe::Accepted
            },
        )
        .err()
        .expect("transport errors should pass through");
        assert_eq!(error, "transport failed");
        assert_eq!(transport_probes, 0);
    }
}

/// Raw-body variant of `backend_json_request` for binary uploads (chat
/// attachment vault ingestion). Keeps the same session-token, transport-proof,
/// and 401/403 re-verify semantics; only the request body encoding differs.
pub(crate) fn backend_bytes_request(
    method: &str,
    path: String,
    body: &[u8],
    content_type: &str,
    timeout_ms: Option<u64>,
) -> Result<serde_json::Value, String> {
    let context = backend_request_context(method, &path, timeout_ms, 120_000)?;
    let response = authenticated_backend_response(&context.token, || {
        let response = context
            .authenticated_request(method)
            .set("Content-Type", content_type)
            .send_bytes(body);
        app_api_response_from_ureq(response)
    })?;
    if response.ok {
        Ok(response.body)
    } else {
        Err(webview_error_message(&response.body))
    }
}

#[tauri::command]
pub fn start_backend(
    app_handle: tauri::AppHandle,
    state: State<'_, BackendState>,
    retry: Option<bool>,
) -> Result<BackendStartResult, String> {
    let already_running = backend_port_open();
    let (started_background, startup_status) = {
        let mut status = state
            .startup_status
            .lock()
            .map_err(|_| "backend startup status lock poisoned".to_string())?;
        if !status.in_progress && !startup_has_failed(&status) {
            if let Some(mut result) =
                ready_backend_start_result(already_running, backend_session_verify_cache_valid())
            {
                result.startup_status = status.receipt.clone();
                return Ok(result);
            }
        }
        let started = claim_backend_start(&mut status, retry.unwrap_or(false));
        (started, status.receipt.clone())
    };
    if started_background {
        thread::spawn(move || run_backend_start_worker(app_handle));
    }
    Ok(BackendStartResult {
        endpoint: BACKEND_ENDPOINT.to_string(),
        started: started_background && !already_running,
        already_running,
        mode: "starting".to_string(),
        message: if started_background {
            "VRCForge runtime is starting in the background.".to_string()
        } else {
            "VRCForge runtime startup is already in progress.".to_string()
        },
        startup_status,
    })
}

#[cfg(test)]
mod backend_start_result_tests {
    use super::{
        backend_exit_payload, backend_verification_error_payload, claim_backend_start,
        existing_backend_start_error, ready_backend_start_result, wait_for_backend_or_child_exit,
        wait_for_managed_backend_session, BackendSessionProbe, BackendStartupStatus,
        BackendStartupWait, BackendState,
    };
    #[cfg(windows)]
    use std::os::windows::process::CommandExt;
    use std::{
        path::Path,
        process::{Command, Stdio},
        time::{Duration, Instant},
    };

    #[test]
    fn verified_early_backend_is_returned_without_starting_a_second_worker() {
        assert!(ready_backend_start_result(false, true).is_none());
        assert!(ready_backend_start_result(true, false).is_none());

        let result = ready_backend_start_result(true, true)
            .expect("the verified early backend should be returned as ready");
        assert_eq!(result.mode, "ready");
        assert!(result.already_running);
        assert!(!result.started);
    }

    #[test]
    fn managed_child_exit_is_reported_before_port_timeout() {
        let payload = backend_exit_payload(Path::new(r"C:\logs"), Some(137));
        assert_eq!(payload["status"], "exited");
        assert_eq!(payload["ok"], false);
        assert_eq!(payload["exitCode"], 137);
        assert!(payload["error"].as_str().unwrap().contains("exit code 137"));
        assert_eq!(payload["logSummary"], payload["error"]);
        assert_eq!(payload["logDir"], r"C:\logs");
    }

    #[test]
    fn session_rejection_is_not_projected_as_port_timeout() {
        let payload = backend_verification_error_payload(
            Path::new(r"C:\logs"),
            BackendSessionProbe::Rejected,
        );
        assert_eq!(payload["status"], "error");
        assert!(payload["error"]
            .as_str()
            .unwrap()
            .contains("session verification failed"));
    }

    #[test]
    fn existing_backend_probe_distinguishes_busy_from_another_profile() {
        let error = existing_backend_start_error(BackendSessionProbe::Unavailable)
            .expect("an unavailable session probe must report a busy runtime");
        assert_eq!(error, super::runtime_session_busy_error());
        assert!(!error.contains("Another VRCForge installation"));

        let error = existing_backend_start_error(BackendSessionProbe::Rejected)
            .expect("a rejected session probe must report another profile");
        assert!(error.contains("Another VRCForge installation or profile"));
        assert!(existing_backend_start_error(BackendSessionProbe::Accepted).is_none());
    }

    #[test]
    fn early_exit_stays_available_until_explicit_retry() {
        let mut status = BackendStartupStatus::default();
        assert!(claim_backend_start(&mut status, false));
        assert!(!claim_backend_start(&mut status, true));
        status.in_progress = false;
        status.receipt = Some(backend_exit_payload(Path::new(r"C:\logs"), Some(137)));
        assert!(!claim_backend_start(&mut status, false));
        assert_eq!(status.attempt, 1);
        assert!(status.receipt.is_some());
        assert!(claim_backend_start(&mut status, true));
        assert_eq!(status.attempt, 2);
        assert!(status.receipt.is_none());
    }

    #[test]
    fn exited_managed_child_is_seen_before_startup_deadline() {
        let mut command = if cfg!(windows) {
            let mut command = Command::new("cmd.exe");
            command.args(["/C", "exit 23"]);
            command
        } else {
            let mut command = Command::new("sh");
            command.args(["-c", "exit 23"]);
            command
        };
        command
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(windows)]
        command.creation_flags(super::CREATE_NO_WINDOW);
        let mut child = command.spawn().expect("test child should start");
        let _ = child.wait();
        let state = BackendState::new();
        *state.child.lock().expect("child lock") = Some(child);
        let started = Instant::now();
        let outcome = wait_for_backend_or_child_exit(&state, Duration::from_secs(2), || {})
            .expect("child observation should succeed");
        assert_eq!(outcome, BackendStartupWait::ChildExited(Some(23)));
        assert!(started.elapsed() < Duration::from_millis(500));
    }

    #[test]
    fn child_exit_interrupts_a_pending_session_probe() {
        let mut command = if cfg!(windows) {
            let mut command = Command::new("cmd.exe");
            command.args(["/C", "exit 23"]);
            command
        } else {
            let mut command = Command::new("sh");
            command.args(["-c", "exit 23"]);
            command
        };
        command
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(windows)]
        command.creation_flags(super::CREATE_NO_WINDOW);
        let child = command.spawn().expect("test child should start");
        let child_id = child.id();
        let state = BackendState::new();
        *state.child.lock().expect("child lock") = Some(child);
        let started = Instant::now();
        let result = wait_for_managed_backend_session(
            &state,
            child_id,
            || {
                std::thread::sleep(Duration::from_secs(2));
                BackendSessionProbe::Accepted
            },
            || {},
        )
        .expect("verification observer should run");
        assert_eq!(result, Err(BackendStartupWait::ChildExited(Some(23))));
        assert!(started.elapsed() < Duration::from_secs(1));
    }
}

pub(crate) fn begin_backend_start(state: &BackendState) -> Result<bool, String> {
    let mut status = state
        .startup_status
        .lock()
        .map_err(|_| "backend startup status lock poisoned".to_string())?;
    Ok(claim_backend_start(&mut status, false))
}

fn startup_has_failed(status: &BackendStartupStatus) -> bool {
    matches!(
        status
            .receipt
            .as_ref()
            .and_then(|value| value["status"].as_str()),
        Some("error" | "exited")
    )
}

fn claim_backend_start(status: &mut BackendStartupStatus, retry: bool) -> bool {
    if status.in_progress || (!retry && startup_has_failed(status)) {
        return false;
    }
    status.in_progress = true;
    status.attempt += 1;
    status.sequence = 0;
    status.receipt = None;
    true
}

fn publish_backend_start_status(
    app_handle: &tauri::AppHandle,
    attempt: u64,
    mut payload: serde_json::Value,
    terminal: bool,
) {
    let state = app_handle.state::<BackendState>();
    let Ok(mut status) = state.startup_status.lock() else {
        return;
    };
    if status.attempt != attempt {
        return;
    }
    status.sequence += 1;
    payload["attempt"] = attempt.into();
    payload["sequence"] = status.sequence.into();
    if terminal {
        status.in_progress = false;
    }
    if state.shutdown_started.load(Ordering::Acquire) {
        return;
    }
    if payload["status"] == "exited" {
        clear_backend_session_verify_cache();
    }
    status.receipt = Some(payload.clone());
    let _ = app_handle.emit(BACKEND_START_STATUS_EVENT, payload);
}

pub(crate) fn run_backend_start_worker(app_handle: tauri::AppHandle) {
    let state = app_handle.state::<BackendState>();
    let attempt = match state.startup_status.lock() {
        Ok(status) => status.attempt,
        Err(_) => return,
    };
    let mut payload = match start_backend_in_background(&app_handle, attempt) {
        Ok(payload) => payload,
        Err(error) => serde_json::json!({
            "ok": false,
            "status": "error",
            "error": error,
            "logSummary": error,
        }),
    };
    if payload["logDir"].is_null() {
        if let Ok(user_data) = user_data_dir() {
            payload["logDir"] = user_data.join("logs").display().to_string().into();
        }
    }
    let managed_child_id = state
        .child
        .lock()
        .ok()
        .and_then(|child| child.as_ref().map(Child::id));
    let log_dir = payload["logDir"].as_str().map(PathBuf::from);
    let exited = payload["status"] == "exited";
    if exited {
        if let Some(child_id) = managed_child_id {
            release_exited_backend(&state, child_id);
        }
    }
    publish_backend_start_status(&app_handle, attempt, payload, true);
    if let (Some(child_id), Some(log_dir)) = (managed_child_id, log_dir) {
        if !exited {
            watch_managed_backend_exit(&app_handle, attempt, child_id, &log_dir);
        }
    }
}

#[derive(Debug, PartialEq, Eq)]
pub(crate) enum BackendStartupWait {
    Ready,
    Stopped,
    ChildExited(Option<i32>),
}

fn inspect_managed_backend(
    state: &BackendState,
    child_id: Option<u32>,
) -> Result<Option<BackendStartupWait>, String> {
    if state.shutdown_started.load(Ordering::Acquire) {
        return Ok(Some(BackendStartupWait::Stopped));
    }
    let mut guard = state
        .child
        .lock()
        .map_err(|_| "backend state lock poisoned".to_string())?;
    let Some(child) = guard.as_mut().filter(|child| Some(child.id()) == child_id) else {
        return Ok(Some(BackendStartupWait::Stopped));
    };
    child
        .try_wait()
        .map(|status| status.map(|exit| BackendStartupWait::ChildExited(exit.code())))
        .map_err(|error| format!("unable to inspect managed runtime process: {error}"))
}

pub(crate) fn wait_for_backend_or_child_exit(
    state: &BackendState,
    timeout: Duration,
    on_timeout: impl FnOnce(),
) -> Result<BackendStartupWait, String> {
    let start = Instant::now();
    let child_id = state
        .child
        .lock()
        .map_err(|_| "backend state lock poisoned".to_string())?
        .as_ref()
        .map(Child::id);
    let mut on_timeout = Some(on_timeout);
    loop {
        if let Some(outcome) = inspect_managed_backend(state, child_id)? {
            return Ok(outcome);
        }
        if backend_port_open() {
            return Ok(BackendStartupWait::Ready);
        }
        if start.elapsed() >= timeout {
            // A slow child still belongs to this startup worker. Report the
            // delay once, then retain ownership until readiness, exit or Stop.
            if let Some(notify) = on_timeout.take() {
                notify();
            }
        }
        thread::sleep(BACKEND_CHILD_CHECK_INTERVAL);
    }
}

fn backend_exit_payload(log_dir: &Path, exit_code: Option<i32>) -> serde_json::Value {
    let detail = exit_code
        .map(|code| format!("exit code {code}"))
        .unwrap_or_else(|| "no exit code".to_string());
    let error = format!("VRCForge runtime process exited ({detail}).");
    serde_json::json!({
        "ok": false,
        "status": "exited",
        "error": error,
        "exitCode": exit_code,
        "logSummary": error,
        "logDir": log_dir.display().to_string()
    })
}

fn backend_verification_error_payload(
    log_dir: &Path,
    probe: BackendSessionProbe,
) -> serde_json::Value {
    let error = runtime_session_probe_error(probe);
    serde_json::json!({
        "ok": false,
        "status": "error",
        "error": error,
        "logSummary": error,
        "logDir": log_dir.display().to_string()
    })
}

fn release_exited_backend(state: &BackendState, child_id: u32) {
    let Ok(mut child) = state.child.lock() else {
        return;
    };
    if !child.as_ref().is_some_and(|child| child.id() == child_id) {
        return;
    }
    let _ = child.take();
    if let Ok(mut token) = state.app_session_token.lock() {
        let _ = token.take();
    }
    #[cfg(windows)]
    if let Ok(mut job) = state.job.lock() {
        let _ = job.take();
    }
}

fn watch_managed_backend_exit(
    app_handle: &tauri::AppHandle,
    attempt: u64,
    child_id: u32,
    log_dir: &Path,
) {
    let state = app_handle.state::<BackendState>();
    loop {
        let current = state
            .startup_status
            .lock()
            .is_ok_and(|status| status.attempt == attempt);
        if !current {
            return;
        }
        match inspect_managed_backend(&state, Some(child_id)) {
            Ok(Some(BackendStartupWait::ChildExited(exit_code))) => {
                release_exited_backend(&state, child_id);
                publish_backend_start_status(
                    app_handle,
                    attempt,
                    backend_exit_payload(log_dir, exit_code),
                    true,
                );
                return;
            }
            Ok(None) => thread::sleep(BACKEND_CHILD_CHECK_INTERVAL),
            _ => return,
        }
    }
}

fn wait_for_managed_backend_session(
    state: &BackendState,
    child_id: u32,
    probe_session: impl Fn() -> BackendSessionProbe + Send + 'static,
    on_unavailable: impl FnOnce(),
) -> Result<Result<BackendSessionProbe, BackendStartupWait>, String> {
    let (sender, receiver) = std::sync::mpsc::sync_channel(1);
    // The bounded HTTP probe cannot block the owner from reporting a child exit.
    thread::spawn(move || loop {
        let probe = probe_session();
        if sender.send(probe).is_err() || probe != BackendSessionProbe::Unavailable {
            break;
        }
    });
    let mut notify = Some(on_unavailable);
    loop {
        if let Some(outcome) = inspect_managed_backend(state, Some(child_id))? {
            return Ok(Err(outcome));
        }
        match receiver.recv_timeout(BACKEND_CHILD_CHECK_INTERVAL) {
            Ok(BackendSessionProbe::Unavailable) => {
                if let Some(notify) = notify.take() {
                    notify();
                }
            }
            Ok(probe) => {
                return Ok(match inspect_managed_backend(state, Some(child_id))? {
                    Some(outcome) => Err(outcome),
                    None => Ok(probe),
                });
            }
            Err(std::sync::mpsc::RecvTimeoutError::Timeout) => {}
            Err(std::sync::mpsc::RecvTimeoutError::Disconnected) => {
                return Err("VRCForge runtime verification worker stopped.".to_string());
            }
        }
    }
}

fn wait_for_startup_verification(
    app_handle: &tauri::AppHandle,
    attempt: u64,
    log_dir: &Path,
    child_id: u32,
    token: String,
) -> Result<Result<BackendSessionProbe, serde_json::Value>, String> {
    let state = app_handle.state::<BackendState>();
    match wait_for_managed_backend_session(
        &state,
        child_id,
        move || wait_for_backend_session_probe(&token, BACKEND_SESSION_VERIFY_WAIT),
        || {
            publish_backend_start_progress(
            app_handle,
            attempt,
            "verify",
            log_dir,
            "The local listener is open, but the managed runtime has not responded to session verification.",
        );
        },
    )? {
        Ok(probe) => Ok(Ok(probe)),
        Err(BackendStartupWait::ChildExited(exit_code)) => {
            Ok(Err(backend_exit_payload(log_dir, exit_code)))
        }
        Err(_) => Ok(Err(serde_json::json!({"ok": false, "status": "stopped"}))),
    }
}

fn publish_backend_start_progress(
    app_handle: &tauri::AppHandle,
    attempt: u64,
    step: &str,
    log_dir: &Path,
    log_summary: impl Into<String>,
) {
    publish_backend_start_status(
        app_handle,
        attempt,
        serde_json::json!({
            "status": "progress",
            "step": step,
            "logDir": log_dir.display().to_string(),
            "logSummary": log_summary.into(),
        }),
        false,
    );
}

pub(crate) fn start_backend_in_background(
    app_handle: &tauri::AppHandle,
    attempt: u64,
) -> Result<serde_json::Value, String> {
    let user_data = user_data_dir()?;
    let log_dir = user_data.join("logs");
    publish_backend_start_progress(
        app_handle,
        attempt,
        "prepare",
        &log_dir,
        "Preparing the local runtime and app session.",
    );
    let app_session_token = ensure_app_session_token(&user_data)?;
    let state = app_handle.state::<BackendState>();
    if backend_port_open() {
        publish_backend_start_progress(
            app_handle,
            attempt,
            "verify",
            &log_dir,
            "A local listener is open. Verifying the app session.",
        );
        let managed_child_id = state
            .child
            .lock()
            .map_err(|_| "backend state lock poisoned".to_string())?
            .as_ref()
            .map(Child::id);
        let probe = match managed_child_id {
            Some(child_id) => match wait_for_startup_verification(
                app_handle,
                attempt,
                &log_dir,
                child_id,
                app_session_token.clone(),
            )? {
                Ok(probe) => probe,
                Err(payload) => return Ok(payload),
            },
            None => probe_backend_session(&app_session_token),
        };
        if let Some(error) = existing_backend_start_error(probe) {
            return Err(error);
        }
        mark_backend_session_verified();
        start_backend_event_bridge_once(app_handle.clone(), &state, app_session_token)?;
        return Ok(serde_json::json!({
            "ok": true,
            "status": "ready",
            "mode": "existing"
        }));
    }

    let root = repo_root()?;
    prepare_runtime_files(&root, &user_data)?;

    let mut command = backend_command(&root)?;
    let capture_helper = env::current_exe().map_err(|error| {
        format!("unable to resolve the VRCForge capture helper executable: {error}")
    })?;
    command
        .current_dir(&root)
        .env("VRCFORGE_APP_DIR", &root)
        .env("VRCFORGE_USER_DATA_DIR", &user_data)
        .env("VRCFORGE_CONFIG_DIR", user_data.join("config"))
        .env("VRCFORGE_DASHBOARD_DIR", root.join("dashboard"))
        .env("VRCFORGE_DESKTOP_VERSION", env!("CARGO_PKG_VERSION"))
        .env(
            "VRCFORGE_SETTINGS_PATH",
            user_data.join("config").join("settings.json"),
        )
        .env("VRCFORGE_APP_SESSION_TOKEN", &app_session_token)
        .env("VRCFORGE_TAURI_PID", std::process::id().to_string())
        .env("VRCFORGE_CAPTURE_HELPER", &capture_helper)
        .arg("--host")
        .arg(BACKEND_HOST)
        .arg("--port")
        .arg(BACKEND_PORT.to_string())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    #[cfg(windows)]
    command.creation_flags(CREATE_NO_WINDOW);

    let mut child = command
        .spawn()
        .map_err(|error| format!("无法启动本地 runtime: {error}"))?;
    let child_id = child.id();

    #[cfg(windows)]
    let backend_job = match BackendJob::assign(&child) {
        Ok(job) => job,
        Err(error) => {
            let _ = child.kill();
            let _ = child.wait();
            return Err(error);
        }
    };

    {
        // Keep the child lock until all managed-only shutdown state is
        // installed. Shutdown takes this lock first, so it cannot observe a
        // child without the matching token and Windows Job Object.
        let mut child_guard = state
            .child
            .lock()
            .map_err(|_| "backend state lock poisoned".to_string())?;
        let mut token_guard = state
            .app_session_token
            .lock()
            .map_err(|_| "backend session-token state lock poisoned".to_string())?;
        #[cfg(windows)]
        let mut job_guard = state
            .job
            .lock()
            .map_err(|_| "backend job state lock poisoned".to_string())?;
        *token_guard = Some(app_session_token.clone());
        #[cfg(windows)]
        {
            *job_guard = Some(backend_job);
        }
        *child_guard = Some(child);
    }

    start_backend_event_bridge_once(app_handle.clone(), &state, app_session_token.clone())?;
    publish_backend_start_progress(
        app_handle,
        attempt,
        "listen",
        &log_dir,
        "The managed process started. Waiting for its local listener.",
    );
    let startup_wait = wait_for_backend_or_child_exit(
        &state,
        Duration::from_secs(BACKEND_START_BACKGROUND_WAIT_SECONDS),
        || {
            publish_backend_start_progress(
                app_handle, attempt, "listen", &log_dir,
                format!("The managed process is still running after {BACKEND_START_BACKGROUND_WAIT_SECONDS} seconds and its local listener is not open."),
            );
        },
    )?;
    match startup_wait {
        BackendStartupWait::ChildExited(exit_code) => {
            return Ok(backend_exit_payload(&log_dir, exit_code));
        }
        BackendStartupWait::Stopped => {
            return Ok(serde_json::json!({"ok": false, "status": "stopped"}));
        }
        BackendStartupWait::Ready => {}
    }

    publish_backend_start_progress(
        app_handle,
        attempt,
        "verify",
        &log_dir,
        "The runtime is listening. Verifying the app session.",
    );
    let session_probe = match wait_for_startup_verification(
        app_handle,
        attempt,
        &log_dir,
        child_id,
        app_session_token,
    )? {
        Ok(probe) => probe,
        Err(payload) => return Ok(payload),
    };
    if session_probe == BackendSessionProbe::Accepted {
        mark_backend_session_verified();
        return Ok(serde_json::json!({
            "ok": true,
            "status": "ready",
            "mode": "managed"
        }));
    }
    Ok(backend_verification_error_payload(&log_dir, session_probe))
}

pub(crate) fn backend_command(root: &Path) -> Result<Command, String> {
    let packaged = root.join("backend").join("vrcforge_backend.exe");
    if packaged.exists() {
        return Ok(Command::new(packaged));
    }

    let script = root.join("dashboard_server.py");
    if !script.exists() {
        return Err(format!("找不到 dashboard_server.py: {}", script.display()));
    }
    let python = env::var("PYTHON").unwrap_or_else(|_| "python".to_string());
    let mut command = Command::new(python);
    command.arg(script);
    Ok(command)
}

pub(crate) fn prepare_runtime_files(root: &Path, user_data: &Path) -> Result<(), String> {
    for dir in ["config", "logs", "artifacts", "backups", "skills"] {
        let path = user_data.join(dir);
        fs::create_dir_all(&path)
            .map_err(|error| format!("无法创建必要的运行目录 {}: {error}", path.display()))?;
    }
    let settings_path = user_data.join("config").join("settings.json");
    if !settings_path.exists() {
        let settings = serde_json::json!({
            "gemini": {
                "api_key_env": "GEMINI_API_KEY",
                "model": "gemini-2.5-flash",
                "thinking_level": ""
            },
            "unity_mcp": {
                "project_path": "",
                "retries": 3,
                "retry_backoff_seconds": 2.0,
                "timeout_seconds": 30,
                "export_tool_name": "vrc_export_blendshapes",
                "execute_tool_name": "vrc_apply_blendshapes"
            },
            "paths": {
                "blendshape_export": "Assets/VRCForge/blendshapes_export.json"
            },
            "planning": {
                "min_confidence": 0.65
            },
            "dashboard": {
                "project_roots": [],
                "unity_editor_path": "",
                "status_push_interval_seconds": 2.5
            }
        });
        fs::write(
            settings_path,
            serde_json::to_string_pretty(&settings).map_err(|error| error.to_string())?,
        )
        .map_err(|error| format!("无法写入默认 settings.json: {error}"))?;
    }
    if let Err(error) = try_ensure_agent_notes_file(user_data) {
        eprintln!("Optional AGENTS.md is unavailable: {error}");
    }
    if !root.join("dashboard").join("index.html").exists() {
        return Err("缺少 dashboard 静态资源，无法启动 runtime。".to_string());
    }
    Ok(())
}

pub(crate) fn repo_root() -> Result<PathBuf, String> {
    if let Ok(exe_path) = env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            let packaged_markers = [
                exe_dir.join("backend").join("vrcforge_backend.exe"),
                exe_dir.join("dashboard").join("index.html"),
                exe_dir.join("unity_plugin"),
            ];
            if packaged_markers.iter().any(|marker| marker.exists()) {
                return Ok(exe_dir.to_path_buf());
            }
        }
    }

    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    manifest
        .parent()
        .map(Path::to_path_buf)
        .ok_or_else(|| "无法解析 VRCForge 项目根目录".to_string())
}

pub(crate) fn user_data_dir() -> Result<PathBuf, String> {
    if let Ok(value) = env::var("VRCFORGE_USER_DATA_DIR") {
        if !value.trim().is_empty() {
            return Ok(PathBuf::from(value));
        }
    }
    let base = env::var("LOCALAPPDATA")
        .or_else(|_| env::var("APPDATA"))
        .map_err(|_| "无法解析 Windows 用户数据目录".to_string())?;
    Ok(PathBuf::from(base).join("VRCForge").join("agentic-app"))
}

pub(crate) fn ensure_app_session_token(user_data: &Path) -> Result<String, String> {
    let config_dir = user_data.join("config");
    fs::create_dir_all(&config_dir).map_err(|error| format!("无法创建用户配置目录: {error}"))?;
    let token_path = config_dir.join("app-session-token");
    if let Ok(existing) = fs::read_to_string(&token_path) {
        let token = existing.trim().to_string();
        if token.len() >= 32 {
            return Ok(token);
        }
    }
    let token = generate_session_token()?;
    fs::write(&token_path, &token)
        .map_err(|error| format!("无法写入 app session token: {error}"))?;
    Ok(token)
}

pub(crate) fn generate_session_token() -> Result<String, String> {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes)
        .map_err(|error| format!("Unable to generate app session token: {error}"))?;
    Ok(bytes.iter().map(|byte| format!("{byte:02x}")).collect())
}

/// HMAC-SHA256 hex digest backed by the audited RustCrypto `hmac` crate
/// (replaces a hand-rolled ipad/opad implementation with identical output —
/// see the known-vector test below).
pub(crate) fn hmac_sha256_hex(key: &[u8], message: &[u8]) -> String {
    let mut mac =
        Hmac::<Sha256>::new_from_slice(key).expect("HMAC-SHA256 accepts keys of any length");
    mac.update(message);
    mac.finalize()
        .into_bytes()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

pub(crate) fn tauri_ipc_bridge_proof(token: &str, method: &str, path_and_query: &str) -> String {
    hmac_sha256_hex(
        token.as_bytes(),
        format!(
            "vrcforge.tauri-ipc-bridge.v1\n{}\n{}",
            method.to_ascii_uppercase(),
            path_and_query
        )
        .as_bytes(),
    )
}

/// Nonce-challenge design (kept intentionally): the shell generates a fresh
/// random nonce per probe, the backend signs "vrcforge.app-session.v1\n{nonce}"
/// with the shared app session token, and the shell recomputes the signature
/// locally to compare. The token itself never travels over the wire, and a
/// captured response cannot be replayed against a different nonce.
#[cfg(test)]
pub(crate) fn app_session_challenge_signature(token: &str, nonce: &str) -> String {
    hmac_sha256_hex(
        token.as_bytes(),
        format!("vrcforge.app-session.v1\n{nonce}").as_bytes(),
    )
}

pub(crate) fn app_session_challenge_signature_matches(
    token: &str,
    nonce: &str,
    signature: &str,
) -> bool {
    let Some(signature_bytes) = decode_hmac_sha256_hex(signature) else {
        return false;
    };
    let mut mac =
        Hmac::<Sha256>::new_from_slice(token.as_bytes()).expect("HMAC-SHA256 accepts any key");
    mac.update(format!("vrcforge.app-session.v1\n{nonce}").as_bytes());
    mac.verify_slice(&signature_bytes).is_ok()
}

pub(crate) fn ensure_backend_session_verified(token: &str) -> Result<(), String> {
    if backend_session_verify_cache_valid() {
        return Ok(());
    }
    if !backend_port_open() {
        clear_backend_session_verify_cache();
        return Err("Could not connect to the VRCForge runtime.".to_string());
    }
    match wait_for_backend_session_probe(token, BACKEND_SESSION_VERIFY_WAIT) {
        BackendSessionProbe::Accepted => {
            mark_backend_session_verified();
            Ok(())
        }
        BackendSessionProbe::Unavailable => {
            clear_backend_session_verify_cache();
            Err(runtime_session_busy_error())
        }
        BackendSessionProbe::Rejected => {
            clear_backend_session_verify_cache();
            Err(runtime_session_verification_error())
        }
    }
}

pub(crate) fn runtime_session_busy_error() -> String {
    "VRCForge runtime is busy and did not answer the desktop session challenge in time. Retry after the current operation finishes.".to_string()
}

pub(crate) fn runtime_session_verification_error() -> String {
    "VRCForge runtime session verification failed before an internal IPC request. Restart VRCForge if the local runtime was replaced.".to_string()
}

pub(crate) fn backend_session_verify_cache() -> &'static Mutex<Option<Instant>> {
    BACKEND_SESSION_VERIFIED_UNTIL.get_or_init(|| Mutex::new(None))
}

pub(crate) fn backend_session_verify_cache_valid() -> bool {
    let Ok(guard) = backend_session_verify_cache().lock() else {
        return false;
    };
    guard
        .as_ref()
        .is_some_and(|deadline| Instant::now() <= *deadline)
}

pub(crate) fn mark_backend_session_verified() {
    if let Ok(mut guard) = backend_session_verify_cache().lock() {
        *guard = Some(Instant::now() + BACKEND_SESSION_VERIFY_CACHE_TTL);
    }
}

pub(crate) fn clear_backend_session_verify_cache() {
    if let Ok(mut guard) = backend_session_verify_cache().lock() {
        *guard = None;
    }
}

pub(crate) fn percent_encode_query_component(value: &str) -> String {
    let mut encoded = String::new();
    for byte in value.as_bytes() {
        match *byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                encoded.push(*byte as char)
            }
            _ => encoded.push_str(&format!("%{byte:02X}")),
        }
    }
    encoded
}

pub(crate) fn app_api_response_from_ureq(
    result: Result<ureq::Response, ureq::Error>,
) -> Result<AppApiResponse, String> {
    app_api_response_with_transport_code(result, &mut None)
}

fn app_api_response_with_transport_code(
    result: Result<ureq::Response, ureq::Error>,
    transport_code: &mut Option<&'static str>,
) -> Result<AppApiResponse, String> {
    let (status, response) = match result {
        Ok(response) => (response.status(), response),
        Err(ureq::Error::Status(status, response)) => (status, response),
        Err(ureq::Error::Transport(error)) => {
            *transport_code = request_transport_error_code(&error);
            return Err(format!("VRCForge runtime is not reachable at {BACKEND_ENDPOINT}: {error}"));
        }
    };
    app_api_response_from_parts(status, app_api_response_body_from_ureq(response), transport_code)
}

fn app_tool_detail_from_response(response: ureq::Response) -> Result<AppApiResponse, String> {
    let status = response.status();
    let body = serde_json::from_reader(std::io::BufReader::new(response.into_reader()))
        .map_err(|error| format!("Could not read tool detail: {error}"))?;
    Ok(AppApiResponse { ok: (200..300).contains(&status), status, body })
}

const APP_API_RESPONSE_MAX_BYTES: usize = 32 * 1024 * 1024;

fn app_api_response_body_from_ureq(response: ureq::Response) -> Result<String, std::io::Error> {
    let mut bytes = Vec::new();
    response
        .into_reader()
        .take((APP_API_RESPONSE_MAX_BYTES + 1) as u64)
        .read_to_end(&mut bytes)?;
    if bytes.len() > APP_API_RESPONSE_MAX_BYTES {
        return Err(std::io::Error::new(
            std::io::ErrorKind::Other,
            "runtime response exceeds 32 MiB bridge budget",
        ));
    }
    Ok(String::from_utf8_lossy(&bytes).into_owned())
}

#[cfg(test)]
mod app_api_response_tests {
    use super::{app_api_response_from_parts, app_api_response_from_ureq, app_tool_detail_from_response};

    #[test]
    fn app_api_response_accepts_valid_json_above_ureq_into_string_limit() {
        let body = format!(r#"{{"payload":"{}"}}"#, "x".repeat(11 * 1024 * 1024));
        let response = ureq::Response::new(200, "OK", &body).expect("response should build");

        let result = app_api_response_from_ureq(Ok(response)).expect("large JSON should parse");

        assert!(result.ok);
        assert_eq!(result.status, 200);
        assert_eq!(
            result.body["payload"].as_str().unwrap().len(),
            11 * 1024 * 1024
        );
    }

    #[test]
    fn app_api_response_rejects_body_above_bridge_budget() {
        let body = format!(r#"{{"payload":"{}"}}"#, "x".repeat(32 * 1024 * 1024));
        let response = ureq::Response::new(200, "OK", &body).expect("response should build");

        let error = match app_api_response_from_ureq(Ok(response)) {
            Ok(_) => panic!("oversized body must fail"),
            Err(error) => error,
        };

        assert!(error.contains("runtime response exceeds 32 MiB bridge budget"));
        let detail = ureq::Response::new(200, "OK", &body).unwrap();
        let result = app_tool_detail_from_response(detail).unwrap();
        assert_eq!(result.body["payload"].as_str().unwrap().len(), 32 * 1024 * 1024);
    }

    #[test]
    fn app_api_response_preserves_status_error_json_and_non_json() {
        let json_response = ureq::Response::new(409, "Conflict", r#"{"detail":"stale"}"#)
            .expect("response should build");
        let json_result = app_api_response_from_ureq(Err(ureq::Error::Status(409, json_response)))
            .expect("JSON status error should parse");
        assert_eq!(json_result.status, 409);
        assert!(!json_result.ok);
        assert_eq!(json_result.body["detail"], "stale");

        let non_json_response = ureq::Response::new(502, "Bad Gateway", "upstream failed")
            .expect("response should build");
        let non_json_result =
            app_api_response_from_ureq(Err(ureq::Error::Status(502, non_json_response)))
                .expect("non-JSON status error should become an envelope");
        assert_eq!(non_json_result.status, 502);
        assert!(!non_json_result.ok);
        assert_eq!(
            non_json_result.body["detail"],
            "HTTP 502: response was not JSON"
        );
    }

    #[test]
    fn app_api_response_parts_preserves_invalid_utf8_error() {
        let error = match app_api_response_from_parts(
            200,
            Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "stream did not contain valid UTF-8",
            )),
            &mut None,
        ) {
            Ok(_) => panic!("invalid UTF-8 must remain a read error"),
            Err(error) => error,
        };

        assert!(error.starts_with("unable to read runtime response:"));
    }
}

pub(crate) fn app_api_response_from_parts(
    status: u16,
    body_result: Result<String, std::io::Error>,
    transport_code: &mut Option<&'static str>,
) -> Result<AppApiResponse, String> {
    let text = body_result.map_err(|error| {
        *transport_code = io_transport_error_code(error.kind());
        format!("unable to read runtime response: {error}")
    })?;
    let (body, ok) = if text.trim().is_empty() {
        (serde_json::json!({}), (200..300).contains(&status))
    } else {
        match serde_json::from_str(&text) {
            Ok(payload) => (payload, (200..300).contains(&status)),
            Err(_) => (
                serde_json::json!({
                    "detail": format!("HTTP {status}: response was not JSON"),
                    "excerpt": text.chars().take(300).collect::<String>(),
                }),
                false,
            ),
        }
    };
    Ok(AppApiResponse { status, ok, body })
}

pub(crate) fn decode_hmac_sha256_hex(value: &str) -> Option<[u8; 32]> {
    let bytes = value.as_bytes();
    if bytes.len() != 64 {
        return None;
    }
    let mut out = [0u8; 32];
    for (index, chunk) in bytes.chunks_exact(2).enumerate() {
        let high = hex_nibble(chunk[0])?;
        let low = hex_nibble(chunk[1])?;
        out[index] = (high << 4) | low;
    }
    Some(out)
}

pub(crate) fn hex_nibble(byte: u8) -> Option<u8> {
    match byte {
        b'0'..=b'9' => Some(byte - b'0'),
        b'a'..=b'f' => Some(byte - b'a' + 10),
        b'A'..=b'F' => Some(byte - b'A' + 10),
        _ => None,
    }
}

pub(crate) fn backend_port_open() -> bool {
    let addrs = (BACKEND_HOST, BACKEND_PORT).to_socket_addrs();
    let Ok(mut addrs) = addrs else {
        return false;
    };
    if let Some(addr) = addrs.next() {
        TcpStream::connect_timeout(&addr, Duration::from_millis(25)).is_ok()
    } else {
        false
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) enum BackendSessionProbe {
    Accepted,
    Rejected,
    Unavailable,
}

pub(crate) fn probe_backend_session(token: &str) -> BackendSessionProbe {
    let Ok(nonce) = generate_session_token() else {
        return BackendSessionProbe::Unavailable;
    };
    // Plain-HTTP probe via `ureq` (sync, no tokio/reqwest, no startup wait).
    // Fail fast, but distinguish a busy owned runtime from a runtime that
    // explicitly rejects this session or returns an invalid challenge.
    let agent = ureq::builder()
        .timeout_connect(Duration::from_millis(350))
        .timeout(Duration::from_millis(1500))
        .redirects(0)
        .build();
    let challenge_path = format!(
        "/api/app/session-challenge?nonce={}",
        percent_encode_query_component(&nonce)
    );
    let transport_proof = tauri_ipc_bridge_proof(token, "GET", &challenge_path);
    let response = match agent
        .get(&format!("{BACKEND_ENDPOINT}{challenge_path}"))
        .set("Origin", "tauri://localhost")
        .set("X-VRCForge-Transport", "tauri-ipc-bridge")
        .set("X-VRCForge-Transport-Proof", &transport_proof)
        .call()
    {
        Ok(response) => response,
        Err(ureq::Error::Status(status, _)) if matches!(status, 408 | 429 | 500..=599) => {
            return BackendSessionProbe::Unavailable;
        }
        Err(ureq::Error::Status(_, _)) => return BackendSessionProbe::Rejected,
        Err(ureq::Error::Transport(_)) => return BackendSessionProbe::Unavailable,
    };
    let Ok(payload) = response.into_json::<serde_json::Value>() else {
        return BackendSessionProbe::Rejected;
    };
    let Some(signature) = extract_challenge_signature(&payload) else {
        return BackendSessionProbe::Rejected;
    };
    if app_session_challenge_signature_matches(token, &nonce, &signature) {
        BackendSessionProbe::Accepted
    } else {
        BackendSessionProbe::Rejected
    }
}

pub(crate) fn runtime_session_probe_error(probe: BackendSessionProbe) -> String {
    match probe {
        BackendSessionProbe::Unavailable => runtime_session_busy_error(),
        BackendSessionProbe::Accepted | BackendSessionProbe::Rejected => {
            runtime_session_verification_error()
        }
    }
}

fn existing_backend_start_error(probe: BackendSessionProbe) -> Option<String> {
    match probe {
        BackendSessionProbe::Accepted => None,
        BackendSessionProbe::Rejected => Some(
            "Another VRCForge installation or profile is already using port 8757. Close the other VRCForge window before starting this one. Its MCP binding is separate: switching windows does not switch the external client's saved configuration."
                .to_string(),
        ),
        BackendSessionProbe::Unavailable => Some(runtime_session_busy_error()),
    }
}

pub(crate) fn wait_for_backend_session_probe(
    token: &str,
    timeout: Duration,
) -> BackendSessionProbe {
    let start = Instant::now();
    let mut result = BackendSessionProbe::Unavailable;
    loop {
        match probe_backend_session(token) {
            BackendSessionProbe::Accepted => return BackendSessionProbe::Accepted,
            BackendSessionProbe::Rejected => result = BackendSessionProbe::Rejected,
            BackendSessionProbe::Unavailable => {}
        }
        if start.elapsed() >= timeout {
            return result;
        }
        thread::sleep(Duration::from_millis(150));
    }
}

pub(crate) fn wait_for_backend_session(token: &str, timeout: Duration) -> bool {
    wait_for_backend_session_probe(token, timeout) == BackendSessionProbe::Accepted
}

pub(crate) fn extract_challenge_signature(payload: &serde_json::Value) -> Option<String> {
    payload
        .get("signature")
        .and_then(|value| value.as_str())
        .map(str::to_string)
}

pub(crate) fn wait_for_backend(timeout: Duration) -> bool {
    let start = Instant::now();
    while start.elapsed() < timeout {
        if backend_port_open() {
            return true;
        }
        thread::sleep(Duration::from_millis(250));
    }
    false
}

pub(crate) fn send_backend_graceful_shutdown_request_to(endpoint: &str, token: &str) -> bool {
    let transport_proof = tauri_ipc_bridge_proof(
        token,
        BACKEND_GRACEFUL_SHUTDOWN_METHOD,
        BACKEND_GRACEFUL_SHUTDOWN_PATH,
    );
    let agent = ureq::builder()
        .timeout_connect(Duration::from_millis(350))
        .timeout(BACKEND_GRACEFUL_REQUEST_TIMEOUT)
        .redirects(0)
        .build();
    let response = agent
        .post(&format!(
            "{}{BACKEND_GRACEFUL_SHUTDOWN_PATH}",
            endpoint.trim_end_matches('/')
        ))
        .set("Accept", "application/json")
        .set("Origin", "tauri://localhost")
        .set("X-VRCForge-Transport", "tauri-ipc-bridge")
        .set("X-VRCForge-Transport-Proof", &transport_proof)
        .set("Authorization", &format!("Bearer {token}"))
        .call();
    match response {
        Ok(response) if (200..300).contains(&response.status()) => response.into_string().is_ok(),
        _ => false,
    }
}

pub(crate) fn wait_for_child_exit(child: &mut Child, timeout: Duration) -> bool {
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => return true,
            Ok(None) => {}
            Err(_) => return false,
        }
        if started.elapsed() >= timeout {
            return false;
        }
        thread::sleep(Duration::from_millis(25));
    }
}

pub(crate) fn force_child_exit(child: &mut Child, timeout: Duration) -> bool {
    if child.kill().is_err() {
        return matches!(child.try_wait(), Ok(Some(_)));
    }
    wait_for_child_exit(child, timeout)
}

pub(crate) fn stop_managed_backend_child(state: &BackendState) {
    let Ok(mut guard) = state.child.lock() else {
        return;
    };
    let child = guard.take();
    drop(guard);
    let app_session_token = state
        .app_session_token
        .lock()
        .ok()
        .and_then(|mut token_guard| token_guard.take());
    #[cfg(windows)]
    let _backend_job = state
        .job
        .lock()
        .ok()
        .and_then(|mut job_guard| job_guard.take());
    clear_backend_session_verify_cache();
    let Some(mut child) = child else {
        return;
    };
    if matches!(child.try_wait(), Ok(Some(_))) {
        return;
    }
    let graceful_requested = app_session_token
        .as_deref()
        .is_some_and(|token| send_backend_graceful_shutdown_request_to(BACKEND_ENDPOINT, token));
    if graceful_requested && wait_for_child_exit(&mut child, BACKEND_GRACEFUL_EXIT_WAIT) {
        return;
    }
    let _ = force_child_exit(&mut child, BACKEND_FORCE_EXIT_WAIT);
}

pub(crate) fn shutdown_managed_backend(app: &tauri::AppHandle) {
    let state = app.state::<BackendState>();
    stop_managed_backend_child(&state);
}

/// Claim the single shutdown lane before work is moved off the Tauri event
/// thread. A second tray/IPC/restart request must not call `app.exit` while
/// the first owner is still draining the backend child.
pub(crate) fn begin_managed_backend_shutdown(state: &BackendState) -> bool {
    state
        .shutdown_started
        .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
        .is_ok()
}
