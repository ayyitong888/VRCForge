use crate::backend::{
    backend_json_request_with_error_envelope, blocking_backend_json_request_with_error_envelope,
    BackendJsonErrorEnvelope,
};
use crate::sanitize::sanitize_text_for_webview;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

const PATH: &str = "/api/app/mcp-client";

#[derive(Deserialize, Serialize)]
#[serde(
    tag = "action",
    rename_all = "lowercase",
    rename_all_fields = "camelCase"
)]
pub(crate) enum McpClientAction {
    Save {
        name: String,
        config: Map<String, Value>,
    },
    Import {
        mcp_servers: Map<String, Value>,
    },
    Enable {
        name: String,
    },
    Disable {
        name: String,
    },
    Login {
        name: String,
    },
    Logout {
        name: String,
    },
    Retry {
        name: String,
    },
    Remove {
        name: String,
    },
    Trust {
        name: String,
        read_only_tools: Vec<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        approval_policy: Option<String>,
        #[serde(skip_serializing_if = "Option::is_none")]
        tool_approvals: Option<std::collections::BTreeMap<String, String>>,
    },
}

// Keep configuration values out of the WebView. Unlike free text, key names
// such as Authorization and tool identifiers must round-trip unchanged.
fn public_status(mut response: Value) -> Value {
    if let Some(body) = response.as_object_mut() {
        body.retain(|key, _| matches!(key.as_str(), "ok" | "servers"));
    }
    if let Some(servers) = response.get_mut("servers").and_then(Value::as_array_mut) {
        for server in servers.iter_mut().filter_map(Value::as_object_mut) {
            server.retain(|key, _| {
                matches!(
                    key.as_str(),
                    "name"
                        | "type"
                        | "invalidName"
                        | "enabled"
                        | "status"
                        | "error"
                        | "oauthSignedIn"
                        | "capabilities"
                        | "tools"
                        | "readOnlyTools"
                        | "approvalPolicy"
                        | "toolApprovals"
                        | "startupTimeoutSeconds"
                        | "callTimeoutSeconds"
                        | "command"
                        | "args"
                        | "url"
                        | "envKeys"
                        | "headerKeys"
                )
            });
            if let Some(Value::String(error)) = server.get_mut("error") {
                *error = sanitize_text_for_webview(error);
            }
            if let Some(Value::Array(tools)) = server.get_mut("tools") {
                for tool in tools.iter_mut().filter_map(Value::as_object_mut) {
                    tool.retain(|key, _| matches!(key.as_str(), "name" | "description"));
                    if let Some(Value::String(description)) = tool.get_mut("description") {
                        *description = sanitize_text_for_webview(description);
                    }
                }
            }
        }
    }
    response
}

// Each command owns one bounded request over the existing authenticated
// app session. The destination and HTTP method are fixed by the desktop.
#[tauri::command]
pub async fn fetch_mcp_client() -> Result<Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(|| {
        backend_json_request_with_error_envelope("GET", PATH.into(), None, None).map(public_status)
    })
    .await
}

#[tauri::command]
pub async fn update_mcp_client(
    request: McpClientAction,
) -> Result<Value, BackendJsonErrorEnvelope> {
    blocking_backend_json_request_with_error_envelope(move || {
        backend_json_request_with_error_envelope(
            "POST",
            PATH.into(),
            Some(serde_json::json!(request)),
            None,
        )
        .map(public_status)
    })
    .await
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn preserve_omission_explicit_clear_import_and_tool_names() {
        for action in [
            json!({"action":"save","name":"docs","config":{"type":"http","url":"https://example.org/mcp"}}),
            json!({"action":"save","name":"docs","config":{"type":"http","url":"https://example.org/mcp","headers":{}}}),
            json!({"action":"save","name":"docs","config":{"command":"test","startupTimeoutSeconds":5,"callTimeoutSeconds":12.5}}),
            json!({"action":"import","mcpServers":{"cli":{"command":"test","args":["a b"],"env":{"KEY":"value"}}}}),
            json!({"action":"trust","name":"docs","readOnlyTools":["get_api_key_name"]}),
            json!({"action":"trust","name":"docs","readOnlyTools":[],"approvalPolicy":"mode","toolApprovals":{"publish":"ask"}}),
        ] {
            let request: McpClientAction = serde_json::from_value(action.clone()).unwrap();
            assert_eq!(json!(request), action);
        }
    }

    #[test]
    fn browser_login_only_exchanges_server_name_and_public_status() {
        for action in ["login", "logout"] {
            let request: McpClientAction = serde_json::from_value(json!({
                "action":action, "name":"docs", "token":"fixture", "url":"https://example.org"
            }))
            .unwrap();
            assert_eq!(json!(request), json!({"action": action, "name": "docs"}));
        }
        let status = public_status(json!({"ok":true,"servers":[{
            "status":"authorizing","oauthSignedIn":false,"capabilities":["resources","prompts"],
            "accessToken":"fixture","refreshToken":"fixture","authorizationUrl":"https://example.org"
        }]}));
        assert_eq!(
            status["servers"][0],
            json!({
                "status":"authorizing","oauthSignedIn":false,"capabilities":["resources","prompts"]
            })
        );
    }

    #[test]
    fn expose_names_without_secret_maps() {
        let status = public_status(json!({"ok":true,"servers":[{
            "env":{"API_KEY":"fixture"}, "headers":{"Authorization":"fixture"},
            "envKeys":["API_KEY"], "headerKeys":["Authorization"],
            "tools":[{"name":"get_api_key_name", "description":"Bearer fixture"}]
        }]}));
        assert_eq!(
            status["servers"][0],
            json!({
                "envKeys":["API_KEY"], "headerKeys":["Authorization"],
                "tools":[{"name":"get_api_key_name", "description":"[redacted]"}]
            })
        );
    }

    #[test]
    fn allow_repair_of_invalid_entries_without_exposing_the_original_config() {
        let status = public_status(json!({"ok":true, "servers":[{
            "type":"invalid", "invalidName":true, "raw":{"command":"private"}
        }]}));
        assert_eq!(status["servers"][0], json!({"type":"invalid", "invalidName":true}));
    }
}
