"""Sub-agent skill delegation domain module for the ROADMAP 1.2.0 runtime.

Every delegated skill runs through AgentGateway's existing allowlist and
runtime dispatch path. The legacy role result envelopes remain compatible,
selected-context review stays local and read-only, and blocked or unknown
skills fail visibly through the durable task registry.
"""

from __future__ import annotations

from contextvars import ContextVar
import json
from pathlib import Path
from typing import Any, Callable, Protocol

from agent_command_safety import normalize_filesystem_path
from agent_runtime_skill_executor import ReadScope, RuntimeSkillTool
from agent_subagent_runtime import project_child_handoff_evidence, redact_child_result_references
from agent_tool_result_reader import TOOL_NAME as RESULT_READER_TOOL
from agent_task_loop import SUB_AGENT_TASK_TOOLS
from general_agent_tools import _authorized_path
from internal_tool_blocks import CONVERSATION_TOOL_NAMES
from sub_agent_tasks import DEFAULT_SUB_AGENT_ROLE, CancelledError, SubAgentRole
from sub_agent_roles import load_sub_agent_roles
from unity_tool_schema_projection import canonical_unity_read_tool_input_schema


class RuntimeSkillGateway(Protocol):
    """子代理分发所需的最小 runtime Skill 执行面。"""

    def execute(
        self,
        tool_name: str,
        params: dict[str, Any],
        agent_name: str,
        *,
        read_scope: ReadScope | None = None,
    ) -> dict[str, Any]: ...

    def run_sub_agent_llm(self, *, task: str, child_session_id: str, provider: str, model: str,
                          thinking_level: str, execution_worker: bool, system_prompt: str,
                          max_steps: int | None, project_path: str,
                          selected_materials: list[dict[str, Any]], client_turn_id: str, task_source: str,
                          is_resume: bool, allowed_tools: list[str] | tuple[str, ...] | None,
                          cancel_event: Any, general_read_roots: tuple[str, ...] | None) -> dict[str, Any]: ...


def _checkpoint(cancel_event: Any) -> None:
    if cancel_event.is_set():
        raise CancelledError("Sub-agent task was cancelled.")


_PROJECT_PATH_KEYS = ("projectPath", "projectRoot", "project_path", "project_root")
_GENERAL_READ_TOOLS = frozenset({
    "vrcforge_list_directory", "vrcforge_read_text_file", "vrcforge_read_local_image",
    "vrcforge_find_files", "vrcforge_search_text",
})
_RUNTIME_CONTROL_TOOLS = SUB_AGENT_TASK_TOOLS | CONVERSATION_TOOL_NAMES | frozenset({
    "vrcforge_ask_user", "vrcforge_call_user", "vrcforge_browser", "vrcforge_request_project_selection",
    "vrcforge_vision_audit_multi", "vrcforge_create_goal", "vrcforge_update_goal",
    "vrcforge_progress_replace", "vrcforge_progress_create", "vrcforge_progress_update", "vrcforge_progress_delete",
})


def _delegated_read_scope(project_path: str, read_roots: tuple[str, ...]) -> ReadScope:
    def bind(tool: RuntimeSkillTool, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool.name in _RUNTIME_CONTROL_TOOLS:
            raise PermissionError("Runtime control tools cannot run through a read-only sub-agent skill.")
        params = {key: value for key, value in arguments.items() if not key.startswith("_")}
        if tool.name in _GENERAL_READ_TOOLS:
            source_root = str(params.get("projectPath") or "").strip()
            source_path = str(params.get("path") or "").strip()
            if source_root and source_path and not Path(source_path).is_absolute():
                params["path"] = str(Path(source_root) / source_path)
            params["_generalAllowedRoots"] = list(read_roots)
        else:
            supplied = [str(params.pop(key, "") or "").strip() for key in _PROJECT_PATH_KEYS]
            if any(value and (not project_path or normalize_filesystem_path(value) != normalize_filesystem_path(project_path))
                   for value in supplied):
                raise PermissionError("The delegated tool must use the project attached to its parent.")
            declares_project = "projectPath" in canonical_unity_read_tool_input_schema(tool.name).get("properties", {})
            if declares_project or any(supplied):
                if not project_path:
                    raise PermissionError("This delegated tool requires a project attached to its parent.")
                params["projectPath"] = project_path
        for key in ("packagePath", "package_path"):
            if params.get(key):
                params[key] = str(_authorized_path(str(params[key]), read_roots))
        return params

    return bind


def _dispatch(
    gateway: RuntimeSkillGateway,
    tool_name: str,
    params: dict[str, Any],
    agent_name: str,
    task_payload: dict[str, Any],
) -> dict[str, Any]:
    """经 runtime allowlist 执行一个技能并取回工具结果本体。

    blocked / unknown / failed 都转成 RuntimeError，由注册表落成
    failed 状态；这里绝不绕过 gateway 的策略闸另起炉灶。
    """
    arguments = {key: value for key, value in params.items() if not key.startswith("_")}
    scope = _delegated_read_scope(str(task_payload.get("projectPath") or ""), task_payload.get("_generalReadRoots", ()))
    return _dispatched_result(gateway.execute(tool_name, arguments, agent_name, read_scope=scope), tool_name)


def _dispatched_result(envelope: dict[str, Any], tool_name: str) -> dict[str, Any]:
    status = str(envelope.get("status") or "")
    if status != "executed":
        raise RuntimeError(str(envelope.get("error") or f"Skill was not executable: {tool_name}"))
    result = envelope.get("result")
    return result if isinstance(result, dict) else {"value": result}


def run_project_index_review(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
) -> dict[str, Any]:
    _checkpoint(cancel_event)
    project_path = str(payload.get("projectPath") or "").strip()
    if not project_path:
        raise RuntimeError("project_index_review requires projectPath (or projectRoot/project_path).")
    # The fixed role owns only the App's index cache for its bound project.
    # User-selected tools and argument overrides still use the read-only lane.
    index_tool = "vrcforge_scan_project_index"
    result = _dispatched_result(gateway.execute(
        index_tool,
        {"projectPath": project_path, "maxFiles": payload.get("maxFiles") or 100000},
        "sub-agent:project_index_review",
    ), index_tool)
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    changed = bool(summary.get("changed"))
    scanner_families = result.get("summary", {}).get("scannerFamilies") if isinstance(result.get("summary"), dict) else []
    summary_text = (
        f"Project index {'changed' if changed else 'is clean'}: "
        f"+{summary.get('addedFiles', 0)} / ~{summary.get('modifiedFiles', 0)} / -{summary.get('deletedFiles', 0)}; "
        f"scanner families: {', '.join(scanner_families or []) or 'none'}."
    )
    _checkpoint(cancel_event)
    return {
        "ok": bool(result.get("ok")),
        "schema": "vrcforge.sub_agent.project_index_review.v1",
        "role": "project_index_review",
        "readOnly": True,
        "summaryText": summary_text,
        "plannerEvidence": {
            "role": "project_index_review",
            "changed": changed,
            "addedFiles": int(summary.get("addedFiles") or 0),
            "modifiedFiles": int(summary.get("modifiedFiles") or 0),
            "deletedFiles": int(summary.get("deletedFiles") or 0),
            "scannerFamilies": [str(item)[:120] for item in (scanner_families or [])[:12]],
        },
        "projectIndex": result,
        "proposedNextAction": "Run targeted scanners for the affected families before planning writes." if changed else "No project-index-triggered scanner rerun is needed.",
    }


def run_validation_triage(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
) -> dict[str, Any]:
    _checkpoint(cancel_event)
    result = _dispatch(
        gateway,
        "vrcforge_run_validation_report",
        {
            "avatarPath": payload.get("avatarPath") or payload.get("avatar_path") or "",
            "projectPath": payload.get("projectPath") or payload.get("project_path") or "",
            "includeQuest": payload.get("includeQuest", True),
            "maxErrors": payload.get("maxErrors") or 50,
        },
        "sub-agent:validation_triage",
        payload,
    )
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    severity_counts = summary.get("severityCounts") if isinstance(summary.get("severityCounts"), dict) else {}
    summary_text = (
        "Validation triage finished: "
        f"{severity_counts.get('Error', 0)} error(s), "
        f"{severity_counts.get('Warning', 0)} warning(s), "
        f"{severity_counts.get('Suggestion', 0)} suggestion(s)."
    )
    return {
        "ok": bool(result.get("ok")),
        "schema": "vrcforge.sub_agent.validation_triage.v1",
        "role": "validation_triage",
        "readOnly": True,
        "summaryText": summary_text,
        "plannerEvidence": {
            "role": "validation_triage",
            "severityCounts": {
                "Error": int(severity_counts.get("Error") or 0),
                "Warning": int(severity_counts.get("Warning") or 0),
                "Suggestion": int(severity_counts.get("Suggestion") or 0),
            },
        },
        "validation": result,
        "proposedNextAction": "Convert selected validation findings into separate supervised fix plans.",
    }


def run_selected_context_review(payload: dict[str, Any], cancel_event: Any) -> dict[str, Any]:
    """纯本地文本处理，无外部工具，不走 gateway。"""
    _checkpoint(cancel_event)
    selected_text = str(payload.get("selectedText") or payload.get("selected_text") or "").strip()
    if not selected_text:
        selected_text = str(payload.get("task") or "").strip()
    preview = selected_text[:1600]
    omitted = max(0, len(selected_text) - len(preview))
    summary_text = (
        f"Selected context opened in a sub-agent thread: {len(selected_text)} character(s)"
        + (f", preview truncated by {omitted} character(s)." if omitted else ".")
    )
    _checkpoint(cancel_event)
    return {
        "ok": True,
        "schema": "vrcforge.sub_agent.selected_context_review.v1",
        "role": "selected_context_review",
        "readOnly": True,
        "summaryText": summary_text,
        "plannerEvidence": {
            "role": "selected_context_review",
            "selectedTextPreview": preview,
            "selectedTextCharacters": len(selected_text),
        },
        "selectedTextPreview": preview,
        "selectedTextCharacters": len(selected_text),
        "proposedNextAction": "Use this scoped sub-agent thread for follow-up review without branching the main chat history.",
    }


def run_package_install_diagnosis(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
) -> dict[str, Any]:
    _checkpoint(cancel_event)
    result = _dispatch(
        gateway,
        "vrcforge_diagnose_package_install_errors",
        dict(payload or {}),
        "sub-agent:package_install_diagnosis",
        payload,
    )
    symptoms = result.get("symptoms") if isinstance(result.get("symptoms"), list) else []
    titles = [str(item.get("title") or item.get("code") or "") for item in symptoms if isinstance(item, dict)]
    symptom_codes = [str(item.get("code") or "") for item in symptoms if isinstance(item, dict)]
    summary_text = f"Package install diagnosis found {len(symptoms)} symptom(s): {', '.join(titles[:4]) or 'none'}."
    return {
        "ok": bool(result.get("ok")),
        "schema": "vrcforge.sub_agent.package_install_diagnosis.v1",
        "role": "package_install_diagnosis",
        "readOnly": True,
        "summaryText": summary_text,
        "plannerEvidence": {
            "role": "package_install_diagnosis",
            "symptomCount": len(symptoms),
            "symptomCodes": [item[:120] for item in symptom_codes[:8] if item],
            "symptomTitles": [item[:240] for item in titles[:8] if item],
        },
        "diagnostics": result,
        "proposedNextAction": "Create a separate supervised repair plan for any selected symptom.",
    }


def run_outfit_import_plan_review(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
) -> dict[str, Any]:
    _checkpoint(cancel_event)
    package_path = str(payload.get("packagePath") or "").strip()
    if not package_path:
        raise RuntimeError("outfit_import_plan_review requires params.packagePath.")
    result = _dispatch(
        gateway,
        "vrcforge_plan_outfit_import",
        dict(payload or {}),
        "sub-agent:outfit_import_plan_review",
        payload,
    )
    plan = result.get("plan") if isinstance(result.get("plan"), dict) else {}
    ready = bool(plan.get("readyToApply"))
    summary_text = (
        f"Outfit import plan {'ready' if ready else 'needs review'}: "
        f"kind={plan.get('kind') or 'unknown'}, writeTarget={plan.get('writeTarget') or 'none'}."
    )
    return {
        "ok": bool(result.get("ok")),
        "schema": "vrcforge.sub_agent.outfit_import_plan_review.v1",
        "role": "outfit_import_plan_review",
        "readOnly": True,
        "planOnly": True,
        "summaryText": summary_text,
        "plannerEvidence": {
            "role": "outfit_import_plan_review",
            "readyToApply": ready,
            "kind": str(plan.get("kind") or "")[:120],
            "writeTarget": str(plan.get("writeTarget") or "")[:240],
            "blockers": [
                str(item)[:240]
                for item in (plan.get("blockers") if isinstance(plan.get("blockers"), list) else [])[:8]
            ],
        },
        "importPlan": result,
        "proposedNextAction": "Queue the normal VRCForge approval from the parent thread if the user accepts this plan." if ready else "Resolve package ambiguity before requesting a write.",
    }


# skill_delegate 的控制键：这些不作为工具参数下发。
_DELEGATE_CONTROL_KEYS = {
    "toolName",
    "tool_name",
    "skillParams",
    "skill_params",
    "skillArguments",
    "skill_arguments",
    "source",
}


def run_skill_delegate(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
) -> dict[str, Any]:
    """/delegate 任意技能分发：allowlist 内任何只读/预览技能都可被委派。

    参数约定：payload.toolName 指定技能名；工具参数优先取
    payload.skillParams（显式），否则回落为 payload 去掉控制键
    （让 projectPath/packagePath 之类常用键自然透传）。
    """
    _checkpoint(cancel_event)
    tool_name = str(payload.get("toolName") or payload.get("tool_name") or "").strip()
    if not tool_name:
        raise RuntimeError("skill_delegate requires params.toolName (or params.tool_name).")
    explicit_params = payload.get("skillParams") if isinstance(payload.get("skillParams"), dict) else None
    tool_params = dict(explicit_params) if explicit_params is not None else {
        key: value for key, value in (payload or {}).items() if key not in _DELEGATE_CONTROL_KEYS
    }
    skill_arguments = str(payload.get("skillArguments") or payload.get("skill_arguments") or "").strip()
    if skill_arguments:
        # Registry skills resolve $ARGUMENTS from this semantic field. Direct
        # tools only receive it when an API caller explicitly supplied it.
        tool_params.setdefault("arguments", skill_arguments)
    result = _dispatch(gateway, tool_name, tool_params, "sub-agent:skill_delegate", payload)
    _checkpoint(cancel_event)
    ok = bool(result.get("ok")) if "ok" in result else True
    summary_source = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    summary_hint = str(result.get("summaryText") or summary_source.get("summaryText") or "").strip()
    summary_text = summary_hint or f"Delegated skill {tool_name} {'finished' if ok else 'reported a problem'}."
    evidence = project_child_handoff_evidence(tool_name, result, max_chars=12000)
    coverage = {
        "excerpt": evidence.get("truncated") is True,
        "sourceIncomplete": evidence["sourceIncomplete"],
    }
    report = {"toolName": tool_name, "evidenceCoverage": coverage,
              "sourceCompleteness": evidence.get("sourceCompleteness", []), "facts": evidence.get("data", {})}
    return {
        "ok": ok,
        "schema": "vrcforge.sub_agent.skill_delegate.v1",
        "role": "skill_delegate",
        "readOnly": True,
        "toolName": tool_name,
        "summaryText": redact_child_result_references(summary_text),
        "finalReport": "Delegated read evidence:\n" + json.dumps(report, ensure_ascii=False, separators=(",", ":")),
        "plannerEvidence": {
            "role": "skill_delegate",
            "toolName": tool_name[:160],
            "evidenceCoverage": coverage,
            "sourceCompleteness": report["sourceCompleteness"],
        },
        "result": result,
        "proposedNextAction": "Review the delegated skill output in the parent thread before planning any write.",
    }


_OUTFIT_INSPECTION_TOOL = "vrcforge_inspect_outfit_package"
_OUTFIT_COUNTS = ("unityPackageCount", "prefabCandidateCount", "textureCount")
_OUTFIT_COVERAGE = ("assetCountScope", "truncated", "nestedPathnamesTruncated", "warningCount",
                    "archiveCount", "archiveUnityPackageCount", "archiveCensusComplete")
# Scoped to the native child turn. Tool execution is synchronous on this worker.
_OUTFIT_INSPECTION = ContextVar("child_outfit_inspection", default=None)


def outfit_inventory_parent(owner: str) -> str | None:
    bound = _OUTFIT_INSPECTION.get()
    scope = bound[0] if bound else None
    if scope and scope.get("childOwner") == owner:
        return scope.get("parentOwner")
    return None


def child_outfit_read_scope(
    project_path: str,
    read_roots: tuple[str, ...],
) -> ReadScope:
    bind_read = _delegated_read_scope(project_path, read_roots)
    def bind(tool: RuntimeSkillTool, arguments: dict[str, Any]) -> dict[str, Any]:
        inspection = _OUTFIT_INSPECTION.get()
        if tool.name == RESULT_READER_TOOL:
            return bind_read(tool, arguments)
        if inspection is not None and inspection[0] is None:
            raise PermissionError("The original package is outside the current scope. Use the existing inspection result.")
        params = bind_read(tool, arguments)
        if inspection is not None:
            expected, dispatched = inspection
            if tool.name == _OUTFIT_INSPECTION_TOOL and params.get("archiveCursor"):
                if "packagePath" in params and params["packagePath"] != expected["packagePath"]:
                    raise PermissionError("Continue the archive in the delegated package scope.")
                # The cursor is checked against both the session owner and the exact source.
                params["packagePath"] = expected["packagePath"]
                return params
            if params.get("packagePath") != expected["packagePath"] or (
                params.get("maxEntries", 5000) != expected["maxEntries"]
            ):
                raise PermissionError("Use the exact packagePath and maxEntries in the delegated inspection scope.")
            if dispatched:
                raise RuntimeError("The delegated inspection already ran. Use its existing result.")
            _OUTFIT_INSPECTION.set((expected, True))
        return params

    return bind


def run_outfit_package_inspection(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
) -> dict[str, Any]:
    _checkpoint(cancel_event)
    package_path = str(payload.get("packagePath") or payload.get("package_path") or "").strip()
    if not package_path:
        raise RuntimeError("outfit_package_inspection requires params.packagePath.")
    prior = payload.get("_priorOutfitInspection") if payload.get("isResume") else None
    can_reuse = isinstance(prior, dict) and all(isinstance(prior.get(key), int) for key in _OUTFIT_COUNTS)
    scope = None
    try:
        scope = {
            "packagePath": str(_authorized_path(package_path, payload.get("_generalReadRoots", ()))),
            "maxEntries": int(payload.get("maxEntries") or 5000),
        }
        if payload.get("_taskSeed") and payload.get("childSessionId") and payload.get("parentSessionId"):
            scope.update(childOwner=f"runtime:{payload['childSessionId']}", parentOwner=f"runtime:{payload['parentSessionId']}")
    except OSError:
        if not can_reuse:
            raise
    token = _OUTFIT_INSPECTION.set((scope, False))
    try:
        result = run_readonly_llm_agent(
            gateway, payload if scope is not None else {**payload, "tools": []}, cancel_event,
            scope_material={"label": "Delegated inspection tool arguments", "packagePath": scope["packagePath"],
                            "maxEntries": scope["maxEntries"]} if scope is not None else None,
        )
    finally:
        _OUTFIT_INSPECTION.reset(token)

    steps = result["rawResult"].get("steps") or []
    receipts = [step for step in steps if step.get("tool") == _OUTFIT_INSPECTION_TOOL]
    for receipt in reversed(receipts):
        inspection = receipt.get("result")
        if isinstance(inspection, dict) and inspection.get("ok") is True:
            summary = inspection["summary"]
            result["plannerEvidence"].update({
                key: summary[key] for key in (*_OUTFIT_COUNTS, *_OUTFIT_COVERAGE) if key in summary
            })
            result["plannerEvidence"]["warningCount"] = len(inspection.get("warnings") or [])
            if isinstance(inspection.get("sourceRead"), dict):
                # Page tokens remain private to this child. The parent can consume a
                # finished inventory or ask the same child to continue a partial scan.
                result["plannerEvidence"]["sourceRead"] = {
                    key: value for key, value in inspection["sourceRead"].items() if key != "nextRequest"
                }
            break
    else:
        if can_reuse and not receipts:
            result["plannerEvidence"].update({
                key: prior[key] for key in (*_OUTFIT_COUNTS, *_OUTFIT_COVERAGE, "sourceRead") if key in prior
            })
        elif result.get("status") != "paused":
            failure = next(
                (receipt["error"] for receipt in receipts if receipt.get("error")),
                result.get("error")
                or "The child did not obtain a successful package inspection receipt.",
            )
            result["ok"] = False
            result["status"] = "failed"
            result["error"] = result["summaryText"] = failure
            # Keep the provider's reply in its native conversation. Only a
            # receipt-backed initial report is handed to the parent as output.
            result.pop("finalReport")
    return result


def run_readonly_llm_agent(
    gateway: RuntimeSkillGateway,
    payload: dict[str, Any],
    cancel_event: Any,
    *,
    scope_material: dict[str, Any] | None = None,
    execution_worker: bool = False,
) -> dict[str, Any]:
    """Run one independent child session through AgentGateway's native runtime loop."""
    _checkpoint(cancel_event)
    task = str(payload.get("task") or "").strip()
    child_session_id = str(payload.get("childSessionId") or "").strip()
    if not task or not child_session_id:
        raise RuntimeError("llm_readonly requires task and childSessionId.")
    raw_materials = payload.get("selectedMaterials") or payload.get("selected_materials") or []
    if not isinstance(raw_materials, list) or any(not isinstance(item, dict) for item in raw_materials):
        raise RuntimeError("selectedMaterials must be a list of objects.")
    # Deliberately never forward parent native history, task seed, or arbitrary params.
    materials = [dict(item) for item in raw_materials]
    if payload.get("isResume") and isinstance(payload.get("_resumeContext"), dict):
        materials.insert(0, payload["_resumeContext"])
    if scope_material is not None:
        materials.insert(0, scope_material)
    # The registry projects this private value from its typed task record.
    read_roots = payload.get("_generalReadRoots")
    response = gateway.run_sub_agent_llm(
        task=task,
        task_source=payload.get("taskSource", "parent_agent"),
        child_session_id=child_session_id,
        provider=str(payload.get("provider") or ""),
        model=str(payload.get("model") or "").strip(),
        thinking_level=str(payload.get("thinkingLevel") or ""),
        execution_worker=execution_worker,
        system_prompt=str(payload.get("systemPrompt") or payload.get("system_prompt") or "").strip(),
        max_steps=payload.get("maxSteps"),
        project_path=str(payload.get("projectPath") or "").strip(),
        selected_materials=materials,
        client_turn_id=str(payload.get("taskId") or ""),
        is_resume=bool(payload.get("isResume")),
        allowed_tools=payload["tools"],
        general_read_roots=read_roots if isinstance(read_roots, tuple) else (),
        cancel_event=cancel_event,
    )
    _checkpoint(cancel_event)
    if not isinstance(response, dict) or not isinstance(response.get("finalReport"), str):
        raise RuntimeError("Native child runtime did not return a final report.")
    role_id = str(payload.get("roleId") or "llm_readonly")
    raw_route = response.get("providerRoute")
    provider_route = {
        key: raw_route[key]
        for key in ("provider", "model", "thinkingLevel")
        if isinstance(raw_route, dict) and isinstance(raw_route.get(key), str)
        and (key != "thinkingLevel" or raw_route.get(key))
    }
    pause = {
        key: response[key]
        for key in ("partialEvidence", "remainingTask")
        if response.get("status") == "paused" and key in response
    }
    failures = {
        key: response[key] for key in ("error", "errorCode", "runtimeError", "reason")
        if response.get(key)
    }
    if isinstance(failures.get("error"), str):
        failures["error"] = redact_child_result_references(failures["error"])
    return {
        "ok": bool(response.get("ok", True)),
        "schema": "vrcforge.sub_agent.llm_worker.v1" if execution_worker else "vrcforge.sub_agent.llm_readonly.v1",
        **({"status": response["status"]} if response.get("status") else {}),
        **failures,
        **pause,
        "role": role_id,
        "readOnly": not execution_worker,
        "childSessionId": child_session_id,
        "summaryText": redact_child_result_references(str(response.get("summaryText") or response["finalReport"]))[:1000],
        "finalReport": redact_child_result_references(response["finalReport"]),
        "plannerEvidence": {"role": role_id, "childSessionId": child_session_id,
                            "stepCount": int(response.get("stepCount") or 0),
                            **({"evidenceCoverage": response["evidenceCoverage"]}
                               if isinstance(response.get("evidenceCoverage"), dict) else {})},
        "rawResult": response.get("rawResult", response),
        "providerRoute": provider_route,
        "resumable": response.get("resumable") is True,
    }


def build_sub_agent_roles(*, data_dir: str | Path | None = None,
                          builtin_dir: str | Path | None = None) -> list[SubAgentRole]:
    """Load packaged role declarations and user additions from DATA_DIR."""
    return load_sub_agent_roles(data_dir=data_dir, builtin_dir=builtin_dir)


def build_sub_agent_input_schema(
    roles: list[SubAgentRole] | None = None,
    *,
    read_only_roles_only: bool = False,
) -> dict[str, Any]:
    """Build the public delegate schema from the executable role catalogue."""

    roles = roles if roles is not None else build_sub_agent_roles()
    if read_only_roles_only:
        roles = [role for role in roles if role.read_only]
    role_ids = [role.id for role in roles]
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "role": {
                "type": "string",
                "enum": role_ids,
                "description": f"Optional; omit for {DEFAULT_SUB_AGENT_ROLE} for general read-only research. "
                "Choose a conversational agent for interpretation or follow-up questions. "
                "Single-run inspectors return the results of their predefined operation. " + "; ".join(
                    f"{role.id} ({'conversational agent' if role.handler in {'llm_readonly', 'llm_worker'} else 'single-run inspector'}, "
                    f"{role.title}): {role.description}" for role in roles
                ),
            },
            "task": {"type": "string", "description": "Bounded task for the selected role. Use actual line breaks for multiline instructions."},
            "provider": {"type": "string", "description": "Optional provider override; takes precedence over legacy params.provider."},
            "model": {"type": "string", "description": "Optional provider model override; defaults to the configured provider model."},
            "thinkingLevel": {"type": "string", "description": "Optional reasoning level; takes precedence over legacy params.thinkingLevel."},
            "systemPrompt": {"type": "string", "description": "Optional role instructions for this child session. Preserve actual line breaks and indentation."},
            "maxSteps": {"type": "integer", "minimum": 1,
                         "description": "Optional model request budget. Omit to run until completion. Reaching an explicit budget pauses the child."},
            "selectedMaterials": {
                "type": "array", "items": {"type": "object"},
                "description": "Select only short excerpts or verified facts needed for this child task. For Skill guidance, "
                "pass the adopted short constraint and its guidanceSource with exact name, optional file, page and version. "
                "The child can read the installed file as needed. Keep whole Skill bodies and catalogs in the parent. "
                "Parent resultRef and archiveId values cannot be read by the child. Include the necessary short fact if it depends on an earlier receipt.",
            },
            "prompt": {"type": "string", "description": "Alias for task. Use actual line breaks for multiline instructions."},
            "displayName": {"type": "string"},
            "display_name": {"type": "string"},
            "parentSessionId": {"type": "string"},
            "parent_session_id": {"type": "string"},
            "projectPath": {"type": "string", "description": "Exact absolute filesystem path of the project bound to this task."},
            "projectRoot": {"type": "string", "description": "Alias for projectPath. Supply the same absolute filesystem path."},
            "project_path": {"type": "string", "description": "Alias for projectPath. Supply the same absolute filesystem path."},
            "params": {
                "type": "object",
                "additionalProperties": True,
                "properties": {
                    "packagePath": {"type": "string", "description": "Required by outfit_package_inspection and outfit_import_plan_review."},
                    "package_path": {"type": "string", "description": "Existing alias accepted by outfit_package_inspection."},
                    "maxEntries": {"type": "integer", "minimum": 1, "maximum": 50000},
                    "toolName": {"type": "string", "description": "Required by skill_delegate; exact allowlisted tool or Skill name."},
                    "tool_name": {"type": "string", "description": "Existing alias of toolName."},
                    "skillParams": {"type": "object", "additionalProperties": True},
                    "skill_params": {"type": "object", "additionalProperties": True},
                    "skillArguments": {"type": "string"},
                    "skill_arguments": {"type": "string"},
                },
            },
        },
    }


def build_sub_agent_role_handlers(
    gateway: RuntimeSkillGateway,
    roles: list[SubAgentRole] | None = None,
) -> dict[str, Callable[[dict[str, Any], Any], dict[str, Any]]]:
    """Bind fixed inspectors and conversational roles to their declared execution profiles."""
    handlers = {
        "project_index_review": lambda payload, cancel_event: run_project_index_review(gateway, payload, cancel_event),
        "validation_triage": lambda payload, cancel_event: run_validation_triage(gateway, payload, cancel_event),
        "selected_context_review": lambda payload, cancel_event: run_selected_context_review(payload, cancel_event),
        "package_install_diagnosis": lambda payload, cancel_event: run_package_install_diagnosis(gateway, payload, cancel_event),
        "outfit_import_plan_review": lambda payload, cancel_event: run_outfit_import_plan_review(gateway, payload, cancel_event),
        "skill_delegate": lambda payload, cancel_event: run_skill_delegate(gateway, payload, cancel_event),
        "llm_readonly": lambda payload, cancel_event: run_readonly_llm_agent(gateway, payload, cancel_event),
    }
    for role in roles if roles is not None else build_sub_agent_roles():
        if role.handler in {"llm_readonly", "llm_worker"}:
            def run_role(payload: dict[str, Any], cancel_event: Any, *, role_id: str = role.id, worker: bool = role.handler == "llm_worker") -> dict[str, Any]:
                role_payload = dict(payload)
                role_payload.setdefault("roleId", role_id)
                if role_id == "outfit_package_inspection":
                    return run_outfit_package_inspection(gateway, role_payload, cancel_event)
                return run_readonly_llm_agent(gateway, role_payload, cancel_event, execution_worker=worker and role_payload.get("toolProfile") != "read-only")

            handlers[role.id] = run_role
    return handlers
