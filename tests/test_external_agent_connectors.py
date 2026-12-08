from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest
import yaml

from backend.external.connectors_service import (
    DEFAULT_MCP_URL,
    DEFAULT_SERVER_NAME,
    DEFAULT_SMOKE_SCRIPT,
    DEFAULT_SKILLS_PROJECTION_DIR,
    DEFAULT_STDIO_EXTRA_ARGS,
    DEFAULT_STDIO_SCRIPT,
    DEFAULT_TOKEN_ENV_VAR,
    ExternalAgentConnectorOptions,
    build_claude_code_stdio_config,
    build_claude_code_style_config,
    build_codex_stdio_config,
    build_connector_bundle,
    build_deepseek_harness_patch,
    build_generic_http_config,
    build_generic_stdio_config,
    build_skills_projection,
    render_claude_code_stdio_json,
    render_claude_code_json,
    render_codex_stdio_toml,
    render_codex_toml,
    render_connector_bundle_json,
    render_deepseek_harness_patch,
    render_generic_http_json,
    render_generic_stdio_json,
)


def test_deepseek_harness_patch_uses_official_insert_row_shape_and_standard_profile() -> None:
    patch = build_deepseek_harness_patch()
    rendered = yaml.safe_load(render_deepseek_harness_patch())

    assert rendered == patch
    assert isinstance(patch, list)
    assert len(patch) == 1
    rows = patch[0]["insert"]
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "mcp-vrcforge"
    assert row["name"] == "@deepseek-ai/dsh-mcp-client"
    assert row["config"]["serverName"] == DEFAULT_SERVER_NAME
    assert row["config"]["transport"] == "stdio"
    assert row["config"]["args"][-2:] == ["--protocol-profile", "auto"]
    assert "--exposure-layer" not in row["config"]["args"]
    assert "token" not in json.dumps(patch, ensure_ascii=False).casefold()


def test_stdio_connector_uses_execution_unless_client_selects_planning(tmp_path, monkeypatch) -> None:
    from tools.vrcforge_agent_mcp_stdio import VRCForgeBridge, parse_args

    monkeypatch.delenv("VRCFORGE_MCP_EXPOSURE_LAYER", raising=False)
    args = build_deepseek_harness_patch()[0]["insert"][0]["config"]["args"]
    parsed = parse_args(args[1:])
    assert parsed.exposure_layer is None
    config = tmp_path / "gateway.json"
    bridge = VRCForgeBridge(
        base_url="http://127.0.0.1:17831", config_path=config,
        timeout_seconds=30, start_runtime=False,
    )
    config.write_text(json.dumps({"external_mcp_exposure_layer": "planning"}), encoding="utf-8")
    assert bridge.resolve_exposure_layer(parsed.exposure_layer) == "execution"
    assert bridge.resolve_exposure_layer("planning") == "planning"
    monkeypatch.setenv("VRCFORGE_MCP_EXPOSURE_LAYER", "planning")
    assert bridge.resolve_exposure_layer(None) == "planning"
    assert bridge.resolve_exposure_layer("execution") == "execution"


def test_connector_bundle_uses_loopback_endpoint_and_env_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "real-token-value-that-must-not-be-rendered"
    monkeypatch.setenv(DEFAULT_TOKEN_ENV_VAR, secret)

    bundle = build_connector_bundle()
    rendered = json.dumps(bundle, ensure_ascii=False)

    assert bundle["mcp"]["url"] == DEFAULT_MCP_URL
    assert bundle["mcp"]["loopbackOnly"] is True
    assert bundle["auth"]["type"] == "bearer"
    assert bundle["auth"]["storesPlaintextToken"] is False
    assert DEFAULT_TOKEN_ENV_VAR in rendered
    assert secret not in rendered


def test_codex_style_toml_is_parseable_and_uses_env_header() -> None:
    toml_text = render_codex_toml()

    parsed = tomllib.loads(toml_text)
    server = parsed["mcp_servers"][DEFAULT_SERVER_NAME]

    assert server["url"] == DEFAULT_MCP_URL
    assert server["bearer_token_env_var"] == DEFAULT_TOKEN_ENV_VAR
    assert server["startup_timeout_sec"] == 20
    assert DEFAULT_TOKEN_ENV_VAR in toml_text
    assert "Authorization" not in toml_text
    assert "real-token" not in toml_text


def test_codex_stdio_toml_is_parseable_and_uses_launcher() -> None:
    toml_text = render_codex_stdio_toml()

    parsed = tomllib.loads(toml_text)
    server = parsed["mcp_servers"][DEFAULT_SERVER_NAME]

    assert server["command"] == "python"
    assert server["args"] == [DEFAULT_STDIO_SCRIPT, *DEFAULT_STDIO_EXTRA_ARGS]
    assert server["cwd"] == "."
    assert build_codex_stdio_config()["mcp_servers"][DEFAULT_SERVER_NAME] == server


def test_claude_code_style_json_is_parseable_and_uses_env_header() -> None:
    json_text = render_claude_code_json()

    parsed = json.loads(json_text)
    server = parsed["mcpServers"][DEFAULT_SERVER_NAME]

    assert server["type"] == "http"
    assert server["url"] == DEFAULT_MCP_URL
    assert server["headers"]["Authorization"] == f"Bearer ${{{DEFAULT_TOKEN_ENV_VAR}}}"
    assert build_claude_code_style_config()["mcpServers"][DEFAULT_SERVER_NAME] == server


def test_claude_code_stdio_json_is_parseable_and_uses_launcher() -> None:
    json_text = render_claude_code_stdio_json()

    parsed = json.loads(json_text)
    server = parsed["mcpServers"][DEFAULT_SERVER_NAME]

    assert server["command"] == "python"
    assert server["args"] == [DEFAULT_STDIO_SCRIPT, *DEFAULT_STDIO_EXTRA_ARGS]
    assert server["env"] == {}
    assert build_claude_code_stdio_config()["mcpServers"][DEFAULT_SERVER_NAME] == server


def test_connector_bundle_includes_launcher_and_smoke_metadata() -> None:
    bundle = build_connector_bundle()

    assert bundle["launcher"]["stdioBridge"]["args"] == [DEFAULT_STDIO_SCRIPT, *DEFAULT_STDIO_EXTRA_ARGS]
    assert bundle["launcher"]["stdioBridge"]["startsOrReconnectsRuntime"] is False
    assert bundle["launcher"]["stdioBridge"]["requiresRuntimeAlreadyOnline"] is True
    assert bundle["launcher"]["stdioBridge"]["storesPlaintextToken"] is False
    assert bundle["launcher"]["smoke"]["args"] == [DEFAULT_SMOKE_SCRIPT]
    assert bundle["launcher"]["smoke"]["preflightArgs"] == ["--enable-gateway"]
    assert bundle["launcher"]["smoke"]["liveWriteRollbackArgs"] == [
        "--enable-gateway",
        "--live-write-rollback",
        "--parent-path",
        "EXISTING_GAMEOBJECT_PATH",
    ]
    assert "codexStdio" in bundle["clientConfigs"]
    assert "claudeCodeStdio" in bundle["clientConfigs"]
    assert "claudeCowork" in bundle["clientConfigs"]
    assert "generic" in bundle["clientConfigs"]
    assert "genericHttp" in bundle["clientConfigs"]


def test_generic_client_configs_use_standard_mcp_servers_shape() -> None:
    stdio_parsed = json.loads(render_generic_stdio_json())
    stdio_server = stdio_parsed["mcpServers"][DEFAULT_SERVER_NAME]
    assert stdio_server["command"] == "python"
    assert stdio_server["args"] == [DEFAULT_STDIO_SCRIPT, *DEFAULT_STDIO_EXTRA_ARGS]
    assert stdio_server["env"] == {}
    assert build_generic_stdio_config() == build_claude_code_stdio_config()

    http_parsed = json.loads(render_generic_http_json())
    http_server = http_parsed["mcpServers"][DEFAULT_SERVER_NAME]
    assert http_server["type"] == "http"
    assert http_server["url"] == DEFAULT_MCP_URL
    assert http_server["headers"]["Authorization"] == f"Bearer ${{{DEFAULT_TOKEN_ENV_VAR}}}"
    assert build_generic_http_config() == build_claude_code_style_config()

    bundle = build_connector_bundle()
    assert bundle["clientConfigs"]["generic"]["transport"] == "stdio"
    assert bundle["clientConfigs"]["generic"]["format"] == "json"
    assert bundle["clientConfigs"]["genericHttp"]["transport"] == "streamable_http"
    assert bundle["clientConfigs"]["genericHttp"]["format"] == "json"


def test_skills_projection_suggests_user_data_skill_package_layout() -> None:
    projection = build_skills_projection()

    assert projection["recommendedDirectory"] == DEFAULT_SKILLS_PROJECTION_DIR
    assert projection["layout"] == "skills/<skill-name>/SKILL.md"
    assert "tokens" in projection["secretPolicy"]
    assert "API keys" in projection["secretPolicy"]


def test_custom_options_normalize_path_json_and_toml_outputs(tmp_path: Path) -> None:
    skills_dir = tmp_path / "Skill Projection"
    options = ExternalAgentConnectorOptions(
        server_name="vrcforge_local",
        mcp_url="http://localhost:8757",
        token_env_var="CUSTOM_VRCFORGE_TOKEN",
        skills_projection_dir=skills_dir,
    )

    assert options.mcp_url == "http://localhost:8757/mcp"

    bundle = json.loads(render_connector_bundle_json(options))
    assert bundle["skillsProjection"]["recommendedDirectory"] == str(skills_dir)
    assert bundle["auth"]["headerTemplate"] == "Bearer ${CUSTOM_VRCFORGE_TOKEN}"

    toml_server = tomllib.loads(render_codex_toml(options))["mcp_servers"]["vrcforge_local"]
    assert toml_server["url"] == "http://localhost:8757/mcp"
    assert toml_server["bearer_token_env_var"] == "CUSTOM_VRCFORGE_TOKEN"

    stdio_server = tomllib.loads(render_codex_stdio_toml(options))["mcp_servers"]["vrcforge_local"]
    assert stdio_server["args"] == [DEFAULT_STDIO_SCRIPT, *DEFAULT_STDIO_EXTRA_ARGS]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mcp_url": "https://127.0.0.1:8757/mcp"},
        {"mcp_url": "http://example.com:8757/mcp"},
        {"mcp_url": "http://127.0.0.1:8757/not-mcp"},
        {"token_env_var": "plain-token-value"},
        {"server_name": "vrcforge.local"},
        {"skills_projection_dir": "C:/bad\npath"},
    ],
)
def test_invalid_connector_inputs_are_rejected(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        ExternalAgentConnectorOptions(**kwargs)
