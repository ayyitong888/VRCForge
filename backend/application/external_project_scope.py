"""Bind external tool arguments to the authorized project and checkpoint."""
from __future__ import annotations
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from backend.common.values import ensure_dict
from backend.application.external_agent import EXTERNAL_CHECKPOINT_RESTORE_TOOLS
from backend.tools.contracts import AgentGatewayError
from backend.external.gateway_catalog import _external_tool_requires_project_path
from execution_target import normalize_project_root, project_root_key
from backend.workspace.guard import PROJECT_PATH_KEYS, WorkspaceGuard
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema, canonical_unity_write_tool_input_schema


@dataclass
class ExternalProjectScope:
    workspace_guard: WorkspaceGuard
    load_checkpoint: Callable
    has_write_handler: Callable[[str], bool]

    def recorded_checkpoint_project(self, arguments: Mapping[str, Any]) -> str:
        checkpoint_id = str(arguments.get("checkpoint_id") or arguments.get("checkpointId") or "").strip()
        checkpoint = self.load_checkpoint(checkpoint_id)
        return str((checkpoint or {}).get("projectRoot") or "")

    def bind(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        schema: Mapping[str, Any] | None = None,
        prepared_project: str = "",
    ) -> str:
        """Bind a supplied or single connected project before external tool dispatch."""

        if schema is None:
            schema = (
                canonical_unity_write_tool_input_schema(tool_name)
                if tool_name in EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
                else canonical_unity_read_tool_input_schema(tool_name)
            )
        catalogue = tool_name == "vrcforge_project_catalog_registration_status"
        properties = ensure_dict(schema.get("properties"))
        path_field = "projectPath" if "projectPath" in properties else "projectRoot"
        checkpoint_list = tool_name == "vrcforge_list_checkpoints"
        checkpoint_project = ""
        if tool_name in EXTERNAL_CHECKPOINT_RESTORE_TOOLS:
            checkpoint_project = prepared_project or self.recorded_checkpoint_project(arguments)
            if not checkpoint_project:
                return ""
        elif not catalogue and not checkpoint_list and not _external_tool_requires_project_path(tool_name, schema):
            return ""
        scopes = [arguments, *(
            ensure_dict(arguments.get(key)) for key in ("arguments", "params")
            if "projectPath" in ensure_dict(ensure_dict(properties.get(key)).get("properties"))
        )]
        supplied_paths = [
            value.strip() for scope in scopes for key in PROJECT_PATH_KEYS
            if isinstance(value := scope.get(key), str) and value.strip()
        ]
        if catalogue and not supplied_paths:
            return ""
        target_root = ensure_dict(ensure_dict(arguments.get("executionTarget")).get("project")).get("root")
        bound_root = checkpoint_project or prepared_project or (target_root if isinstance(target_root, str) else "")
        absolute_paths = all(Path(path).is_absolute() for path in supplied_paths)
        project_paths = []
        project_keys = set()
        try:
            bound_key = project_root_key(bound_root) if bound_root else ""
            if absolute_paths:
                project_paths = [normalize_project_root(path) for path in supplied_paths]
                project_keys = {os.path.normcase(path) for path in project_paths}
                if project_paths and bound_key:
                    project_keys.add(bound_key)
        except ValueError:
            absolute_paths = False
            bound_key = ""
        if absolute_paths and len(project_keys) == 1:
            project_path = project_paths[0]
            arguments[path_field] = project_path
            self.workspace_guard.register_runtime_project_scope(project_path)
            return project_path

        connected = self.workspace_guard.connected_unity_projects()
        if not supplied_paths and len(connected) == 1:
            if not bound_root or bound_key == os.path.normcase(connected[0]):
                arguments[path_field] = connected[0]
                self.workspace_guard.register_runtime_project_scope(connected[0])
                return connected[0]
        if not supplied_paths and len(connected) > 1:
            raise AgentGatewayError(
                "Multiple Unity projects are connected. Specify arguments.projectPath.",
                status_code=409,
                cause_code="multiple_projects_connected",
                failure_layer="gateway_validation",
                failure_phase="external_mcp_project_scope_validation",
                operation_kind="write" if self.has_write_handler(tool_name) else "read",
                tool=tool_name,
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
                status="not_executed",
                details={
                    "connectedProjects": connected,
                    "knownProjectPaths": connected,
                    "nextAction": "Choose the intended project root from connectedProjects and pass it in arguments.projectPath.",
                },
            )
        if not connected and not supplied_paths and (checkpoint_list or checkpoint_project):
            return checkpoint_project
        known_project_paths = self.workspace_guard.known_project_paths()
        next_action = "Provide the exact intended project root in arguments.projectPath and retry; do not guess."
        message = "An absolute projectPath is required in arguments.projectPath for every project-scoped external tool call."
        cause_code = "external_mcp_project_path_required"
        if (absolute_paths and len(project_keys) > 1) or (not supplied_paths and bound_root and connected):
            cause_code = "external_mcp_project_path_conflict"
            message = "arguments.projectPath, its supplied aliases, and the bound target must identify the same project."
        elif not supplied_paths and len(known_project_paths) > 1:
            cause_code = "external_mcp_project_scope_ambiguous"
            message += " The Gateway has seen multiple Unity project scopes."
            next_action = "Choose the exact intended projectPath from knownProjectPaths or ask the user for the exact root, then pass it in arguments.projectPath. Do not guess."
        raise AgentGatewayError(
            message, status_code=409, cause_code=cause_code,
            failure_layer="gateway_validation",
            failure_phase="external_mcp_project_scope_validation",
            operation_kind="write" if self.has_write_handler(tool_name) else "read",
            tool=tool_name, tool_routing_started=False, mutation_started=False,
            committed=False, commit_state="not_started",
            status="not_executed" if connected else None,
            details={"connectedProjects": connected, "knownProjectPaths": known_project_paths, "nextAction": next_action},
        )
