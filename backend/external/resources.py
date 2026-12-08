"""Session-scoped MCP resource publication, validation and reads."""

from __future__ import annotations

import json
import secrets
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

from agent_tool_result_contract import normalize_agent_tool_result
from backend.common.atomic_io import stable_hash
from backend.common.values import ensure_dict
from backend.external.catalog import external_mcp_visible_value
from backend.external.resource_contract import (
    McpResourceError, McpWriteReceiptUnavailable, is_write_receipt_alias, scoped_base_uri,
)
from backend.tools.contracts import AgentGatewayError
from backend.workspace.guard import WorkspaceGuard
from backend.workspace.projects import extract_project_root
from execution_target import validate_execution_target

if TYPE_CHECKING:
    from mcp_resource_registry import McpResourceRegistry


def resource_identity(target: Mapping[str, Any] | None) -> dict[str, Any]:
    target = target if isinstance(target, Mapping) else {}
    project = target.get("project") if isinstance(target.get("project"), Mapping) else {}
    editor = target.get("editor") if isinstance(target.get("editor"), Mapping) else {}
    scene = target.get("scene") if isinstance(target.get("scene"), Mapping) else {}
    avatar = target.get("avatar") if isinstance(target.get("avatar"), Mapping) else {}
    obj = target.get("object") if isinstance(target.get("object"), Mapping) else {}
    component = target.get("component") if isinstance(target.get("component"), Mapping) else {}
    return {
        "projectId": project.get("projectId"),
        "projectRoot": project.get("root"),
        "unityPid": editor.get("unityPid"),
        "processStartTime": editor.get("processStartTime"),
        "coreInstanceId": editor.get("coreInstanceId"),
        "sceneGuid": scene.get("guid"),
        "sceneRevision": scene.get("revision"),
        "avatarGlobalObjectId": avatar.get("globalObjectId"),
        "objectGlobalObjectId": obj.get("globalObjectId"),
        "componentGlobalObjectId": component.get("globalObjectId"),
        "componentType": component.get("type"),
        "namespace": target.get("namespace"),
        "scope": target.get("scope"),
        "hierarchyPathIsIdentity": False,
    }


class ExternalResources:
    def __init__(
        self, registry: McpResourceRegistry | None, context: ContextVar,
        workspace: WorkspaceGuard, is_write_tool: Callable[[str], bool],
    ) -> None:
        self.registry = registry
        self.context = context
        self.workspace = workspace
        self._is_write_tool = is_write_tool

    @contextmanager
    def resource_context(self, context_id: str):
        if not isinstance(context_id, str) or not context_id:
            raise ValueError("A resource session context is required")
        token = self.context.set(context_id)
        try:
            yield
        finally:
            self.context.reset(token)

    @contextmanager
    def approved_resource_context(self, approval: Mapping[str, Any]):
        """Restore the owning internal runtime scope while an approval executes."""
        project = extract_project_root(ensure_dict(approval.get("arguments")))
        with self.registry.project_context(project) if self.registry else nullcontext():
            task_context = ensure_dict(approval.get("taskContext"))
            session_id = str(task_context.get("sessionId") or "").strip()
            restore_session = (
                session_id and self.context.get() is None
                and approval.get("approvalChannel") != "external_mcp"
            )
            with self.resource_context(f"runtime:{session_id}") if restore_session else nullcontext():
                yield

    def _sync_mcp_resource_catalogue(self, project_root: str, planning: list, execution: list,
                                     *, publish_identity: bool) -> None:
        """Publish shared registry metadata without touching Unity state."""

        catalogue_digest = stable_hash(
            json.dumps(
                {"planning": planning, "execution": execution},
                ensure_ascii=True,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        self.registry.publish(
            base_uri=f"vrcforge://catalog/tools/{catalogue_digest}",
            name="VRCForge shared Tool catalog",
            description="Canonical Tool descriptors shared by internal and external Agents; exposure layers only filter visibility.",
            resource_type="tool_catalog",
            data={
                "catalogGeneration": catalogue_digest,
                "planning": planning,
                "execution": execution,
                "sameDefinitionSource": True,
            },
            identity={},
            source_mode="gateway_registry",
            refresh_rule="Republish when the canonical Gateway Tool registry changes.",
        )
        context_id = self.context.get()
        if context_id is None or not publish_identity:
            return
        self.registry.publish(
            base_uri="vrcforge://session/current/identity",
            name="Current MCP session identity lock",
            description="Truthful Gateway identity-binding state. Exact Unity identity appears only after an explicitly targeted Tool call.",
            resource_type="session_identity_lock",
            data={
                "status": "unbound",
                "observedProjectRoots": [],
                "exactExecutionTarget": None,
                "note": "This summary is not write authority; writes require the exact ExecutionTarget envelope.",
            },
            identity={
                "projectId": None,
                "editorInstanceId": None,
                "sceneGuid": None,
                "avatarId": None,
            },
            source_mode="gateway_session",
            refresh_rule="Updated after explicit identity-bound Tool activity.",
            only_if_absent=True,
            context_id=context_id,
            project_root=project_root or None,
        )

    def validate_prompt_resource(self, uri, expected_type, expected_identity=None):
        context_id = self.context.get()
        if context_id is None:
            raise McpResourceError("Current Prompt context requires a resource session; historical resources remain readable")
        resource = self.registry.validate_reference(
            uri, expected_type=expected_type or None, expected_identity=expected_identity,
            context_id=context_id,
        )
        if expected_type == "session_identity_lock":
            data = resource["data"]
            if data.get("status") != "bound":
                raise McpResourceError("Current Gateway identity is unbound; explicitly bind an ExecutionTarget")
            target = validate_execution_target(data.get("exactExecutionTarget"))
            expected_resource_identity = resource_identity(target)
            base_uri = scoped_base_uri("vrcforge://session/current/identity", context_id)
            project_uri = self.registry.project_scoped_uri(base_uri, expected_resource_identity["projectRoot"])
            if resource["canonicalUri"] not in (base_uri, project_uri):
                raise McpResourceError("Prompt requires this Gateway's current identity lock")
            if resource["canonicalUri"] == base_uri:
                current = self.registry.read_context_alias(
                    "vrcforge://session/current/identity", context_id,
                    project_root=expected_resource_identity["projectRoot"],
                )
                if current["structuredContent"]["uri"] != resource["uri"]:
                    raise McpResourceError("The current project identity has changed")
            if resource["identity"] != expected_resource_identity:
                raise McpResourceError("Identity Resource anchors do not match its ExecutionTarget")
        return resource

    def list_mcp_resources(self, params: Mapping[str, Any], project_root: str, planning: list,
                           execution: list, *, publish_identity: bool) -> dict[str, Any]:
        self._sync_mcp_resource_catalogue(project_root, planning, execution, publish_identity=publish_identity)
        return self.registry.list(
            cursor=str(params.get("cursor") or ""),
            page_size=int(params.get("pageSize") or 100),
            context_id=self.context.get() or "unbound:no-current-context",
            project_root=project_root or None,
        )

    def list_mcp_resource_templates(self, _params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        return {"resourceTemplates": self.registry.templates()}

    def read_mcp_resource(self, uri: str) -> dict[str, Any]:
        identity_alias = "vrcforge://session/current/identity"
        parts = urlsplit(uri)
        selectors = parse_qs(parts.query, keep_blank_values=True)
        project_root = None
        if uri == identity_alias or (parts._replace(query="").geturl() == identity_alias and set(selectors) == {"projectPath"}):
            context_id = self.context.get()
            if context_id is None:
                raise McpResourceError("This resource alias requires a resource session")
            project_paths = selectors.get("projectPath")
            if project_paths is not None:
                if len(project_paths) != 1 or not Path(project_paths[0]).is_absolute():
                    raise McpResourceError("Identity resources require one absolute projectPath")
                project_root = project_paths[0]
            elif not self.registry.project.get():
                connected = self.workspace.connected_unity_projects()
                if len(connected) > 1:
                    raise AgentGatewayError(
                        "Multiple Unity projects are connected. Specify projectPath in the identity Resource URI.",
                        status_code=409, cause_code="multiple_projects_connected",
                        failure_layer="gateway_validation", failure_phase="external_mcp_project_scope_validation",
                        operation_kind="read", status="not_executed",
                        tool_routing_started=False, mutation_started=False, committed=False,
                        details={"connectedProjects": connected},
                    )
                if connected:
                    project_root = connected[0]
            return self.registry.read_context_alias(identity_alias, context_id, project_root=project_root)
        if is_write_receipt_alias(uri):
            context_id = self.context.get()
            if context_id is None:
                raise McpWriteReceiptUnavailable()
            try:
                return self.registry.read_context_alias(uri, context_id)
            except McpResourceError as exc:
                raise McpWriteReceiptUnavailable() from exc
        return self.registry.read(uri)

    def publish_mcp_tool_result_resource(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
        *,
        source_mode: str,
    ) -> dict[str, Any]:
        nested = result.get("result") if isinstance(result.get("result"), Mapping) else {}
        target = result.get("executionTarget") or nested.get("executionTarget")
        target = target if isinstance(target, Mapping) else None
        if normalize_agent_tool_result(
            result, fallback_summary="Tool Resource identity capture", write=self._is_write_tool(tool_name),
        )["status"] == "failed" or ensure_dict(result.get("outcome")).get("status") == "failed":
            target = None
        identity = resource_identity(target)
        operation_id = str(
            result.get("operationId")
            or result.get("requestId")
            or ensure_dict(result.get("outcome")).get("operationId")
            or ""
        ).strip()
        if not operation_id:
            operation_id = f"resource_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}"
        entries = [{
            "base_uri": f"vrcforge://operation/{operation_id}/receipt",
            "name": f"{tool_name} operation receipt",
            "description": "Immutable result captured from the shared Gateway Tool execution path.",
            "resource_type": "operation_receipt",
            "data": {
                "tool": tool_name,
                "operationId": operation_id,
                "result": external_mcp_visible_value(result),
            },
            "identity": identity, "source_mode": source_mode,
            "refresh_rule": "Immutable historical result; use a read-only Tool to observe the current target state.",
            "stale": target is None,
            "stale_reason": "execution_target_missing" if target is None else "",
        }]
        lowered_name = tool_name.casefold()
        if target is not None:
            snapshot_scope = str(target.get("scope") or "project")
            snapshot_id = stable_hash(
                f"{target.get('namespace') or json.dumps(dict(target), sort_keys=True)}:{tool_name}"
            )
            entries.append({
                "base_uri": f"vrcforge://snapshot/{snapshot_scope}/{snapshot_id}",
                "name": f"{tool_name} Unity snapshot",
                "description": "Identity-bound Tool result captured without any implicit Resource read scan.",
                "resource_type": "unity_snapshot",
                "data": {
                    "tool": tool_name,
                    "sourceOperationId": operation_id,
                    "result": external_mcp_visible_value(result),
                },
                "identity": identity, "source_mode": source_mode,
                "refresh_rule": "Invoke the corresponding read Tool directly.",
                "stale": False,
                "stale_reason": "",
            })
        if "checkpoint" in lowered_name or "diff" in lowered_name or "restore" in lowered_name:
            entries.append({"base_uri": f"vrcforge://checkpoint/{operation_id}/diff",
                "name": f"{tool_name} checkpoint evidence",
                "description": "Checkpoint or diff evidence captured by the explicit Tool call.",
                "resource_type": "checkpoint_diff",
                "data": {"tool": tool_name, "sourceOperationId": operation_id, "result": external_mcp_visible_value(result)},
                "identity": identity, "source_mode": source_mode,
                "refresh_rule": "Invoke an explicit checkpoint or diff Tool; resources/read never restores state.",
                "stale": target is None,
                "stale_reason": "execution_target_missing" if target is None else ""})
        if any(marker in lowered_name for marker in ("menu", "parameter", "animator", "controller", "control_graph")):
            entries.append({"base_uri": f"vrcforge://control-graph/{operation_id}",
                "name": f"{tool_name} control graph",
                "description": "Menu, parameter or animation graph evidence captured by the explicit Tool call.",
                "resource_type": "control_graph",
                "data": {"tool": tool_name, "sourceOperationId": operation_id, "result": external_mcp_visible_value(result)},
                "identity": identity, "source_mode": source_mode,
                "refresh_rule": "Invoke the corresponding control-graph read Tool.",
                "stale": target is None,
                "stale_reason": "execution_target_missing" if target is None else ""})
        if "gesture_manager" in lowered_name:
            entries.append({"base_uri": f"vrcforge://gesture-manager/{operation_id}/runtime",
                "name": f"{tool_name} Gesture Manager runtime",
                "description": "Gesture Manager runtime evidence captured by the explicit Tool call.",
                "resource_type": "gm_runtime",
                "data": {"tool": tool_name, "sourceOperationId": operation_id, "result": external_mcp_visible_value(result)},
                "identity": identity, "source_mode": source_mode,
                "refresh_rule": "Invoke an explicit Gesture Manager status or test Tool.",
                "stale": target is None,
                "stale_reason": "execution_target_missing" if target is None else ""})
        identity_resource = None
        if target is not None:
            identity_entry_index = len(entries)
            entries.append({"base_uri": "vrcforge://session/current/identity",
                "name": "Current MCP session identity lock",
                "description": "Exact ExecutionTarget last verified by the shared Gateway Tool path.",
                "resource_type": "session_identity_lock",
                "data": {
                    "status": "bound",
                    "exactExecutionTarget": dict(target),
                    "sourceOperationId": operation_id,
                },
                "identity": identity, "source_mode": source_mode,
                "refresh_rule": "Replaced only by a later explicit identity-bound Tool operation."})
        project_root = self.registry.project.get() or extract_project_root(
            {"projectPath": result.get("projectPath")} if result.get("projectPath") else dict(arguments)
        ) or identity.get("projectRoot")
        records = self.registry.publish_many(
            entries,
            context_id=self.context.get() or f"transient:{secrets.token_urlsafe(24)}",
            project_root=project_root,
        )
        receipt = records[0]
        if target is not None:
            identity_resource = records[identity_entry_index]
        if isinstance(result, dict):
            result["operationResource"] = receipt["uri"]
            result["resources"] = {
                "status": "available",
                "operationReceiptUri": receipt["uri"],
                "operationReceiptHandle": {
                    "uri": receipt["uri"],
                    "resourceType": receipt["resourceType"],
                    "revision": receipt["revision"],
                    "contentHash": receipt["contentHash"],
                },
                **(
                    {"identityLockUri": identity_resource["uri"]}
                    if identity_resource is not None
                    else {}
                ),
            }
        return receipt
