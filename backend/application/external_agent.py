"""External tool invocation, approval notifications and connector management."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
import secrets
import sqlite3
from typing import Any, TYPE_CHECKING

from backend.application import external_batch
from backend.common import redaction
from backend.common.values import ensure_dict
from backend.external.config import AgentGatewayConfig, ExternalConfigStore, normalize_checkpoint_archive_max_size_mb
from backend.external.connectors import ExternalConnectors, list_or_empty
from backend.external.resources import ExternalResources
from backend.tools.contracts import AgentGatewayError, AgentTool, AgentWriteHandler, _gateway_tool_admission_error
from backend.tools.dispatch import ToolApprovalRequest, ToolDispatch
from backend.tools.results import capture_tool_receipt_resources
from backend.workspace import selection as workspace_selection
from backend.workspace.guard import WorkspaceGuard
from backend.workspace.projects import extract_project_root
import vrcforge_runtime_paths as runtime_paths
from connector_action_status import ConnectorActionStatusStore
from external_agent_connector_installer import (
    ConnectorInstallError, connector_client_statuses, install_connector, uninstall_connector,
)
from credential_redaction import redact_credential_text
from execution_target import project_root_key, reported_prompt_provenance
from external_mcp_knowledge import TOOL as KNOWLEDGE_TOOL
from mcp_tool_descriptor import canonical_tool_name
from tool_effect import ToolEffect
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema

if TYPE_CHECKING:
    from agent_runtime_session_state import AgentRuntimeSessionState
    from backend.application.workspace import WorkspaceSnapshots
    from backend.approval.audit import AuditService
    from backend.approval.recovery import AgentCheckpointRecoveryService
    from backend.diagnostics.logs import DashboardLogs
    from backend.approval.transactions import AgentApprovalTransactionService
    from backend.external.gateway_catalog import ExternalMcpGatewayCatalog
    from external_mcp_knowledge import ExternalKnowledge


EXTERNAL_CHECKPOINT_RESTORE_TOOLS = frozenset({"vrcforge_restore_checkpoint", "vrcforge_preview_restore_checkpoint"})


@dataclass
class ExternalAgentTools:
    config: ExternalConfigStore
    external_catalog: ExternalMcpGatewayCatalog
    resources: ExternalResources
    external_knowledge: ExternalKnowledge
    workspace_guard: WorkspaceGuard
    approval_transactions: AgentApprovalTransactionService
    runtime_session_state: AgentRuntimeSessionState
    audit: AuditService
    find_tool: Callable[[str], AgentTool | None]
    find_write_handler: Callable[[str], AgentWriteHandler | None]
    write_input_schema: Callable[[str], dict[str, Any]]
    guard_project_scope: Callable
    recorded_checkpoint_project: Callable[[Mapping[str, Any]], str]
    reject_invalid_arguments: Callable
    call_read_tool: Callable
    invalid_confirmation: Callable
    confirm_write: Callable
    no_write_error: Callable
    propose_write: Callable
    write_result: Callable
    read_confirmation_context: Callable[[str, str], tuple[str, dict[str, Any]] | None]
    remember_confirmation_context: Callable[[str, str], None]
    batches: external_batch.ExternalBatches = field(default_factory=external_batch.ExternalBatches)

    def call_external_mcp_tool(
        self,
        name: str,
        params: dict[str, Any] | None = None,
        *,
        agent_name: str = "mcp-agent",
        batch=None, bound_project="",
    ) -> dict[str, Any]:
        """Dispatch a real external tool without running VRCForge's Agent loop."""

        requested_name = str(name or "").strip()
        config = self.config.ensure_config()
        if not config.enabled:
            raise _gateway_tool_admission_error(
                requested_name, "Agent Gateway is disabled in config/agent_gateway.json.", status_code=403,
                cause_code="external_gateway_disabled", failure_phase="tool_access_check",
            )
        name = self.external_catalog.resolve_external_mcp_tool_name(name)
        arguments = dict(params or {})
        context_id = arguments.get("contextId") if name == KNOWLEDGE_TOOL else arguments.pop("contextId", None)
        prompt_skill_provenance = reported_prompt_provenance(arguments.pop("promptSkillProvenance", None))
        if name == external_batch.NAME:
            return self.batches.call(self, arguments, agent_name, prompt_skill_provenance)
        external_question_project_bound = False
        if name == "vrcforge_call_user":
            if "_externalQuestionProjectBound" in arguments or "_externalQuestionAuthority" in arguments:
                raise _gateway_tool_admission_error(
                    name, "External Question authority is server-owned.", status_code=400,
                    cause_code="external_tool_arguments_invalid", failure_phase="argument_validation",
                )
            raw_project = str(arguments.get("projectRoot") or arguments.get("projectPath") or "").strip()
            if raw_project:
                try:
                    project_key = project_root_key(raw_project)
                except ValueError:
                    project_key = raw_project.casefold()
                external_question_project_bound = self.workspace_guard.has_project_key(project_key)
            arguments["_externalQuestionProjectBound"] = external_question_project_bound
        write_handler = self.find_write_handler(name)
        schema = (
            self.write_input_schema(name)
            if write_handler is not None
            else canonical_unity_read_tool_input_schema(name)
        )
        confirmation = ensure_dict(arguments.get("confirmation"))
        prepared_project = str(bound_project or "")
        if bound_project and "projectPath" in schema.get("properties", {}):
            arguments.setdefault("projectPath", str(bound_project))
        if write_handler is not None and isinstance(operation_id := confirmation.get("operationId"), str):
            context = self.read_confirmation_context(operation_id, name)
            if context is not None:
                knowledge_context_id, prepared_arguments = context
                context_id = knowledge_context_id or context_id
                prepared_project = str(extract_project_root(prepared_arguments) or "")
                if not prepared_project and name in EXTERNAL_CHECKPOINT_RESTORE_TOOLS:
                    prepared_project = self.recorded_checkpoint_project(prepared_arguments)
        project_root = self.guard_project_scope(
            name, arguments, schema=schema, prepared_project=prepared_project,
        )
        project_context = self.resources.registry.project_context(project_root) if self.resources.registry else nullcontext()
        with project_context:
            observation_arguments = dict(arguments)
            result = self._call_scoped_external_mcp_tool(
                name, requested_name, arguments, schema, write_handler, config, prompt_skill_provenance, agent_name, batch,
            )
            if result.pop("_waitForResult", False):
                result = external_batch.observe(self, write_handler, result, project_root, agent_name)
            if project_root:
                result["projectPath"] = project_root
            if self.resources.registry is not None and self.resources.context.get():
                if not result.get("operationResource"):
                    capture_tool_receipt_resources(
                        self.resources.publish_mcp_tool_result_resource, name, observation_arguments, result,
                        source_mode="external_agent",
                    )
                if name == KNOWLEDGE_TOOL:
                    related = ensure_dict(result.get("result"))
                else:
                    try:
                        related = self.external_knowledge.query(
                            {"contextId": context_id, "projectPath": project_root},
                            receipt=result, tool_name=name, observation_arguments=observation_arguments,
                        )
                    except (RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
                        related = {}
                        result.setdefault("gatewayContext", {})["knowledgeDiagnostic"] = {
                            "type": type(exc).__name__, "message": redact_credential_text(str(exc)),
                        }
                if related.get("contextId"):
                    result["relatedContext"] = related
                    if name == KNOWLEDGE_TOOL:
                        result["result"] = {"contextId": related["contextId"]}
                operation_id = ensure_dict(result.get("confirmation")).get("operationId")
                if operation_id and related.get("contextId"):
                    self.remember_confirmation_context(operation_id, related["contextId"])
            return result

    def _call_scoped_external_mcp_tool(
        self,
        name: str,
        requested_name: str,
        arguments: dict[str, Any],
        schema: Mapping[str, Any],
        write_handler: AgentWriteHandler | None,
        config: AgentGatewayConfig,
        prompt_skill_provenance: Any,
        agent_name: str,
        batch=None,
    ) -> dict[str, Any]:
        if write_handler is None:
            tool = self.find_tool(name)
            if tool is None or not self.external_catalog.read_tool_visible(tool, config):
                raise _gateway_tool_admission_error(
                    name, f"Unknown or unavailable MCP tool: {name}", status_code=404,
                    cause_code="external_tool_not_exposed", failure_phase="tool_access_check",
                )
            invalid = self.reject_invalid_arguments(
                name, arguments, schema, write=tool.effective_effect is ToolEffect.WRITE,
            )
            if invalid:
                return invalid
            result = self.call_read_tool(
                tool,
                dict(arguments),
                agent_name=agent_name,
            )
            result["canonicalToolName"] = canonical_tool_name(name)
            result["legacyAliasUsed"] = requested_name != name
            if prompt_skill_provenance is not None:
                result["promptSkillProvenance"] = prompt_skill_provenance
            return result
        if not self.external_catalog.write_handler_block(write_handler, config):
            raise _gateway_tool_admission_error(
                name, f"Unknown or unavailable MCP tool: {name}", status_code=404,
                cause_code="external_tool_not_exposed", failure_phase="tool_access_check",
            )

        group = external_batch.compiled_group(batch, name, arguments)
        if "confirmation" not in arguments and not group:
            invalid = self.reject_invalid_arguments(name, arguments, schema, write=True)
            if invalid:
                return invalid

        confirmation = arguments.pop("confirmation", None)
        if confirmation is not None:
            if not isinstance(confirmation, Mapping):
                return self.invalid_confirmation(
                    name,
                    "confirmation must be an object returned by the first tool call.",
                )
            result = self.confirm_write(
                name,
                dict(confirmation),
                agent_name=agent_name,
                **({"batch_id": batch.call_id} if batch else {}),
            )
            result["canonicalToolName"] = canonical_tool_name(name)
            result["legacyAliasUsed"] = requested_name != name
            if prompt_skill_provenance is not None:
                result["promptSkillProvenance"] = prompt_skill_provenance
            return result

        wait = write_handler.await_observation and arguments.pop(
            "waitForResult", getattr(write_handler.handler, "wait_by_default", False))
        preparation_arguments = dict(arguments)
        checkpoint_session = self.resources.context.get()
        checkpoint_choice = arguments.get("checkpointChoice")
        if "checkpointChoice" in arguments:
            if (
                not isinstance(checkpoint_choice, Mapping)
                or set(checkpoint_choice) != {"mode", "quote"}
                or checkpoint_choice.get("mode") not in {"skip", "require"}
                or not isinstance(checkpoint_choice.get("quote"), str)
                or not checkpoint_choice["quote"].strip()
            ):
                return self.no_write_error(name, "write_preparation",
                    AgentGatewayError("checkpointChoice requires mode=skip or require and the user's explicit instruction quote.", status_code=400))
            checkpoint_session = self.workspace_guard.execution_target_session_context()
        elif checkpoint_session and not batch:
            checkpoint_choice = self.runtime_session_state.checkpoint_choice(checkpoint_session)
        if "checkpointChoice" in arguments:
            self.runtime_session_state.set_checkpoint_choice(checkpoint_session, {
                **checkpoint_choice, "source": "external_user_instruction",
            })
            self.audit.append({"event": "checkpoint_session_choice_changed", "sessionId": checkpoint_session,
                "mode": checkpoint_choice["mode"], "sourceQuote": checkpoint_choice["quote"],
                "source": "external_user_instruction"})
        if checkpoint_choice and checkpoint_choice["mode"] == "skip":
            preparation_arguments["checkpointChoice"] = {
                "mode": "skip", "quote": checkpoint_choice["quote"],
            }
        else:
            preparation_arguments.pop("checkpointChoice", None)
        try:
            prepared = self.approval_transactions.prepare_external_mcp_write(
                name, preparation_arguments,
                **({"batch_group": group} if group else {}),
                **({"external_session_id": self.workspace_guard.execution_target_session_context()}
                   if batch or "checkpointChoice" in preparation_arguments else {}),
            )
        except AgentGatewayError as exc:
            return self.no_write_error(name, "write_preparation", exc)
        except Exception as exc:  # noqa: BLE001 - preserve the redacted causal chain for the calling Agent.
            return self.no_write_error(
                name,
                "write_preparation",
                exc,
            )
        prepared = dict(prepared)
        if batch:
            prepared["_externalBatchId"] = batch.call_id
            prepared["_externalBatchOwner"] = self.workspace_guard.execution_target_session_context()
        if wait:
            prepared["_waitForResult"] = True
        if prepared.get("requiresUserConfirmation"):
            try:
                proposal = self.propose_write(prepared)
                if prompt_skill_provenance is not None:
                    proposal["promptSkillProvenance"] = prompt_skill_provenance
                return proposal
            except AgentGatewayError as exc:
                return self.no_write_error(
                    name,
                    "confirmation_proposal",
                    exc,
                )
        try:
            applied = self.approval_transactions.execute_prepared_external_mcp_write(
                prepared,
                agent_name=agent_name,
                **({"external_session_id": self.workspace_guard.execution_target_session_context()}
                   if prepared.get("checkpointUserPolicy") is not None or self.resources.context.get() else {}),
            )
        except AgentGatewayError as exc:
            return self.no_write_error(name, "transaction_start", exc)
        if batch and prepared.get("authoritativePreviewOnly") and applied.get("status") == "preview" and (
                ensure_dict(applied.get("result")).get("preview") is True
                and ensure_dict(applied.get("result")).get("ok") is not False):
            result = {**applied, "tool": name, "status": "ok", "mutationStarted": False, "committed": False,
                      "mutationApplied": False, "persistenceState": "not_applicable",
                      "gatewayContext": {"requestId": applied["operationId"]},
                      "outcome": {"schema": "vrcforge.tool_result.v1", "status": "ok",
                                  "summary": "Preview returned. No write was requested or committed."}}
        else:
            result = self.write_result(name, applied)
        if wait:
            result["_waitForResult"] = True
        result["canonicalToolName"] = canonical_tool_name(name)
        result["legacyAliasUsed"] = requested_name != name
        if prompt_skill_provenance is not None:
            result["promptSkillProvenance"] = prompt_skill_provenance
        return result


@dataclass
class RegisteredToolCalls:
    dispatch: ToolDispatch
    create_apply_request: Callable[[dict[str, Any]], dict[str, Any]]

    def call_tool(
        self, name: str, params: dict[str, Any] | None = None, agent_name: str = "external-agent",
        *, require_external_gateway: bool = True,
    ) -> dict[str, Any]:
        if require_external_gateway:
            result = self.dispatch.call_tool(name, params, agent_name)
        else:
            result = self.dispatch._call_registered_tool(name, params, agent_name)
        if isinstance(result, ToolApprovalRequest):
            return self.create_apply_request(result.request)
        return result


@dataclass
class ExternalAgentRequests:
    calls: RegisteredToolCalls
    guard_project_scope: Callable
    transactions: AgentApprovalTransactionService
    list_progress: Callable
    list_questions: Callable
    list_desktop_actions: Callable
    broadcast: Callable
    broadcast_goal_state: Callable
    broadcast_approvals: Callable

    async def call_scoped_tool(self, tool_name: str, params: dict[str, Any], agent_name: str) -> dict[str, Any]:
        if tool_name == "vrcforge_request_apply":
            target = str(params.get("target_tool") or params.get("targetTool") or "").strip()
            arguments = ensure_dict(params.get("arguments") or params.get("params"))
            self.guard_project_scope(target, arguments)
        else:
            self.guard_project_scope(tool_name, params)
        payload = await asyncio.to_thread(self.calls.call_tool, tool_name, params, agent_name)
        session_id = str(params.get("sessionId") or params.get("session_id") or "")
        project_root = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "")
        if tool_name.startswith("vrcforge_progress_"):
            await self.broadcast("agentProgress", self.list_progress(limit=30, session_id=session_id, project_root=project_root))
        elif tool_name in {"vrcforge_ask_user", "vrcforge_call_user"}:
            await self.broadcast("agentQuestions", self.list_questions(limit=30, session_id=session_id, project_root=project_root, include_answered=True))
        elif tool_name == "vrcforge_agent_desktop_action":
            await self.broadcast("agentDesktopActions", self.list_desktop_actions(limit=30, session_id=session_id, project_root=project_root))
        elif tool_name == "vrcforge_apply_approved":
            await self.broadcast_approvals()
            if isinstance(payload, dict) and payload.get("goalDelivery") is not None:
                await self.broadcast_goal_state({})
        return payload

    async def approve(self, approval_id: str) -> dict[str, Any]:
        payload = self.transactions.approve(approval_id)
        await self.broadcast_approvals()
        return payload

    async def reject(self, approval_id: str) -> dict[str, Any]:
        payload = self.transactions.reject(approval_id)
        await self.broadcast_approvals()
        if payload.get("goalDelivery") is not None:
            await self.broadcast_goal_state({})
        return payload


@dataclass
class ExternalAgentConnections:
    connectors: ExternalConnectors
    workspace: WorkspaceSnapshots
    checkpoint_recovery: AgentCheckpointRecoveryService
    audit: AuditService
    logs: DashboardLogs
    action_status: ConnectorActionStatusStore = field(default_factory=ConnectorActionStatusStore)

    def summarize_external_agent_audit(self, limit: int = 25) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        for entry in self.audit.recent_audit_logs(limit=limit * 3):
            event = str(entry.get("event") or "")
            if not any(marker in event for marker in ("approval", "checkpoint", "agent")):
                continue
            approval = entry.get("approval") if isinstance(entry.get("approval"), dict) else {}
            calls.append(
                {
                    "event": event,
                    "createdAt": entry.get("createdAt") or approval.get("createdAt") or entry.get("timestamp") or "",
                    "agentName": approval.get("agentName") or entry.get("agentName") or "",
                    "targetTool": approval.get("targetTool") or entry.get("targetTool") or "",
                    "status": approval.get("status") or entry.get("status") or "",
                    "riskLevel": approval.get("riskLevel") or entry.get("riskLevel") or "",
                }
            )
            if len(calls) >= limit:
                break
        return calls

    def external_agent_status_sync(self, project_path: str | None = None, generic_config_path: str | None = None) -> dict[str, Any]:
        config = self.connectors.config.ensure_config()
        health = self.workspace.safe_agent_health()
        manifest = self.workspace.safe_agent_manifest()
        selected_project_path = workspace_selection.selected_project_path_or(project_path)
        clients = connector_client_statuses(
            root_dir=runtime_paths.ROOT_DIR,
            project_path=selected_project_path,
            generic_config_path_value=generic_config_path,
            gateway_config_path=self.connectors.config.path,
        )
        return {
            **self.connectors.connector_bundle_sync({}),
            "contextProjectPath": selected_project_path,
            "clients": clients,
            "gateway": {
                "enabled": bool(config.enabled),
                "requiresToken": bool(config.require_token),
                "tokenConfigured": bool(config.token),
                "approvalTokenConfigured": bool(config.approval_token),
                "configPath": str(self.connectors.config.path),
                "mcpUrl": health.get("mcpUrl"),
                "restUrl": health.get("restUrl"),
                "pendingApprovalCount": health.get("pendingApprovalCount"),
                "checkpointArchiveMaxSizeMb": int(config.checkpoint_archive_max_size_mb),
                "autoCheckpointsEnabled": bool(config.auto_checkpoints_enabled),
                "checkpointArchiveUsage": self.checkpoint_recovery.checkpoint_archive_usage(config),
            },
            "advertisedTools": [
                {"name": tool.get("name"), "category": tool.get("category"), "write": bool(tool.get("write"))}
                for tool in list_or_empty(manifest.get("tools"))
                if isinstance(tool, dict)
            ],
            "writeTargets": [
                {"name": target.get("name"), "riskLevel": target.get("riskLevel"), "advanced": bool(target.get("advanced"))}
                for target in list_or_empty(manifest.get("writeTargets"))
                if isinstance(target, dict)
            ],
            "lastCalls": self.summarize_external_agent_audit(),
            "connectorActions": self.action_status.current(
                str(self.connectors.config.path), selected_project_path, clients,
            ),
        }

    def update_external_agent_gateway_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        checkpoint_limit = params.get("checkpointArchiveMaxSizeMb", params.get("checkpoint_archive_max_size_mb"))
        auto_checkpoints_enabled = params.get("autoCheckpointsEnabled")
        with self.connectors.config.edit_config() as config:
            if params.get("enabled") is not None:
                config.enabled = bool(params.get("enabled"))
            if type(auto_checkpoints_enabled) is bool:
                config.auto_checkpoints_enabled = auto_checkpoints_enabled
            if checkpoint_limit is not None:
                config.checkpoint_archive_max_size_mb = normalize_checkpoint_archive_max_size_mb(checkpoint_limit)
            if params.get("revokeToken") is True or params.get("revoke_token") is True:
                config.token = secrets.token_urlsafe(32)
                config.approval_token = secrets.token_urlsafe(32)
                rotated_at = datetime.now(timezone.utc).isoformat()
                config.token_created_at = config.token_created_at or rotated_at
                config.token_rotated_at = rotated_at
        prune_summary: dict[str, Any] | None = None
        if checkpoint_limit is not None:
            prune_summary = self.checkpoint_recovery.prune_checkpoint_archives(config.checkpoint_archive_max_size_mb)

        delete_ids = params.get("deleteCheckpointArchiveIds")
        if delete_ids is None:
            delete_ids = params.get("delete_checkpoint_archive_ids")
        delete_summary: dict[str, Any] | None = None
        if delete_ids:
            try:
                delete_summary = self.checkpoint_recovery.delete_checkpoint_archives(delete_ids)
            except Exception as exc:  # noqa: BLE001
                delete_summary = {"ok": False, "error": str(exc)}

        relocate_dir = params.get("checkpointArchiveDirectory")
        if relocate_dir is None:
            relocate_dir = params.get("checkpoint_archive_directory")
        relocate_summary: dict[str, Any] | None = None
        if isinstance(relocate_dir, str) and relocate_dir.strip():
            try:
                relocate_summary = self.checkpoint_recovery.relocate_checkpoint_archives(relocate_dir)
            except Exception as exc:  # noqa: BLE001
                relocate_summary = {"ok": False, "error": str(exc)}

        status = self.external_agent_status_sync()
        if prune_summary:
            status["gateway"]["checkpointArchivePrune"] = prune_summary
        if delete_summary is not None:
            status["gateway"]["checkpointArchiveDelete"] = delete_summary
        if relocate_summary is not None:
            status["gateway"]["checkpointArchiveRelocate"] = relocate_summary
        return status

    def install_external_agent_connector_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        client = str(params.get("client") or "").strip()
        project_path = workspace_selection.selected_project_path_or(params.get("projectPath") or params.get("project_path"))
        config_path = str(params.get("configPath") or params.get("config_path") or "").strip() or None
        try:
            action = install_connector(client, root_dir=runtime_paths.ROOT_DIR, project_path=project_path, config_path=config_path,
                                       gateway_config_path=self.connectors.config.path)
        except ConnectorInstallError as exc:
            action = exc.as_result(client=client or "unknown", action="install")
        except Exception as exc:  # noqa: BLE001 - connector UX should return diagnostics instead of crashing Settings.
            action = {
                "ok": False,
                "client": client or "unknown",
                "action": "install",
                "stage": "unexpected",
                "error": str(exc),
                "suggestion": "Export a support bundle and retry after restarting VRCForge.",
            }
        if config_path:
            action.setdefault("configPath", config_path)
        action_diagnostics = redaction.redact_sensitive({key: action[key] for key in ("error", "suggestion") if key in action})
        action = {**self.action_status.record(str(self.connectors.config.path), project_path, action), **action_diagnostics}
        self.logs.emit_log(
            "success" if action.get("ok") else "warn",
            "connectors",
            f"External agent connector install {'succeeded' if action.get('ok') else 'failed'}.",
            {
                "client": action.get("client"),
                "stage": action.get("stage", ""),
                "configPath": action.get("configPath", ""),
                "error": action.get("error", ""),
                "suggestion": action.get("suggestion", ""),
                "handshake": action.get("handshake", {}),
            },
        )
        return {**self.external_agent_status_sync(project_path, config_path), "lastConnectorAction": action}

    def uninstall_external_agent_connector_sync(self, params: dict[str, Any]) -> dict[str, Any]:
        client = str(params.get("client") or "").strip()
        project_path = workspace_selection.selected_project_path_or(params.get("projectPath") or params.get("project_path"))
        config_path = str(params.get("configPath") or params.get("config_path") or "").strip() or None
        try:
            action = uninstall_connector(client, root_dir=runtime_paths.ROOT_DIR, project_path=project_path, config_path=config_path,
                                         gateway_config_path=self.connectors.config.path)
        except ConnectorInstallError as exc:
            action = exc.as_result(client=client or "unknown", action="uninstall")
        except Exception as exc:  # noqa: BLE001
            action = {
                "ok": False,
                "client": client or "unknown",
                "action": "uninstall",
                "stage": "unexpected",
                "error": str(exc),
                "suggestion": "Export a support bundle and retry after restarting VRCForge.",
            }
        if config_path:
            action.setdefault("configPath", config_path)
        action_diagnostics = redaction.redact_sensitive({key: action[key] for key in ("error", "suggestion") if key in action})
        action = {**self.action_status.record(str(self.connectors.config.path), project_path, action), **action_diagnostics}
        self.logs.emit_log(
            "success" if action.get("ok") else "warn",
            "connectors",
            f"External agent connector uninstall {'succeeded' if action.get('ok') else 'failed'}.",
            {
                "client": action.get("client"),
                "stage": action.get("stage", ""),
                "configPath": action.get("configPath", ""),
                "error": action.get("error", ""),
                "suggestion": action.get("suggestion", ""),
            },
        )
        return {**self.external_agent_status_sync(project_path, config_path), "lastConnectorAction": action}

    def custom_connector_status(self, params: dict[str, Any]) -> dict[str, Any]:
        payload = self.connectors.connector_bundle_sync(params)
        return {**self.external_agent_status_sync(), **payload}
