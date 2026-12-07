from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import vrcforge_runtime_paths as runtime_paths
from agent_skill_registry import AgentSkillRegistryService
from backend.external.config import ExternalConfigStore
from backend.external.connectors_service import ExternalAgentConnectorOptions, build_connector_bundle
from external_agent_connector_installer import resolve_stdio_bridge


@dataclass
class ExternalConnectors:
    config: ExternalConfigStore
    skills: AgentSkillRegistryService

    def connector_bundle_sync(self, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        bridge = resolve_stdio_bridge(runtime_paths.ROOT_DIR, gateway_config_path=self.config.path)
        stdio_command = str(params.get("stdioCommand") or params.get("stdio_command") or bridge.command)
        stdio_script = params.get("stdioScript") or params.get("stdio_script") or (bridge.args[0] if bridge.args else "")
        stdio_cwd = params.get("stdioCwd") or params.get("stdio_cwd") or bridge.cwd
        smoke_script = params.get("smokeScript") or params.get("smoke_script") or (runtime_paths.ROOT_DIR / "scripts" / "smoke_external_agent_bridge.py")
        options = ExternalAgentConnectorOptions(
            server_name=str(params.get("serverName") or params.get("server_name") or "vrcforge"),
            mcp_url=str(params.get("mcpUrl") or params.get("mcp_url") or "http://127.0.0.1:8757/mcp"),
            token_env_var=str(params.get("tokenEnvVar") or params.get("token_env_var") or "VRCFORGE_AGENT_TOKEN"),
            skills_projection_dir=str(
                params.get("skillsProjectionDir")
                or params.get("skills_projection_dir")
                or self.skills.user_skills_dir
            ),
            stdio_command=stdio_command,
            stdio_script=str(stdio_script),
            stdio_extra_args=tuple(bridge.args[1:]) if stdio_command == bridge.command and str(stdio_script) == bridge.args[0] else (),
            stdio_cwd=str(stdio_cwd),
            smoke_script=str(smoke_script),
        )
        return {"ok": True, **build_connector_bundle(options)}


def list_or_empty(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
