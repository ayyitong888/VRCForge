#![allow(unused_imports)]

use crate::backend::*;
use crate::chat_snapshot_paging::{ChatSnapshotAssembler, ChatSnapshotPage};
use crate::event_bridge::*;
use crate::sanitize::*;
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

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub(crate) enum DesktopGatewayAuthMode {
    Default,
    None,
    Bearer,
    ApiKey,
}

#[derive(Deserialize, Serialize)]
pub(crate) struct DesktopGatewayHeader {
    name: String,
    value: String,
}

#[derive(Deserialize, Serialize)]
pub(crate) struct DesktopGatewayConfig {
    mode: DesktopGatewayAuthMode,
    headers: Vec<DesktopGatewayHeader>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopRuntimeSnapshotRequest {
    session_id: Option<String>,
    project_root: Option<String>,
    include_patch: Option<bool>,
    global_only: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
pub(crate) struct DesktopProviderConfigRequest {
    provider: String,
    #[serde(default, alias = "apiKey")]
    api_key: Option<String>,
    #[serde(default, alias = "baseUrl")]
    base_url: Option<String>,
    model: Option<String>,
    #[serde(default, alias = "apiType")]
    api_type: Option<String>,
    #[serde(default)]
    gateway: Option<DesktopGatewayConfig>,
    #[serde(default, alias = "thinkingLevel")]
    thinking_level: Option<String>,
    #[serde(default, alias = "contextWindow")]
    context_window: Option<u64>,
    #[serde(default, alias = "timeoutMs")]
    timeout_ms: Option<u64>,
}

const MODEL_CONTEXT_WINDOW_PATH: &str = "/api/app/models/context-window";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopModelContextWindowRequest {
    provider: String,
    model: String,
    timeout_ms: Option<u64>,
}

impl DesktopModelContextWindowRequest {
    fn path(&self) -> String {
        format!(
            "{MODEL_CONTEXT_WINDOW_PATH}?provider={}&model={}",
            percent_encode_query_component(&self.provider),
            percent_encode_query_component(&self.model),
        )
    }
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopModelContextWindowUpdateRequest {
    provider: String,
    model: String,
    #[serde(deserialize_with = "Option::deserialize")]
    context_window: Option<String>,
    #[serde(skip_serializing)]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
pub(crate) struct DesktopVisionConfigRequest {
    provider: String,
    #[serde(default, alias = "apiKey")]
    api_key: Option<String>,
    #[serde(default, alias = "baseUrl")]
    base_url: Option<String>,
    model: Option<String>,
    #[serde(default, alias = "apiType")]
    api_type: Option<String>,
    #[serde(default)]
    gateway: Option<DesktopGatewayConfig>,
    enabled: bool,
    #[serde(default, alias = "timeoutMs")]
    timeout_ms: Option<u64>,
}

#[test]
fn custom_provider_protocol_survives_desktop_requests() {
    for protocol in ["auto", "responses", "chat_completions", "messages", "generate_content"] {
        let payload = serde_json::json!({
            "provider": "custom", "api_type": protocol, "enabled": true,
            "base_url": "http://127.0.0.1:9999/gateway/v1", "model": "team/vision",
            "gateway": {"mode": "api_key", "headers": [{"name": "X-Team", "value": "fixture-secret"}]},
            "capability": "text"
        });
        let main: DesktopProviderConfigRequest = serde_json::from_value(payload.clone()).unwrap();
        let probe: DesktopProviderTestRequest = serde_json::from_value(payload.clone()).unwrap();
        let vision: DesktopVisionConfigRequest = serde_json::from_value(payload.clone()).unwrap();
        assert_eq!(main.api_type.as_deref(), Some(protocol));
        assert_eq!(probe.api_type, main.api_type);
        assert_eq!(vision.api_type, main.api_type);
        assert_eq!(vision.base_url, main.base_url);
        assert_eq!(vision.model, main.model);
        assert!(matches!(main.gateway.as_ref().unwrap().mode, DesktopGatewayAuthMode::ApiKey));
        assert_eq!(main.gateway.as_ref().unwrap().headers[0].name, "X-Team");
        assert_eq!(main.gateway.as_ref().unwrap().headers[0].value, "fixture-secret");
        let serialized = serde_json::to_value(main.gateway.as_ref().unwrap()).unwrap();
        assert_eq!(serialized, payload["gateway"]);
        let probe_json = serde_json::to_value(probe.gateway.as_ref().unwrap()).unwrap();
        let vision_json = serde_json::to_value(vision.gateway.as_ref().unwrap()).unwrap();
        assert_eq!(probe_json, serialized);
        assert_eq!(vision_json, serialized);
    }
}

#[derive(Deserialize)]
pub(crate) struct DesktopProviderTestRequest {
    provider: String,
    #[serde(default, alias = "apiKey")]
    api_key: Option<String>,
    #[serde(default, alias = "baseUrl")]
    base_url: Option<String>,
    model: Option<String>,
    #[serde(default, alias = "apiType")]
    api_type: Option<String>,
    #[serde(default)]
    gateway: Option<DesktopGatewayConfig>,
    #[serde(default, alias = "thinkingLevel")]
    thinking_level: Option<String>,
    capability: String,
    #[serde(default, alias = "timeoutMs")]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
pub(crate) struct DesktopReasoningVariantsRequest {
    provider: String,
    model: String,
    #[serde(default, alias = "apiType")]
    api_type: Option<String>,
    #[serde(default, alias = "timeoutMs")]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
pub(crate) struct DesktopPermissionRequest {
    #[serde(alias = "executionMode")]
    execution_mode: String,
    #[serde(default, alias = "acknowledgeRoslynRisk")]
    acknowledge_roslyn_risk: bool,
    #[serde(default, alias = "timeoutMs")]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAdvancedSettingsUpdateRequest {
    desktop_app_choice: Option<serde_json::Value>,
    remove_desktop_app: Option<String>,
    developer_options_enabled: bool,
    background_goal_notifications_enabled: Option<bool>,
    developer_challenge_id: Option<String>,
    #[serde(default)]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopDeveloperOptionsChallengeRequest {
    challenge_id: String,
    #[serde(default)]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentMessageRequest {
    message: String,
    session_id: Option<String>,
    chat_id: Option<String>,
    history: Option<Vec<serde_json::Value>>,
    compaction_recovery: Option<Vec<serde_json::Value>>,
    compaction_recovery_refs: Option<Vec<serde_json::Value>>,
    agent_name: Option<String>,
    attachments: Option<Vec<serde_json::Value>>,
    project_path: Option<String>,
    project_type: Option<String>,
    provider: Option<String>,
    provider_label: Option<String>,
    model: Option<String>,
    context_limit: Option<u64>,
    #[serde(alias = "max_agentic_turns")]
    max_agentic_turns: Option<u64>,
    #[serde(default)]
    plan_mode: bool,
    agent_mode: Option<String>,
    thinking_level: Option<String>,
    sub_agent_route: Option<serde_json::Value>,
    client_turn_id: Option<String>,
    goal_delivery_id: Option<String>,
    computer_use_visual_theme: Option<String>,
    computer_use_visual_accent: Option<String>,
    followup_queue_id: Option<String>,
    followup_lane_id: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentRunCancelRequest {
    session_id: Option<String>,
    turn_id: Option<String>,
    client_turn_id: Option<String>,
    reason: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopAgentTurnResponseRequest {
    session_id: String,
    client_turn_id: String,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentRunTimelineRequest {
    session_id: String,
    client_turn_id: String,
    turn_id: Option<String>,
    chat_id: Option<String>,
    item_id: Option<String>,
    project_path: Option<String>,
    after_sequence: Option<u64>,
    limit: Option<u64>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopAgentRunDetailRequest {
    session_id: String,
    client_turn_id: String,
    turn_id: Option<String>,
    run_id: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentRunQueuedRequest {
    agent_mode: Option<String>,
    thinking_level: Option<String>,
    sub_agent_route: Option<serde_json::Value>,
    #[serde(default)]
    plan_mode: bool,
    session_id: Option<String>,
    chat_id: Option<String>,
    lane_id: Option<String>,
    client_turn_id: String,
    target_client_turn_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    message: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    attachments: Option<Vec<serde_json::Value>>,
    provider: Option<String>,
    provider_label: Option<String>,
    model: Option<String>,
    project_path: Option<String>,
    project_root: Option<String>,
    project_type: Option<String>,
    #[serde(skip_serializing)]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentRunQueueTransitionRequest {
    queue_id: String,
    session_id: String,
    claim_token: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentRunQueueListRequest {
    session_id: Option<String>,
    #[serde(default)]
    include_terminal: bool,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopApprovalScopeRequest {
    approval_id: String,
    expected_project_root: Option<String>,
    global_only: Option<bool>,
    allow_future_category: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopApprovalRevisionRequest {
    approval_id: String,
    reason: Option<String>,
    note: Option<String>,
    expected_project_root: Option<String>,
    global_only: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopCheckpointsRequest {
    project_root: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopCheckpointIdRequest {
    checkpoint_id: String,
    #[serde(default)]
    history: bool,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopRecoveriesRequest {
    project_root: Option<String>,
    include_resolved: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopRecoveryIdRequest {
    recovery_id: String,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopResolveRecoveryRequest {
    recovery_id: String,
    preview: Option<bool>,
    note: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopExternalAgentConnectorsRequest {
    project_path: Option<String>,
    config_path: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopExternalAgentGatewayRequest {
    enabled: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    revoke_token: Option<bool>,
    #[serde(skip_serializing_if = "Option::is_none")]
    auto_checkpoints_enabled: Option<bool>,
    checkpoint_archive_max_size_mb: Option<i64>,
    delete_checkpoint_archive_ids: Option<Vec<String>>,
    checkpoint_archive_directory: Option<String>,
    #[serde(skip_serializing)]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopExternalAgentConnectorActionRequest {
    client: String,
    project_path: Option<String>,
    config_path: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopBootstrapRequest {
    refresh_projects: Option<bool>,
    defer_agent_catalog: Option<bool>,
    include_continuations: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "lowercase")]
enum UpdateChannel {
    Stable,
    Pre,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopAppUpdateRequest {
    timeout_ms: Option<u64>,
    refresh: Option<bool>,
    channel: Option<UpdateChannel>,
}

impl DesktopAppUpdateRequest {
    fn path(&self) -> String {
        let mut path = "/api/app/update".to_string();
        match self.channel {
            Some(UpdateChannel::Stable) => path.push_str("?channel=stable"),
            Some(UpdateChannel::Pre) => path.push_str("?channel=pre"),
            None => {}
        }
        if self.refresh.unwrap_or(false) {
            path.push(if self.channel.is_some() { '&' } else { '?' });
            path.push_str("refresh=true");
        }
        path
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopOpenAppReleaseUrlRequest {
    release_url: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopTimeoutRequest {
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopProjectSelectionRequest {
    project_path: String,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopUnityReadinessRequest {
    project_path: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopWorkspaceDiffRequest {
    root: Option<String>,
    include_patch: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopUnityMcpRepairRequest {
    project_path: Option<String>,
    allow_unity_relaunch: Option<bool>,
    wait_seconds: Option<u64>,
    close_timeout_seconds: Option<u64>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopDoctorFixRequest {
    check_id: String,
    mode: Option<String>,
    project_path: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopDiagnosticsUpdateRequest {
    log_level: Option<String>,
    debug_logging: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopSupportBundleRequest {
    include_full_paths: Option<bool>,
    log_limit: Option<u64>,
    timeout_ms: Option<u64>,
}

pub(crate) fn support_bundle_body(request: &DesktopSupportBundleRequest) -> serde_json::Value {
    serde_json::json!({
        "includeFullPaths": request.include_full_paths.unwrap_or(false),
        "logLimit": request.log_limit.unwrap_or(200),
    })
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopProjectPrefsRequest {
    custom_paths: Option<Vec<String>>,
    custom_projects: Option<Vec<serde_json::Value>>,
    hidden_paths: Option<Vec<String>>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopRecycleProjectRequest {
    path: String,
    confirmation: String,
    #[serde(default)]
    unregister_only: bool,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopCreateUnityProjectRequest {
    name: String,
    parent_path: String,
    template_path: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    request_id: Option<String>,
    #[serde(skip_serializing)]
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopProjectIndexScanRequest {
    project_path: String,
    max_files: Option<u64>,
    timeout_ms: Option<u64>,
}

pub(crate) fn project_index_scan_body(
    request: &DesktopProjectIndexScanRequest,
) -> serde_json::Value {
    let mut body = serde_json::json!({
        "projectPath": request.project_path,
    });
    if let Some(max_files) = request.max_files {
        body["maxFiles"] = serde_json::Value::from(max_files);
    }
    body
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAdjustmentCheckpointsRequest {
    kind: Option<String>,
    project_root: Option<String>,
    avatar_path: Option<String>,
    include_deleted: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAdjustmentCheckpointBodyRequest {
    body: serde_json::Value,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAdjustmentCheckpointIdRequest {
    checkpoint_id: String,
    body: Option<serde_json::Value>,
    hard_delete: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopJsonBodyRequest {
    body: serde_json::Value,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopSessionHandoffActionRequest {
    handoff_id: String,
    action: String,
    body: Option<serde_json::Value>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopSessionHandoffConsumeRequest {
    chat_id: String,
    client_turn_id: String,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopIdJsonBodyRequest {
    id: String,
    body: serde_json::Value,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopMemoryReviewCandidateRequest {
    id: String,
    action: String,
    body: serde_json::Value,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct DesktopMemoryReviewQueryRequest {
    scope: Option<String>,
    project_root: Option<String>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopAgentListRequest {
    limit: Option<u64>,
    question_id: Option<String>,
    session_id: Option<String>,
    project_root: Option<String>,
    client_turn_id: Option<String>,
    chat_id: Option<String>,
    parent_chat_id: Option<String>,
    scope: Option<String>,
    include_events: Option<bool>,
    include_answered: Option<bool>,
    global_only: Option<bool>,
    active_only: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopChatListRequest {
    project_paths: Option<Vec<String>>,
    known_chat_digests: Option<std::collections::BTreeMap<String, String>>,
    catalog: Option<bool>,
    chat_id: Option<String>,
    chat_project_path: Option<String>,
    before: Option<String>,
    full: Option<bool>,
    owner: Option<bool>,
    owner_items: Option<Vec<String>>,
    context: Option<bool>,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopOptimizationProofsRequest {
    limit: Option<u64>,
    timeout_ms: Option<u64>,
}

#[tauri::command]
pub async fn desktop_runtime_snapshot(
    request: DesktopRuntimeSnapshotRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let mut query = Vec::new();
        if let Some(value) = request
            .session_id
            .as_deref()
            .filter(|value| !value.is_empty())
        {
            query.push(format!(
                "sessionId={}",
                percent_encode_query_component(value)
            ));
        }
        if let Some(value) = request
            .project_root
            .as_deref()
            .filter(|value| !value.is_empty())
        {
            query.push(format!(
                "projectRoot={}",
                percent_encode_query_component(value)
            ));
        }
        if request.include_patch.unwrap_or(false) {
            query.push("includePatch=true".to_string());
        }
        if request.global_only.unwrap_or(false) {
            query.push("globalOnly=true".to_string());
        }
        let suffix = if query.is_empty() {
            String::new()
        } else {
            format!("?{}", query.join("&"))
        };
        backend_json_request(
            "GET",
            format!("/api/app/runtime/snapshot{suffix}"),
            None,
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn update_api_config(
    request: DesktopProviderConfigRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let secret = request.api_key.clone().unwrap_or_default();
        let mut body = provider_config_body(
            request.provider,
            request.api_key,
            request.base_url,
            request.model,
            request.api_type,
            request
                .gateway
                .map(|gateway| serde_json::to_value(gateway).expect("gateway config serializes")),
        );
        if let serde_json::Value::Object(object) = &mut body {
            if let Some(thinking_level) = request.thinking_level {
                object.insert(
                    "thinking_level".to_string(),
                    serde_json::Value::String(thinking_level),
                );
            }
            if let Some(context_window) = request.context_window {
                object.insert(
                    "context_window".to_string(),
                    serde_json::Value::Number(context_window.into()),
                );
            }
        }
        sanitize_provider_result(
            backend_json_request(
                "POST",
                "/api/config".to_string(),
                Some(body),
                request.timeout_ms,
            ),
            &[secret.as_str()],
        )
    })
    .await
}

#[derive(Deserialize, Serialize)]
#[serde(tag = "action", rename_all = "lowercase", deny_unknown_fields)]
pub(crate) enum VertexAccountRequest {
    Import {
        #[serde(rename = "serviceAccountJson")]
        service_account_json: String,
    },
    Clear,
}

#[test]
fn vertex_account_ipc_preserves_import_and_requires_explicit_clear() {
    for body in [
        serde_json::json!({"action":"import", "serviceAccountJson":"{fixture}"}),
        serde_json::json!({"action":"clear"}),
    ] {
        let request: VertexAccountRequest = serde_json::from_value(body.clone()).unwrap();
        assert_eq!(serde_json::to_value(request).unwrap(), body);
    }
    assert!(serde_json::from_str::<VertexAccountRequest>(r#"{"action":"import"}"#).is_err());
    assert!(serde_json::from_str::<VertexAccountRequest>(r#"{}"#).is_err());
}

#[tauri::command]
pub async fn update_vertex_account(request: VertexAccountRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let body = serde_json::to_value(request).map_err(|_| "Invalid Vertex account request")?;
        backend_json_request(
            "POST",
            "/api/config/vertex-account".to_string(),
            Some(body),
            Some(30000),
        )
    })
    .await
}

#[tauri::command]
pub async fn update_vision_config(
    request: DesktopVisionConfigRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let secret = request.api_key.clone().unwrap_or_default();
        let mut body = provider_config_body(
            request.provider,
            request.api_key,
            request.base_url,
            request.model,
            request.api_type,
            request
                .gateway
                .map(|gateway| serde_json::to_value(gateway).expect("gateway config serializes")),
        );
        if let serde_json::Value::Object(object) = &mut body {
            object.insert(
                "enabled".to_string(),
                serde_json::Value::Bool(request.enabled),
            );
        }
        sanitize_provider_result(
            backend_json_request(
                "POST",
                "/api/config/vision".to_string(),
                Some(body),
                request.timeout_ms,
            ),
            &[secret.as_str()],
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_provider_models(
    request: DesktopProviderConfigRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let secret = request.api_key.clone().unwrap_or_default();
        sanitize_provider_result(
            backend_json_request(
                "POST",
                "/api/models".to_string(),
                Some(provider_config_body(
                    request.provider,
                    request.api_key,
                    request.base_url,
                    request.model,
                    request.api_type,
                    request
                        .gateway
                        .map(|gateway| serde_json::to_value(gateway).expect("gateway config serializes")),
                )),
                request.timeout_ms,
            ),
            &[secret.as_str()],
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_model_context_window(
    request: DesktopModelContextWindowRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("GET", request.path(), None, request.timeout_ms)
    })
    .await
}

#[tauri::command]
pub async fn update_model_context_window(
    request: DesktopModelContextWindowUpdateRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "PUT",
            MODEL_CONTEXT_WINDOW_PATH.to_string(),
            Some(serde_json::json!(request)),
            request.timeout_ms,
        )
    })
    .await
}

#[cfg(test)]
mod model_context_window_transport_tests {
    use super::{DesktopModelContextWindowRequest, DesktopModelContextWindowUpdateRequest};
    use serde_json::{from_value, json};

    #[test]
    fn model_context_window_keeps_exact_model_keys_in_query_and_body() {
        let request: DesktopModelContextWindowRequest = from_value(json!({
            "provider": "openrouter",
            "model": "vendor/model:free&tag",
            "timeoutMs": 10000,
        }))
        .unwrap();
        assert_eq!(
            request.path(),
            "/api/app/models/context-window?provider=openrouter&model=vendor%2Fmodel%3Afree%26tag",
        );
        assert_eq!(request.timeout_ms, Some(10000));

        for value in [json!("272.5k"), json!(null)] {
            let body = json!({ "provider": "openrouter", "model": "vendor/model:free&tag", "contextWindow": value });
            let mut ipc = body.clone();
            ipc["timeoutMs"] = json!(10000);
            let update: DesktopModelContextWindowUpdateRequest = from_value(ipc).unwrap();
            assert_eq!(update.timeout_ms, Some(10000));
            assert_eq!(json!(update), body);
        }
        assert!(from_value::<DesktopModelContextWindowUpdateRequest>(json!({
            "provider": "openrouter", "model": "vendor/model:free&tag"
        }))
        .is_err());
    }
}

#[tauri::command]
pub async fn test_provider_capability(
    request: DesktopProviderTestRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let secret = request.api_key.clone().unwrap_or_default();
        let mut body = provider_config_body(
            request.provider,
            request.api_key,
            request.base_url,
            request.model,
            request.api_type,
            request
                .gateway
                .map(|gateway| serde_json::to_value(gateway).expect("gateway config serializes")),
        );
        if let serde_json::Value::Object(object) = &mut body {
            object.insert(
                "thinking_level".to_string(),
                serde_json::Value::String(request.thinking_level.unwrap_or_default()),
            );
            object.insert(
                "capability".to_string(),
                serde_json::Value::String(request.capability),
            );
        }
        sanitize_provider_result(
            backend_json_request(
                "POST",
                "/api/app/provider/test".to_string(),
                Some(body),
                request.timeout_ms,
            ),
            &[secret.as_str()],
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_reasoning_variants(
    request: DesktopReasoningVariantsRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/provider/reasoning-variants".to_string(),
            Some(serde_json::json!({
            "provider": request.provider,
            "model": request.model,
            "api_type": request.api_type,
            })),
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn update_permission_mode(
    request: DesktopPermissionRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/permission".to_string(),
            Some(serde_json::json!({
                "execution_mode": request.execution_mode,
                "acknowledge_roslyn_risk": request.acknowledge_roslyn_risk,
            })),
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_advanced_settings(
    request: DesktopTimeoutRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/advanced-settings".to_string(),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

pub(crate) fn advanced_settings_update_body(
    developer_options_enabled: bool,
    background_goal_notifications_enabled: Option<bool>,
    developer_challenge_id: Option<String>,
) -> serde_json::Value {
    let mut body = serde_json::Map::from_iter([
        (
            "developerOptionsEnabled".to_string(),
            serde_json::Value::Bool(developer_options_enabled),
        ),
    ]);
    if let Some(enabled) = background_goal_notifications_enabled {
        body.insert(
            "backgroundGoalNotificationsEnabled".to_string(),
            serde_json::Value::Bool(enabled),
        );
    }
    if let Some(challenge_id) = developer_challenge_id {
        body.insert(
            "developerChallengeId".to_string(),
            serde_json::Value::String(challenge_id),
        );
    }
    serde_json::Value::Object(body)
}

#[tauri::command]
pub async fn update_advanced_settings(
    request: DesktopAdvancedSettingsUpdateRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/advanced-settings".to_string(),
            Some({
                let mut body = advanced_settings_update_body(
                    request.developer_options_enabled,
                    request.background_goal_notifications_enabled, request.developer_challenge_id,
                );
                if let Some(choice) = request.desktop_app_choice { body["desktopAppChoice"] = choice; }
                if let Some(app) = request.remove_desktop_app { body["removeDesktopApp"] = app.into(); }
                body
            }),
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn begin_developer_options_challenge(
    request: DesktopTimeoutRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/advanced-settings/developer-challenge".to_string(),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

pub(crate) fn developer_options_challenge_path(challenge_id: &str) -> Result<String, String> {
    if challenge_id.is_empty() || challenge_id.len() > 512 {
        return Err("Developer Options challenge is invalid.".to_string());
    }
    Ok(format!(
        "/api/app/advanced-settings/developer-challenge/{}",
        percent_encode_query_component(challenge_id)
    ))
}

#[tauri::command]
pub async fn cancel_developer_options_challenge(
    request: DesktopDeveloperOptionsChallengeRequest,
) -> Result<serde_json::Value, String> {
    let path = developer_options_challenge_path(&request.challenge_id)?;
    blocking_backend_json_request(move || {
        backend_json_request("DELETE", path, None, request.timeout_ms)
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn send_agent_message(
    request: DesktopAgentMessageRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        let mut payload = serde_json::json!({
            "agent_name": request.agent_name.unwrap_or_else(|| "desktop-agent".to_string()),
            "session_id": request.session_id,
            "chatId": request.chat_id,
            "clientTurnId": request.client_turn_id,
            "goalDeliveryId": request.goal_delivery_id,
            "message": request.message,
            "history": request.history.unwrap_or_default(),
            "compactionRecovery": request.compaction_recovery.unwrap_or_default(),
            "compactionRecoveryRefs": request.compaction_recovery_refs.unwrap_or_default(),
            "attachments": request.attachments.unwrap_or_default(),
            "projectPath": request.project_path,
            "projectType": request.project_type,
            "provider": request.provider,
            "providerLabel": request.provider_label,
            "model": request.model,
            "contextLimit": request.context_limit,
            "maxAgenticTurns": request.max_agentic_turns,
            "planMode": request.plan_mode,
            "agentMode": request.agent_mode,
            "thinkingLevel": request.thinking_level,
            "subAgentRoute": request.sub_agent_route,
            "computerUseVisualTheme": request.computer_use_visual_theme,
            "computerUseVisualAccent": request.computer_use_visual_accent,
            "followupQueueId": request.followup_queue_id,
            "followupLaneId": request.followup_lane_id,
        });
        if request.max_agentic_turns.is_none() {
            payload
                .as_object_mut()
                .expect("agent message payload is an object")
                .remove("maxAgenticTurns");
        }
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/agent/message".to_string(),
            Some(payload),
            request
                .timeout_ms
                .or(Some(DESKTOP_AGENT_MESSAGE_TIMEOUT_MS)),
        )
        .map(|mut turn| {
            sanitize_turn_display_text(&mut turn);
            turn
        })
    })
    .await
}

#[tauri::command]
pub async fn generate_chat_title(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/chat-title", request, 16_000)
    })
    .await
}

#[tauri::command]
pub async fn generate_chat_input_prediction(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/chat/input-prediction", request, 12_000)
    })
    .await
}

#[tauri::command]
pub async fn validate_chat_input_prediction_model(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/chat/input-prediction/validate".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(5_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn cancel_chat_input_prediction(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/chat/input-prediction/cancel", request, 2_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_provider_request_details(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/diagnostics/requests", request, 10_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_resource_image(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/resource-image", request, 10_000)
    })
    .await
}

#[cfg(test)]
mod agent_message_transport_tests {
    use super::DesktopAgentMessageRequest;

    fn request_with(field: serde_json::Value) -> DesktopAgentMessageRequest {
        serde_json::from_value(field).expect("desktop agent message should deserialize")
    }

    #[test]
    fn background_budget_accepts_frontend_camel_case_and_snake_case_alias() {
        let camel = request_with(serde_json::json!({
            "message": "continue the background goal",
            "maxAgenticTurns": 25
        }));
        let snake = request_with(serde_json::json!({
            "message": "continue the background goal",
            "max_agentic_turns": 31
        }));
        assert_eq!(camel.max_agentic_turns, Some(25));
        assert_eq!(snake.max_agentic_turns, Some(31));
    }

    #[test]
    fn foreground_request_keeps_background_budget_absent() {
        let request = request_with(serde_json::json!({"message": "inspect the project"}));
        assert_eq!(request.max_agentic_turns, None);
        assert!(!request.plan_mode);
    }

    #[test]
    fn queue_body_preserves_the_owner_separately_from_the_lane() {
        let request: super::DesktopAgentRunQueuedRequest = serde_json::from_value(serde_json::json!({
            "sessionId": "runtime", "chatId": "owner", "laneId": "followups",
            "clientTurnId": "new", "targetClientTurnId": "active",
            "attachments": [{"name": "fixture.txt"}], "timeoutMs": 30000
        })).unwrap();
        let body = serde_json::json!(request);
        assert_eq!(body["chatId"], "owner");
        assert_eq!(body["laneId"], "followups");
        assert_eq!(body["targetClientTurnId"], "active");
        assert_eq!(body["attachments"][0]["name"], "fixture.txt");
        assert!(body.get("timeoutMs").is_none());
    }

    #[test]
    fn recovery_archive_preserves_long_text_separately_from_history() {
        let text = format!("{}TAIL", "original fact ".repeat(2500));
        let archive = serde_json::json!({"sourceEntries": [{"role": "user", "text": text}]});
        let request = request_with(serde_json::json!({
            "message": "recall", "compactionRecovery": [archive.clone()], "compactionRecoveryRefs": [{"itemId": "compact-one"}]
        }));
        assert_eq!(request.compaction_recovery, Some(vec![archive]));
        assert_eq!(request.compaction_recovery_refs.unwrap()[0]["itemId"], "compact-one");
        assert!(request.history.is_none());
    }

    #[test]
    fn plan_mode_requires_explicit_boolean_selection() {
        let request =
            request_with(serde_json::json!({"message": "plan the change", "planMode": true}));
        assert!(request.plan_mode);
        let routed = request_with(serde_json::json!({
            "message": "inspect", "agentMode": "orchestrator", "thinkingLevel": "low", "subAgentRoute": {"thinkingLevel": "high"}
        }));
        assert_eq!(routed.agent_mode.as_deref(), Some("orchestrator"));
        assert_eq!(routed.thinking_level.as_deref(), Some("low"));
        assert_eq!(routed.sub_agent_route.unwrap(), serde_json::json!({"thinkingLevel": "high"}));
        let queued: super::DesktopAgentRunQueuedRequest = serde_json::from_value(serde_json::json!({
            "clientTurnId": "later", "agentMode": "orchestrator", "thinkingLevel": "low", "subAgentRoute": {"model": "worker"}
        })).unwrap();
        assert_eq!(queued.agent_mode.as_deref(), Some("orchestrator"));
        assert_eq!(queued.thinking_level.as_deref(), Some("low"));
        assert_eq!(queued.sub_agent_route.unwrap()["model"], "worker");
        assert!(serde_json::from_value::<DesktopAgentMessageRequest>(
            serde_json::json!({"message": "inspect", "planMode": "true"})
        )
        .is_err());
    }
}

#[tauri::command]
pub async fn request_agent_run_cancel(
    request: DesktopAgentRunCancelRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/agent/runs/cancel".to_string(),
            Some(serde_json::json!({
                "sessionId": request.session_id,
                "turnId": request.turn_id,
                "clientTurnId": request.client_turn_id,
                "reason": request.reason,
            })),
            request.timeout_ms.or(Some(30_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn record_agent_run_queued(
    request: DesktopAgentRunQueuedRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/agent/runs/queue".to_string(),
            Some(serde_json::json!(request)),
            request.timeout_ms.or(Some(30_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn list_agent_run_followups(
    request: DesktopAgentRunQueueListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let mut query = vec![format!("includeTerminal={}", request.include_terminal)];
        if let Some(session_id) = request.session_id.as_deref().map(str::trim).filter(|value| !value.is_empty()) {
            query.push(format!("sessionId={}", percent_encode_query_component(session_id)));
        }
        backend_json_request(
            "GET",
            format!("/api/app/agent/runs/queue?{}", query.join("&")),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn cancel_agent_run_followup(
    request: DesktopAgentRunQueueTransitionRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        let queue_id = percent_encode_query_component(request.queue_id.trim());
        if queue_id.is_empty() || request.queue_id.len() > 180 {
            return Err(BackendJsonErrorEnvelope::transport("Invalid Agent follow-up queue ID."));
        }
        backend_json_request_with_error_envelope(
            "POST",
            format!("/api/app/agent/runs/queue/{queue_id}/cancel"),
            Some(serde_json::json!({
                "sessionId": request.session_id,
                "claimToken": request.claim_token,
            })),
            request.timeout_ms.or(Some(30_000)),
        )
    })
    .await
}

pub(crate) fn normalized_approval_scope_body(
    expected_project_root: Option<&str>,
    global_only: Option<bool>,
) -> serde_json::Value {
    let expected_project_root = expected_project_root
        .map(str::trim)
        .filter(|value| !value.is_empty());
    // A request without an exact project root is a no-project/global action.
    // Never serialize it as project-scoped, even if a caller explicitly sends
    // `globalOnly: false`, because the backend cannot bind that action to the
    // project that owns the pending approval.
    let global_only = if expected_project_root.is_some() {
        global_only.unwrap_or(false)
    } else {
        true
    };
    serde_json::json!({
        "expectedProjectRoot": expected_project_root,
        "globalOnly": global_only,
    })
}

pub(crate) fn approval_scope_body(request: &DesktopApprovalScopeRequest) -> serde_json::Value {
    let mut body = normalized_approval_scope_body(
        request.expected_project_root.as_deref(),
        request.global_only,
    );
    if let Some(allow_future_category) = request.allow_future_category {
        body["allowFutureCategory"] = serde_json::Value::Bool(allow_future_category);
    }
    body
}

pub(crate) fn approval_revision_body(
    request: &DesktopApprovalRevisionRequest,
) -> serde_json::Value {
    let mut body = normalized_approval_scope_body(
        request.expected_project_root.as_deref(),
        request.global_only,
    );
    body["reason"] = serde_json::Value::String(request.reason.clone().unwrap_or_default());
    body["note"] = serde_json::Value::String(request.note.clone().unwrap_or_default());
    body
}

#[tauri::command]
pub async fn approve_agent_approval(
    request: DesktopApprovalScopeRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/approvals/{}/approve",
                percent_encode_query_component(&request.approval_id)
            ),
            Some(approval_scope_body(&request)),
            request.timeout_ms.or(Some(180_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn reject_agent_approval(
    request: DesktopApprovalScopeRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/approvals/{}/reject",
                percent_encode_query_component(&request.approval_id)
            ),
            Some(approval_scope_body(&request)),
            request.timeout_ms.or(Some(60_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn request_approval_revision(
    request: DesktopApprovalRevisionRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/approvals/{}/revision",
                percent_encode_query_component(&request.approval_id)
            ),
            Some(approval_revision_body(&request)),
            request.timeout_ms.or(Some(60_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_checkpoints(
    request: DesktopCheckpointsRequest,
) -> Result<serde_json::Value, String> {
    let mut query = Vec::new();
    if let Some(value) = request
        .project_root
        .as_deref()
        .filter(|value| !value.is_empty())
    {
        query.push(format!(
            "projectRoot={}",
            percent_encode_query_component(value)
        ));
    }
    let suffix = if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    };
    let timeout_ms = request.timeout_ms;
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/checkpoints{suffix}"),
            None,
            timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn preview_restore_checkpoint(
    request: DesktopCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/checkpoints/{}/preview{}",
                percent_encode_query_component(&request.checkpoint_id),
                if request.history { "?history=true" } else { "" }
            ),
            None,
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn request_restore_checkpoint(
    request: DesktopCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/checkpoints/{}/restore{}",
                percent_encode_query_component(&request.checkpoint_id),
                if request.history { "?history=true" } else { "" }
            ),
            None,
            request.timeout_ms.or(Some(180_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_interrupted_apply_recoveries(
    request: DesktopRecoveriesRequest,
) -> Result<serde_json::Value, String> {
    let mut query = Vec::new();
    if let Some(value) = request
        .project_root
        .as_deref()
        .filter(|value| !value.is_empty())
    {
        query.push(format!(
            "projectRoot={}",
            percent_encode_query_component(value)
        ));
    }
    if request.include_resolved.unwrap_or(false) {
        query.push("includeResolved=true".to_string());
    }
    let suffix = if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    };
    let timeout_ms = request.timeout_ms;
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/recoveries{suffix}"),
            None,
            timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn preview_interrupted_apply_recovery(
    request: DesktopRecoveryIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/recoveries/{}/preview",
                percent_encode_query_component(&request.recovery_id)
            ),
            None,
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn recheck_interrupted_apply_recovery(
    request: DesktopRecoveryIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/recoveries/{}/recheck",
                percent_encode_query_component(&request.recovery_id)
            ),
            None,
            request.timeout_ms.or(Some(60_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn request_restore_interrupted_apply_recovery(
    request: DesktopRecoveryIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/recoveries/{}/restore",
                percent_encode_query_component(&request.recovery_id)
            ),
            None,
            request.timeout_ms.or(Some(180_000)),
        )
    })
    .await
}

#[tauri::command]
pub async fn resolve_interrupted_apply_recovery(
    request: DesktopResolveRecoveryRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/recoveries/{}/resolve",
                percent_encode_query_component(&request.recovery_id)
            ),
            Some(serde_json::json!({
                "preview": request.preview.unwrap_or(false),
                "note": request.note,
            })),
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn export_interrupted_apply_incident_bundle(
    request: DesktopRecoveryIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/recoveries/{}/incident-bundle",
                percent_encode_query_component(&request.recovery_id)
            ),
            None,
            request.timeout_ms,
        )
    })
    .await
}

#[tauri::command]
pub async fn fetch_app_bootstrap(
    request: DesktopBootstrapRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/bootstrap{}", bootstrap_query(&request)),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_runtime_continuations() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(|| {
        backend_json_request("GET", "/api/app/runtime/continuations".to_string(), None, Some(30_000))
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn check_app_update(
    request: DesktopAppUpdateRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            request.path(),
            None,
            request.timeout_ms.or(Some(4_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

fn validate_app_release_url(raw: &str) -> Result<String, String> {
    const PREFIX: &str = "https://github.com/ayyitong888/VRCForge/releases/tag/v";
    let url = raw.trim();
    let version = url
        .strip_prefix(PREFIX)
        .ok_or_else(|| "Only official VRCForge GitHub release URLs can be opened.".to_string())?;
    semver::Version::parse(version)
        .map_err(|_| "The VRCForge release URL is invalid.".to_string())?;
    Ok(url.to_string())
}

#[tauri::command]
pub fn open_app_release_url(request: DesktopOpenAppReleaseUrlRequest) -> Result<(), String> {
    let release_url = validate_app_release_url(&request.release_url)?;
    open_validated_external_url(&release_url, "GitHub Releases")
}

fn is_codex_chat_url(url: &str) -> bool {
    let Some(id) = url.strip_prefix("codex://threads/") else {
        return false;
    };
    id.len() == 36
        && id.bytes().enumerate().all(|(index, byte)| match index {
            8 | 13 | 18 | 23 => byte == b'-',
            _ => byte.is_ascii_hexdigit(),
        })
}

#[tauri::command]
pub fn open_codex_chat_url(url: String) -> Result<(), String> {
    if !is_codex_chat_url(&url) {
        return Err("Only links to existing Codex chats can be opened.".to_string());
    }
    open_validated_external_url(&url, "Codex chat")
}

fn chat_web_link_url(raw: &str) -> Option<tauri::Url> {
    if raw.chars().any(char::is_control) {
        return None;
    }
    let url = tauri::Url::parse(raw).ok()?;
    match url.scheme() {
        "http" | "https" if url.host().is_some() => Some(url),
        "mailto" | "tel" if url.cannot_be_a_base() && !url.path().is_empty() => Some(url),
        _ => None,
    }
}

#[tauri::command]
pub fn open_chat_web_link(url: String) -> Result<(), String> {
    let url = chat_web_link_url(&url).ok_or("The chat link cannot be opened.")?;
    open_validated_external_url(url.as_str(), "the chat link")
}

// Callers must validate the complete URL first. The fixed platform opener receives only that URL;
// its short-lived dispatcher is owned by the invoking desktop session, while the browser remains user-owned.
pub(crate) fn open_validated_external_url(url: &str, target: &str) -> Result<(), String> {
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::Shell::ShellExecuteW;

        let wide_url = url
            .encode_utf16()
            .chain(std::iter::once(0))
            .collect::<Vec<_>>();
        let result = unsafe {
            ShellExecuteW(
                std::ptr::null_mut(),
                std::ptr::null(),
                wide_url.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                1,
            )
        };
        if result as isize <= 32 {
            return Err(format!("Unable to open {target} in the default browser."));
        }
        return Ok(());
    }

    #[cfg(not(windows))]
    {
        let opener = if cfg!(target_os = "macos") {
            "open"
        } else {
            "xdg-open"
        };
        Command::new(opener)
            .arg(url)
            .spawn()
            .map_err(|error| format!("Unable to open {target}: {error}"))?;
        Ok(())
    }
}

pub(crate) fn bootstrap_query(request: &DesktopBootstrapRequest) -> String {
    let mut query = Vec::new();
    if request.refresh_projects.unwrap_or(false) {
        query.push("refreshProjects=true");
    }
    if request.defer_agent_catalog.unwrap_or(false) {
        query.push("deferAgentCatalog=true");
    }
    if request.include_continuations == Some(false) {
        query.push("includeContinuations=false");
    }
    if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    }
}

#[cfg(test)]
mod bootstrap_transport_tests {
    use super::{
        bootstrap_query, chat_web_link_url, is_codex_chat_url, validate_app_release_url,
        DesktopAppUpdateRequest, DesktopBootstrapRequest,
    };

    #[test]
    fn deferred_catalog_deserializes_and_reaches_the_backend_query() {
        let request: DesktopBootstrapRequest = serde_json::from_value(serde_json::json!({
            "refreshProjects": true,
            "deferAgentCatalog": true,
            "includeContinuations": false,
            "timeoutMs": 30000
        }))
        .expect("bootstrap request should deserialize");

        assert_eq!(
            bootstrap_query(&request),
            "?refreshProjects=true&deferAgentCatalog=true&includeContinuations=false"
        );
    }

    #[test]
    fn app_update_transport_accepts_no_mode_or_url() {
        let request: DesktopAppUpdateRequest = serde_json::from_value(serde_json::json!({
            "timeoutMs": 4000,
            "refresh": true
        }))
        .expect("startup update request should deserialize");
        assert_eq!(request.timeout_ms, Some(4000));
        assert_eq!(request.path(), "/api/app/update?refresh=true");
        assert!(
            serde_json::from_value::<DesktopAppUpdateRequest>(serde_json::json!({
                "mode": "manual"
            }))
            .is_err()
        );
    }

    #[test]
    fn app_update_only_accepts_known_channels() {
        for channel in ["stable", "pre", "pre&refresh=true", "other"] {
            let request = serde_json::from_value::<DesktopAppUpdateRequest>(serde_json::json!({
                "channel": channel, "refresh": true
            }));
            if matches!(channel, "stable" | "pre") {
                assert_eq!(request.unwrap().path(), format!("/api/app/update?channel={channel}&refresh=true"));
            } else {
                assert!(request.is_err());
            }
        }
    }

    #[test]
    fn app_release_url_only_accepts_the_official_tag_page() {
        let expected = "https://github.com/ayyitong888/VRCForge/releases/tag/v1.7.3";
        assert_eq!(validate_app_release_url(expected), Ok(expected.to_string()));
        let nightly = "https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.0-next.1";
        assert_eq!(validate_app_release_url(nightly), Ok(nightly.to_string()));
        let rc = "https://github.com/ayyitong888/VRCForge/releases/tag/v2.0.0-rc.2+build.3";
        assert_eq!(validate_app_release_url(rc), Ok(rc.to_string()));
        assert!(validate_app_release_url(&format!("{nightly}?url=invalid")).is_err());
        assert!(validate_app_release_url(&format!("{expected}-next.01")).is_err());
        assert!(validate_app_release_url("https://attacker.invalid/v1.7.3").is_err());
        assert!(validate_app_release_url(
            "https://github.com/ayyitong888/VRCForge/releases/tag/v1.7.3/extra"
        )
        .is_err());
        assert!(validate_app_release_url(
            "https://github.com/ayyitong888/VRCForge/releases/tag/v1.12.0-next.1/extra"
        )
        .is_err());
    }

    #[test]
    fn codex_chat_url_only_accepts_a_canonical_thread_uuid() {
        let valid = "codex://threads/019f052c-5b66-7ad3-829b-825371654321";
        assert!(is_codex_chat_url(valid));
        for suffix in ["?prompt=hello", "#open", "/extra", "\n"] {
            assert!(!is_codex_chat_url(&format!("{valid}{suffix}")));
        }
        for invalid in [
            "codex://threads/new",
            "codex://automations",
            "codex://threads/019f052c-5b66-7ad3-829b-82537165432z",
            "vrcforge://chat/019f052c-5b66-7ad3-829b-825371654321",
        ] {
            assert!(!is_codex_chat_url(invalid));
        }
    }

    #[test]
    fn desktop_deep_link_queries_keep_encoded_unicode_and_delimiters() {
        let cases = [
            (
                "vrcforge://chat/chat%20id?msg=%E6%B6%88%E6%81%AF%20%E4%B8%80%26k%3Dv",
                "chat",
                "chat%20id",
                "msg",
                "消息 一&k=v",
            ),
            (
                "vrcforge://new?project=C%3A%5CProgram%20Files%5CAvatar&prompt=%E8%AF%B7%20%E6%AF%94%E8%BE%83%20A%26B&from=parent-chat",
                "new",
                "",
                "prompt",
                "请 比较 A&B",
            ),
            (
                "vrcforge://fork/parent-chat?at=%E5%8E%86%E5%8F%B2%20%E6%B6%88%E6%81%AF%26%E4%B8%80",
                "fork",
                "parent-chat",
                "at",
                "历史 消息&一",
            ),
        ];

        for (raw, expected_host, expected_path, key, expected_value) in cases {
            let url = tauri::Url::parse(raw).expect("registered deep link parses");
            assert_eq!(url.scheme(), "vrcforge");
            assert_eq!(url.host_str(), Some(expected_host));
            assert_eq!(url.path().trim_start_matches('/'), expected_path);
            assert_eq!(
                url.query_pairs().find(|(name, _)| name == key).map(|(_, value)| value.into_owned()),
                Some(expected_value.to_string()),
            );
        }

        let raw_space = tauri::Url::parse("vrcforge://new?prompt=two words")
            .expect("URL parser safely escapes query whitespace");
        assert_eq!(
            raw_space.query_pairs().find(|(name, _)| name == "prompt").unwrap().1,
            "two words",
        );
    }

    #[test]
    fn deep_link_registration_quotes_the_executable_and_entire_uri_argument() {
        let installer = include_str!("../../installer/VRCForge_DeepLink.nsh");
        assert!(installer.lines().any(|line| {
            line.trim()
                == r#"!define VRCFORGE_DEEP_LINK_COMMAND "$\"$INSTDIR\VRCForge.exe$\" $\"%1$\"""#
        }));
    }

    #[test]
    fn chat_web_links_accept_only_web_and_explicit_contact_protocols() {
        for url in [
            "https://example.com/docs?q=1#section",
            "http://example.com/",
            "mailto:reader@example.com",
            "tel:+1234567890",
        ] {
            assert_eq!(chat_web_link_url(url).unwrap().as_str(), url);
        }
        for invalid in [
            "/docs",
            "file:///C:/document.pdf",
            "about:blank",
            "vrcforge://chat/fixture",
            "mailto:",
            "https://example.com/\n",
        ] {
            assert!(chat_web_link_url(invalid).is_none(), "{invalid}");
        }
    }
}

#[tauri::command]
pub async fn fetch_app_health(request: DesktopTimeoutRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("GET", "/api/health".to_string(), None, request.timeout_ms)
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn refresh_projects(request: DesktopTimeoutRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/projects/refresh".to_string(),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn select_unity_project(
    request: DesktopProjectSelectionRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/state".to_string(),
            Some(serde_json::json!({"projectPath": request.project_path})),
            request.timeout_ms.or(Some(20_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn refresh_unity_readiness(
    request: DesktopUnityReadinessRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/unity/readiness/refresh".to_string(),
            request.project_path.map(|path| serde_json::json!({"projectPath": path})),
            request.timeout_ms.or(Some(20_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_workspace_diff(
    request: DesktopWorkspaceDiffRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let mut query = Vec::new();
        if let Some(value) = request.root.as_deref().filter(|value| !value.is_empty()) {
            query.push(format!("root={}", percent_encode_query_component(value)));
        }
        if request.include_patch.unwrap_or(false) {
            query.push("includePatch=true".to_string());
        }
        let suffix = if query.is_empty() {
            String::new()
        } else {
            format!("?{}", query.join("&"))
        };
        backend_json_request(
            "GET",
            format!("/api/app/workspace/diff{suffix}"),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_doctor(request: DesktopUnityReadinessRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let suffix = request.project_path.as_deref().map_or_else(String::new, |project_path| {
            format!("?projectPath={}", percent_encode_query_component(project_path))
        });
        backend_json_request(
            "GET",
            format!("/api/app/doctor{suffix}"),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fix_doctor_check(
    request: DesktopDoctorFixRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let check_id = request.check_id.trim();
        if check_id.is_empty() || check_id.len() > 160 {
            return Err("Doctor check id is invalid.".to_string());
        }
        backend_json_request(
            "POST",
            format!(
                "/api/app/doctor/fix/{}",
                percent_encode_query_component(check_id)
            ),
            Some(serde_json::json!({
                "mode": request.mode.as_deref().unwrap_or("safe"),
                "projectPath": request.project_path,
            })),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn repair_unity_mcp_bridge(
    request: DesktopUnityMcpRepairRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/doctor/unity-mcp/repair".to_string(),
            Some(serde_json::json!({
                "projectPath": request.project_path,
                "allowUnityRelaunch": request.allow_unity_relaunch,
                "waitSeconds": request.wait_seconds,
                "closeTimeoutSeconds": request.close_timeout_seconds,
            })),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_diagnostics(
    request: DesktopTimeoutRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/diagnostics".to_string(),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

pub(crate) fn diagnostics_update_body(
    log_level: Option<String>,
    debug_logging: Option<bool>,
) -> serde_json::Value {
    let mut body = serde_json::Map::new();
    if let Some(log_level) = log_level {
        body.insert("logLevel".to_string(), serde_json::Value::String(log_level));
    }
    if let Some(debug_logging) = debug_logging {
        body.insert(
            "debugLogging".to_string(),
            serde_json::Value::Bool(debug_logging),
        );
    }
    serde_json::Value::Object(body)
}

#[tauri::command]
pub async fn update_diagnostics(
    request: DesktopDiagnosticsUpdateRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/diagnostics".to_string(),
            Some(diagnostics_update_body(
                request.log_level,
                request.debug_logging,
            )),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn export_support_bundle(
    request: DesktopSupportBundleRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/support-bundle".to_string(),
            Some(support_bundle_body(&request)),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_project_prefs(
    request: DesktopTimeoutRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/projects/prefs".to_string(),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn save_project_prefs(
    request: DesktopProjectPrefsRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/projects/prefs".to_string(),
            Some(serde_json::json!({
                "customPaths": request.custom_paths.unwrap_or_default(),
                "customProjects": request.custom_projects.unwrap_or_default(),
                "hiddenPaths": request.hidden_paths.unwrap_or_default(),
            })),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_project_create_options(
    request: DesktopTimeoutRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/projects/create-options".to_string(),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_unity_project(
    request: DesktopCreateUnityProjectRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/projects/create".to_string(),
            Some(serde_json::json!(request)),
            request.timeout_ms.or(Some(300_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn register_unity_project_managers(
    request: DesktopProjectSelectionRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/projects/register-managers".to_string(),
            Some(serde_json::json!({ "projectPath": request.project_path })),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn recycle_project(
    request: DesktopRecycleProjectRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/projects/recycle".to_string(),
            Some(serde_json::json!({
                "path": request.path,
                "confirmation": request.confirmation,
                "unregisterOnly": request.unregister_only,
            })),
            Some(120_000),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn scan_project_index(
    request: DesktopProjectIndexScanRequest,
) -> Result<serde_json::Value, String> {
    let body = project_index_scan_body(&request);
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/project-index/scan".to_string(),
            Some(body),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[cfg(test)]
mod project_index_transport_tests {
    use super::{project_index_scan_body, DesktopProjectIndexScanRequest};

    #[test]
    fn package_progress_create_forwards_optional_request_id_without_transport_timeout() {
        let base = serde_json::json!({"name":"Demo","parentPath":"parent","templatePath":"template"});
        for id in [None, Some("create-123")] {
            let mut expected = base.clone();
            if let Some(id) = id {
                expected["requestId"] = id.into();
            }
            let mut input = expected.clone();
            input["timeoutMs"] = 5000.into();
            let request: super::DesktopCreateUnityProjectRequest = serde_json::from_value(input).unwrap();
            assert_eq!(request.timeout_ms, Some(5000));
            assert_eq!(serde_json::json!(request), expected);
        }
    }

    #[test]
    fn omitted_max_files_stays_omitted_for_the_backend_default() {
        let request: DesktopProjectIndexScanRequest = serde_json::from_value(serde_json::json!({
            "projectPath": "D:\\Projects\\Avatar"
        }))
        .expect("project index request should deserialize");
        let body = project_index_scan_body(&request);
        assert_eq!(body["projectPath"], "D:\\Projects\\Avatar");
        assert!(body.get("maxFiles").is_none());
    }

    #[test]
    fn explicit_max_files_is_forwarded_as_an_integer() {
        let request: DesktopProjectIndexScanRequest = serde_json::from_value(serde_json::json!({
            "projectPath": "D:\\Projects\\Avatar",
            "maxFiles": 250000
        }))
        .expect("project index request should deserialize");
        let body = project_index_scan_body(&request);
        assert_eq!(body["maxFiles"], 250000);
    }
}

#[tauri::command]
pub async fn fetch_adjustment_checkpoints(
    request: DesktopAdjustmentCheckpointsRequest,
) -> Result<serde_json::Value, String> {
    let mut query = Vec::new();
    if let Some(value) = request.kind.as_deref().filter(|value| !value.is_empty()) {
        query.push(format!("kind={}", percent_encode_query_component(value)));
    }
    if let Some(value) = request
        .project_root
        .as_deref()
        .filter(|value| !value.is_empty())
    {
        query.push(format!(
            "projectRoot={}",
            percent_encode_query_component(value)
        ));
    }
    if let Some(value) = request
        .avatar_path
        .as_deref()
        .filter(|value| !value.is_empty())
    {
        query.push(format!(
            "avatarPath={}",
            percent_encode_query_component(value)
        ));
    }
    if request.include_deleted.unwrap_or(false) {
        query.push("includeDeleted=true".to_string());
    }
    let suffix = if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    };
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/adjustment-checkpoints{suffix}"),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/adjustment-checkpoints".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn update_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "PUT",
            format!(
                "/api/app/adjustment-checkpoints/{}",
                percent_encode_query_component(&request.checkpoint_id)
            ),
            Some(request.body.unwrap_or_else(|| serde_json::json!({}))),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn delete_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let suffix = if request.hard_delete.unwrap_or(false) {
            "?hardDelete=true"
        } else {
            ""
        };
        backend_json_request(
            "DELETE",
            format!(
                "/api/app/adjustment-checkpoints/{}{suffix}",
                percent_encode_query_component(&request.checkpoint_id)
            ),
            None,
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn overwrite_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/adjustment-checkpoints/{}/overwrite",
                percent_encode_query_component(&request.checkpoint_id)
            ),
            Some(request.body.unwrap_or_else(|| serde_json::json!({}))),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn select_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/adjustment-checkpoints/{}/select",
                percent_encode_query_component(&request.checkpoint_id)
            ),
            Some(request.body.unwrap_or_else(|| serde_json::json!({}))),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn apply_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/adjustment-checkpoints/{}/apply",
                percent_encode_query_component(&request.checkpoint_id)
            ),
            None,
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn preview_adjustment_checkpoint(
    request: DesktopAdjustmentCheckpointIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/adjustment-checkpoints/{}/preview",
                percent_encode_query_component(&request.checkpoint_id)
            ),
            None,
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

pub(crate) fn post_json_body_command(
    path: &str,
    request: DesktopJsonBodyRequest,
    default_timeout_ms: u64,
) -> Result<serde_json::Value, String> {
    json_body_command("POST", path, request, default_timeout_ms)
}

pub(crate) fn json_body_command(
    method: &str,
    path: &str,
    request: DesktopJsonBodyRequest,
    default_timeout_ms: u64,
) -> Result<serde_json::Value, String> {
    backend_json_request(
        method,
        path.to_string(),
        Some(request.body),
        request.timeout_ms.or(Some(default_timeout_ms)),
    )
    .map(sanitize_webview_response)
}

pub(crate) fn append_query_param(query: &mut Vec<String>, key: &str, value: &Option<String>) {
    if let Some(value) = value.as_deref().filter(|value| !value.is_empty()) {
        query.push(format!("{key}={}", percent_encode_query_component(value)));
    }
}

pub(crate) fn agent_list_query(request: &DesktopAgentListRequest) -> String {
    let mut query = Vec::new();
    append_query_param(&mut query, "questionId", &request.question_id);
    if let Some(value) = request.limit {
        query.push(format!("limit={value}"));
    }
    append_query_param(&mut query, "sessionId", &request.session_id);
    append_query_param(&mut query, "projectRoot", &request.project_root);
    append_query_param(&mut query, "clientTurnId", &request.client_turn_id);
    append_query_param(&mut query, "chatId", &request.chat_id);
    append_query_param(&mut query, "parentChatId", &request.parent_chat_id);
    append_query_param(&mut query, "scope", &request.scope);
    if request.include_events.unwrap_or(false) {
        query.push("includeEvents=true".to_string());
    }
    if request.include_answered.unwrap_or(false) {
        query.push("includeAnswered=true".to_string());
    }
    if request.global_only.unwrap_or(false) {
        query.push("globalOnly=1".to_string());
    }
    if request.active_only.unwrap_or(false) {
        query.push("activeOnly=true".to_string());
    }
    if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    }
}

#[cfg(test)]
mod agent_list_transport_tests {
    use super::{agent_list_query, DesktopAgentListRequest};

    #[test]
    fn parent_chat_scope_reaches_the_backend_query() {
        let request: DesktopAgentListRequest = serde_json::from_value(serde_json::json!({
            "parentChatId": "chat-a:b", "includeEvents": true
        })).unwrap();
        assert_eq!(agent_list_query(&request), "?parentChatId=chat-a%3Ab&includeEvents=true");
    }

    #[test]
    fn answered_questions_flag_reaches_the_backend_without_changing_default() {
        for (value, expected) in [
            (true, "?sessionId=question-session&includeAnswered=true"),
            (false, "?sessionId=question-session"),
        ] {
            let request: DesktopAgentListRequest = serde_json::from_value(serde_json::json!({
                "sessionId": "question-session", "includeAnswered": value
            }))
            .unwrap();
            assert_eq!(agent_list_query(&request), expected);
        }
        let request: DesktopAgentListRequest =
            serde_json::from_value(serde_json::json!({"sessionId": "question-session"})).unwrap();
        assert_eq!(agent_list_query(&request), "?sessionId=question-session");
    }

    #[test]
    fn active_only_deserializes_and_reaches_the_backend_query() {
        let request: DesktopAgentListRequest = serde_json::from_value(serde_json::json!({
            "limit": 8,
            "activeOnly": true,
            "timeoutMs": 30000
        }))
        .expect("active-only desktop action request should deserialize");

        assert_eq!(agent_list_query(&request), "?limit=8&activeOnly=true");
    }

}

pub(crate) fn memory_review_query(request: &DesktopMemoryReviewQueryRequest) -> String {
    let mut query = Vec::new();
    append_query_param(&mut query, "scope", &request.scope);
    append_query_param(&mut query, "projectRoot", &request.project_root);
    if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    }
}

pub(crate) fn memory_review_candidate_path(id: &str, action: &str) -> Result<String, String> {
    let id = id.trim();
    if id.is_empty() || id.len() > 512 || matches!(id, "." | "..") {
        return Err("Invalid Memory Review candidate ID.".to_string());
    }
    let action = action.trim().to_ascii_lowercase();
    if !matches!(
        action.as_str(),
        "accept" | "reject" | "defer" | "erase" | "undo" | "read" | "confirm_global"
    ) {
        return Err("Unsupported Memory Review candidate action.".to_string());
    }
    Ok(format!(
        "/api/app/agent/memory/review/candidates/{}/{}",
        percent_encode_query_component(id),
        action
    ))
}

pub(crate) fn bounded_memory_review_run_timeout(timeout_ms: Option<u64>) -> u64 {
    // Three bounded provider attempts can each consume five minutes, with
    // policy backoff between attempts. Keep the desktop transport alive
    // longer than that server-side bound so a late durable commit is never
    // reported to the user as a client timeout.
    timeout_ms.unwrap_or(1_200_000).clamp(1_000, 1_200_000)
}

#[tauri::command]
pub async fn fetch_avatars(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/avatars", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_optimization_plan(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/optimization/plan", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn request_optimization_apply(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/optimization/apply-request", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn plan_outfit_import(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/outfit-imports/plan", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn request_outfit_import(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/outfit-imports/request", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn request_package_install(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/package-install/request", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn plan_avatar_encryption(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/avatar-encryption/plan", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn request_avatar_encryption_apply(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/avatar-encryption/apply-request", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_skill_packages() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("GET", "/api/app/skill-packages".to_string(), None, None)
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_official_skill_signing_key() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/skill-packages/official-key".to_string(),
            None,
            Some(10_000),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn export_official_skill_signing_key(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command(
            "/api/app/skill-packages/official-key/export",
            request,
            60_000,
        )
    })
    .await
}

#[tauri::command]
pub async fn import_official_skill_signing_key(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command(
            "/api/app/skill-packages/official-key/import",
            request,
            60_000,
        )
    })
    .await
}

#[tauri::command]
pub async fn preflight_skill_package(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/preflight", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn import_skill_package(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/import", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn set_skill_package_safe_mode(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/safe-mode", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn trust_skill_package_signer(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/trust-signer", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn revoke_skill_package_signer(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/revoke-signer", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn block_skill_package(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/block-package", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn export_skill_package(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skill-packages/export", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn set_skill_package_enabled(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "PUT",
            format!(
                "/api/app/skill-packages/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn uninstall_skill_package(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "DELETE",
            format!(
                "/api/app/skill-packages/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn request_unity_tool_install(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/skill-packages/{}/unity-tools/install",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn preview_support_feedback(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/support-feedback/preview".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_support_feedback_response)
    })
    .await
}

#[tauri::command]
pub async fn preview_support_bundle(
    request: DesktopTimeoutRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/support-feedback/bundle-preview".to_string(),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_support_feedback_response)
    })
    .await
}

#[tauri::command]
pub fn open_support_feedback_url() -> Result<(), String> {
    const URL: &str = "https://github.com/ayyitong888/VRCForge/issues/new?template=bug_report.yml";
    #[cfg(windows)]
    {
        use windows_sys::Win32::UI::Shell::ShellExecuteW;
        let wide_url = URL
            .encode_utf16()
            .chain(std::iter::once(0))
            .collect::<Vec<_>>();
        let result = unsafe {
            ShellExecuteW(
                std::ptr::null_mut(),
                std::ptr::null(),
                wide_url.as_ptr(),
                std::ptr::null(),
                std::ptr::null(),
                1,
            )
        };
        if result as isize <= 32 {
            return Err("Unable to open the VRCForge feedback page.".to_string());
        }
        return Ok(());
    }
    #[cfg(not(windows))]
    {
        let opener = if cfg!(target_os = "macos") {
            "open"
        } else {
            "xdg-open"
        };
        Command::new(opener)
            .arg(URL)
            .spawn()
            .map(|_| ())
            .map_err(|_| "Unable to open the VRCForge feedback page.".to_string())
    }
}

#[tauri::command]
pub async fn preview_path_to_skill(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/path-to-skill/preview", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn write_path_to_skill(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/path-to-skill/write", request, 120_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_skills() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("GET", "/api/app/skills".to_string(), None, None)
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn check_skills() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("GET", "/api/app/skills/check".to_string(), None, None)
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_skill(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/skills", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn update_skill(request: DesktopIdJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "PUT",
            format!(
                "/api/app/skills/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn delete_skill(request: DesktopIdJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "DELETE",
            format!(
                "/api/app/skills/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_sub_agents(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/sub-agents{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_sub_agent(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/sub-agents", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_sub_agent(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!(
                "/api/app/sub-agents/{}",
                percent_encode_query_component(&request.id)
            ),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn cancel_sub_agent(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/sub-agents/{}/cancel",
                percent_encode_query_component(&request.id)
            ),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn retry_sub_agent(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/sub-agents/{}/retry",
                percent_encode_query_component(&request.id)
            ),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn resume_sub_agent(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/sub-agents/{}/resume",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn merge_sub_agent(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/sub-agents/{}/merge",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn acknowledge_sub_agent_handoff(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/sub-agents/{}/handoff-ack",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_runs(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    #[cfg(windows)]
    crate::approval_notification_windows::record_background_notification_stage("runs_requested", None);
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/runs{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(|value| {
            #[cfg(windows)]
            crate::approval_notification_windows::record_background_notification_stage("runs_returned", None);
            sanitize_webview_response(value)
        })
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_run_timeline(
    request: DesktopAgentRunTimelineRequest,
) -> Result<serde_json::Value, String> {
    let path = agent_run_timeline_path(&request)?;
    // Request-owned blocking read through the existing authenticated backend.
    // This does not start/recover a turn or create a background process.
    blocking_backend_json_request(move || {
        backend_json_request("GET", path, None, request.timeout_ms.or(Some(10_000)))
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_chat_tool_detail(request: serde_json::Value) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("POST", "/api/app/agent/tool-detail".into(), Some(request), Some(30_000))
            .map(sanitize_webview_response)
    }).await
}

#[tauri::command]
pub async fn fetch_agent_run_detail(
    request: DesktopAgentRunDetailRequest,
) -> Result<serde_json::Value, String> {
    let path = agent_run_detail_path(&request)?;
    blocking_backend_json_request(move || {
        backend_json_request("GET", path, None, request.timeout_ms.or(Some(10_000)))
            .map(sanitize_webview_response)
    })
    .await
}

fn agent_run_detail_path(request: &DesktopAgentRunDetailRequest) -> Result<String, String> {
    if request.session_id.trim().is_empty() || request.client_turn_id.trim().is_empty()
        || request.turn_id.as_deref().unwrap_or("").trim().is_empty()
            && request.run_id.as_deref().unwrap_or("").trim().is_empty() {
        return Err("sessionId, clientTurnId and turnId or runId are required.".to_string());
    }
    let mut path = format!(
        "/api/app/agent/runs/detail?sessionId={}&clientTurnId={}",
        percent_encode_query_component(&request.session_id),
        percent_encode_query_component(&request.client_turn_id),
    );
    if let Some(turn_id) = request.turn_id.as_deref().filter(|value| !value.trim().is_empty()) {
        path.push_str(&format!("&turnId={}", percent_encode_query_component(turn_id)));
    }
    if let Some(run_id) = request.run_id.as_deref().filter(|value| !value.trim().is_empty()) {
        path.push_str(&format!("&runId={}", percent_encode_query_component(run_id)));
    }
    Ok(path)
}

fn agent_run_timeline_path(request: &DesktopAgentRunTimelineRequest) -> Result<String, String> {
    let archived = request.chat_id.is_some() && request.item_id.is_some();
    if !archived && (request.session_id.trim().is_empty() || request.client_turn_id.trim().is_empty()) {
        return Err("sessionId and clientTurnId are required.".to_string());
    }
    let mut path = format!(
        "/api/app/agent/runs/timeline?sessionId={}&clientTurnId={}&afterSequence={}&limit={}",
        percent_encode_query_component(&request.session_id),
        percent_encode_query_component(&request.client_turn_id),
        request.after_sequence.unwrap_or(0),
        request.limit.unwrap_or(200).clamp(1, 200),
    );
    if let Some(turn) = &request.turn_id {
        path.push_str(&format!("&turnId={}", percent_encode_query_component(turn)));
    }
    if archived {
        for (key, value) in [("chatId", &request.chat_id), ("itemId", &request.item_id), ("projectPath", &request.project_path)] {
            if let Some(value) = value {
                path.push_str(&format!("&{key}={}", percent_encode_query_component(value)));
            }
        }
    }
    Ok(path)
}

#[cfg(test)]
mod agent_run_timeline_tests {
    use super::{agent_run_timeline_path, DesktopAgentRunTimelineRequest};

    #[test]
    fn exact_public_timeline_read_encodes_identity_and_bounds_page() {
        let request = DesktopAgentRunTimelineRequest {
            session_id: "s/a?b".into(), client_turn_id: "c&other=1".into(),
            turn_id: None, chat_id: None, item_id: None, project_path: None,
            after_sequence: Some(200), limit: Some(5000), timeout_ms: None,
        };
        assert_eq!(agent_run_timeline_path(&request).unwrap(),
            "/api/app/agent/runs/timeline?sessionId=s%2Fa%3Fb&clientTurnId=c%26other%3D1&afterSequence=200&limit=200");
        let empty = DesktopAgentRunTimelineRequest { session_id: " ".into(), ..request };
        assert!(agent_run_timeline_path(&empty).is_err());
    }
}

#[cfg(test)]
mod agent_run_detail_tests {
    use super::{agent_run_detail_path, DesktopAgentRunDetailRequest};

    #[test]
    fn exact_detail_read_requires_identity_and_encodes_turn() {
        let request = DesktopAgentRunDetailRequest {
            session_id: "s/a".into(), client_turn_id: "c".into(), turn_id: Some("t?1".into()),
            run_id: None, timeout_ms: None,
        };
        assert_eq!(agent_run_detail_path(&request).unwrap(),
            "/api/app/agent/runs/detail?sessionId=s%2Fa&clientTurnId=c&turnId=t%3F1");
        let invalid = DesktopAgentRunDetailRequest { turn_id: None, ..request };
        assert!(agent_run_detail_path(&invalid).is_err());
    }
}

#[tauri::command]
pub async fn fetch_agent_turn_response(
    request: DesktopAgentTurnResponseRequest,
) -> Result<serde_json::Value, String> {
    #[cfg(windows)]
    crate::approval_notification_windows::record_background_notification_stage("receipt_requested", None);
    let path = agent_turn_response_path(&request.session_id, &request.client_turn_id)?;
    // Same authenticated loopback backend and request-owned blocking lifetime
    // as the other typed reads; this never starts or retries an Agent turn.
    // The Gateway returns the same public response as send_agent_message.
    blocking_backend_json_request(move || {
        backend_json_request("GET", path, None, request.timeout_ms.or(Some(10_000))).map(|mut value| {
            #[cfg(windows)]
            crate::approval_notification_windows::record_background_notification_stage("receipt_returned", None);
            if let Some(turn) = value.get_mut("response") {
                sanitize_turn_display_text(turn);
            }
            value
        })
    })
    .await
}

fn agent_turn_response_path(session_id: &str, client_turn_id: &str) -> Result<String, String> {
    if session_id.trim().is_empty() || client_turn_id.trim().is_empty() {
        return Err("sessionId and clientTurnId are required.".to_string());
    }
    Ok(format!(
        "/api/app/agent/session/{}?clientTurnId={}",
        percent_encode_query_component(session_id),
        percent_encode_query_component(client_turn_id),
    ))
}

#[cfg(test)]
mod agent_turn_response_tests {
    use super::agent_turn_response_path;

    #[test]
    fn exact_turn_response_read_requires_both_identities() {
        assert!(agent_turn_response_path("", "turn").is_err());
        assert!(agent_turn_response_path("session", " ").is_err());
    }

    #[test]
    fn exact_turn_response_read_encodes_identity_without_changing_route() {
        assert_eq!(
            agent_turn_response_path("session/a?b", "turn:1&other=2").unwrap(),
            "/api/app/agent/session/session%2Fa%3Fb?clientTurnId=turn%3A1%26other%3D2"
        );
    }
}

#[tauri::command]
pub async fn fetch_agent_approvals(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/approvals{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_desktop_actions(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!(
                "/api/app/agent/desktop-actions{}",
                agent_list_query(&request)
            ),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn request_agent_desktop_action(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/desktop-actions", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn cancel_agent_desktop_action(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/desktop-actions/{}/cancel",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_goals(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/goals{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_agent_goal(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/goals", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn update_agent_goal(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/goals/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_due_agent_goals(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/goals/due{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn wake_agent_goal(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/goals/{}/wake",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn bind_agent_goal_owner(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/goals/{}/bind-owner",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_recoverable_agent_goal_deliveries(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!(
                "/api/app/agent/goals/deliveries/recoverable{}",
                agent_list_query(&request)
            ),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_goal_background_state(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!(
                "/api/app/agent/goals/background{}",
                agent_list_query(&request)
            ),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn acknowledge_agent_goal_background_state(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/goals/background/ack", request, 30_000)
    })
    .await
}

#[tauri::command]
pub async fn acknowledge_doctor_sidebar(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/doctor/sidebar", request, 2_000)
    })
    .await
}

#[tauri::command]
pub async fn materialize_agent_goal_delivery(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/goals/deliveries/{}/materialized",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn defer_agent_goal_delivery(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/goals/deliveries/{}/defer",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_progress(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/progress{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn replace_agent_progress(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/progress/replace", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn create_agent_progress(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/progress", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn update_agent_progress(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/progress/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn delete_agent_progress(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "DELETE",
            format!(
                "/api/app/agent/progress/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_questions(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/questions{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_agent_question(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/questions", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn answer_agent_question(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/agent/questions/{}/answer",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_memory(
    request: DesktopAgentListRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/agent/memory{}", agent_list_query(&request)),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn create_agent_memory(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/memory", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn delete_agent_memory(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "DELETE",
            format!(
                "/api/app/agent/memory/{}",
                percent_encode_query_component(&request.id)
            ),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn clear_agent_memory(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent/memory/clear", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_memory_review(
    request: DesktopMemoryReviewQueryRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "GET",
            format!(
                "/api/app/agent/memory/review{}",
                memory_review_query(&request)
            ),
            None,
            request.timeout_ms,
        )
        .map(sanitize_memory_review_response)
    })
    .await
}

#[tauri::command]
pub async fn update_agent_memory_review(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/agent/memory/review/config".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_memory_review_response)
    })
    .await
}

#[tauri::command]
pub async fn run_agent_memory_review(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        let timeout_ms = bounded_memory_review_run_timeout(request.timeout_ms);
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/agent/memory/review/run".to_string(),
            Some(request.body),
            Some(timeout_ms),
        )
        .map(sanitize_memory_review_response)
    })
    .await
}

#[tauri::command]
pub async fn cancel_agent_memory_review(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/agent/memory/review/cancel".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_memory_review_response)
    })
    .await
}

#[tauri::command]
pub async fn mutate_agent_memory_review_candidate(
    request: DesktopMemoryReviewCandidateRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    let path = memory_review_candidate_path(&request.id, &request.action)
        .map_err(BackendJsonErrorEnvelope::transport)?;
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            path,
            Some(request.body),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_memory_review_response)
    })
    .await
}

#[cfg(test)]
mod memory_review_transport_tests {
    use super::{
        bounded_memory_review_run_timeout, memory_review_candidate_path, memory_review_query,
        support_bundle_body, DesktopMemoryReviewCandidateRequest, DesktopMemoryReviewQueryRequest,
        DesktopSupportBundleRequest,
    };

    #[test]
    fn review_query_has_a_narrow_encoded_contract() {
        let request: DesktopMemoryReviewQueryRequest = serde_json::from_value(serde_json::json!({
            "scope": "project",
            "projectRoot": "D:\\VR Projects\\Avatar?one#two",
            "timeoutMs": 30000
        }))
        .expect("review query should deserialize");
        assert_eq!(
            memory_review_query(&request),
            "?scope=project&projectRoot=D%3A%5CVR%20Projects%5CAvatar%3Fone%23two"
        );
        assert!(
            serde_json::from_value::<DesktopMemoryReviewQueryRequest>(serde_json::json!({
                "scope": "user",
                "limit": 100
            }))
            .is_err()
        );
    }

    #[test]
    fn candidate_path_encodes_opaque_ids_and_rejects_path_actions() {
        assert_eq!(
            memory_review_candidate_path("candidate/../next?x=1#tail", "accept")
                .expect("opaque ID should be encoded"),
            "/api/app/agent/memory/review/candidates/candidate%2F..%2Fnext%3Fx%3D1%23tail/accept"
        );
        assert!(memory_review_candidate_path("..", "accept").is_err());
        assert!(memory_review_candidate_path("candidate", "accept/undo").is_err());
        assert!(memory_review_candidate_path("candidate", "publish").is_err());
        assert_eq!(
            memory_review_candidate_path("experience:mem_1:12:34+00", "confirm_global")
                .expect("project experience confirmation should use the candidate command"),
            "/api/app/agent/memory/review/candidates/experience%3Amem_1%3A12%3A34%2B00/confirm_global"
        );
    }

    #[test]
    fn candidate_body_keeps_frontend_camel_case_fields_unchanged() {
        let request: DesktopMemoryReviewCandidateRequest =
            serde_json::from_value(serde_json::json!({
                "id": "candidate_123",
                "action": "accept",
                "body": {
                    "expectedRevision": 7,
                    "projectRoot": "D:\\Projects\\Avatar",
                    "editedText": "keep this"
                },
                "timeoutMs": 30000
            }))
            .expect("candidate mutation should deserialize");
        assert_eq!(request.body["expectedRevision"], 7);
        assert_eq!(request.body["projectRoot"], "D:\\Projects\\Avatar");
        assert_eq!(request.body["editedText"], "keep this");
        assert!(request.body.get("expected_revision").is_none());
    }

    #[test]
    fn review_run_timeout_covers_bounded_provider_retries() {
        assert_eq!(bounded_memory_review_run_timeout(None), 1_200_000);
        assert_eq!(
            bounded_memory_review_run_timeout(Some(9_999_999)),
            1_200_000
        );
        assert_eq!(bounded_memory_review_run_timeout(Some(999_999)), 999_999);
        assert_eq!(bounded_memory_review_run_timeout(Some(45_000)), 45_000);
        assert_eq!(bounded_memory_review_run_timeout(Some(1)), 1_000);
    }

    #[test]
    fn support_bundle_body_defaults_optional_wire_fields_for_existing_ui_calls() {
        let request: DesktopSupportBundleRequest = serde_json::from_value(serde_json::json!({
            "logLimit": 200
        }))
        .expect("existing support export request should deserialize");
        assert_eq!(
            support_bundle_body(&request),
            serde_json::json!({"includeFullPaths": false, "logLimit": 200})
        );
    }

    #[test]
    fn all_review_commands_are_registered_once() {
        let main_source = include_str!("main.rs");
        for command in [
            "fetch_agent_memory_review",
            "update_agent_memory_review",
            "run_agent_memory_review",
            "cancel_agent_memory_review",
            "mutate_agent_memory_review_candidate",
        ] {
            assert_eq!(
                main_source.matches(command).count(),
                1,
                "{command} must be registered exactly once"
            );
        }
    }

    #[test]
    fn scoped_candidate_sanitizer_is_wired_only_to_memory_review_commands() {
        let source = include_str!("commands.rs");
        let start = source
            .find("pub async fn fetch_agent_memory_review")
            .expect("memory review command block must exist");
        let end = source[start..]
            .find("mod memory_review_transport_tests")
            .map(|relative| start + relative)
            .expect("memory review command block must stay bounded");
        let review_commands = &source[start..end];

        assert_eq!(
            review_commands
                .matches(".map(sanitize_memory_review_response)")
                .count(),
            5,
            "every memory review response path must use the scoped sanitizer"
        );
        assert_eq!(
            source[..end]
                .matches("sanitize_memory_review_response")
                .count(),
            5,
            "ordinary desktop responses must retain the global sanitizer"
        );
    }
}

#[tauri::command]
pub async fn compact_agent_history(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/agent/compact".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_compaction_response)
    })
    .await
}

#[tauri::command]
pub async fn session_handoff_action(
    request: DesktopSessionHandoffActionRequest,
) -> Result<serde_json::Value, String> {
    let path = session_handoff_action_path(&request)?;
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            path,
            request.body,
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

fn session_handoff_action_path(
    request: &DesktopSessionHandoffActionRequest,
) -> Result<String, String> {
    let action = request.action.trim();
    if !matches!(
        action,
        "send" | "fork" | "deliver" | "accept" | "dismiss" | "cancel" | "pause" | "resume"
    ) {
        return Err("unsupported session handoff action".to_string());
    }
    let handoff_id = bounded_session_handoff_id(&request.handoff_id, "id", 180)?;
    if matches!(action, "send" | "fork") {
        if handoff_id != action {
            return Err(format!("invalid session handoff {action} id"));
        }
        if request.body.is_none() {
            return Err(format!("session handoff {action} body is required"));
        }
        return Ok(format!("/api/app/session-handoff/{action}"));
    }
    if request.body.is_some() {
        return Err("session handoff action body is not accepted".to_string());
    }
    Ok(format!(
        "/api/app/session-handoff/{}/{}",
        percent_encode_query_component(&handoff_id),
        action
    ))
}

fn bounded_session_handoff_id(
    value: &str,
    field: &str,
    max_chars: usize,
) -> Result<String, String> {
    let normalized = value.trim();
    if normalized.is_empty() || normalized.chars().count() > max_chars {
        return Err(format!("invalid session handoff {field}"));
    }
    Ok(normalized.to_string())
}

#[cfg(test)]
mod session_handoff_transport_tests {
    use super::{session_handoff_action_path, DesktopSessionHandoffActionRequest};
    use serde_json::json;

    #[test]
    fn fork_and_new_handoff_use_collection_routes_with_their_original_body() {
        for (action, body) in [
            (
                "fork",
                json!({"sourceChatId": "parent", "messageId": "user-turn-1"}),
            ),
            (
                "send",
                json!({"sourceChatId": "parent", "payload": {"goal": "Open a new chat"}}),
            ),
        ] {
            let request: DesktopSessionHandoffActionRequest = serde_json::from_value(json!({
                "action": action, "handoffId": action, "body": body.clone(),
            }))
            .unwrap();
            assert_eq!(
                session_handoff_action_path(&request).unwrap(),
                format!("/api/app/session-handoff/{action}")
            );
            assert_eq!(request.body, Some(body));
        }
    }
}

#[tauri::command]
pub async fn consume_session_handoff_context(
    request: DesktopSessionHandoffConsumeRequest,
) -> Result<serde_json::Value, String> {
    let chat_id = bounded_session_handoff_id(&request.chat_id, "chat id", 180)?;
    let client_turn_id =
        bounded_session_handoff_id(&request.client_turn_id, "client turn id", 128)?;
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            format!(
                "/api/app/session-handoff/consume?chatId={}&clientTurnId={}",
                percent_encode_query_component(&chat_id),
                percent_encode_query_component(&client_turn_id),
            ),
            None,
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_agent_notes() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request("GET", "/api/app/agent-notes".to_string(), None, None)
            .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn save_agent_notes(request: DesktopJsonBodyRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/agent-notes", request, 60_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_chats(
    request: DesktopChatListRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        let mut query = Vec::new();
        for project_path in request.project_paths.unwrap_or_default() {
            if !project_path.trim().is_empty() {
                query.push(format!(
                    "projectPath={}",
                    percent_encode_query_component(project_path.trim())
                ));
            }
        }
        if let Some(known) = request.known_chat_digests {
            let encoded = serde_json::to_string(&known)
                .map_err(|error| BackendJsonErrorEnvelope::transport(error.to_string()))?;
            if encoded.len() > 65536 {
                return Err(BackendJsonErrorEnvelope::transport(
                    "known chat digests exceed the request limit",
                ));
            }
            query.push(format!(
                "knownChatDigests={}",
                percent_encode_query_component(&encoded)
            ));
        }
        if request.catalog == Some(true) {
            query.push("catalog=1".to_string());
        }
        for (key, value) in [
            ("chatId", request.chat_id),
            ("chatProjectPath", request.chat_project_path),
            ("before", request.before),
        ] {
            if let Some(value) = value {
                query.push(format!(
                    "{key}={}",
                    percent_encode_query_component(&value)
                ));
            }
        }
        if request.full == Some(true) {
            query.push("full=1".to_string());
        }
        if request.owner == Some(true) {
            query.push("owner=1".to_string());
        }
        if let Some(ids) = request.owner_items {
            query.push(format!("ownerItems={}", percent_encode_query_component(&serde_json::json!(ids).to_string())));
        }
        if request.context == Some(true) {
            query.push("context=1".to_string());
        }
        let timeout = bounded_backend_request_timeout(request.timeout_ms, 60_000);
        let deadline = Instant::now()
            .checked_add(timeout)
            .ok_or_else(|| {
                BackendJsonErrorEnvelope::transport("chat snapshot timeout is invalid")
            })?;
        let timed_out = || BackendJsonErrorEnvelope::transport("chat snapshot request timed out");
        let mut assembler = ChatSnapshotAssembler::new();
        loop {
            let remaining = deadline.saturating_duration_since(Instant::now());
            if remaining < Duration::from_secs(1) {
                return Err(timed_out());
            }
            let (offset, digest) = assembler
                .next_request()
                .map_err(BackendJsonErrorEnvelope::transport)?;
            let mut page_query = query.clone();
            page_query.push("snapshotPage=1".to_string());
            page_query.push(format!("textOffset={offset}"));
            if !digest.is_empty() {
                page_query.push(format!(
                    "snapshotDigest={}",
                    percent_encode_query_component(&digest)
                ));
            }
            let response = backend_json_request_with_error_envelope(
                "GET",
                format!("/api/app/chats?{}", page_query.join("&")),
                None,
                Some(remaining.as_millis().max(1) as u64),
            )?;
            if Instant::now() >= deadline {
                return Err(timed_out());
            }
            let page: ChatSnapshotPage = serde_json::from_value(response).map_err(|error| {
                BackendJsonErrorEnvelope::transport(format!("chat snapshot page is invalid: {error}"))
            })?;
            if assembler
                .append_page(page)
                .map_err(BackendJsonErrorEnvelope::transport)?
            {
                break;
            }
        }
        let chats = assembler.finish().map_err(BackendJsonErrorEnvelope::transport)?;
        if Instant::now() >= deadline {
            return Err(timed_out());
        }
        Ok(sanitize_chat_snapshot_response(chats))
    })
    .await
}

#[tauri::command]
pub async fn save_chats(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/chats".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn save_chat_record(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            "/api/app/chats/single".to_string(),
            Some(request.body),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

/// Hard shell-side ceiling for chat attachment uploads. The backend vault
/// enforces the real per-kind caps (512MB archives / 64MB images); this only
/// bounds what the IPC bridge is willing to carry.
const CHAT_ATTACHMENT_UPLOAD_CHUNK_MAX_BYTES: usize = 8 * 1024 * 1024;
#[tauri::command]
pub async fn begin_chat_attachment_upload(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/chat-attachments/uploads", request, 30_000)
    })
    .await
}

#[tauri::command]
pub async fn append_chat_attachment_upload(
    request: tauri::ipc::Request<'_>,
) -> Result<serde_json::Value, String> {
    let tauri::ipc::InvokeBody::Raw(bytes) = request.body() else {
        return Err("Chat attachment upload chunk requires a raw binary body.".to_string());
    };
    if bytes.is_empty() {
        return Err("Chat attachment upload chunk is empty.".to_string());
    }
    if bytes.len() > CHAT_ATTACHMENT_UPLOAD_CHUNK_MAX_BYTES {
        return Err("Chat attachment upload chunk exceeds the transport size limit.".to_string());
    }
    let header_text = |name: &str| -> Result<String, String> {
        request
            .headers()
            .get(name)
            .ok_or_else(|| format!("Chat attachment header {name} is required."))?
            .to_str()
            .map(str::to_string)
            .map_err(|_| format!("Chat attachment header {name} is not ASCII."))
    };
    let upload_id = header_text("x-vrcforge-upload-id")?;
    if !upload_id
        .chars()
        .all(|character| character.is_ascii_alphanumeric() || character == '_' || character == '-')
    {
        return Err("Chat attachment upload id is invalid.".to_string());
    }
    let offset = header_text("x-vrcforge-upload-offset")?
        .parse::<u64>()
        .map_err(|_| "Chat attachment upload offset is invalid.".to_string())?;
    let bytes = bytes.to_vec();
    let path = format!("/api/app/chat-attachments/uploads/{upload_id}/chunks?offset={offset}");
    blocking_backend_json_request(move || {
        backend_bytes_request(
            "POST",
            path,
            &bytes,
            "application/octet-stream",
            Some(120_000),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn finish_chat_attachment_upload(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/chat-attachments/uploads/finish", request, 300_000)
    })
    .await
}

#[tauri::command]
pub async fn abort_chat_attachment_upload(
    request: DesktopJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        post_json_body_command("/api/app/chat-attachments/uploads/abort", request, 30_000)
    })
    .await
}

#[tauri::command]
pub async fn fetch_optimization_proofs(
    request: DesktopOptimizationProofsRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        let limit = request.limit.unwrap_or(8);
        backend_json_request(
            "GET",
            format!("/api/app/optimization/proofs?limit={limit}"),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_optimization_proof(
    request: DesktopIdJsonBodyRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!(
                "/api/app/optimization/proofs/{}",
                percent_encode_query_component(&request.id)
            ),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_external_agent_connectors(
    request: DesktopExternalAgentConnectorsRequest,
) -> Result<serde_json::Value, String> {
    let mut query = Vec::new();
    append_query_param(&mut query, "projectPath", &request.project_path);
    append_query_param(&mut query, "configPath", &request.config_path);
    let suffix = if query.is_empty() {
        String::new()
    } else {
        format!("?{}", query.join("&"))
    };
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            format!("/api/app/external-agent/connectors{suffix}"),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn update_external_agent_gateway(
    request: DesktopExternalAgentGatewayRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/external-agent/gateway".to_string(),
            Some(serde_json::json!(request)),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[test]
fn gateway_update_preserves_checkpoint_toggle_and_omission() {
    use serde_json::{from_value, json};

    for enabled in [false, true] {
        let request: DesktopExternalAgentGatewayRequest = from_value(json!({
            "autoCheckpointsEnabled": enabled, "timeoutMs": 60000,
        })).unwrap();
        let body = json!(request);
        assert_eq!(body["autoCheckpointsEnabled"], enabled);
        assert!(body.get("timeoutMs").is_none());
    }
    let request: DesktopExternalAgentGatewayRequest =
        from_value(json!({ "checkpointArchiveMaxSizeMb": 6000 })).unwrap();
    let body = json!(request);
    assert_eq!(body["checkpointArchiveMaxSizeMb"], 6000);
    assert!(body.get("autoCheckpointsEnabled").is_none());
    assert!(body.get("revokeToken").is_none());
}

#[tauri::command]
pub async fn fetch_checkpoint_archive_usage() -> Result<serde_json::Value, String> {
    // Read-only, session-authenticated loopback request. Owned by this IPC call;
    // blocking HTTP runs off the UI thread and expires after five seconds.
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/checkpoint-archive-usage".to_string(),
            None,
            Some(5_000),
        )
    })
    .await
}

#[tauri::command]
pub async fn install_external_agent_connector(
    request: DesktopExternalAgentConnectorActionRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/external-agent/connectors/install".to_string(),
            Some(serde_json::json!({
                "client": request.client,
                "projectPath": request.project_path,
                "configPath": request.config_path,
            })),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn uninstall_external_agent_connector(
    request: DesktopExternalAgentConnectorActionRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/external-agent/connectors/uninstall".to_string(),
            Some(serde_json::json!({
                "client": request.client,
                "projectPath": request.project_path,
                "configPath": request.config_path,
            })),
            request.timeout_ms.or(Some(60_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub fn ensure_agent_notes_file() -> String {
    let Ok(user_data) = user_data_dir() else {
        eprintln!("Optional AGENTS.md path could not be resolved");
        return String::new();
    };
    let path = user_data.join("AGENTS.md");
    if let Err(error) = try_ensure_agent_notes_file(&user_data) {
        eprintln!("Optional AGENTS.md is unavailable: {error}");
    }
    path.display().to_string()
}

#[tauri::command]
pub fn open_folder(path: String) -> Result<(), String> {
    let folder = validate_project_folder_to_open(&path)?;
    open_folder_in_shell(folder)
}

#[tauri::command]
pub fn open_local_folder(path: String) -> Result<(), String> {
    let folder = validate_local_folder_to_open(&path)?;
    open_folder_in_shell(folder)
}

#[tauri::command]
pub async fn open_checkpoint_archive_folder() -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(|| {
        let usage = backend_json_request(
            "GET", "/api/app/checkpoint-archive-usage".to_string(), None, Some(5_000),
        )?;
        let active = backend_json_request(
            "GET", "/api/app/settings/data-root?includeRetained=false".to_string(), None, Some(5_000),
        )?;
        open_folder_in_shell(resolve_checkpoint_archive_folder(&usage, &active)?)
    }).await.map_err(|_| "Unable to open the checkpoint archive folder.".to_string())?
}

#[tauri::command]
pub async fn open_logs_folder() -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(|| {
        let active = backend_json_request(
            "GET", "/api/app/settings/data-root?includeRetained=false".to_string(), None, Some(5_000),
        );
        let folder = match active {
            Ok(payload) => resolve_logs_folder(&payload)?,
            Err(_) => {
                let profile = user_data_dir().map_err(|_| "Unable to resolve the logs folder.".to_string())?;
                resolve_startup_logs_folder(&profile)?
            }
        };
        open_folder_in_shell(folder).map_err(|_| "Unable to open the logs folder.".to_string())
    }).await.map_err(|_| "Unable to open the logs folder.".to_string())?
}

#[tauri::command]
pub fn select_folder(initial_path: Option<String>) -> Result<Option<String>, String> {
    select_folder_dialog(initial_path.as_deref())
}

pub(crate) fn open_folder_in_shell(folder: PathBuf) -> Result<(), String> {
    #[cfg(windows)]
    {
        let mut command = Command::new("explorer.exe");
        command.arg(folder);
        command.creation_flags(CREATE_NO_WINDOW);
        command
            .spawn()
            .map_err(|error| format!("unable to open folder: {error}"))?;
        return Ok(());
    }

    #[cfg(not(windows))]
    {
        let opener = if cfg!(target_os = "macos") {
            "open"
        } else {
            "xdg-open"
        };
        Command::new(opener)
            .arg(folder)
            .spawn()
            .map_err(|error| format!("unable to open folder: {error}"))?;
        Ok(())
    }
}

fn prepare_data_folder(folder: &Path, active: &serde_json::Value) -> Result<PathBuf, ()> {
    let root = Path::new(active["path"].as_str().ok_or(())?);
    if !root.is_absolute() || !folder.starts_with(root)
        || folder.components().any(|part| part == std::path::Component::ParentDir) {
        return Err(());
    }
    let root = root.canonicalize().map_err(|_| ())?;
    // Check the existing ancestor before creating anything through a directory junction.
    let ancestor = folder.ancestors().find(|path| path.exists()).ok_or(())?;
    if !ancestor.canonicalize().map_err(|_| ())?.starts_with(&root) {
        return Err(());
    }
    fs::create_dir_all(folder).map_err(|_| ())?;
    let folder = folder.canonicalize().map_err(|_| ())?;
    if !folder.is_dir() || !folder.starts_with(root) {
        return Err(());
    }
    Ok(folder)
}

pub(crate) fn resolve_checkpoint_archive_folder(
    usage: &serde_json::Value, active: &serde_json::Value,
) -> Result<PathBuf, String> {
    const ERROR: &str = "Unable to prepare the checkpoint archive folder.";
    let directory = usage["directory"].as_str().ok_or(ERROR)?;
    let default = usage["defaultDirectory"].as_str().ok_or(ERROR)?;
    if Path::new(directory) != Path::new(default) {
        return validate_local_folder_to_open(directory)
            .map_err(|_| "The custom checkpoint archive folder is missing or unavailable.".to_string());
    }
    prepare_data_folder(Path::new(directory), active).map_err(|_| ERROR.to_string())
}

pub(crate) fn resolve_logs_folder(data_root_status: &serde_json::Value) -> Result<PathBuf, String> {
    const ERROR: &str = "Unable to prepare the logs folder.";
    let logs = data_root_status["logPath"].as_str().ok_or(ERROR)?;
    prepare_data_folder(Path::new(logs), data_root_status).map_err(|_| ERROR.to_string())
}

pub(crate) fn resolve_startup_logs_folder(profile: &Path) -> Result<PathBuf, String> {
    const ERROR: &str = "Unable to prepare the logs folder.";
    let setting = fs::read_to_string(profile.join("config").join("data-root.json")).ok()
        .and_then(|raw| serde_json::from_str::<serde_json::Value>(&raw).ok());
    let saved = setting.as_ref().and_then(|value| value.get("path")).and_then(serde_json::Value::as_str)
        .map(PathBuf::from).filter(|path| path.is_absolute());
    let root = saved.as_deref().unwrap_or(profile);
    let logs = root.join("logs");
    fs::create_dir_all(&logs).map_err(|_| ERROR.to_string())?;
    let canonical_root = fs::canonicalize(root).map_err(|_| ERROR.to_string())?;
    let canonical_logs = fs::canonicalize(logs).map_err(|_| ERROR.to_string())?;
    if !canonical_logs.is_dir() || !canonical_logs.starts_with(canonical_root) {
        return Err(ERROR.to_string());
    }
    Ok(canonical_logs)
}

pub(crate) fn validate_local_folder_to_open(path: &str) -> Result<PathBuf, String> {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return Err("Folder path is empty.".to_string());
    }
    let folder = PathBuf::from(trimmed);
    if !folder.is_absolute() {
        return Err(format!("Folder must be an absolute path: {trimmed}"));
    }
    let folder = fs::canonicalize(&folder)
        .map_err(|error| format!("Folder does not exist: {} ({error})", folder.display()))?;
    if !folder.is_dir() {
        return Err(format!("Folder does not exist: {}", folder.display()));
    }
    Ok(folder)
}

pub(crate) fn select_folder_dialog(initial_path: Option<&str>) -> Result<Option<String>, String> {
    #[cfg(windows)]
    {
        // Native folder picker via `rfd` (IFileDialog on Windows): no child
        // process, no script injection surface, and non-ASCII paths survive
        // without encoding tricks.
        let mut dialog = rfd::FileDialog::new();
        if let Some(path) = initial_path {
            let trimmed = path.trim();
            if !trimmed.is_empty() {
                let candidate = PathBuf::from(trimmed);
                if candidate.is_dir() {
                    dialog = dialog.set_directory(candidate);
                }
            }
        }
        Ok(dialog
            .pick_folder()
            .map(|folder| folder.display().to_string()))
    }

    #[cfg(not(windows))]
    {
        let _ = initial_path;
        Err("Folder picker is only available on Windows desktop builds.".to_string())
    }
}

pub(crate) fn validate_project_folder_to_open(path: &str) -> Result<PathBuf, String> {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return Err("Project folder path is empty.".to_string());
    }
    let folder = PathBuf::from(trimmed);
    if !folder.is_absolute() {
        return Err(format!(
            "Project folder must be an absolute path: {trimmed}"
        ));
    }
    let folder = fs::canonicalize(&folder)
        .map_err(|error| format!("Folder does not exist: {} ({error})", folder.display()))?;
    if !folder.is_dir() {
        return Err(format!("Folder does not exist: {}", folder.display()));
    }
    if !(folder.join("Assets").is_dir()
        && folder.join("Packages").is_dir()
        && folder.join("ProjectSettings").is_dir())
    {
        return Err(format!("Not a Unity project root: {}", folder.display()));
    }
    Ok(folder)
}

pub(crate) fn try_ensure_agent_notes_file(user_data: &Path) -> Result<PathBuf, String> {
    fs::create_dir_all(user_data).map_err(|error| {
        format!(
            "unable to create AGENTS.md parent directory {}: {error}",
            user_data.display()
        )
    })?;
    let path = user_data.join("AGENTS.md");
    if path.exists() {
        if path.is_file() {
            return Ok(path);
        }
        return Err(format!("{} is not a file", path.display()));
    }
    fs::write(&path, "")
        .map_err(|error| format!("unable to create {}: {error}", path.display()))?;
    Ok(path)
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopChatIdRequest {
    chat_id: String,
    timeout_ms: Option<u64>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct DesktopDataRootUpdateRequest {
    path: String,
    #[serde(default)]
    adopt_existing: bool,
    timeout_ms: Option<u64>,
}

/// DELETE /api/app/agent/chats/{chatId} - permanently delete a chat's native
/// runtime history. chatId is the runtime session id echoed by the agent run.
#[tauri::command]
pub async fn delete_chat_permanently(
    request: DesktopChatIdRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "DELETE",
            format!(
                "/api/app/agent/chats/{}",
                percent_encode_query_component(&request.chat_id)
            ),
            None,
            request.timeout_ms.or(Some(30_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}

#[tauri::command]
pub async fn fetch_usage() -> Result<serde_json::Value, String> {
    blocking_backend_json_request(|| {
        backend_json_request("GET", "/api/app/settings/usage".to_string(), None, Some(30_000))
            .map(sanitize_webview_response)
    })
    .await
}

/// GET /api/app/settings/data-root - read the current user data root.
#[tauri::command]
pub async fn fetch_data_root(request: DesktopTimeoutRequest) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "GET",
            "/api/app/settings/data-root".to_string(),
            None,
            request.timeout_ms,
        )
        .map(sanitize_webview_response)
    })
    .await
}

/// POST /api/app/settings/data-root - migrate the user data root to a new path.
#[tauri::command]
pub async fn update_data_root(
    request: DesktopDataRootUpdateRequest,
) -> Result<serde_json::Value, String> {
    blocking_backend_json_request(move || {
        backend_json_request(
            "POST",
            "/api/app/settings/data-root".to_string(),
            Some(serde_json::json!({ "path": request.path, "adoptExisting": request.adopt_existing })),
            request.timeout_ms.or(Some(120_000)),
        )
        .map(sanitize_webview_response)
    })
    .await
}
