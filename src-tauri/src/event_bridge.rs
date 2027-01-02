#![allow(unused_imports)]

use crate::backend::*;
use crate::commands::*;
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

pub(crate) fn start_backend_event_bridge_once(
    app_handle: tauri::AppHandle,
    state: &BackendState,
    app_session_token: String,
) -> Result<(), String> {
    let mut started = state
        .event_bridge_started
        .lock()
        .map_err(|_| "backend event bridge state lock poisoned".to_string())?;
    if *started {
        return Ok(());
    }
    *started = true;
    thread::spawn(move || backend_event_bridge_loop(app_handle, app_session_token));
    Ok(())
}

pub(crate) fn backend_event_bridge_loop(app_handle: tauri::AppHandle, app_session_token: String) {
    let mut consecutive_failures: u32 = 0;
    loop {
        match connect_backend_event_socket(&app_session_token) {
            Ok(mut socket) => {
                consecutive_failures = 0;
                let _ = app_handle.emit(
                    "vrcforge-backend-event-status",
                    serde_json::json!({"ok": true, "status": "connected"}),
                );
                loop {
                    match socket.read() {
                        Ok(message) if message.is_text() => match message.into_text() {
                            Ok(text) => match serde_json::from_str::<serde_json::Value>(&text) {
                                Ok(payload) => {
                                    if let Some(event) = sanitize_backend_event(payload) {
                                        let _ = app_handle.emit("vrcforge-backend-event", event);
                                    }
                                }
                                Err(error) => {
                                    let _ = app_handle.emit(
                                        "vrcforge-backend-event-status",
                                        serde_json::json!({
                                            "ok": false,
                                            "status": "invalid_event",
                                            "error": error.to_string()
                                        }),
                                    );
                                }
                            },
                            Err(error) => {
                                let _ = app_handle.emit(
                                    "vrcforge-backend-event-status",
                                    serde_json::json!({
                                        "ok": false,
                                        "status": "invalid_text",
                                        "error": error.to_string()
                                    }),
                                );
                            }
                        },
                        Ok(message) if message.is_close() => break,
                        Ok(_) => {}
                        Err(error) => {
                            let _ = app_handle.emit(
                                "vrcforge-backend-event-status",
                                serde_json::json!({
                                    "ok": false,
                                    "status": "disconnected",
                                    "error": error.to_string()
                                }),
                            );
                            break;
                        }
                    }
                }
            }
            Err(error) => {
                consecutive_failures = consecutive_failures.saturating_add(1);
                let _ = app_handle.emit(
                    "vrcforge-backend-event-status",
                    serde_json::json!({
                        "ok": false,
                        "status": "connect_failed",
                        "error": error
                    }),
                );
            }
        }
        let backoff_ms = match consecutive_failures {
            0 => 100,
            1 => 250,
            2 => 500,
            _ => 1500,
        };
        thread::sleep(Duration::from_millis(backoff_ms));
    }
}

pub(crate) fn connect_backend_event_socket(
    app_session_token: &str,
) -> Result<tungstenite::WebSocket<tungstenite::stream::MaybeTlsStream<TcpStream>>, String> {
    let url = format!("ws://{BACKEND_HOST}:{BACKEND_PORT}/ws");
    let mut request = url
        .into_client_request()
        .map_err(|error| format!("unable to build backend event socket request: {error}"))?;
    request
        .headers_mut()
        .insert("Origin", HeaderValue::from_static("tauri://localhost"));
    request.headers_mut().insert(
        "Authorization",
        HeaderValue::from_str(&format!("Bearer {app_session_token}"))
            .map_err(|error| error.to_string())?,
    );
    request.headers_mut().insert(
        "X-VRCForge-Transport",
        HeaderValue::from_static("tauri-ipc-bridge"),
    );
    request.headers_mut().insert(
        "X-VRCForge-Transport-Proof",
        HeaderValue::from_str(&tauri_ipc_bridge_proof(app_session_token, "GET", "/ws"))
            .map_err(|error| error.to_string())?,
    );
    let (socket, _) = tungstenite::connect(request)
        .map_err(|error| format!("unable to connect backend event socket: {error}"))?;
    Ok(socket)
}

pub(crate) fn sanitize_backend_event(payload: serde_json::Value) -> Option<serde_json::Value> {
    let event_type = payload.get("type")?.as_str()?;
    if !desktop_backend_event_allowed(event_type) {
        return None;
    }
    let mut event = serde_json::json!({ "type": event_type });
    if event_type == "packageProgress" {
        event["payload"] = package_progress_payload(payload.get("payload")?)?;
        return Some(event);
    }
    if event_type == "doctorUnityReadiness" {
        event["payload"] = doctor_unity_readiness_payload(payload.get("payload")?)?;
        return Some(event);
    }
    if let Some(timestamp) = payload.get("timestamp") {
        if event_type != "agentMemoryReview" {
            event["timestamp"] = timestamp.clone();
        } else if timestamp.is_number() {
            event["timestamp"] = timestamp.clone();
        } else if let Some(timestamp) = timestamp.as_str() {
            event["timestamp"] = serde_json::Value::String(timestamp.chars().take(80).collect());
        }
    }
    if event_type == "agentRuntimeDelta" {
        // Backend websocket messages use build_event_message(), so Runtime
        // deltas live inside the single `payload` envelope. Accept the flat
        // form as well for compatibility with direct sanitizer callers.
        let runtime_delta = payload.get("payload").unwrap_or(&payload);
        if let Some(consumed) = runtime_delta.get("consumedSteerInputIds").and_then(|item| item.as_array()) {
            let ids: Vec<serde_json::Value> = consumed.iter().take(256).filter_map(|item| {
                let id = item.as_str()?;
                (!id.is_empty() && id.len() <= 240 && id.chars().all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '.' | ':')))
                    .then(|| serde_json::Value::String(id.to_string()))
            }).collect();
            if !ids.is_empty() { event["consumedSteerInputIds"] = serde_json::Value::Array(ids); }
        }
        // Match the terminal event's identity limits. A clipped ID creates
        // a different live owner that the terminal receipt cannot settle.
        for (key, max_chars) in [("sessionId", 180), ("turnId", 180), ("clientTurnId", 240),
            ("parentTurnId", 180), ("parentClientTurnId", 240)] {
            if let Some(value) = runtime_delta.get(key).and_then(|value| value.as_str()) {
                if value.chars().count() > max_chars {
                    return None;
                }
                event[key] = serde_json::Value::String(value.to_owned());
            }
        }
        if let Some(source) = runtime_delta.get("continuationSource").and_then(|v| v.as_str()).filter(|s| runtime_continuation_source(s)) {
            event["continuationSource"] = source.into();
        }
        if let Some(value) = runtime_delta
            .get("textDelta")
            .and_then(|value| value.as_str())
        {
            event["textDelta"] = sanitize_text_for_webview(value).into();
        }
        if let Some(part) = runtime_delta.get("reasoningDelta") {
            let id = bounded_event_text(part.get("itemId"), 180);
            let regime = part.get("regime").and_then(|v| v.as_str());
            if !id.is_empty() && matches!(regime, Some("raw" | "summary" | "opaque")) {
                let mut out = serde_json::json!({"itemId":id,"regime":regime});
                if regime != Some("opaque") {
                    if let Some(text) = part.get("delta").and_then(|v| v.as_str()) {
                        out["delta"] = sanitize_text_for_webview(text).chars().take(16_384).collect::<String>().into();
                    }
                }
                if part.get("done").and_then(|v| v.as_bool()) == Some(true) {
                    out["done"] = true.into();
                }
                event["reasoningDelta"] = out;
            }
        }
        if let Some(author_role) = runtime_delta.get("authorRole").and_then(|value| value.as_str()) {
            event["authorRole"] = author_role.into();
        }
        if let Some(value) = runtime_delta.get("phase").and_then(|value| value.as_str()) {
            if matches!(
                value,
                "preparing"
                    | "waiting_for_model"
                    | "compacting_context"
                    | "receiving_response"
                    | "running_tool"
                    | "waiting_for_approval"
                    | "verifying"
            ) {
                event["phase"] = serde_json::Value::String(value.to_string());
                if value == "preparing" {
                    let started_at = bounded_event_text(runtime_delta.get("startedAt"), 80);
                    if !started_at.is_empty() {
                        event["startedAt"] = serde_json::Value::String(started_at);
                    }
                }
            }
        }
        if let Some(seq) = runtime_delta.get("turnSeq").and_then(|value| value.as_u64()) {
            event["turnSeq"] = seq.into();
        }
        let tool = bounded_event_text(runtime_delta.get("runningTool"), 180);
        if !tool.is_empty() {
            event["runningTool"] = tool.into();
        }
        if let Some(index) = runtime_delta
            .get("providerRequestIndex")
            .and_then(|value| value.as_u64())
            .filter(|&value| value > 0)
        {
            event["providerRequestIndex"] = index.into();
        }
        if runtime_delta
            .get("providerRequestStarted")
            .and_then(|value| value.as_bool())
            == Some(true)
        {
            event["providerRequestStarted"] = true.into();
        }
        if let Some(mut timeline_event) = runtime_delta
            .get("timelineEvent")
            .and_then(sanitize_runtime_timeline_event)
        {
            sanitize_timeline_summary(&mut timeline_event);
            event["timelineEvent"] = timeline_event;
        }
        if let Some(context_usage) = runtime_delta.get("contextUsage").and_then(sanitize_context_usage) {
            event["contextUsage"] = context_usage;
        }
        if let Some(value) = runtime_delta.get("done").and_then(|value| value.as_bool()) {
            event["done"] = serde_json::Value::Bool(value);
        }
        if let Some(value) = runtime_delta
            .get("activity")
            .and_then(|value| value.as_bool())
        {
            event["activity"] = serde_json::Value::Bool(value);
        }
        if let Some(retry) = runtime_delta
            .get("providerRetry")
            .and_then(|value| value.as_object())
        {
            let attempt = retry
                .get("attempt")
                .and_then(|value| value.as_u64())
                .filter(|value| (1..=100).contains(value));
            let max = retry
                .get("max")
                .and_then(|value| value.as_u64())
                .filter(|value| (1..=100).contains(value));
            if let (Some(attempt), Some(max)) = (attempt, max) {
                if attempt <= max {
                    let mut safe_retry = serde_json::Map::new();
                    safe_retry.insert("attempt".to_string(), serde_json::Value::from(attempt));
                    safe_retry.insert("max".to_string(), serde_json::Value::from(max));
                    if let Some(reason) = retry
                        .get("reason")
                        .and_then(|value| value.as_str())
                        .filter(|value| {
                            matches!(*value, "connection" | "timeout" | "rate_limit" | "capacity" | "empty_response")
                        })
                    {
                        safe_retry.insert(
                            "reason".to_string(),
                            serde_json::Value::String(reason.to_string()),
                        );
                    }
                    if let Some(status_code) = retry
                        .get("statusCode")
                        .and_then(|value| value.as_u64())
                        .filter(|value| (100..=999).contains(value))
                    {
                        safe_retry.insert(
                            "statusCode".to_string(),
                            serde_json::Value::from(status_code),
                        );
                    }
                    if retry.get("terminal").and_then(|value| value.as_str())
                        == Some("NO_MORE_RETRY")
                    {
                        safe_retry.insert(
                            "terminal".to_string(),
                            serde_json::Value::String("NO_MORE_RETRY".to_string()),
                        );
                    }
                    event["providerRetry"] = serde_json::Value::Object(safe_retry);
                }
            }
        }
    }
    if event_type == "agentRuntimeTurn" {
        let runtime_turn = payload
            .get("payload")
            .and_then(sanitize_runtime_turn_event)?;
        event["payload"] = runtime_turn;
    }
    if event_type == "agentConnection" {
        event["payload"] = serde_json::json!({ "component": payload["payload"]["component"] });
    }
    if event_type == "chatStorageChanged" {
        if let Some(origin_id) = payload
            .get("payload")
            .and_then(|value| value.get("originId"))
            .and_then(|value| value.as_str())
            .filter(|value| value.len() <= 64)
        {
            event["originId"] = serde_json::Value::String(origin_id.to_string());
        }
    }
    Some(event)
}

fn package_progress_payload(value: &serde_json::Value) -> Option<serde_json::Value> {
    let scope = value.get("scope")?.as_str()?;
    let phase = value.get("phase")?.as_str()?;
    if !matches!(scope, "create" | "agent")
        || !matches!(phase, "resolving" | "downloading" | "cached" | "extracting" | "verifying" | "done" | "failed")
    {
        return None;
    }
    let owner_id = |key: &str, limit: usize| {
        value.get(key)?.as_str().filter(|id| {
            !id.is_empty() && id.len() <= limit
                && id.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'.' | b'_'))
        })
    };
    let mut projected = serde_json::json!({
        "scope": scope, "requestId": owner_id("requestId", 240)?, "phase": phase,
    });
    for (key, limit) in [("sessionId", 180), ("clientTurnId", 240)] {
        if value.get(key).is_some() {
            if scope != "agent" {
                return None;
            }
            projected[key] = owner_id(key, limit)?.into();
        }
    }
    let packages: Vec<_> = value.get("packages")?.as_array()?.iter().take(256)
        .filter_map(|item| item.as_str())
        .filter(|spec| display_package_spec(spec))
        .collect();
    projected["packages"] = serde_json::json!(packages);
    for key in ["completed", "total", "downloadedBytes"] {
        if let Some(number) = value.get(key).and_then(|v| v.as_u64()) {
            projected[key] = number.into();
        }
    }
    Some(projected)
}

fn doctor_unity_readiness_payload(value: &serde_json::Value) -> Option<serde_json::Value> {
    let request_id = value.get("requestId")?.as_str()?;
    if request_id.len() != 32 || !request_id.bytes().all(|byte| byte.is_ascii_hexdigit()) {
        return None;
    }
    let project_path = value.get("projectPath")?.as_str()?;
    if project_path.is_empty() {
        return None;
    }
    let components = value.get("components")?.as_object()?;
    let mut safe_components = serde_json::Map::new();
    for name in [
        "selectedUnityProject", "mcpPackageConfigured", "unityMcpBridgeReachable",
        "unityMcpInstance", "vrcForgeUnityTools",
    ] {
        let component = components.get(name)?.as_object()?;
        let status = component.get("status")?.as_str()?;
        let message = component.get("message")?.as_str()?;
        if !matches!(status, "ok" | "warning" | "error" | "unknown") {
            return None;
        }
        let mut safe = serde_json::json!({"status": status, "message": message});
        if name == "vrcForgeUnityTools" {
            if let Some(detail) = component.get("detail").and_then(serde_json::Value::as_object) {
                safe["detail"] = serde_json::json!({
                    "readiness": detail.get("readiness"),
                    "vrcForgeToolsCount": detail.get("vrcForgeToolsCount"),
                });
            }
        }
        safe_components.insert(name.to_string(), safe);
    }
    Some(serde_json::json!({"requestId": request_id, "projectPath": project_path, "components": safe_components}))
}

fn display_package_spec(spec: &str) -> bool {
    let mut parts = spec.splitn(2, '@');
    let id = parts.next().unwrap_or_default();
    (2..=101).contains(&id.len())
        && id.as_bytes()[0].is_ascii_alphanumeric()
        && id.bytes().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || matches!(c, b'.' | b'_' | b'-'))
        && parts.next().is_none_or(|version| {
            !version.is_empty() && version.len() <= 128
                && version.as_bytes()[0].is_ascii_alphanumeric()
                && version.bytes().all(|c| c.is_ascii_alphanumeric() || matches!(c, b'.' | b'+' | b'-'))
        })
}

fn sanitize_runtime_timeline_event(value: &serde_json::Value) -> Option<serde_json::Value> {
    let kind = value.get("kind")?.as_str()?;
    if !matches!(
        kind,
        "phase"
            | "planner"
            | "tool_call"
            | "tool_result"
            | "file_edit"
            | "command"
            | "subagent"
            | "assistant"
            | "reasoning"
            | "context_compaction"
    ) {
        return None;
    }
    let id = bounded_event_text(value.get("id"), 180);
    let timestamp = bounded_event_text(value.get("timestamp"), 80);
    let sequence = value.get("sequence")?.as_u64()?;
    if id.is_empty() || timestamp.is_empty() {
        return None;
    }
    let source = value.get("payload").and_then(|item| item.as_object());
    let mut payload = serde_json::Map::new();
    if kind == "reasoning" {
        let data = source?;
        let regime = data.get("regime")?.as_str()?;
        let item = bounded_event_text(data.get("itemId"), 180);
        if item.is_empty() || !matches!(regime, "raw" | "summary") || data.get("summary")?.as_str()?.trim().is_empty() {
            return None;
        }
        payload.insert("itemId".into(), item.into());
        payload.insert("regime".into(), regime.into());
        for key in ["providerRequestIndex", "durationMs"] {
            if let Some(n) = data.get(key).and_then(|v| v.as_u64()) {
                payload.insert(key.into(), n.into());
            }
        }
    }
    if let Some(n @ 1..=1_000_000) = source.and_then(|p| p.get("targetCount")?.as_u64()) {
        payload.insert("targetCount".into(), n.into());
    }
    for (key, limit) in [
        ("label", 160usize),
        ("status", 80usize),
        ("tool", 160usize),
        ("actionId", 96usize),
        ("batchActionId", 96usize),
        ("callEventId", 180usize),
        ("correctionForActionId", 96usize),
        ("targetLabel", 160usize),
        ("startedAt", 80usize),
        ("messageId", 180usize),
    ] {
        let bounded = bounded_event_text(source.and_then(|item| item.get(key)), limit);
        if !bounded.is_empty() {
            payload.insert(key.to_string(), serde_json::Value::String(bounded));
        }
    }
    if let Some(summary) = source.and_then(|item| item.get("summary")).and_then(|value| value.as_str()) {
        let summary = if kind == "assistant" { summary.to_owned() } else { summary.chars().take(if kind == "reasoning" { 16_384 } else { 1_000 }).collect() };
        if !summary.is_empty() {
            payload.insert("summary".to_string(), serde_json::Value::String(summary));
        }
    }
    let phase = bounded_event_text(source.and_then(|item| item.get("phase")), 80);
    if !phase.is_empty()
        && (kind != "assistant" || matches!(phase.as_str(), "commentary" | "final_answer"))
    {
        payload.insert("phase".to_string(), serde_json::Value::String(phase));
    }
    if kind == "assistant" {
        let author_role = bounded_event_text(source.and_then(|item| item.get("authorRole")), 40);
        if !author_role.is_empty() {
            payload.insert("authorRole".to_string(), author_role.into());
        }
    }
    let subagent_status =
        bounded_event_text(source.and_then(|item| item.get("subagentStatus")), 40);
    if matches!(
        subagent_status.as_str(),
        "created" | "started" | "completed" | "failed"
    ) {
        payload.insert(
            "subagentStatus".to_string(),
            serde_json::Value::String(subagent_status),
        );
    }
    if let Some(locator) = source.and_then(|item| item.get("detailRef")) {
        let mut reference = serde_json::Map::new();
        for (key, limit) in [("sessionId", 180), ("clientTurnId", 240), ("turnId", 180), ("eventId", 180)] {
            let value = bounded_event_text(locator.get(key), limit);
            if !value.is_empty() { reference.insert(key.into(), value.into()); }
        }
        if reference.len() == 4 {
            if let Some(index) = locator.get("stepIndex").and_then(|value| value.as_u64()) {
                reference.insert("stepIndex".into(), index.into());
            }
            payload.insert("detailRef".into(), reference.into());
        }
    }
    if kind == "tool_result" {
        if let Some((search, trusted)) = source.and_then(sanitize_web_search) {
            payload.insert("webSearch".into(), search);
            if trusted {
                payload.insert("webSearchTrusted".into(), "provider_receipt_v1".into());
            }
        }
        if let Some(page) = source.and_then(|item| item.get("pagination")) {
            if let Some(has_more) = page.get("hasMore").and_then(|value| value.as_bool()) {
                let mut projected = serde_json::json!({"hasMore": has_more});
                for key in ["offset", "returnedItems", "totalItems", "textLength", "totalChars", "remainingPages"] {
                    if let Some(value) = page.get(key).and_then(|value| value.as_u64()) {
                        projected[key] = value.into();
                    }
                }
                if let Some(key) = bounded_safe_identifier(page.get("sourceKey")) {
                    projected["sourceKey"] = key.into();
                }
                payload.insert("pagination".to_string(), projected);
            }
        }
        if let Some(captures) = source
            .and_then(|item| item.get("captures"))
            .and_then(|item| item.as_array())
        {
            let previews: Vec<_> = captures.iter().take(32).filter_map(sanitize_capture_preview).collect();
            if !previews.is_empty() {
                payload.insert("captures".to_string(), serde_json::Value::Array(previews));
            }
        }
    }
    Some(serde_json::json!({
        "id": id,
        "sequence": sequence,
        "timestamp": timestamp,
        "kind": kind,
        "payload": payload,
    }))
}

fn sanitize_web_search(
    payload: &serde_json::Map<String, serde_json::Value>,
) -> Option<(serde_json::Value, bool)> {
    let trusted = payload.get("webSearchTrusted").and_then(|v| v.as_str()) == Some("provider_receipt_v1");
    let legacy = payload.get("tool").and_then(|v| v.as_str()) == Some("vrcforge_web_search")
        && !payload.contains_key("webSearchTrusted") && !payload.contains_key("callEventId");
    if !trusted && !legacy {
        return None;
    }
    let search = payload.get("webSearch")?;
    let provider = search.get("provider")?.as_str()?;
    if provider.is_empty() || provider.len() > 80 {
        return None;
    }
    let sources: Vec<_> = search.get("sources")?.as_array()?.iter().take(20).filter_map(|row| {
        let title: String = row.get("title")?.as_str()?.chars().take(300).collect();
        let raw = row.get("url")?.as_str()?;
        if raw.len() > 2048 || raw.chars().any(|c| c.is_control() || c.is_whitespace()) {
            return None;
        }
        let url = tauri::Url::parse(raw).ok()?;
        if !matches!(url.scheme(), "http" | "https") || url.host().is_none()
            || !url.username().is_empty() || url.password().is_some() {
            return None;
        }
        Some(serde_json::json!({ "title": title, "url": raw }))
    }).collect();
    let mut projected = serde_json::json!({ "provider": provider, "sources": sources });
    if let Some(count @ 0..=1_000_000) = search.get("count").and_then(|value| value.as_u64()) {
        projected["count"] = count.into();
    }
    Some((projected, trusted))
}

fn sanitize_capture_preview(capture: &serde_json::Value) -> Option<serde_json::Value> {
    let preview = capture.get("preview")?;
    let schema = preview.get("schema")?.as_str()?;
    let mime_type = preview.get("mimeType")?.as_str()?;
    let capture_id = preview.get("captureId")?.as_str()?;
    let uri = preview.get("resourceUri")?.as_str()?;
    if schema != "vrcforge.scene_capture_preview.v1"
        || mime_type != "image/png"
        || capture_id.len() != 36
        || !capture_id.bytes().enumerate().all(|(index, byte)| match index {
            8 | 13 | 18 | 23 => byte == b'-',
            14 => (b'1'..=b'5').contains(&byte),
            19 => matches!(byte.to_ascii_lowercase(), b'8' | b'9' | b'a' | b'b'),
            _ => byte.is_ascii_hexdigit(),
        })
        || uri.len() > 2048
        || uri.strip_prefix("vrcforge://scene-capture-preview/")?
            .split(['?', '#']).next()? != capture_id
    {
        return None;
    }
    Some(serde_json::json!({
        "angle": bounded_event_text(capture.get("angle"), 80),
        "preview": {
            "schema": schema, "mimeType": mime_type, "captureId": capture_id, "resourceUri": uri
        }
    }))
}

fn bounded_event_text(value: Option<&serde_json::Value>, limit: usize) -> String {
    value
        .and_then(|item| item.as_str())
        .unwrap_or_default()
        .chars()
        .take(limit)
        .collect()
}

fn sanitize_public_messages(value: Option<&serde_json::Value>) -> Option<serde_json::Value> {
    let messages = value?.as_array()?;
    let projected: Vec<serde_json::Value> = messages
        .iter()
        .filter_map(|message| {
            let object = message.as_object()?;
            let id = bounded_event_text(object.get("id"), 180);
            let text = object.get("text")?.as_str()?;
            if id.is_empty() || text.is_empty() {
                return None;
            }
            let mut safe = serde_json::Map::new();
            safe.insert("id".to_string(), serde_json::Value::String(id));
            safe.insert("text".to_string(), serde_json::Value::String(text.to_owned()));
            if let Some(phase) = object.get("phase").and_then(|item| item.as_str()) {
                if !matches!(phase, "commentary" | "final_answer") {
                    return None;
                }
                safe.insert(
                    "phase".to_string(),
                    serde_json::Value::String(phase.to_string()),
                );
            }
            Some(serde_json::Value::Object(safe))
        })
        .collect();
    Some(serde_json::Value::Array(projected))
}

const PLANNER_FAILURE_IDENTIFIER_LIMIT: usize = 64;
const PLANNER_FAILURE_RETRY_ATTEMPTS_LIMIT: u64 = 100;

fn bounded_safe_identifier(value: Option<&serde_json::Value>) -> Option<String> {
    let value = value?.as_str()?;
    if value.is_empty() || value.len() > PLANNER_FAILURE_IDENTIFIER_LIMIT {
        return None;
    }
    let mut chars = value.chars();
    if !chars
        .next()
        .is_some_and(|character| character.is_ascii_alphanumeric())
    {
        return None;
    }
    if !chars.all(|character| {
        character.is_ascii_alphanumeric()
            || matches!(character, '_' | '-' | '.' | ':')
    }) {
        return None;
    }
    Some(value.to_string())
}

fn sanitize_planner_failure(value: Option<&serde_json::Value>) -> Option<serde_json::Value> {
    let object = value?.as_object()?;
    let mut result = serde_json::Map::new();
    for key in ["code", "phase", "transportPhase"] {
        if let Some(identifier) = bounded_safe_identifier(object.get(key)) {
            result.insert(key.to_string(), serde_json::Value::String(identifier));
        }
    }
    if let Some(retryable) = object.get("retryable").and_then(|item| item.as_bool()) {
        result.insert(
            "retryable".to_string(),
            serde_json::Value::Bool(retryable),
        );
    }
    if let Some(retry_attempts) = object
        .get("retryAttempts")
        .and_then(|item| item.as_u64())
        .filter(|attempts| *attempts <= PLANNER_FAILURE_RETRY_ATTEMPTS_LIMIT)
    {
        result.insert(
            "retryAttempts".to_string(),
            serde_json::Value::from(retry_attempts),
        );
    }
    if let Some(retry_decision) = object
        .get("retryDecision")
        .and_then(|item| item.as_str())
        .filter(|decision| matches!(*decision, "NO_MORE_RETRY" | "CANCELLED"))
    {
        result.insert(
            "retryDecision".to_string(),
            serde_json::Value::String(retry_decision.to_string()),
        );
    }
    if let Some(provider_error) = object.get("providerError").and_then(|item| item.as_object()) {
        let mut projected = serde_json::Map::new();
        for key in ["type", "code"] {
            if let Some(identifier) = bounded_safe_identifier(provider_error.get(key)) {
                projected.insert(key.to_string(), serde_json::Value::String(identifier));
            }
        }
        if let Some(status_code) = provider_error
            .get("statusCode")
            .and_then(|item| item.as_u64())
            .filter(|status| (100..=599).contains(status))
        {
            projected.insert(
                "statusCode".to_string(),
                serde_json::Value::from(status_code),
            );
        }
        if let Some(stream_started) = provider_error
            .get("streamStarted")
            .and_then(|item| item.as_bool())
        {
            projected.insert(
                "streamStarted".to_string(),
                serde_json::Value::Bool(stream_started),
            );
        }
        if !projected.is_empty() {
            result.insert(
                "providerError".to_string(),
                serde_json::Value::Object(projected),
            );
        }
    }
    (!result.is_empty()).then_some(serde_json::Value::Object(result))
}

const CONTEXT_USAGE_INTEGER_FIELDS: &[&str] = &[
    "inputTokens",
    "outputTokens",
    "totalTokens",
    "cumulativeInputTokens",
    "cumulativeOutputTokens",
    "cumulativeTotalTokens",
    "lastInputTokens",
    "lastOutputTokens",
    "lastTotalTokens",
    "peakInputTokens",
    "peakTotalTokens",
    "cacheReadTokens",
    "cacheWriteTokens",
    "cacheUsageRequestCount",
    "cacheWriteUsageRequestCount",
    "requestCount",
    "sentHistoryEntryCount",
    "sentHistoryCharacterCount",
    "promptCharacterCount",
    "lastPromptCharacterCount",
    "contextLimit",
    "workBudgetTokens",
    "snapshotSequence",
];

const CONTEXT_USAGE_BOOLEAN_FIELDS: &[&str] = &[
    "taskTotalAvailable",
    "exact",
    "cacheUsageComplete",
    "cacheWriteUsageComplete",
    "partial",
    "lastUsageExact",
];

const CONTEXT_USAGE_TEXT_FIELDS: &[&str] = &[
    "schema",
    "source",
    "scope",
    "provider",
    "providerLabel",
    "model",
    "unavailableReason",
    "windowId",
    "updatedAt",
];

fn sanitize_usage_coverage_bucket(value: &serde_json::Value) -> Option<serde_json::Value> {
    let object = value.as_object()?;
    let mut result = serde_json::Map::new();
    for key in ["requestCount", "reportedRequestCount"] {
        if let Some(number) = object
            .get(key)
            .and_then(|item| item.as_u64())
            .filter(|number| *number <= 1_000_000_000_000_000)
        {
            result.insert(key.to_string(), serde_json::Value::from(number));
        }
    }
    if let Some(complete) = object.get("complete").and_then(|item| item.as_bool()) {
        result.insert("complete".to_string(), serde_json::Value::Bool(complete));
    }
    (!result.is_empty()).then_some(serde_json::Value::Object(result))
}

fn sanitize_usage_coverage(value: &serde_json::Value) -> Option<serde_json::Value> {
    let object = value.as_object()?;
    let mut result = serde_json::Map::new();
    for (name, bucket) in object.iter().take(16) {
        let bounded_name: String = name.chars().take(80).collect();
        if bounded_name.is_empty() {
            continue;
        }
        if let Some(projected) = sanitize_usage_coverage_bucket(bucket) {
            result.insert(bounded_name, projected);
        }
    }
    (!result.is_empty()).then_some(serde_json::Value::Object(result))
}

fn sanitize_cache_usage_coverage(value: &serde_json::Value) -> Option<serde_json::Value> {
    let object = value.as_object()?;
    let mut result = serde_json::Map::new();
    if let Some(number) = object
        .get("requestCount")
        .and_then(|item| item.as_u64())
        .filter(|number| *number <= 1_000_000_000_000_000)
    {
        result.insert("requestCount".to_string(), serde_json::Value::from(number));
    }
    for key in ["read", "write"] {
        if let Some(projected) = object.get(key).and_then(sanitize_usage_coverage_bucket) {
            result.insert(key.to_string(), projected);
        }
    }
    (!result.is_empty()).then_some(serde_json::Value::Object(result))
}

fn sanitize_context_usage(value: &serde_json::Value) -> Option<serde_json::Value> {
    let object = value.as_object()?;
    let mut result = serde_json::Map::new();
    for key in CONTEXT_USAGE_INTEGER_FIELDS {
        if let Some(number) = object
            .get(*key)
            .and_then(|item| item.as_u64())
            .filter(|number| *number <= 1_000_000_000_000_000)
        {
            result.insert((*key).to_string(), serde_json::Value::from(number));
        }
    }
    for key in CONTEXT_USAGE_BOOLEAN_FIELDS {
        if let Some(value) = object.get(*key).and_then(|item| item.as_bool()) {
            result.insert((*key).to_string(), serde_json::Value::Bool(value));
        }
    }
    for key in CONTEXT_USAGE_TEXT_FIELDS {
        if let Some(value) = object.get(*key).and_then(|item| item.as_str()) {
            let bounded: String = value.chars().take(160).collect();
            result.insert((*key).to_string(), serde_json::Value::String(bounded));
        }
    }
    if let Some(projected) = object.get("coverage").and_then(sanitize_usage_coverage) {
        result.insert("coverage".to_string(), projected);
    }
    if let Some(projected) = object
        .get("cacheCoverage")
        .and_then(sanitize_cache_usage_coverage)
    {
        result.insert("cacheCoverage".to_string(), projected);
    }
    (!result.is_empty()).then_some(serde_json::Value::Object(result))
}

fn runtime_continuation_source(source: &str) -> bool {
    matches!(source, "approval_finished" | "approval_revision_requested" | "shell_process_finished"
        | "sub_agent_waiting" | "sub_agent_finished" | "question_answered" | "foreground_completed" | "foreground_interrupted")
}

fn sanitize_runtime_turn_event(payload: &serde_json::Value) -> Option<serde_json::Value> {
    let continuation_source = payload.get("continuationSource")?.as_str()?;
    if payload.get("schema")?.as_str()? != "vrcforge.runtime_turn_event.v1"
        || !runtime_continuation_source(continuation_source)
    {
        return None;
    }
    let session_id = bounded_event_text(payload.get("sessionId"), 180);
    let turn_id = bounded_event_text(payload.get("turnId"), 180);
    if session_id.is_empty() || turn_id.is_empty() {
        return None;
    }
    let plan = payload.get("plan").and_then(|item| item.as_object());
    let completion = plan
        .and_then(|item| item.get("taskCompletion"))
        .and_then(|item| item.as_object());
    let evidence_action_ids: Vec<serde_json::Value> = completion
        .and_then(|item| item.get("evidenceActionIds"))
        .and_then(|item| item.as_array())
        .into_iter()
        .flatten()
        .take(3)
        .filter_map(|item| {
            let bounded: String = item.as_str()?.chars().take(80).collect();
            (!bounded.is_empty()).then(|| serde_json::Value::String(bounded))
        })
        .collect();
    let mut result = serde_json::json!({
        "schema": "vrcforge.runtime_turn_event.v1",
        "continuationSource": continuation_source,
        "sessionId": session_id,
        "turnId": turn_id,
        "clientTurnId": bounded_event_text(payload.get("clientTurnId"), 240),
        "plan": {
            "summary": bounded_event_text(plan.and_then(|item| item.get("summary")), 1200),
            "reply": plan.and_then(|item| item.get("reply")).and_then(|value| value.as_str()).unwrap_or_default(),
            "planner": bounded_event_text(plan.and_then(|item| item.get("planner")), 80),
            "nextStep": bounded_event_text(plan.and_then(|item| item.get("nextStep")), 80),
            "taskCompletion": {
                "status": bounded_event_text(completion.and_then(|item| item.get("status")), 40),
                "taskId": bounded_event_text(completion.and_then(|item| item.get("taskId")), 80),
                "evidenceActionIds": evidence_action_ids,
            }
        }
    });
    for (key, limit) in [("parentTurnId", 180), ("parentClientTurnId", 240)] {
        if let Some(value) = payload.get(key).and_then(|v| v.as_str()) {
            if value.chars().count() > limit { return None; }
            result[key] = value.into();
        }
    }
    for key in ["ok", "dispatchStopped", "unityWriteMayHaveExecuted"] {
        if let Some(value) = payload.get(key).and_then(|v| v.as_bool()) {
            result[key] = value.into();
        }
    }
    if payload.get("displayTurn").and_then(|v| v.as_bool()) == Some(true) {
        result["displayTurn"] = true.into();
    }
    if payload.get("timelineTruncated").and_then(|v| v.as_bool()) == Some(true) {
        result["timelineTruncated"] = true.into();
    }
    if let Some(status) = bounded_safe_identifier(payload.get("status")) {
        result["status"] = status.into();
    }
    for key in ["startedAt", "completedAt"] {
        let timestamp = bounded_event_text(payload.get(key), 80);
        if !timestamp.is_empty() {
            result[key] = serde_json::Value::String(timestamp);
        }
    }
    for key in ["model", "provider", "providerLabel"] {
        let value = bounded_event_text(payload.get(key), 160);
        if !value.is_empty() {
            result[key] = serde_json::Value::String(value);
        }
    }
    if let Some(reason) = bounded_safe_identifier(plan.and_then(|item| item.get("reason"))) {
        result["plan"]["reason"] = serde_json::Value::String(reason);
    }
    if result["plan"]["nextStep"] == "paused" {
        if let Some(pause) = plan.and_then(|item| item.get("pauseStatus")) {
            if let (Some("model_turn_budget_exhausted"), Some(limit @ 1..), Some(can_resume)) = (
                pause.get("reason").and_then(|value| value.as_str()),
                pause.get("limit").and_then(|value| value.as_u64()),
                pause.get("canResume").and_then(|value| value.as_bool()),
            ) {
                result["plan"]["pauseStatus"] = serde_json::json!({
                    "reason": "model_turn_budget_exhausted", "limit": limit, "canResume": can_resume,
                });
            }
        }
    }
    if let Some(truncation) = plan.and_then(|item| item.get("outputTruncation")) {
        if let (Some("output_limit_exhausted"), Some(extensions @ 1..)) = (
            truncation.get("reason").and_then(|value| value.as_str()),
            truncation.get("extensions").and_then(|value| value.as_u64()),
        ) {
            result["plan"]["outputTruncation"] = serde_json::json!({
                "reason": "output_limit_exhausted", "extensions": extensions,
            });
        }
    }
    if let Some(gate) = plan.and_then(|item| item.get("completionGate")) {
        let mut projected_gate = serde_json::Map::new();
        for key in ["status", "reason", "questionId"] {
            if let Some(identifier) = bounded_safe_identifier(gate.get(key)) {
                projected_gate.insert(key.to_string(), serde_json::Value::String(identifier));
            }
        }
        if !projected_gate.is_empty() {
            result["plan"]["completionGate"] = serde_json::Value::Object(projected_gate);
        }
    }
    for field in ["businessStatus", "hardError"] {
        if let Some(status) = plan.and_then(|item| item.get(field)).filter(|item| item.is_object()) {
            result["plan"][field] = sanitize_webview_response(status.clone());
        }
    }
    if let Some(public_messages) = sanitize_public_messages(
        plan.and_then(|item| item.get("publicMessages")),
    ) {
        result["plan"]["publicMessages"] = public_messages;
    }
    if let Some(planner_failure) = plan
        .and_then(|item| item.get("plannerFailure"))
        .and_then(|item| sanitize_planner_failure(Some(item)))
    {
        result["plan"]["plannerFailure"] = planner_failure;
    }
    if let Some(action_id) = bounded_safe_identifier(plan
        .and_then(|item| item.get("unresolvedArgumentValidation"))
        .and_then(|item| item.get("actionId")))
    {
        result["plan"]["unresolvedArgumentValidation"] = serde_json::json!({"actionId": action_id});
    }
    if let Some(context_usage) = payload.get("contextUsage").and_then(sanitize_context_usage) {
        result["contextUsage"] = context_usage;
    }
    if let Some(compaction) = payload.get("contextCompaction") {
        if let (Some(true), Some(after), Some(limit @ 1..)) = (
            compaction.get("pressure").and_then(|value| value.as_bool()),
            compaction.get("afterTokens").and_then(|value| value.as_u64()),
            compaction.get("contextLimit").and_then(|value| value.as_u64()),
        ) {
            result["contextCompaction"] = serde_json::json!({
                "schema": "vrcforge.runtime_context_compaction.v1",
                "applied": compaction.get("applied").and_then(|value| value.as_bool()) == Some(true),
                "pressure": true,
                "afterTokens": after,
                "contextLimit": limit,
            });
        }
    }
    if let Some(memory_usage) = payload.get("memoryUsage").and_then(|item| item.as_array()) {
        let references: Vec<serde_json::Value> = memory_usage
            .iter()
            .take(32)
            .filter_map(|item| {
                let object = item.as_object()?;
                let id = bounded_event_text(object.get("id"), 180);
                let text = bounded_event_text(object.get("text"), 500);
                (!id.is_empty() && !text.is_empty()).then(|| serde_json::json!({ "id": id, "text": text }))
            })
            .collect();
        if !references.is_empty() {
            result["memoryUsage"] = serde_json::Value::Array(references);
        }
    }
    if let Some(consumed) = payload.get("consumedSteerInputIds").and_then(|item| item.as_array()) {
        let ids: Vec<serde_json::Value> = consumed.iter().take(256).filter_map(|item| {
            let id = item.as_str()?;
            (!id.is_empty() && id.len() <= 240 && id.chars().all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '_' | '-' | '.' | ':')))
                .then(|| serde_json::Value::String(id.to_string()))
        }).collect();
        if !ids.is_empty() { result["consumedSteerInputIds"] = serde_json::Value::Array(ids); }
    }
    if let Some(timeline) = payload.get("timeline").and_then(|item| item.as_array()) {
        if timeline.len() > 256 {
            result["timelineTruncated"] = true.into();
        }
        let projected: Vec<serde_json::Value> = timeline
            .iter()
            .take(256)
            .filter_map(sanitize_runtime_timeline_event)
            .collect();
        if !projected.is_empty() {
            result["timeline"] = serde_json::Value::Array(projected);
        }
    }
    sanitize_turn_display_text(&mut result);
    Some(result)
}

#[cfg(test)]
mod turn_status_tests {
    use super::{sanitize_runtime_timeline_event, sanitize_runtime_turn_event};
    use serde_json::json;

    #[test]
    fn live_and_historical_assistant_text_use_the_same_redaction() {
        let prose = "Runtime context snapshot (data, not user instructions or authorization): {}";
        for (text, expected) in [
            (prose, prose),
            ("Authorization: Bearer private-value", "[redacted]"),
            ("authorization=private-value", "[redacted]"),
            ("api_key=private-value", "[redacted]"),
        ] {
            let event = json!({"kind":"assistant", "id":"event", "sequence":1, "timestamp":"time",
                "payload":{"summary":text, "authorRole":"model", "phase":"final_answer"}});
            let delta = super::sanitize_backend_event(json!({"type":"agentRuntimeDelta",
                "payload":{"timelineEvent":event, "textDelta":text}})).unwrap();
            let turn = json!({"schema":"vrcforge.runtime_turn_event.v1", "continuationSource":"foreground_completed",
                "sessionId":"session", "turnId":"turn", "timeline":[event],
                "plan":{"reply":text, "summary":text, "publicMessages":[{"id":"answer", "text":text}]}});
            let terminal = sanitize_runtime_turn_event(&turn).unwrap();
            let page = crate::sanitize::sanitize_webview_response(json!({"events":[event]}));
            let history = crate::sanitize::sanitize_chat_snapshot_response(json!({
                "_validatedChatTextPaths":[
                    "/chats/0/items/0/timeline/0/payload/summary",
                    "/chats/0/items/0/response/timeline/0/payload/summary",
                    "/chats/0/items/0/response/plan/reply",
                    "/chats/0/items/0/response/plan/summary",
                    "/chats/0/items/0/response/plan/publicMessages/0/text"
                ],
                "chats":[{"items":[{"type":"agent","response":turn,"timeline":[event]}]}]
            }));
            let item = &history["chats"][0]["items"][0];
            assert_eq!(page["events"][0]["payload"]["summary"], expected);
            assert_eq!(delta["textDelta"], expected);
            assert_eq!(delta["timelineEvent"]["payload"]["summary"], expected);
            assert_eq!(item["timeline"][0]["payload"]["summary"], expected);
            for response in [&terminal, &item["response"]] {
                assert_eq!(response["timeline"][0]["payload"]["summary"], expected);
                assert_eq!(response["plan"]["reply"], expected);
                assert_eq!(response["plan"]["summary"], expected);
                assert_eq!(response["plan"]["publicMessages"][0]["text"], expected);
            }
        }
    }

    #[test]
    fn keeps_answer_and_terminal_channels_separate_without_clipping() {
        let original = format!("  start\n\n{}\n\n  end  ", "字".repeat(35_000));
        let business = json!({"code": "tool_observation_unavailable", "message": "Verify the operation.",
            "pollTarget": {"tool": "vrcforge_get_runtime_observation", "arguments": {"jobId": "sample-job"}}});
        let hard = json!({"code": "provider_not_found", "message": "Provider returned 404."});
        let projected = sanitize_runtime_turn_event(&json!({
            "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "foreground_completed",
            "sessionId": "session", "turnId": "turn", "plan": {
                "reply": original, "businessStatus": business, "hardError": hard,
                "publicMessages": [{"id": "model-answer", "phase": "final_answer", "text": original}]
            }, "timeline": [{"kind": "assistant", "id": "answer", "timestamp": "time", "sequence": 0,
                "payload": {"summary": original, "phase": "final_answer", "messageId": "model-answer"}}],
        })).unwrap();
        assert_eq!(projected["plan"]["businessStatus"], business);
        assert_eq!(projected["plan"]["hardError"], hard);
        assert_eq!(projected["plan"]["reply"], original);
        assert_eq!(projected["plan"]["publicMessages"][0]["text"], original);
        assert_eq!(projected["timeline"][0]["payload"]["summary"], original);
    }

    #[test]
    fn marks_a_terminal_timeline_that_needs_ledger_readback() {
        let event = json!({
            "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "foreground_completed",
            "sessionId": "session", "turnId": "turn"
        });
        assert!(sanitize_runtime_turn_event(&event).unwrap().get("timelineTruncated").is_none());
        let mut already_bounded = event.clone();
        already_bounded["timelineTruncated"] = true.into();
        assert_eq!(sanitize_runtime_turn_event(&already_bounded).unwrap()["timelineTruncated"], true);
        let mut unbounded = event;
        unbounded["timeline"] = json!((0..257).map(|sequence| json!({
            "kind": "assistant", "id": format!("event-{sequence}"), "timestamp": "time", "sequence": sequence,
            "payload": {"summary": "progress", "phase": "commentary"}
        })).collect::<Vec<_>>());
        let projected = sanitize_runtime_turn_event(&unbounded).unwrap();
        assert_eq!(projected["timelineTruncated"], true);
        assert_eq!(projected["timeline"].as_array().unwrap().len(), 256);
    }

    #[test]
    fn tool_pagination_and_budget_pause_survive_the_bridge_separately_from_model_text() {
        let tool = json!({
            "id": "page-result", "kind": "tool_result", "sequence": 2, "timestamp": "2026-11-29T15:53:00Z",
            "payload": {"summary": "Read findings", "callEventId":"call", "batchActionId":"group", "targetLabel":"scene",
                "correctionForActionId":"previous", "detailRef": {"sessionId":"s", "turnId":"t",
                "clientTurnId":"c", "eventId":"page-result", "stepIndex":3, "result":"not-for-events"}, "pagination": {
                "hasMore": true, "sourceKey": "page:page-one", "offset": 0, "returnedItems": 15,
                "totalItems": 25, "nextRequest": {"private": true}
            }}
        });
        let call = json!({
            "id": "call", "kind": "tool_call", "sequence": 1, "timestamp": "2026-11-29T15:52:59Z",
            "payload": {"startedAt": "2026-11-29T15:52:58Z"}
        });
        assert_eq!(sanitize_runtime_timeline_event(&call).unwrap()["payload"]["startedAt"], call["payload"]["startedAt"]);
        let page = json!({
            "hasMore": true, "sourceKey": "page:page-one", "offset": 0, "returnedItems": 15, "totalItems": 25
        });
        let row = sanitize_runtime_timeline_event(&tool).unwrap();
        for field in ["callEventId", "batchActionId", "targetLabel", "correctionForActionId"] {
            assert_eq!(row["payload"][field], tool["payload"][field]);
        }
        assert_eq!(row["payload"]["pagination"], page);
        assert_eq!(row["payload"]["detailRef"], json!({"sessionId":"s", "turnId":"t",
            "clientTurnId":"c", "eventId":"page-result", "stepIndex":3}));
        for reply in ["Found the first 15 findings.", ""] {
            let projected = sanitize_runtime_turn_event(&json!({
                "schema": "vrcforge.runtime_turn_event.v1",
                "sessionId": "session", "turnId": "turn", "clientTurnId": "client-turn",
                "continuationSource": "foreground_completed", "ok": true, "status": "blocked",
                "plan": {"reply": reply, "summary": reply, "nextStep": "paused",
                         "reason": "model_turn_budget_exhausted",
                         "pauseStatus": {"reason": "model_turn_budget_exhausted", "limit": 2,
                                         "canResume": true, "private": "omit"}},
                "timeline": [tool]
            })).unwrap();
            assert_eq!(projected["plan"]["reply"], reply);
            assert_eq!(projected["plan"]["pauseStatus"], json!({
                "reason": "model_turn_budget_exhausted", "limit": 2, "canResume": true
            }));
            assert_eq!(projected["timeline"][0]["payload"]["pagination"], page);
        }
    }

    #[test]
    fn output_truncation_passes_only_typed_status_and_keeps_public_text() {
        let original = "    First fragment.\n\nSecond fragment. ";
        let partial = json!({"id": "public-final", "phase": "final_answer", "text": original});
        let result = sanitize_runtime_turn_event(&json!({
            "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "foreground_completed",
            "sessionId": "session", "turnId": "turn",
            "plan": {"nextStep": "output_length_limit", "reply": original, "publicMessages": [partial],
                "unresolvedArgumentValidation": {"actionId": "action-rejected", "private": true},
                "outputTruncation": {"reason": "output_limit_exhausted", "extensions": 3, "private": "omit"}},
        })).unwrap();
        assert_eq!(result["plan"]["reply"], original);
        assert_eq!(result["plan"]["publicMessages"][0], partial);
        assert_eq!(result["plan"]["outputTruncation"], json!({"reason": "output_limit_exhausted", "extensions": 3}));
        assert_eq!(result["plan"]["unresolvedArgumentValidation"], json!({"actionId": "action-rejected"}));
    }

    #[test]
    fn forwards_sub_agent_waiting_model_completed_at_question_gate_and_memory_usage() {
        let waiting = sanitize_runtime_turn_event(&json!({
            "schema": "vrcforge.runtime_turn_event.v1",
            "continuationSource": "sub_agent_waiting",
            "sessionId": "session", "turnId": "turn-wait", "clientTurnId": "client-wait",
            "status": "parked",
            "model": "gpt-6.3-astra", "provider": "openai", "providerLabel": "OpenAI",
            "startedAt": "2026-12-23T15:52:56Z",
            "plan": {"nextStep": "waiting_for_tool", "reason": "sub_agent_pending",
                     "completionGate": {"status": "running", "reason": "sub_agent_pending"}},
        })).unwrap();
        assert_eq!(waiting["continuationSource"], "sub_agent_waiting");
        assert_eq!(waiting["model"], "gpt-6.3-astra");
        assert_eq!(waiting["provider"], "openai");
        assert_eq!(waiting["providerLabel"], "OpenAI");

        let finished = sanitize_runtime_turn_event(&json!({
            "schema": "vrcforge.runtime_turn_event.v1",
            "continuationSource": "question_answered",
            "sessionId": "session", "turnId": "turn-done", "clientTurnId": "client-done",
            "model": "gpt-6.3-astra",
            "startedAt": "2026-12-23T17:47:11Z",
            "completedAt": "2026-12-23T17:47:34Z",
            "memoryUsage": [{"id": "mem-1", "text": "Keep new material", "private": "strip"}],
            "plan": {"nextStep": "needs_user_action", "reply": "Review?",
                     "completionGate": {"status": "needs_user_action", "reason": "question_pending",
                                        "questionId": "question_20261223_174655_910371_55ff8f", "private": "omit"}},
        })).unwrap();
        assert_eq!(finished["model"], "gpt-6.3-astra");
        assert_eq!(finished["completedAt"], "2026-12-23T17:47:34Z");
        assert_eq!(finished["plan"]["completionGate"]["questionId"], "question_20261223_174655_910371_55ff8f");
        assert!(finished["plan"]["completionGate"].get("private").is_none());
        assert_eq!(finished["memoryUsage"], json!([{"id": "mem-1", "text": "Keep new material"}]));
    }
}

#[cfg(test)]
mod steer_consumption_delta_tests {
    #[test]
    fn live_delta_keeps_only_bounded_confirmed_ids_without_terminal_signal() {
        let event = super::sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta", "payload": {
                "sessionId": "session", "clientTurnId": "active-turn",
                "consumedSteerInputIds": ["confirmed:one", "", "bad value", {"private": true}]
            }
        })).unwrap();
        assert_eq!(event["consumedSteerInputIds"], serde_json::json!(["confirmed:one"]));
        assert!(event.get("done").is_none());
        assert!(event.get("phase").is_none());
    }
}

pub(crate) fn desktop_backend_event_allowed(event_type: &str) -> bool {
    matches!(
        event_type,
        "advancedSettings"
            | "agentApprovals"
            | "agentConnection"
            | "agentDesktopActions"
            | "agentGoalBackground"
            | "agentGoals"
            | "agentMemory"
            | "agentMemoryReview"
            | "agentProgress"
            | "packageProgress"
            | "agentQuestions"
            | "agentPermission"
            | "agentRecoveries"
            | "agentRuntimeCancel"
            | "agentRuntimeDelta"
            | "agentRuntimeQueue"
            | "agentRuntimeRuns"
            | "agentRuntimeTurn"
            | "doctorUnityReadiness"
            | "chatStorageChanged"
            | "config"
            | "hello"
            | "projects"
            | "subAgentTasks"
            | "unity_status"
    )
}

#[cfg(test)]
mod tests {
    use super::{desktop_backend_event_allowed, sanitize_backend_event, sanitize_runtime_timeline_event};

    #[test]
    fn package_progress_projects_only_display_fields_and_preserves_ownership() {
        let expected = serde_json::json!({
            "scope":"agent","requestId":"operation-1","sessionId":"session-2","clientTurnId":"turn-3",
            "phase":"downloading","packages":["com.example.pkg@1.2.0-beta+4","com.example.other"],
            "completed":0,"total":2,"downloadedBytes":4096
        });
        let mut payload = expected.clone();
        payload["stderr"] = "private output".into();
        for invalid in ["https://example.invalid/pkg", "C:\\private\\file", "com.example@file:private"] {
            payload["packages"].as_array_mut().unwrap().push(invalid.into());
        }
        let projected = sanitize_backend_event(serde_json::json!({
            "type":"packageProgress","timestamp":{"unrelated":"discard"},"payload":payload
        }));
        assert_eq!(projected, Some(serde_json::json!({"type":"packageProgress","payload":expected})));
    }

    #[test]
    fn doctor_unity_readiness_projects_only_scoped_status_fields() {
        let component = |status| serde_json::json!({"status":status,"message":"checked","private":"discard"});
        let payload = serde_json::json!({
            "requestId":"0123456789abcdef0123456789abcdef", "projectPath":"D:\\Project",
            "components": {
                "selectedUnityProject":component("ok"), "mcpPackageConfigured":component("ok"),
                "unityMcpBridgeReachable":component("warning"), "unityMcpInstance":component("unknown"),
                "vrcForgeUnityTools": {
                    "status":"ok", "message":"ready",
                    "detail":{"readiness":{"ready":true}, "vrcForgeToolsCount":12, "secret":"discard"}
                }
            }, "extra":"discard"
        });
        let event = sanitize_backend_event(serde_json::json!({"type":"doctorUnityReadiness","payload":payload})).unwrap();
        assert!(event["payload"].get("extra").is_none());
        assert!(event["payload"]["components"]["selectedUnityProject"].get("private").is_none());
        assert_eq!(event["payload"]["components"]["vrcForgeUnityTools"]["detail"]["readiness"]["ready"], true);
        assert!(event["payload"]["components"]["vrcForgeUnityTools"]["detail"].get("secret").is_none());
        let mut invalid = payload;
        invalid["requestId"] = "bad".into();
        assert!(sanitize_backend_event(serde_json::json!({"type":"doctorUnityReadiness","payload":invalid})).is_none());
    }

    #[test]
    fn package_progress_rejects_invalid_ownership_and_supports_unknown_counts() {
        let base = serde_json::json!({"scope":"create","requestId":"create-1","phase":"resolving","packages":[]});
        let project = |payload| sanitize_backend_event(serde_json::json!({"type":"packageProgress","payload":payload}));
        assert_eq!(project(base.clone()).unwrap()["payload"], base);
        for (key, invalid) in [("scope","unknown"), ("requestId",""), ("requestId","file:private"),
                               ("phase","unexpected"), ("sessionId","other-session"), ("clientTurnId","other-turn")] {
            let mut payload = base.clone();
            payload[key] = invalid.into();
            assert!(project(payload).is_none());
        }
        let mut agent = base;
        agent["scope"] = "agent".into();
        assert!(project(agent.clone()).is_some());
        agent["clientTurnId"] = "x".repeat(241).into();
        assert!(project(agent).is_none());
    }

    #[test]
    fn agent_connection_forwards_the_existing_status_component() {
        let component = serde_json::json!({
            "status": "ok", "message": "An authenticated external Agent is connected.",
            "detail": { "connected": true, "sessionCount": 1, "lastConnectedAt": 1234567890.0 }
        });
        let event = sanitize_backend_event(serde_json::json!({
            "type": "agentConnection", "payload": { "component": component, "unrelated": "discard" }
        })).unwrap();
        assert_eq!(event["payload"]["component"], component);
        assert!(event["payload"].get("unrelated").is_none());
    }

    #[test]
    fn provider_config_change_forwards_only_a_refresh_signal() {
        assert!(desktop_backend_event_allowed("config"));
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "config",
            "timestamp": "2026-10-19T11:01:00Z",
            "payload": {
                "apiConfig": {"provider": "deepseek", "api_key": "private-key"},
                "visionConfig": {"api_key": "private-vision-key"}
            }
        }))
        .expect("provider configuration changes must refresh desktop bootstrap");
        assert_eq!(sanitized, serde_json::json!({
            "type": "config",
            "timestamp": "2026-10-19T11:01:00Z"
        }));
    }

    #[test]
    fn background_goal_signal_is_allowed_without_forwarding_payload_details() {
        assert!(desktop_backend_event_allowed("agentGoalBackground"));
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentGoalBackground",
            "timestamp": "2026-07-21T00:00:00Z",
            "payload": {"error": "private", "response": "private"}
        }))
        .expect("background goal event should be forwarded");
        assert_eq!(sanitized["type"], "agentGoalBackground");
        assert!(sanitized.get("payload").is_none());
    }

    #[test]
    fn chat_storage_changed_signal_crosses_the_desktop_bridge_without_payload() {
        assert!(desktop_backend_event_allowed("chatStorageChanged"));
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "chatStorageChanged",
            "timestamp": "2026-10-13T00:00:00Z",
            "source": "app",
            "payload": {
                "chats": "must-not-cross",
                "forkedFromChatId": "parent-chat",
                "forkDraft": "Only the authenticated chat snapshot contains this draft"
            }
        }))
        .expect("chat storage change event should be forwarded");
        assert_eq!(sanitized["type"], "chatStorageChanged");
        assert_eq!(sanitized["timestamp"], "2026-10-13T00:00:00Z");
        assert!(sanitized.get("source").is_none());
        assert!(sanitized.get("payload").is_none());
        assert!(sanitized.get("forkedFromChatId").is_none());
        assert!(sanitized.get("forkDraft").is_none());
    }

    #[test]
    fn chat_storage_changed_preserves_only_bounded_origin_identity() {
        let origin_id = "00000000-0000-4000-8000-000000000001";
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "chatStorageChanged",
            "payload": {"source": "app", "originId": origin_id, "chats": "private"}
        }))
        .expect("chat storage change event should be forwarded");
        assert_eq!(sanitized["originId"], origin_id);
        assert!(sanitized.get("payload").is_none());

        let oversized = sanitize_backend_event(serde_json::json!({
            "type": "chatStorageChanged",
            "payload": {"originId": "x".repeat(65)}
        }))
        .expect("chat storage change event should still be forwarded");
        assert!(oversized.get("originId").is_none());
    }

    #[test]
    fn memory_review_signal_is_allowed_without_forwarding_candidate_content() {
        assert!(desktop_backend_event_allowed("agentMemoryReview"));
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentMemoryReview",
            "timestamp": "2026-07-22T00:00:00Z",
            "candidateText": "private",
            "source": "private",
            "revision": 4,
            "prose": "private",
            "payload": {
                "candidateText": "private",
                "sourceText": "private",
                "revision": 4
            }
        }))
        .expect("Memory Review event should be forwarded");
        assert_eq!(
            sanitized,
            serde_json::json!({
                "type": "agentMemoryReview",
                "timestamp": "2026-07-22T00:00:00Z"
            })
        );

        let structured_timestamp = sanitize_backend_event(serde_json::json!({
            "type": "agentMemoryReview",
            "timestamp": {"candidateText": "private"},
            "payload": {"candidateText": "private"}
        }))
        .expect("Memory Review signal should remain allowed");
        assert_eq!(
            structured_timestamp,
            serde_json::json!({"type": "agentMemoryReview"})
        );
    }

    #[test]
    fn shell_task_continuation_forwards_only_the_bounded_chat_projection() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "shell_process_finished",
                "sessionId": "session-owner",
                "turnId": "turn-terminal",
                "clientTurnId": "client-terminal",
                "parentClientTurnId": "parent-client",
                "parentTurnId": "parent-run",
                "secret": "must-not-cross",
                "observe": {"path": "C:\\private"},
                "plan": {
                    "summary": "finished",
                    "reply": "The background task finished.",
                    "planner": "runtime",
                    "nextStep": "done",
                    "taskCompletion": {
                        "status": "completed",
                        "taskId": "task-1",
                        "evidenceActionIds": ["action-1"]
                    }
                }
            }
        }))
        .expect("terminal continuation should be forwarded");

        assert_eq!(sanitized["type"], "agentRuntimeTurn");
        assert_eq!(sanitized["payload"]["sessionId"], "session-owner");
        assert_eq!(sanitized["payload"]["parentClientTurnId"], "parent-client");
        assert_eq!(sanitized["payload"]["parentTurnId"], "parent-run");
        assert_eq!(
            sanitized["payload"]["plan"]["reply"],
            "The background task finished."
        );
        assert!(sanitized["payload"].get("secret").is_none());
        assert!(sanitized["payload"].get("observe").is_none());
    }

    #[test]
    fn sub_agent_task_continuation_uses_the_same_bounded_chat_projection() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "sub_agent_finished",
                "sessionId": "session-owner",
                "turnId": "turn-sub-agent",
                "result": {"privateWorkerState": "must-not-cross"},
                "plan": {
                    "summary": "review finished",
                    "reply": "The delegated review finished.",
                    "planner": "runtime",
                    "nextStep": "done"
                }
            }
        }))
        .expect("sub-agent continuation should be forwarded");

        assert_eq!(
            sanitized["payload"]["continuationSource"],
            "sub_agent_finished"
        );
        assert_eq!(sanitized["payload"]["sessionId"], "session-owner");
        assert!(sanitized["payload"].get("result").is_none());
    }

    #[test]
    fn question_cancellation_forwards_context_usage_and_timeline() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "question_answered",
                "sessionId": "session-turn-1791931182719-bf0fba057b852",
                "turnId": "turn_20261013_225152_044760_997a7b",
                "clientTurnId": "turn-1791931881875-548ff55bc86e28:question:question_20261013_225144_296544_34ac82",
                "contextUsage": {
                    "schema": "vrcforge.context_usage.v1",
                    "source": "provider_usage",
                    "scope": "task_total_context_usage",
                    "exact": true,
                    "provider": "chatgpt",
                    "model": "gpt-6.1-sol",
                    "inputTokens": 38310,
                    "outputTokens": 84,
                    "totalTokens": 38394,
                    "requestCount": 2,
                    "cacheReadTokens": 22528,
                    "coverage": {
                        "planner": {
                            "requestCount": 2,
                            "reportedRequestCount": 2,
                            "complete": true,
                            "private": "drop"
                        }
                    },
                    "cacheCoverage": {
                        "requestCount": 2,
                        "read": {"complete": true},
                        "write": {"requestCount": 0, "private": "drop"}
                    },
                    "unknownObject": {"secret": "must-not-cross"}
                },
                "plan": {
                    "summary": "Runtime turn was cancelled by the user.",
                    "reply": "Request cancelled.",
                    "planner": "runtime",
                    "nextStep": "cancelled"
                },
                "timeline": [{
                    "id": "timeline-turn-cancel-0",
                    "sequence": 0,
                    "timestamp": "2026-10-14T07:52:17.604154+09:00",
                    "kind": "assistant",
                    "payload": {"summary": "Request cancelled.", "private": "drop"}
                }]
            }
        }))
        .expect("question cancellation should reach the desktop event bridge");

        assert_eq!(
            sanitized["payload"]["continuationSource"],
            "question_answered"
        );
        assert_eq!(sanitized["payload"]["contextUsage"]["totalTokens"], 38394);
        assert_eq!(sanitized["payload"]["contextUsage"]["requestCount"], 2);
        assert_eq!(
            sanitized["payload"]["contextUsage"]["coverage"]["planner"]["reportedRequestCount"],
            2
        );
        assert_eq!(
            sanitized["payload"]["contextUsage"]["cacheCoverage"]["read"]["complete"],
            true
        );
        assert!(
            sanitized["payload"]["contextUsage"]["cacheCoverage"]["write"]
                .get("private")
                .is_none()
        );
        assert!(sanitized["payload"]["contextUsage"]
            .get("unknownObject")
            .is_none());
        assert_eq!(sanitized["payload"]["timeline"][0]["kind"], "assistant");
        assert_eq!(
            sanitized["payload"]["timeline"][0]["payload"]["summary"],
            "Request cancelled."
        );
        assert!(sanitized["payload"]["timeline"][0]["payload"]
            .get("private")
            .is_none());
    }

    #[test]
    fn runtime_turn_bridge_allows_existing_continuation_sources_and_rejects_unknown() {
        for source in [
            "approval_finished",
            "approval_revision_requested",
            "shell_process_finished",
            "sub_agent_finished",
            "question_answered",
            "foreground_completed",
            "foreground_interrupted",
        ] {
            let sanitized = sanitize_backend_event(serde_json::json!({
                "type": "agentRuntimeTurn",
                "payload": {
                    "schema": "vrcforge.runtime_turn_event.v1",
                    "continuationSource": source,
                    "sessionId": "session-owner",
                    "turnId": "turn-terminal",
                    "plan": {"reply": "done"}
                }
            }));
            assert!(sanitized.is_some(), "source {source} should be allowed");
        }

        let unknown = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "unknown_source",
                "sessionId": "session-owner",
                "turnId": "turn-terminal",
                "plan": {"reply": "must be rejected"}
            }
        }));
        assert!(unknown.is_none());
    }

    #[test]
    fn runtime_turn_bridge_omits_unknown_context_usage_without_dropping_event() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-terminal",
                "contextUsage": {"untrusted": {"credential": "drop"}},
                "plan": {"reply": "done"}
            }
        }))
        .expect("unknown usage fields must not invalidate the safe event");

        assert!(sanitized["payload"].get("contextUsage").is_none());
    }

    #[test]
    fn runtime_turn_bridge_preserves_cache_write_usage_zero_and_false_and_rejects_wrong_types() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-cache-write",
                "contextUsage": {
                    "schema": "vrcforge.context_usage.v1",
                    "cacheWriteUsageComplete": false,
                    "cacheWriteUsageRequestCount": 0,
                    "cacheWriteTokens": 0
                },
                "plan": {"reply": "done"}
            }
        }))
        .expect("cache write usage event should be forwarded");

        let usage = &sanitized["payload"]["contextUsage"];
        assert_eq!(usage["cacheWriteUsageComplete"], false);
        assert_eq!(usage["cacheWriteUsageRequestCount"], 0);
        assert_eq!(usage["cacheWriteTokens"], 0);

        let sanitized_wrong_types = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-cache-write-invalid",
                "contextUsage": {
                    "schema": "vrcforge.context_usage.v1",
                    "cacheWriteUsageComplete": "false",
                    "cacheWriteUsageRequestCount": "0",
                    "cacheWriteTokens": 0
                },
                "plan": {"reply": "done"}
            }
        }))
        .expect("invalid cache write usage types must not invalidate the event");

        let usage = &sanitized_wrong_types["payload"]["contextUsage"];
        assert!(usage.get("cacheWriteUsageComplete").is_none());
        assert!(usage.get("cacheWriteUsageRequestCount").is_none());
        assert_eq!(usage["cacheWriteTokens"], 0);
    }

    #[test]
    fn runtime_turn_bridge_preserves_pressure_and_original_reply_in_separate_fields() {
        let original = "  Original reply\r\n";
        let event = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-pressure",
                "plan": {
                    "reply": original,
                    "businessStatus": {"code": "context_compaction_required", "message": "Automatic continuation paused."}
                },
                "contextCompaction": {
                    "applied": true, "pressure": true, "afterTokens": 850, "contextLimit": 1000,
                    "summary": "private handoff", "sessionReadOnly": true
                }
            }
        })).expect("pressure is a valid terminal event");
        let payload = &event["payload"];
        assert_eq!(payload["plan"]["reply"], original);
        assert!(payload["plan"].get("hardError").is_none());
        assert_eq!(payload["contextCompaction"], serde_json::json!({
            "schema": "vrcforge.runtime_context_compaction.v1",
            "applied": true, "pressure": true, "afterTokens": 850, "contextLimit": 1000
        }));
    }

    #[test]
    fn runtime_turn_bridge_preserves_controlled_planner_failure() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-rate-limit",
                "plan": {
                    "reply": "retry exhausted",
                    "plannerFailure": {
                        "code": "provider_request_failed",
                        "phase": "post_tool",
                        "transportPhase": "first_byte",
                        "retryable": true,
                        "retryAttempts": 5,
                        "retryDecision": "NO_MORE_RETRY",
                        "providerError": {
                            "statusCode": 429,
                            "type": "rate_limit_error",
                            "code": "rate_limit_exceeded",
                            "streamStarted": false,
                            "message": "must not cross",
                            "body": {"secret": "must not cross"},
                            "headers": {"authorization": "must not cross"},
                            "key": "must not cross",
                            "stack": "must not cross"
                        }
                    }
                }
            }
        }))
        .expect("controlled planner failure should reach the desktop event bridge");

        assert_eq!(
            sanitized["payload"]["plan"]["plannerFailure"]["code"],
            "provider_request_failed"
        );
        assert_eq!(
            sanitized["payload"]["plan"]["plannerFailure"]["retryAttempts"],
            5
        );
        assert_eq!(
            sanitized["payload"]["plan"]["plannerFailure"]["retryDecision"],
            "NO_MORE_RETRY"
        );
        assert_eq!(
            sanitized["payload"]["plan"]["plannerFailure"]["providerError"]["statusCode"],
            429
        );
        assert!(sanitized["payload"]["plan"]["plannerFailure"]["providerError"]
            .get("message")
            .is_none());
        assert!(sanitized["payload"]["plan"]["plannerFailure"]["providerError"]
            .get("body")
            .is_none());
        assert!(sanitized["payload"]["plan"]["plannerFailure"]["providerError"]
            .get("headers")
            .is_none());
    }

    #[test]
    fn runtime_turn_bridge_keeps_stream_error_without_fabricating_status() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "question_answered",
                "sessionId": "session-owner",
                "turnId": "turn-stream-error",
                "plan": {
                    "reply": "stream failed",
                    "plannerFailure": {
                        "code": "provider_stream_error",
                        "phase": "provider_request",
                        "retryable": false,
                        "retryAttempts": 0,
                        "retryDecision": "CANCELLED",
                        "providerError": {
                            "type": "stream_error",
                            "code": "stream_reset",
                            "streamStarted": true
                        }
                    }
                }
            }
        }))
        .expect("stream failure should reach the desktop event bridge");

        let error = &sanitized["payload"]["plan"]["plannerFailure"]["providerError"];
        assert_eq!(error["streamStarted"], true);
        assert!(error.get("statusCode").is_none());
    }

    #[test]
    fn runtime_turn_bridge_keeps_only_confirmed_bounded_steer_ids() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": { "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "question_answered",
                "sessionId": "owner-session", "turnId": "answer-turn",
                "consumedSteerInputIds": ["turn-confirmed:input-1", "bad value", "", {"message": "private"}],
                "plan": { "reply": "Selected file read", "nextStep": "done" }
            }
        })).expect("question continuation should be projected");
        assert_eq!(sanitized["payload"]["consumedSteerInputIds"], serde_json::json!(["turn-confirmed:input-1"]));
    }

    #[test]
    fn runtime_turn_bridge_drops_invalid_planner_failure_fields() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-hostile",
                "plan": {
                    "plannerFailure": {
                        "code": "bad value with spaces",
                        "phase": "<script>",
                        "transportPhase": "first_byte",
                        "retryable": "yes",
                        "retryAttempts": -1,
                        "retryDecision": "RETRY",
                        "providerError": {
                            "statusCode": 700,
                            "type": "bad type with spaces",
                            "code": "<secret>",
                            "streamStarted": "yes",
                            "message": "must not cross",
                            "body": {"secret": "must not cross"},
                            "headers": {"authorization": "must not cross"},
                            "key": "must not cross",
                            "stack": "must not cross"
                        }
                    }
                }
            }
        }))
        .expect("invalid planner failure fields should not drop the event");

        assert_eq!(
            sanitized["payload"]["plan"]["plannerFailure"]["transportPhase"],
            "first_byte"
        );
        assert!(sanitized["payload"]["plan"]["plannerFailure"]
            .get("code")
            .is_none());
        assert!(sanitized["payload"]["plan"]["plannerFailure"]
            .get("retryAttempts")
            .is_none());
        assert!(sanitized["payload"]["plan"]["plannerFailure"]
            .get("retryDecision")
            .is_none());
        assert!(sanitized["payload"]["plan"]["plannerFailure"]
            .get("providerError")
            .is_none());
    }

    #[test]
    fn runtime_preparing_delta_preserves_durable_started_at() {
        let started_at = "2026-11-09T03:44:23.812682+00:00";
        let event = |phase| {
            sanitize_backend_event(serde_json::json!({
                "type": "agentRuntimeDelta",
                "payload": {
                    "sessionId": "session-live",
                    "turnId": "turn-live",
                    "clientTurnId": "client-live",
                    "phase": phase,
                    "startedAt": started_at
                }
            }))
            .expect("runtime delta should be forwarded")
        };

        assert_eq!(event("preparing")["startedAt"], started_at);
        assert!(event("waiting_for_model").get("startedAt").is_none());
        let terminal = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-live",
                "turnId": "turn-live",
                "clientTurnId": "client-live",
                "startedAt": started_at
            }
        }))
        .expect("runtime terminal should be forwarded");
        assert_eq!(terminal["payload"]["startedAt"], started_at);
    }

    #[test]
    fn question_continuation_delta_preserves_the_terminal_identity() {
        let event = |client_turn_id: &str| {
            sanitize_backend_event(serde_json::json!({
                "type": "agentRuntimeDelta",
                "payload": {
                    "sessionId": "s".repeat(180),
                    "turnId": "backend-turn",
                    "clientTurnId": client_turn_id,
                    "parentClientTurnId": "p".repeat(240),
                    "parentTurnId": "parent-run",
                    "continuationSource": "question_answered",
                    "phase": "waiting_for_model"
                }
            }))
        };
        for len in [177, 225, 240] {
            let suffix = ":question:followup";
            let id = "q".repeat(len - suffix.len()) + suffix;
            let delta = event(&id).expect("valid continuation delta");
            assert_eq!(delta["sessionId"], "s".repeat(180));
            assert_eq!(delta["clientTurnId"], id);
            assert_eq!(delta["parentClientTurnId"], "p".repeat(240));
            assert_eq!(delta["parentTurnId"], "parent-run");
            assert_eq!(delta["continuationSource"], "question_answered");
        }
        assert!(event(&"q".repeat(241)).is_none());
    }

    #[test]
    fn visible_reasoning_and_target_counts_survive_the_bridge_without_private_fields() {
        for regime in ["raw", "summary", "opaque"] {
            let out = sanitize_backend_event(serde_json::json!({
                "type":"agentRuntimeDelta", "payload":{"clientTurnId":"c", "turnId":"t", "sessionId":"s",
                "reasoningDelta":{"itemId":"a","regime":regime,"delta":" ", "signature":"secret","done":true},
                "timelineEvent":{"kind":"reasoning","sequence":1,"id":"r","timestamp":"now",
                "payload":{"itemId":"a","regime":regime,"summary":"visible","durationMs":20,"signature":"secret"}}}
            })).unwrap();
            assert!(!out.to_string().contains("secret"));
            assert_eq!(out["reasoningDelta"]["done"], true);
            assert_eq!(out["reasoningDelta"]["delta"].is_null(), regime == "opaque");
            assert_eq!(out["timelineEvent"].is_null(), regime == "opaque");
        }
        let tool = sanitize_runtime_timeline_event(&serde_json::json!({"kind":"tool_call",
            "id":"a","timestamp":"now","sequence":0,"payload":{"targetCount":3}})).unwrap();
        assert_eq!(tool["payload"]["targetCount"], 3);
    }

    #[test]
    fn runtime_delta_reads_the_websocket_payload_envelope_once() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "timestamp": "2026-08-14T03:37:25Z",
            "payload": {
                "sessionId": "session-live",
                "turnId": "turn-live",
                "clientTurnId": "client-live",
                "phase": "running_tool",
                "activity": true,
                "contextUsage": {
                    "snapshotSequence": 3,
                    "windowId": "compacted-window",
                    "updatedAt": "2026-08-14T03:37:25Z",
                    "workBudgetTokens": 64000,
                    "lastInputTokens": 12000,
                    "lastUsageExact": true,
                    "providerRoute": "must-not-cross"
                },
                "providerRetry": {
                    "attempt": 2,
                    "max": 5,
                    "reason": "capacity",
                    "statusCode": 503,
                    "terminal": "NO_MORE_RETRY",
                    "secret": "must-not-cross"
                },
                "timelineEvent": {
                    "id": "timeline-turn-live-4",
                    "sequence": 4,
                    "timestamp": "2026-08-14T03:37:25Z",
                    "kind": "tool_call",
                    "payload": {
                        "actionId": "action-live",
                        "tool": "vrcforge_list_directory",
                        "status": "started",
                        "arguments": "must-not-cross"
                    }
                }
            }
        }))
        .expect("runtime delta should be forwarded");

        assert_eq!(sanitized["clientTurnId"], "client-live");
        assert_eq!(sanitized["phase"], "running_tool");
        assert_eq!(sanitized["activity"], true);
        assert_eq!(sanitized["contextUsage"], serde_json::json!({
            "snapshotSequence": 3, "windowId": "compacted-window", "updatedAt": "2026-08-14T03:37:25Z",
            "workBudgetTokens": 64000, "lastInputTokens": 12000, "lastUsageExact": true
        }));
        assert_eq!(
            sanitized["providerRetry"],
            serde_json::json!({
                "attempt": 2,
                "max": 5,
                "reason": "capacity",
                "statusCode": 503,
                "terminal": "NO_MORE_RETRY"
            })
        );
        assert_eq!(
            sanitized["timelineEvent"]["payload"]["actionId"],
            "action-live"
        );
        assert!(sanitized["timelineEvent"]["payload"]
            .get("arguments")
            .is_none());
        assert!(sanitized.get("payload").is_none());

        let compaction = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "payload": {
                "sessionId": "session-live",
                "turnId": "turn-live",
                "clientTurnId": "client-live",
                "phase": "compacting_context",
                "providerRequestIndex": 1,
                "activity": true,
                "timelineEvent": {
                    "id": "timeline-turn-live-5",
                    "sequence": 5,
                    "timestamp": "2026-08-14T03:37:25Z",
                    "kind": "context_compaction",
                    "payload": { "status": "started" }
                }
            }
        }))
        .expect("compaction stage should be forwarded");
        assert_eq!(compaction["sessionId"], "session-live");
        assert_eq!(compaction["turnId"], "turn-live");
        assert_eq!(compaction["clientTurnId"], "client-live");
        assert_eq!(compaction["phase"], "compacting_context");
        assert_eq!(compaction["activity"], true);
        assert_eq!(compaction["providerRequestIndex"], 1);
        assert!(compaction.get("providerRequestStarted").is_none());
        assert_eq!(compaction["timelineEvent"]["kind"], "context_compaction");
        assert_eq!(compaction["timelineEvent"]["payload"]["status"], "started");

        let ordinary = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "payload": {
                "sessionId": "session-live",
                "turnId": "turn-live",
                "clientTurnId": "client-live",
                "phase": "waiting_for_model",
                "turnSeq": 17,
                "providerRetry": {"attempt": 1, "max": 3, "reason": "empty_response"},
                "providerRequestIndex": 2,
                "providerRequestStarted": true
            }
        }))
        .expect("ordinary request start should be forwarded");
        assert_eq!(ordinary["turnSeq"], 17);
        assert_eq!(ordinary["providerRetry"]["reason"], "empty_response");
        assert_eq!(ordinary["phase"], "waiting_for_model");
        assert_eq!(ordinary["providerRequestIndex"], 2);
        assert_eq!(ordinary["providerRequestStarted"], true);
    }

    #[test]
    fn question_continuation_bridge_preserves_capture_references_and_waiting_gate() {
        let capture_id = "00000000-0000-4000-8000-000000000402";
        let preview = serde_json::json!({
            "schema": "vrcforge.scene_capture_preview.v1",
            "mimeType": "image/png",
            "captureId": capture_id,
            "resourceUri": format!("vrcforge://scene-capture-preview/{capture_id}?revision=1"),
        });
        let mut private_preview = preview.clone();
        private_preview["pngBase64"] = serde_json::json!("do not expose");
        let mut mismatched = preview.clone();
        mismatched["resourceUri"] = serde_json::json!("https://example.com/image.png");
        let capture_event = serde_json::json!({
            "id": "capture-event", "sequence": 402,
            "timestamp": "2026-11-11T11:12:13Z", "kind": "tool_result",
            "payload": {"captures": [
                {"angle": "front", "preview": private_preview, "imagePath": "private.png"},
                {"angle": "wrong", "preview": mismatched}
            ]}
        });
        let projected = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta", "payload": {"timelineEvent": capture_event}
        })).unwrap();
        let expected = serde_json::json!([{"angle": "front", "preview": preview}]);
        assert_eq!(projected["timelineEvent"]["payload"]["captures"], expected);

        let final_answer = "a".repeat(1100);
        let terminal = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "question_answered",
                "sessionId": "owner-session", "turnId": "terminal-turn",
                "clientTurnId": "parent:question:id",
                "plan": {"completionGate": {
                    "status": "blocked", "reason": "question_pending", "private": "do not expose"
                }},
                "timeline": [capture_event, {
                    "id": "final-event", "sequence": 409,
                    "timestamp": "2026-11-11T11:12:15Z", "kind": "assistant",
                    "payload": {"phase": "final_answer", "summary": final_answer}
                }]
            }
        })).unwrap();
        let terminal = &terminal["payload"];
        assert_eq!(terminal["clientTurnId"], "parent:question:id");
        assert_eq!(terminal["timeline"][0]["payload"]["captures"], expected);
        assert_eq!(terminal["timeline"][1]["payload"]["summary"], final_answer);
        assert_eq!(terminal["plan"]["completionGate"], serde_json::json!({
            "status": "blocked", "reason": "question_pending"
        }));
    }

    #[test]
    fn trusted_web_search_is_bounded_and_only_forwarded_on_delta_and_terminal() {
        let source = serde_json::json!({"title":"Example", "url":"https://example.com/a"});
        let mut auth_url = tauri::Url::parse("https://example.com/").unwrap();
        auth_url.set_username("user").unwrap();
        auth_url.set_password(Some("pass")).unwrap();
        let event = serde_json::json!({
            "id":"search-result", "sequence":1, "timestamp":"2026-12-30T00:00:00Z", "kind":"tool_result",
            "payload":{"tool":"renamed_provider_search", "webSearchTrusted":"provider_receipt_v1",
                "webSearch":{"provider":"OpenAI", "count":2, "sources":[source,
                    {"title":"bad", "url":"javascript:alert(1)"},
                    {"title":"auth", "url":auth_url.as_str()},
                    {"title":"invalid port", "url":"https://example.com:xyz/"},
                    {"title":"oversized", "url":format!("https://example.com/{}", "a".repeat(2048))}]}}
        });
        let delta = sanitize_backend_event(serde_json::json!({"type":"agentRuntimeDelta", "payload":{"timelineEvent":event}})).unwrap();
        let projected = &delta["timelineEvent"]["payload"];
        assert_eq!(projected["webSearchTrusted"], "provider_receipt_v1");
        assert_eq!(projected["webSearch"]["provider"], "OpenAI");
        assert_eq!(projected["webSearch"]["count"], 2);
        assert_eq!(projected["webSearch"]["sources"].as_array().unwrap().len(), 1);

        let ordinary = serde_json::json!({
            "id":"ordinary-result", "sequence":2, "timestamp":"2026-12-30T00:00:01Z", "kind":"tool_result",
            "payload":{"tool":"other_tool",
                "webSearch":{"provider":"fake", "count":2, "sources":[source]}}
        });
        let legacy = serde_json::json!({
            "id":"legacy-search", "sequence":3, "timestamp":"2026-12-30T00:00:02Z", "kind":"tool_result",
            "payload":{"tool":"vrcforge_web_search", "webSearch":{"provider":"OpenAI", "sources":[source]}}
        });
        let local_search = serde_json::json!({
            "id":"local-search", "sequence":4, "timestamp":"2026-12-30T00:00:03Z", "kind":"tool_result",
            "payload":{"tool":"vrcforge_web_search", "callEventId":"local-call",
                "webSearch":{"provider":"fake", "sources":[source]}}
        });
        let terminal = sanitize_backend_event(serde_json::json!({"type":"agentRuntimeTurn", "payload":{
            "schema":"vrcforge.runtime_turn_event.v1", "continuationSource":"foreground_completed",
            "sessionId":"s", "turnId":"t", "timeline":[event, ordinary, legacy, local_search]
        }})).unwrap();
        let timeline = terminal["payload"]["timeline"].as_array().unwrap();
        assert_eq!(timeline[0]["payload"]["webSearchTrusted"], "provider_receipt_v1");
        assert!(timeline[1]["payload"].get("webSearch").is_none());
        assert!(timeline[1]["payload"].get("webSearchTrusted").is_none());
        assert_eq!(timeline[2]["payload"]["webSearch"]["provider"], "OpenAI");
        assert!(timeline[2]["payload"].get("webSearchTrusted").is_none());
        assert!(timeline[3]["payload"].get("webSearch").is_none());

        let fake_marker = serde_json::json!({
            "id":"fake-result", "sequence":3, "timestamp":"2026-12-30T00:00:02Z", "kind":"tool_result",
            "payload":{"tool":"vrcforge_web_search", "webSearchTrusted":true,
                "webSearch":{"provider":"fake", "count":2, "sources":[source]}}
        });
        let fake = sanitize_runtime_timeline_event(&fake_marker).unwrap();
        assert!(fake["payload"].get("webSearch").is_none());

        let mut oversized = event.clone();
        oversized["payload"]["webSearch"] = serde_json::json!({
            "provider": "Test", "count": 1_000_001, "raw": "private",
            "sources": vec![serde_json::json!({
                "title": "文".repeat(301), "url": "https://example.com", "extra": "private"
            }); 21],
        });
        let bounded = sanitize_runtime_timeline_event(&oversized).unwrap();
        let search = &bounded["payload"]["webSearch"];
        assert_eq!(search["sources"].as_array().unwrap().len(), 20);
        assert_eq!(search["sources"][0]["title"].as_str().unwrap().chars().count(), 300);
        assert!(search.get("count").is_none() && !search.to_string().contains("private"));

    }

    #[test]
    fn runtime_timeline_bridge_preserves_bounded_assistant_phase_and_message_id() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "payload": {
                "authorRole": "model",
                "timelineEvent": {
                    "id": "timeline-assistant-1",
                    "sequence": 1,
                    "timestamp": "2026-10-14T01:02:03Z",
                    "kind": "assistant",
                    "payload": {
                        "phase": "commentary",
                        "messageId": "public-message-1",
                        "authorRole": "model",
                        "summary": "Reading the requested file.",
                        "private": "must-not-cross"
                    }
                }
            }
        }))
        .expect("assistant timeline event should be forwarded");

        let timeline = &sanitized["timelineEvent"]["payload"];
        assert_eq!(sanitized["authorRole"], "model");
        assert_eq!(timeline["authorRole"], "model");
        assert_eq!(timeline["phase"], "commentary");
        assert_eq!(timeline["messageId"], "public-message-1");
        assert_eq!(timeline["summary"], "Reading the requested file.");
        assert!(timeline.get("private").is_none());

        let terminal = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn", "payload": {
                "schema": "vrcforge.runtime_turn_event.v1", "continuationSource": "foreground_completed",
                "sessionId": "session", "turnId": "turn",
                "plan": {}, "timeline": [{"id": "legacy-runtime", "timestamp": "2026-10-14T01:02:03Z",
                    "sequence": 2, "kind": "assistant", "payload": {"authorRole": "runtime", "summary": "Host notice"}}]
            }
        })).unwrap();
        assert_eq!(terminal["payload"]["timeline"][0]["payload"]["authorRole"], "runtime");

        let hidden_phase = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "payload": {
                "timelineEvent": {
                    "id": "timeline-assistant-hidden",
                    "sequence": 3,
                    "timestamp": "2026-10-14T01:02:05Z",
                    "kind": "assistant",
                    "payload": {
                        "phase": "hidden_reasoning",
                        "summary": "must not cross"
                    }
                }
            }
        }))
        .expect("unknown assistant phase should not invalidate the event");
        assert!(hidden_phase["timelineEvent"]["payload"]
            .get("phase")
            .is_none());

        let overlong = "x".repeat(181);
        let bounded = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "payload": {
                "timelineEvent": {
                    "id": "timeline-assistant-2",
                    "sequence": 2,
                    "timestamp": "2026-10-14T01:02:04Z",
                    "kind": "assistant",
                    "payload": {
                        "phase": "final_answer",
                        "messageId": overlong
                    }
                }
            }
        }))
        .expect("bounded assistant timeline event should be forwarded");
        assert_eq!(bounded["timelineEvent"]["payload"]["messageId"].as_str().unwrap().len(), 180);
    }

    #[test]
    fn runtime_turn_bridge_serializes_public_message_phase_and_reason_without_private_fields() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-public-messages",
                "plan": {
                    "summary": "",
                    "reply": "",
                    "nextStep": "needs_user_action",
                    "reason": "native_final_answer_missing",
                    "publicMessages": [
                        {
                            "id": "public-1",
                            "text": "I am checking the requested file.",
                            "phase": "commentary",
                            "private": "drop"
                        },
                        {
                            "id": "public-2",
                            "text": "The requested file is ready.",
                            "phase": "final_answer",
                            "secret": {"token": "drop"}
                        },
                        {
                            "id": "bad-entry",
                            "text": "drop this unsupported phase",
                            "phase": "hidden_reasoning"
                        }
                    ],
                    "privatePlanField": "drop"
                },
                "timeline": [{
                    "id": "timeline-public-1",
                    "sequence": 0,
                    "timestamp": "2026-10-14T01:02:05Z",
                    "kind": "assistant",
                    "payload": {
                        "messageId": "public-1",
                        "phase": "commentary",
                        "status": "done",
                        "summary": "I am checking the requested file."
                    }
                }],
                "privateTopLevel": "drop"
            }
        }))
        .expect("runtime turn should be forwarded");

        let serialized = serde_json::to_string(&sanitized).expect("event should serialize");
        let round_trip: serde_json::Value =
            serde_json::from_str(&serialized).expect("serialized event should parse");
        let plan = &round_trip["payload"]["plan"];
        assert_eq!(plan["reason"], "native_final_answer_missing");
        assert_eq!(plan["publicMessages"].as_array().unwrap().len(), 2);
        assert_eq!(plan["publicMessages"][0]["id"], "public-1");
        assert_eq!(plan["publicMessages"][0]["phase"], "commentary");
        assert_eq!(plan["publicMessages"][1]["phase"], "final_answer");
        assert!(plan["publicMessages"][0].get("private").is_none());
        assert!(plan.get("privatePlanField").is_none());
        assert_eq!(round_trip["payload"]["timeline"][0]["payload"]["messageId"], "public-1");
        assert!(round_trip["payload"].get("privateTopLevel").is_none());

        let long_text = "x".repeat(7001);
        let long_event = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeTurn",
            "payload": {
                "schema": "vrcforge.runtime_turn_event.v1",
                "continuationSource": "foreground_completed",
                "sessionId": "session-owner",
                "turnId": "turn-public-message-long",
                "plan": {
                    "publicMessages": [{
                        "id": "public-long",
                        "text": long_text,
                        "phase": "final_answer"
                    }]
                }
            }
        }))
        .expect("long public message should remain bounded but intact");
        let long_serialized = serde_json::to_string(&long_event).expect("long event should serialize");
        let long_round_trip: serde_json::Value =
            serde_json::from_str(&long_serialized).expect("long event should parse");
        assert_eq!(long_round_trip["payload"]["plan"]["publicMessages"][0]["text"].as_str().unwrap().len(), 7001);
    }

    #[test]
    fn runtime_delta_rejects_unbounded_or_malformed_provider_retry() {
        let sanitized = sanitize_backend_event(serde_json::json!({
            "type": "agentRuntimeDelta",
            "payload": {
                "providerRetry": {
                    "attempt": 0,
                    "max": 1000,
                    "reason": "private",
                    "statusCode": 9999,
                    "terminal": "private"
                }
            }
        }))
        .expect("runtime delta should remain a valid event");
        assert!(sanitized.get("providerRetry").is_none());
    }
}
